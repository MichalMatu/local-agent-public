"""Mac host payload retention: preview and fenced, explicit local compaction."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from local_agent.foundation.process import fsync_directory
from local_agent.repository.host_mailbox_reader import _git
from local_agent.runtime.task_contract import task_digest
from local_agent.supervisor import host_tasks
from local_agent.supervisor.host_control import HostControlSource, host_supervisor_lease
from local_agent.supervisor.host_remote_intake import refresh_host_control_checkout

DEFAULT_KEEP = 50
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _remote_objects(source: HostControlSource) -> tuple[str, dict[str, str]]:
    """Pin one observed origin snapshot; a preview does not fetch or authorize."""
    sha = _git(source.checkout, "rev-parse", "--verify",
               "refs/remotes/origin/agent-control", limit=128).strip()
    if not _OID.fullmatch(sha):
        raise ValueError("invalid remote snapshot")
    prefix = f"{source.namespace}/task-results/"
    rows = _git(source.checkout, "ls-tree", "-r", sha, "--", prefix,
                limit=4 * 1024 * 1024)
    objects = {}
    for row in rows.splitlines():
        left, sep, name = row.partition("\t")
        if not sep or not name.startswith(prefix) or not name.endswith(".json"):
            continue
        task_id = name[len(prefix):-5]
        if not host_tasks._TASK_ID_RE.fullmatch(task_id):
            continue
        parts = left.split()
        if len(parts) != 3 or parts[:2] != ["100644", "blob"] or not _OID.fullmatch(parts[2]):
            continue
        if task_id in objects:
            raise ValueError("duplicate remote result")
        objects[task_id] = parts[2]
    return sha, objects


def _blob_oid(data: bytes, oid: str) -> str:
    digest = hashlib.sha1() if len(oid) == 40 else hashlib.sha256()
    digest.update(b"blob " + str(len(data)).encode("ascii") + b"\0" + data)
    return digest.hexdigest()


def _load(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("unsafe or absent local record")
    return host_tasks._load_private_request(path)


def preview_host_payload_retention(
    source: HostControlSource, state_dir: Path, *, keep: int = DEFAULT_KEEP,
) -> dict[str, Any]:
    """Classify exact published local result/request pairs, without any mutation.

    The caller must select the exact installation and a trusted control checkout.
    This is advisory only: a future writer must independently fence the worker,
    revalidate all evidence and durably commit no-replay authority before unlink.
    """
    if type(keep) is not int or not 1 <= keep <= 1000:
        raise ValueError("keep must be an integer in 1..1000")
    sha, objects = _remote_objects(source)
    return _preview_snapshot(source, state_dir, keep, sha, objects)


def _preview_snapshot(source, state_dir, keep, sha, objects):
    base = state_dir / "host-tasks"
    result_dir = base / "results"
    if not base.exists() and not base.is_symlink():
        return {"snapshot": sha, "keep": keep, "eligible": 0, "protected": 0,
                "candidate_pairs": 0, "candidate_bytes": 0, "candidate_ids": []}
    host_tasks._require_private_dir(base)
    for directory in (result_dir, base / "requests", base / "claims", base / "remote-approvals"):
        if directory.exists() or directory.is_symlink():
            host_tasks._require_private_dir(directory)
    eligible: list[tuple[int, str, int]] = []
    protected = 0
    for path in sorted(result_dir.glob("*.json")):
        tid = path.stem
        try:
            if (not host_tasks._TASK_ID_RE.fullmatch(tid) or tid not in objects
                    or host_tasks.retired_host_result(base, tid) is not None):
                raise ValueError("not remotely confirmed")
            result = _load(path)
            digest = result.get("task_digest")
            if (result.get("id") != tid or result.get("status") not in {"done", "failed"}
                    or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
                    or result.get("target_host_id") != source.host_id
                    or result.get("target_installation_id") != source.installation_id):
                raise ValueError("not a matching terminal result")
            approval = _load(base / "remote-approvals" / path.name)
            if (approval.get("id"), approval.get("host_id"), approval.get("installation_id"),
                    approval.get("task_digest")) != (tid, source.host_id, source.installation_id, digest):
                raise ValueError("approval mismatch")
            request_path = base / "requests" / path.name
            request = _load(request_path)
            if (request.get("id"), request.get("target_host_id"),
                    request.get("target_installation_id"), task_digest(request)) != (
                        tid, source.host_id, source.installation_id, digest):
                raise ValueError("request mismatch")
            claim_path = base / "claims" / path.name
            if claim_path.exists() or claim_path.is_symlink():
                claim = _load(claim_path)
                if (claim.get("id"), claim.get("target_host_id"),
                        claim.get("target_installation_id"), claim.get("task_digest"),
                        claim.get("status")) != (tid, source.host_id, source.installation_id, digest, "claimed"):
                    raise ValueError("claim mismatch")
            elif not (result.get("status") == "failed"
                      and result.get("failure_reason") == "invalid_task_file"
                      and result.get("started_at") is None):
                raise ValueError("missing claim")
            envelope = {"version": 1, "id": tid, "status": result["status"],
                        "target_host_id": source.host_id,
                        "target_installation_id": source.installation_id,
                        "task_digest": digest, "result": result}
            # Exact current Mac publication bytes; older or divergent encodings
            # are deliberately protected rather than normalized or overwritten.
            data = (json.dumps(envelope, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            if _blob_oid(data, objects[tid]) != objects[tid]:
                raise ValueError("remote result mismatch")
            info = path.stat()
            eligible.append((info.st_mtime_ns, tid, info.st_size + request_path.stat().st_size))
        except (OSError, ValueError, TypeError):
            protected += 1
    eligible.sort(reverse=True)
    candidates = eligible[keep:]
    return {"snapshot": sha, "keep": keep, "eligible": len(eligible), "protected": protected,
            "candidate_pairs": len(candidates), "candidate_bytes": sum(row[2] for row in candidates),
            "candidate_ids": [row[1] for row in candidates]}



def _envelope_bytes(source: HostControlSource, tid: str, result: dict[str, Any]) -> bytes:
    envelope = {"version": 1, "id": tid, "status": result["status"],
                "target_host_id": source.host_id,
                "target_installation_id": source.installation_id,
                "task_digest": result["task_digest"], "result": result}
    return (json.dumps(envelope, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _finish_retirement(source: HostControlSource, base: Path, tid: str,
                       receipt: dict[str, Any], objects: dict[str, str]) -> int:
    """Resume interrupted unlink only if the exact remote object is still present."""
    if ((receipt["target_host_id"], receipt["target_installation_id"]) !=
            (source.host_id, source.installation_id)
            or objects.get(tid) != receipt["result_oid"]):
        raise ValueError("retired host result remote evidence changed")
    request = base / "requests" / f"{tid}.json"
    result = base / "results" / f"{tid}.json"
    remaining = []
    if request.exists() or request.is_symlink():
        payload = _load(request)
        if (payload.get("id"), task_digest(payload)) != (tid, receipt["task_digest"]):
            raise ValueError("retired host request differs")
        remaining.append(request)
    if result.exists() or result.is_symlink():
        payload = _load(result)
        if (payload.get("id"), payload.get("status"), payload.get("task_digest"),
                _blob_oid(_envelope_bytes(source, tid, payload), receipt["result_oid"])) != (
                    tid, receipt["status"], receipt["task_digest"], receipt["result_oid"]):
            raise ValueError("retired host result differs")
        remaining.append(result)
    # All remaining evidence is verified before the first unlink.
    for path in remaining:
        path.unlink()
        fsync_directory(path.parent)
    return len(remaining)


def compact_host_payloads(source: HostControlSource, state_dir: Path, *,
                          production_checkout: Path, expected_snapshot: str,
                          keep: int = DEFAULT_KEEP, batch: int = 100) -> dict[str, Any]:
    """Explicit operator primitive, not scheduled or invoked by the daemon.

    Requires compatible workers and rollback tooling. Hold the maintenance,
    runner and authenticated control leases in that order. Never rewrite Git.
    """
    if (type(keep) is not int or not 1 <= keep <= 1000
            or type(batch) is not int or not 1 <= batch <= 500
            or not isinstance(expected_snapshot, str) or not _OID.fullmatch(expected_snapshot)):
        raise ValueError("invalid host retention limits or snapshot")
    base = Path(state_dir) / "host-tasks"
    with (host_tasks.host_payload_lease(state_dir, exclusive=True),
          host_tasks._host_task_turn(base), host_supervisor_lease(source)):
        refresh_host_control_checkout(source, production_checkout=production_checkout)
        sha, objects = _remote_objects(source)
        if sha != expected_snapshot:
            raise ValueError("host retention snapshot advanced; preview again")
        plan = _preview_snapshot(source, state_dir, keep, sha, objects)
        directory = base / "retired-results"
        host_tasks._require_private_dir(directory, create=True)
        fsync_directory(base)
        removed = 0
        resumed = 0
        # Recover partially completed retirements before new candidates.
        for path in sorted(directory.glob("*.json")):
            tid = path.stem
            req = base / "requests" / path.name
            res = base / "results" / path.name
            if not (req.exists() or req.is_symlink() or res.exists() or res.is_symlink()):
                continue
            receipt = host_tasks.retired_host_result(base, tid)
            if receipt is None:
                raise ValueError("retirement receipt missing")
            removed += _finish_retirement(source, base, tid, receipt, objects)
            resumed += 1
            if resumed >= batch:
                break
        retired = 0
        for tid in plan["candidate_ids"][:batch - resumed]:
            # Plan was verified under all three leases from a fresh snapshot.
            result = _load(base / "results" / f"{tid}.json")
            receipt = {"version": 1, "id": tid, "target_host_id": source.host_id,
                       "target_installation_id": source.installation_id,
                       "task_digest": result["task_digest"], "status": result["status"],
                       "result_oid": objects[tid]}
            if _blob_oid(_envelope_bytes(source, tid, result), objects[tid]) != objects[tid]:
                raise ValueError("host result changed before retirement")
            if host_tasks.retired_host_result(base, tid) is not None:
                raise ValueError("retirement receipt already exists")
            # Exclusive maintenance lease serializes writers; atomic durable
            # replacement avoids exposing a half-written receipt after SIGKILL.
            host_tasks._durable_private_result(directory / f"{tid}.json", receipt)
            fsync_directory(directory)
            removed += _finish_retirement(source, base, tid, receipt, objects)
            retired += 1
        return {"snapshot": sha, "keep": keep, "retired": retired,
                "resumed": resumed, "payload_files_removed": removed}
