"""Explicit Linux-core remote retention; never called by the scheduler.

Run from an independently controlled, quiesced installation. The daemon lock
covers local evidence and transport; every Git write is pinned and non-force.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from linux_agent.agent import Agent, HOST_RESULT_RETENTION, MAX_RESULT_BYTES, daemon_lock
from linux_agent.git_transport import BRANCH, GitError, _strict_object, valid_task_id
from linux_agent.runtime.task_contract import task_digest

_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_FIELDS = ("id", "status", "target_host_id", "target_installation_id", "task_digest")
_REF = "refs/heads/" + BRANCH
_TRACKING = "refs/remotes/origin/" + BRANCH


def _git(agent: Agent, *args: str, index: Path | None = None,
         data: bytes | None = None, timeout: int = 30) -> bytes:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    for name in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        env.pop(name, None)
    if agent.config.get("ssh_command"):
        env["GIT_SSH_COMMAND"] = agent.config["ssh_command"]
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    try:
        run = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
            cwd=agent.transport.checkout, env=env, input=data, capture_output=True,
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError("retention Git operation failed or uncertain; inspect remote") from exc
    if run.returncode or len(run.stdout) > MAX_RESULT_BYTES:
        raise GitError("retention Git operation failed or uncertain; inspect remote")
    return run.stdout


def _private(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    if (not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            or info.st_uid != os.getuid() or info.st_mode & 0o077
            or (not directory and info.st_nlink != 1)):
        raise ValueError("unsafe retirement evidence")


def _snapshot_entries(agent: Agent, snapshot: str, folder: str) -> dict[str, str]:
    prefix = f"{agent.transport.prefix}/{folder}/"
    listing = _git(agent, "ls-tree", "-r", "-z", snapshot, "--", prefix).decode("utf-8")
    result = {}
    for row in listing.split("\0"):
        if not row:
            continue
        header, sep, path = row.partition("\t")
        fields = header.split()
        if not sep or len(fields) != 3:
            raise GitError("invalid retention tree entry")
        if not path.startswith(prefix) or not path.endswith(".json"):
            continue
        tid = path[len(prefix):-5]
        if not valid_task_id(tid):
            continue
        if tid in result:
            raise GitError("duplicate retention tree identity")
        if fields[:2] == ["100644", "blob"] and _OID.fullmatch(fields[2]):
            result[tid] = fields[2]
    return result


def _blob(agent: Agent, oid: str) -> bytes:
    size = _git(agent, "cat-file", "-s", oid).decode("ascii").strip()
    if not size.isdecimal() or int(size) > MAX_RESULT_BYTES:
        raise ValueError("oversized retention object")
    raw = _git(agent, "cat-file", "blob", oid)
    if len(raw) != int(size) or agent.transport.git_blob_oid(raw, oid) != oid:
        raise ValueError("retention object mismatch")
    return raw


def _request(agent: Agent, tasks: dict[str, str], tid: str, digest: str) -> bytes:
    if tid not in tasks:
        raise ValueError("retired request missing")
    raw = _blob(agent, tasks[tid])
    task = _strict_object(raw)
    if (task.get("id"), task.get("target_host_id"), task.get("target_installation_id"),
            task_digest(task)) != (tid, agent.transport.host, agent.transport.installation, digest):
        raise ValueError("retired request mismatch")
    return raw


def _plan_locked(agent: Agent, keep: int, batch: int) -> dict[str, Any]:
    if (type(keep) is not int or not 1 <= keep <= 1000
            or type(batch) is not int or not 1 <= batch <= 500):
        raise ValueError("invalid remote retention bounds")
    if not agent.transport.checkout.is_dir() or (agent.transport.checkout / ".git").is_symlink():
        raise ValueError("existing owned control checkout required")
    agent.transport.initialize()
    snapshot = _git(agent, "rev-parse", "--verify", _TRACKING).decode("ascii").strip()
    if not _OID.fullmatch(snapshot):
        raise GitError("invalid retention snapshot")
    report = {"snapshot": snapshot, "keep": keep, "batch": batch,
              "retained_verified_pairs": 0, "protected": 0, "already_compact": 0,
              "candidates": [], "estimated_payload_bytes_removed": 0}
    receipts = agent.state / "retired-results"
    if not receipts.exists() and not receipts.is_symlink():
        return report
    for name in ("claims", "results", "retired-results"):
        folder = agent.state / name
        if folder.exists() or folder.is_symlink():
            _private(folder, directory=True)
    tasks = _snapshot_entries(agent, snapshot, "tasks")
    results = _snapshot_entries(agent, snapshot, "task-results")
    for path in (agent.state / "results").glob("*.json"):
        tid = path.stem
        try:
            if tid not in results or agent._retired_path(tid).exists():
                continue
            _private(path)
            _private(agent._claim_path(tid))
            raw = agent._verified_spool_bytes(path)
            full = _strict_object(raw)
            if (full["status"] not in ("done", "failed")
                    or agent.transport.git_blob_oid(raw, results[tid]) != results[tid]):
                continue
            _request(agent, tasks, tid, full["task_digest"])
            report["retained_verified_pairs"] += 1
        except (ValueError, OSError, GitError, TypeError, RecursionError):
            continue
    if report["retained_verified_pairs"] < keep:
        return report
    for path in sorted(receipts.glob("*.json")):
        if len(report["candidates"]) >= batch:
            break
        tid = path.stem
        try:
            _private(path)
            _private(agent._claim_path(tid))
            receipt = agent._retired_receipt(tid)
            if (receipt is None or type(receipt["version"]) is not int
                    or not re.fullmatch("[0-9a-f]{64}", receipt["task_digest"])):
                raise ValueError("invalid retirement receipt")
            if agent._spool_path(tid).exists() or agent._spool_path(tid).is_symlink():
                raise ValueError("local retirement incomplete")
            compact = {**receipt, "version": 2}
            oid = results.get(tid)
            if oid is None:
                raise ValueError("remote completion missing")
            raw = _blob(agent, oid)
            full = _strict_object(raw)
            if full.get("version") == 2:
                if full != compact or type(full["version"]) is not int or tid in tasks:
                    raise ValueError("compact completion mismatch")
                report["already_compact"] += 1
                continue
            if (oid != receipt["result_oid"] or type(full.get("version")) is not int
                    or full["version"] != 1 or set(full) != {*_FIELDS, "version", "result"}
                    or any(full[k] != receipt[k] for k in _FIELDS)):
                raise ValueError("remote original completion mismatch")
            nested = full["result"]
            if (not isinstance(nested, dict) or nested.get("id") != tid
                    or nested.get("status") != receipt["status"]
                    or any(nested.get(k, receipt[k]) != receipt[k] for k in _FIELDS)):
                raise ValueError("nested completion mismatch")
            task_raw = _request(agent, tasks, tid, receipt["task_digest"])
            encoded = _encode(compact)
            report["candidates"].append({"id": tid, "task_oid": tasks[tid],
                                         "result_oid": oid, "compact": compact})
            report["estimated_payload_bytes_removed"] += len(raw) + len(task_raw) - len(encoded)
        except (ValueError, OSError, GitError, TypeError, RecursionError):
            report["protected"] += 1
    return report


def _encode(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def retention_plan_digest(plan: dict[str, Any]) -> str:
    return hashlib.sha256(_encode(plan)).hexdigest()


def plan_remote_host_retention(agent: Agent, *, keep: int | None = None,
                               batch: int = 100) -> dict[str, Any]:
    """Observed-snapshot preview, no fetch, no remote or payload writes."""
    if keep is None:
        keep = agent.config.get("host_result_retention", HOST_RESULT_RETENTION)
    with daemon_lock(agent.state):
        return _plan_locked(agent, keep, batch)


def _require_remote_head(agent: Agent, snapshot: str) -> None:
    if _git(agent, "ls-remote", "--heads", "origin", _REF).decode("ascii").strip() != f"{snapshot}\t{_REF}":
        raise GitError("retention remote HEAD advanced; refresh and preview again")


def compact_remote_host_retention(agent: Agent, *, expected_snapshot: str,
                                  expected_plan_digest: str, keep: int | None = None,
                                  batch: int = 100) -> dict[str, Any]:
    """Commit one approved batch using an isolated index, without force or retry.

    The dedicated clone may legitimately lag its observed remote ref. Never
    reset it for maintenance. Preserve the old snapshot as the new parent.
    """
    if (not isinstance(expected_snapshot, str) or not _OID.fullmatch(expected_snapshot)
            or not isinstance(expected_plan_digest, str)
            or not re.fullmatch("[0-9a-f]{64}", expected_plan_digest)):
        raise ValueError("invalid retention preview pin")
    if keep is None:
        keep = agent.config.get("host_result_retention", HOST_RESULT_RETENTION)
    with daemon_lock(agent.state):
        plan = _plan_locked(agent, keep, batch)
        if plan["snapshot"] != expected_snapshot or retention_plan_digest(plan) != expected_plan_digest:
            raise ValueError("retention preview changed; inspect again")
        _require_remote_head(agent, expected_snapshot)
        if not plan["candidates"]:
            return {"status": "no_candidates", "snapshot": expected_snapshot, "retired": 0}
        expected = {}
        with tempfile.TemporaryDirectory(prefix="linux-retention-index-") as folder:
            index = Path(folder) / "index"
            _git(agent, "read-tree", expected_snapshot, index=index)
            changes = []
            for item in plan["candidates"]:
                tid = item["id"]
                request = f"{agent.transport.prefix}/tasks/{tid}.json"
                result = f"{agent.transport.prefix}/task-results/{tid}.json"
                data = _encode(item["compact"])
                oid = _git(agent, "hash-object", "-w", "--stdin", data=data).decode("ascii").strip()
                if not _OID.fullmatch(oid) or agent.transport.git_blob_oid(data, oid) != oid:
                    raise GitError("retention compact blob mismatch")
                zero = "0" * len(oid)
                changes.extend((f"0 {zero}\t{request}\0", f"100644 {oid}\t{result}\0"))
                expected[request] = (":100644", "000000", item["task_oid"], zero, "D")
                expected[result] = (":100644", "100644", item["result_oid"], oid, "M")
            _git(agent, "update-index", "-z", "--index-info", index=index,
                 data="".join(changes).encode("utf-8"))
            tree = _git(agent, "write-tree", index=index).decode("ascii").strip()
            if not _OID.fullmatch(tree):
                raise GitError("invalid retention tree")
            commit = _git(agent, "-c", "user.name=Linux Agent", "-c",
                          "user.email=linux-agent@local.invalid", "commit-tree", tree,
                          "-p", expected_snapshot, "-m", "Compact confirmed host task payloads").decode("ascii").strip()
            if not _OID.fullmatch(commit):
                raise GitError("invalid retention commit")
            raw = _git(agent, "diff-tree", "--no-commit-id", "-r", "--raw", "--no-abbrev",
                       "--no-renames", "-z", expected_snapshot, commit).decode("utf-8")
            parts = raw.rstrip("\0").split("\0")
            actual = dict(zip(parts[1::2], (tuple(h.split()) for h in parts[::2])))
            if len(parts) != 2 * len(expected) or actual != expected:
                raise GitError("retention commit differs from approved objects")
            _require_remote_head(agent, expected_snapshot)
            _git(agent, "push", "origin", f"{commit}:{_REF}", timeout=90)
            try:
                _require_remote_head(agent, commit)
            except GitError as exc:
                raise GitError(f"retention publication unconfirmed: candidate {commit}; inspect remote") from exc
        return {"status": "published", "snapshot": expected_snapshot, "commit": commit,
                "retired": len(plan["candidates"]),
                "estimated_payload_bytes_removed": plan["estimated_payload_bytes_removed"]}
