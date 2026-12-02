"""Remote retention preview and explicit, fenced Git compaction.

No automatic invocation. The writer requires a pinned preview and never
changes installed state, the live working tree or old Git commits.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import re
from pathlib import Path, PurePosixPath
from typing import Any

from local_agent.repository.host_mailbox_reader import _blob_from_snapshot, _git, _json_object
from local_agent.repository.host_routing import reject_host_namespace_symlinks
from local_agent.runtime.task_contract import task_digest
from local_agent.supervisor import host_tasks
from local_agent.supervisor.host_control import (
    HostControlSource, host_supervisor_lease, validate_host_control_checkout,
    require_host_publication_identity,
)
from local_agent.foundation.storage import require_control_rebase_clear
from local_agent.supervisor.host_retention import (
    DEFAULT_KEEP, _blob_oid, _load, _preview_snapshot, _remote_objects,
)
from local_agent.supervisor.host_remote_client import validate_retired_result

_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _task_objects(source: HostControlSource, snapshot: str) -> dict[str, str]:
    prefix = f"{source.namespace}/tasks/"
    listing = _git(source.checkout, "ls-tree", "-r", "-z", snapshot,
                   "--", prefix, limit=4 * 1024 * 1024)
    objects = {}
    for row in listing.split("\0"):
        if not row:
            continue
        left, separator, path = row.partition("\t")
        parts = left.split()
        if not separator or len(parts) != 3:
            raise ValueError("invalid Git task tree entry")
        if not path.startswith(prefix) or not path.endswith(".json"):
            continue
        tid = path[len(prefix):-5]
        if not host_tasks._TASK_ID_RE.fullmatch(tid):
            continue
        if tid in objects:
            raise ValueError("duplicate Git task identity")
        if parts[:2] == ["100644", "blob"] and _OID.fullmatch(parts[2]):
            objects[tid] = parts[2]
    return objects


def _checked_blob(source: HostControlSource, snapshot: str, relative: str,
                  oid: str) -> str:
    raw = _blob_from_snapshot(source.checkout, snapshot, PurePosixPath(relative),
                              limit=host_tasks.MAX_LOCAL_REQUEST_BYTES)
    if _blob_oid(raw.encode("utf-8"), oid) != oid:
        raise ValueError("Git retention object changed")
    return raw


def plan_remote_host_retention(source: HostControlSource, state_dir: Path, *,
                               keep: int = DEFAULT_KEEP, batch: int = 100) -> dict[str, Any]:
    """At most batch confirmed old pairs; retain at least keep full local pairs.

    Only previously retired local payloads with exact surviving remote bytes
    qualify. Unresolved, UNKNOWN, missing, changed, foreign and partially
    retired records cannot authorize remote deletion. Retention is conservative
    if protected records mean more than keep full results survive.
    """
    if (type(keep) is not int or not 1 <= keep <= 1000
            or type(batch) is not int or not 1 <= batch <= 500):
        raise ValueError("invalid remote retention bounds")
    for name in ("tasks", "task-results"):
        reject_host_namespace_symlinks(source.checkout,
                                       f"{source.namespace}/{name}/placeholder")
    sha, results = _remote_objects(source)
    report = {"snapshot": sha, "keep": keep, "batch": batch,
              "retained_verified_pairs": 0, "protected": 0, "already_compact": 0,
              "candidates": [], "estimated_payload_bytes_removed": 0}
    base = Path(state_dir) / "host-tasks"
    if not base.exists() and not base.is_symlink():
        return report
    host_tasks._require_private_dir(base)
    directory = base / "retired-results"
    if not directory.exists() and not directory.is_symlink():
        return report
    for name in ("retired-results", "claims", "remote-approvals", "requests", "results"):
        folder = base / name
        if folder.exists() or folder.is_symlink():
            host_tasks._require_private_dir(folder)
    # Count full remotely verified local terminal pairs, not the historical
    # receipt count; never prune the remote hot set below the chosen minimum.
    local = _preview_snapshot(source, state_dir, keep, sha, results)
    report["retained_verified_pairs"] = local["eligible"]
    if local["eligible"] < keep:
        return report
    tasks = _task_objects(source, sha)
    for path in sorted(directory.glob("*.json")):
        tid = path.stem
        if len(report["candidates"]) >= batch:
            break
        try:
            receipt = host_tasks.retired_host_result(base, tid)
            if receipt is None:
                raise ValueError("missing retirement receipt")
            compact = {**receipt, "version": 2}
            validate_retired_result(compact, source, tid)
            # Remote compaction follows completed local retirement, never
            # substitutes for it or removes still-needed rollback bytes.
            for name in ("requests", "results"):
                remaining = base / name / path.name
                if remaining.exists() or remaining.is_symlink():
                    raise ValueError("local retirement incomplete")
            oid = results.get(tid)
            if oid is None:
                raise ValueError("remote result missing")
            raw = _checked_blob(source, sha, f"{source.namespace}/task-results/{tid}.json", oid)
            envelope = _json_object(raw)
            if envelope.get("version") == 2:
                if envelope != compact or tid in tasks:
                    raise ValueError("compact result mismatch or reintroduced request")
                report["already_compact"] += 1
                continue
            fields = ("id", "status", "task_digest", "target_host_id", "target_installation_id")
            if (oid != receipt["result_oid"] or type(envelope.get("version")) is not int
                    or envelope["version"] != 1 or set(envelope) != {*fields, "version", "result"}
                    or any(envelope[key] != receipt[key] for key in fields)):
                raise ValueError("original result mismatch")
            result = envelope["result"]
            if not isinstance(result, dict) or any(result.get(k) != receipt[k] for k in fields):
                raise ValueError("nested result mismatch")
            approval = _load(base / "remote-approvals" / path.name)
            if (approval.get("id"), approval.get("host_id"), approval.get("installation_id"),
                    approval.get("task_digest")) != (tid, source.host_id,
                                                      source.installation_id, receipt["task_digest"]):
                raise ValueError("retired approval mismatch")
            claim_path = base / "claims" / path.name
            if claim_path.exists() or claim_path.is_symlink():
                claim = _load(claim_path)
                if (claim.get("id"), claim.get("status"), claim.get("task_digest"),
                        claim.get("target_host_id"), claim.get("target_installation_id")) != (
                            tid, "claimed", receipt["task_digest"], source.host_id, source.installation_id):
                    raise ValueError("retired claim mismatch")
            elif not (result["status"] == "failed" and result.get("failure_reason") == "invalid_task_file"
                      and result.get("started_at") is None):
                raise ValueError("retired claim missing")
            task_oid = tasks.get(tid)
            if task_oid is None:
                raise ValueError("remote request missing")
            task_raw = _checked_blob(source, sha, f"{source.namespace}/tasks/{tid}.json", task_oid)
            request = _json_object(task_raw)
            if (request.get("id"), request.get("target_host_id"),
                    request.get("target_installation_id"), task_digest(request)) != (
                        tid, source.host_id, source.installation_id, receipt["task_digest"]):
                raise ValueError("retired request mismatch")
            encoded = (json.dumps(compact, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
            savings = len(raw.encode("utf-8")) + len(task_raw.encode("utf-8")) - len(encoded)
            report["candidates"].append({"id": tid, "task_oid": task_oid,
                                         "result_oid": oid, "compact": compact})
            report["estimated_payload_bytes_removed"] += savings
        except (ValueError, OSError, TypeError, RecursionError):
            report["protected"] += 1
    return report



def read_retired_pair(source: HostControlSource, *, snapshot: str,
                      task_id: str, task_oid: str,
                      compact: dict[str, Any]) -> tuple[str, str]:
    """Read exact historical request/result bytes for an offline restore drill.

    The caller supplies a trusted historical commit and approved plan receipt.
    No fetch, writes, execution authority or live rollback is implied.
    """
    if (not isinstance(snapshot, str) or not re.fullmatch("[0-9a-f]{40}", snapshot)
            or not isinstance(task_id, str) or not host_tasks._TASK_ID_RE.fullmatch(task_id)
            or not isinstance(task_oid, str) or not re.fullmatch("[0-9a-f]{40}", task_oid)
            or not isinstance(compact, dict)):
        raise ValueError("invalid historical restore pin")
    validate_retired_result(compact, source, task_id)
    if _git(source.checkout, "rev-parse", "--verify", f"{snapshot}^{{commit}}",
            limit=128).strip() != snapshot:
        raise ValueError("historical restore commit mismatch")
    request_raw = _checked_blob(source, snapshot, f"{source.namespace}/tasks/{task_id}.json",
                                task_oid)
    result_raw = _checked_blob(source, snapshot, f"{source.namespace}/task-results/{task_id}.json",
                               compact["result_oid"])
    request, envelope = _json_object(request_raw), _json_object(result_raw)
    fields = ("id", "target_host_id", "target_installation_id")
    if (any(request.get(key) != compact[key] for key in fields)
            or task_digest(request) != compact["task_digest"]):
        raise ValueError("historical restore request mismatch")
    result_fields = (*fields, "status", "task_digest")
    if (set(envelope) != {"version", "result", *result_fields}
            or type(envelope.get("version")) is not int or envelope["version"] != 1
            or any(envelope.get(key) != compact[key] for key in result_fields)):
        raise ValueError("historical restore envelope mismatch")
    result = envelope["result"]
    if not isinstance(result, dict) or any(result.get(key) != compact[key] for key in result_fields):
        raise ValueError("historical restore nested result mismatch")
    return request_raw, result_raw


def retention_plan_digest(plan: dict[str, Any]) -> str:
    """Bind the exact preview, including candidate identities and limits."""
    return hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


def _retention_git(source: HostControlSource, *args: str, index: Path | None = None,
                   data: bytes | None = None, timeout: int = 30) -> bytes:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    # A caller's inherited alternate index or repository must not redirect
    # this explicitly selected control checkout.
    for name in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        env.pop(name, None)
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    try:
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
            cwd=source.checkout, env=env, input=data, capture_output=True,
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("retention Git operation failed or uncertain; inspect remote") from exc
    if result.returncode or len(result.stdout) > 4 * 1024 * 1024:
        raise RuntimeError("retention Git operation failed or uncertain; inspect remote")
    return result.stdout


def _require_remote_head(source: HostControlSource, snapshot: str) -> None:
    ref = "refs/heads/agent-control"
    actual = _retention_git(source, "ls-remote", "--heads", "origin", ref).decode("ascii").strip()
    if actual != f"{snapshot}\t{ref}":
        raise ValueError("retention remote HEAD advanced; refresh and preview again")


def compact_remote_host_retention(
    source: HostControlSource, state_dir: Path, *, production_checkout: Path,
    expected_snapshot: str, expected_plan_digest: str,
    keep: int = DEFAULT_KEEP, batch: int = 100,
) -> dict[str, Any]:
    """Explicit compare-and-plan operation, never called by a worker or poller.

    A temporary index constructs exactly one commit based on the approved
    snapshot, with one deletion and one replacement per confirmed pair.
    Ordinary non-force push rejects divergent writers. No automatic retry
    after uncertain publication. The original tree is its parent and remains
    available for independently verified recovery.
    """
    if (not isinstance(expected_snapshot, str) or not _OID.fullmatch(expected_snapshot)
            or not isinstance(expected_plan_digest, str)
            or not re.fullmatch("[0-9a-f]{64}", expected_plan_digest)):
        raise ValueError("invalid retention preview pin")
    base = Path(state_dir) / "host-tasks"
    with (host_tasks.host_payload_lease(state_dir, exclusive=True),
          host_tasks._host_task_turn(base), host_supervisor_lease(source)):
        validate_host_control_checkout(source, production_checkout=production_checkout)
        require_host_publication_identity(source)
        require_control_rebase_clear(source.checkout)
        if (_retention_git(source, "status", "--porcelain", "--untracked-files=all").strip()
                or _retention_git(source, "rev-parse", "HEAD").decode().strip() != expected_snapshot):
            raise ValueError("retention requires a clean checkout at the approved snapshot")
        _require_remote_head(source, expected_snapshot)
        plan = plan_remote_host_retention(source, state_dir, keep=keep, batch=batch)
        if (plan["snapshot"] != expected_snapshot
                or retention_plan_digest(plan) != expected_plan_digest):
            raise ValueError("retention preview changed; inspect again")
        candidates = plan["candidates"]
        if not candidates:
            return {"status": "no_candidates", "snapshot": expected_snapshot, "retired": 0}
        expected_paths = {}
        with tempfile.TemporaryDirectory(prefix="la-retention-index-") as folder:
            index = Path(folder) / "index"
            _retention_git(source, "read-tree", expected_snapshot, index=index)
            changes = []
            for candidate in candidates:
                tid = candidate["id"]
                request = f"{source.namespace}/tasks/{tid}.json"
                result = f"{source.namespace}/task-results/{tid}.json"
                encoded = (json.dumps(candidate["compact"], sort_keys=True,
                                      separators=(",", ":")) + "\n").encode("utf-8")
                oid = _retention_git(source, "hash-object", "-w", "--stdin",
                                     data=encoded).decode("ascii").strip()
                if not _OID.fullmatch(oid) or _blob_oid(encoded, oid) != oid:
                    raise RuntimeError("compact retention blob identity mismatch")
                changes.extend((f"0 {'0' * len(oid)}\t{request}\0",
                                f"100644 {oid}\t{result}\0"))
                expected_paths[request] = ("D", candidate["task_oid"], "0" * len(oid))
                expected_paths[result] = ("M", candidate["result_oid"], oid)
            _retention_git(source, "update-index", "-z", "--index-info",
                           index=index, data="".join(changes).encode("utf-8"))
            tree = _retention_git(source, "write-tree", index=index).decode("ascii").strip()
            if not _OID.fullmatch(tree):
                raise RuntimeError("invalid retention tree")
            commit = _retention_git(source, "commit-tree", tree, "-p", expected_snapshot,
                                    "-m", "Compact confirmed host task payloads").decode("ascii").strip()
            if not _OID.fullmatch(commit):
                raise RuntimeError("invalid retention commit")
            # Compare exact old/new Git object identities, not merely names.
            raw = _retention_git(source, "diff-tree", "--no-commit-id", "-r",
                                 "--raw", "--no-abbrev", "--no-renames", "-z",
                                 expected_snapshot, commit).decode("utf-8")
            parts = raw.rstrip("\0").split("\0")
            actual_paths = {}
            if len(parts) % 2:
                raise RuntimeError("invalid retention diff")
            for header, path in zip(parts[::2], parts[1::2]):
                columns = header.split()
                if len(columns) != 5 or not columns[0].startswith(":100644"):
                    raise RuntimeError("unexpected retention tree mode")
                oldmode, newmode, oldoid, newoid, status = columns
                if newmode != ("000000" if status == "D" else "100644"):
                    raise RuntimeError("unexpected retention replacement mode")
                if path in actual_paths:
                    raise RuntimeError("duplicate retention tree path")
                actual_paths[path] = (status, oldoid, newoid)
            if actual_paths != expected_paths:
                raise RuntimeError("retention commit changes differ from approved pairs")
            _require_remote_head(source, expected_snapshot)
            _retention_git(source, "push", "origin", f"{commit}:refs/heads/agent-control", timeout=90)
            try:
                _require_remote_head(source, commit)
            except (ValueError, RuntimeError) as exc:
                raise RuntimeError(f"retention publication unconfirmed: candidate {commit}; inspect remote") from exc
        return {"status": "published", "snapshot": expected_snapshot, "commit": commit,
                "retired": len(candidates), "estimated_payload_bytes_removed":
                plan["estimated_payload_bytes_removed"]}
