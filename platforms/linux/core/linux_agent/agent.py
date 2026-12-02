"""Manually invoked Linux Agent pilot (never automatically installs a daemon)."""
from __future__ import annotations

from contextlib import contextmanager, closing
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import threading
import time
from typing import Any, Iterator

from linux_agent.foundation.process import (
    atomic_write_text, fsync_directory, acquire_execution_leases,
    execution_lease_path,
)
from linux_agent.foundation.state_io import read_bounded_state_file
from linux_agent.execution_recovery import recover_task_lease
from linux_agent.git_transport import GitError, GitTransport
from linux_agent.runtime.core import Core
from linux_agent.runtime.executor import RuntimeExecutor
from linux_agent.runtime.task_contract import task_digest, validate_task
from linux_agent.resources import MachineResourceBusy, machine_resource_lease, resource_lock_dir

ID = re.compile(r"^[A-Za-z0-9._-]{1,200}$")
MAX_CLAIM_BYTES = 4096
MAX_RESULT_BYTES = 4 * 1024 * 1024
# Optimization only: bounded, process-local and periodically reverified.
PUBLICATION_CACHE_MAX = 4096
PUBLICATION_CACHE_TTL = 60.0
# Compact receipts contain only terminal identity; cache metadata, not payloads.
RECOVERY_CACHE_MAX = 8192
RECOVERY_CACHE_TTL = 60.0
HOST_RESULT_RETENTION = 50

def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field: " + key)
        result[key] = value
    return result



# The copied Mac contract validates a broader task grammar than this pilot executes.
# Fail closed on anything the Linux one-shot Core would silently omit.
LINUX_HOST_FIELDS = frozenset({
    "version", "id", "target_host_id", "target_installation_id", "cwd",
    "mode", "commands", "resources", "command_timeout", "idle_timeout",
    "task_timeout", "memory_limit_mb", "output_policy",
})


def validate_linux_host_subset(task: dict[str, Any]) -> None:
    unsupported = sorted(set(task) - LINUX_HOST_FIELDS)
    if unsupported:
        raise ValueError("Linux pilot has not implemented fields: " + ", ".join(unsupported))
    if task.get("version") != 1 or task.get("mode", "commands") != "commands":
        raise ValueError("unsupported Linux host task version or mode")
    commands = task.get("commands")
    if not isinstance(commands, list) or not 1 <= len(commands) <= 32:
        raise ValueError("Linux command-only pilot requires 1..32 commands")
    policy = task.get("output_policy", "summary")
    if not isinstance(policy, str) or policy not in Core.OUTPUT_POLICIES:
        raise ValueError("unsupported Linux output_policy")
    cwd = task.get("cwd")
    if not isinstance(cwd, str) or not Path(cwd).is_absolute() or not Path(cwd).is_dir():
        raise ValueError("Linux host cwd must be an existing absolute directory")
    # Names are validated by the copied Mac task contract and acquired using
    # its exact resource-specific flock admission before any durable claim.


def validate_config(config: dict[str, Any], state: Path) -> None:
    if config.get("version") != 1:
        raise ValueError("unknown config version")
    for field in ("host_id", "installation_id"):
        v = config.get(field)
        if not isinstance(v, str) or not ID.fullmatch(v):
            raise ValueError(f"invalid {field}")
    if config.get("repository") is None or not isinstance(config["repository"], str):
        raise ValueError("repository missing")
    if config.get("branch") != "agent-control":
        raise ValueError("branch mismatch")
    if config.get("host_intake") != {"enabled": True, "authorization": "github_writers"}:
        raise ValueError("host task intake not explicitly enabled")
    retention = config.get("host_result_retention", HOST_RESULT_RETENTION)
    if type(retention) is not int or not 1 <= retention <= 1000:
        raise ValueError("host_result_retention must be an integer in 1..1000")
    if type(config.get("host_result_compaction_enabled", False)) is not bool:
        raise ValueError("host_result_compaction_enabled must be boolean")
    if config.get("enabled") is not True:
        raise ValueError("Linux Agent disabled")
    if not state.is_absolute() or state.is_symlink():
        raise ValueError("state directory must be absolute and not symlink")
    if state.exists():
        mode = state.stat().st_mode
        if not stat.S_ISDIR(mode) or mode & 0o077 or state.stat().st_uid != os.getuid():
            raise ValueError("state must be an owner-private directory (0700)")


@contextmanager
def daemon_lock(state: Path) -> Iterator[None]:
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state.is_symlink() or state.stat().st_mode & 0o077 or state.stat().st_uid != os.getuid():
        raise ValueError("unsafe state permissions")
    lock = state / "agent.lock"
    flags = os.O_RDWR | os.O_CREAT | os.O_NONBLOCK | os.O_NOFOLLOW
    fd = os.open(lock, flags, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o022):
            raise ValueError("unsafe daemon lock")
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "r+") as fp:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _result_envelope(task_id: str, config: dict[str, Any], digest: str,
                     result: dict[str, Any]) -> dict[str, Any]:
    return {"version": 1, "id": task_id, "status": result["status"],
            "target_host_id": config["host_id"],
            "target_installation_id": config["installation_id"],
            "task_digest": digest, "result": result}


class Agent:
    def __init__(self, config: dict[str, Any], state: Path):
        validate_config(config, state)
        self.config = config
        self.state = state
        self.transport = GitTransport(config, state)
        self._publication_cache: dict[str, tuple[tuple[Any, ...], float]] = {}
        self._recovery_cache: dict[str, tuple[tuple[Any, ...], float]] = {}
        # This is the only installation-level stop signal; each task has its
        # own local watcher/cancellation state, never reused across tasks.
        self.stop_requested = threading.Event()
        # Project intake is NOT enabled by a registry alone. It requires the
        # separately selected private local service configuration flag.
        self.project_turn = None
        if "project_turn" in config:
            from linux_agent.repository.project_turn import ProjectTurn
            self.project_turn = ProjectTurn(config, state)

    def request_stop(self) -> None:
        self.stop_requested.set()

    def disabled(self) -> bool:
        # Every directory entry is a stop fence, including dangling symlinks.
        # Permission/I/O errors must fail closed rather than imply intake ON.
        try:
            (self.state / "EMERGENCY_STOP").lstat()
        except FileNotFoundError:
            return False
        return True

    def intake_paused(self) -> bool:
        """Optional platform-specific admission pause, not a process STOP."""
        return False

    def _claim_path(self, task_id: str) -> Path:
        return self.state / "claims" / (task_id + ".json")

    def _spool_path(self, task_id: str) -> Path:
        return self.state / "results" / (task_id + ".json")

    def _retired_path(self, task_id: str) -> Path:
        return self.state / "retired-results" / (task_id + ".json")

    def _retired_receipt(self, task_id: str) -> dict[str, Any] | None:
        path = self._retired_path(task_id)
        if not ID.fullmatch(task_id):
            raise ValueError("unsafe retired task ID")
        if path.parent.is_symlink():
            raise ValueError("unsafe retired result directory")
        try:
            path.lstat()
        except FileNotFoundError:
            return None
        try:
            receipt = json.loads(read_bounded_state_file(
                path, MAX_CLAIM_BYTES, label="invalid retired result"
            ), object_pairs_hook=_unique_pairs)
            claim = json.loads(read_bounded_state_file(
                self._claim_path(task_id), MAX_CLAIM_BYTES, label="invalid retired claim"
            ), object_pairs_hook=_unique_pairs)
        except (ValueError, OSError) as exc:
            raise ValueError("invalid retired result or claim") from exc
        if (not isinstance(receipt, dict) or set(receipt) != {
                "version", "id", "task_digest", "status", "target_host_id",
                "target_installation_id", "result_oid"}
                or receipt["version"] != 1 or receipt["id"] != task_id
                or receipt["status"] not in {"done", "failed"}
                or receipt["target_host_id"] != self.config["host_id"]
                or receipt["target_installation_id"] != self.config["installation_id"]
                or not isinstance(receipt["result_oid"], str)
                or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", receipt["result_oid"])
                or not isinstance(claim, dict) or set(claim) != {
                    "version", "id", "task_digest", "status"}
                or claim["version"] != 1 or claim["id"] != task_id
                or claim["status"] != "execution_may_have_started"
                or not isinstance(claim["task_digest"], str) or not claim["task_digest"]
                or receipt["task_digest"] != claim["task_digest"]):
            raise ValueError("invalid retired result identity")
        return receipt

    def _compact_published_results(
        self, paths: list[Path], remote: dict[str, tuple[str, str, str]]
    ) -> int:
        """Retain newest terminal payloads; never compact UNKNOWN or unconfirmed results.

        Called under the installation daemon lock, after publication verification.
        A durable receipt precedes unlink, so interrupted compaction is restart-safe.
        """
        keep = self.config.get("host_result_retention", HOST_RESULT_RETENTION)
        if not self.config.get("host_result_compaction_enabled", False) or len(paths) <= keep:
            return 0
        terminal = []
        for path in paths:
            # Only consider an already confirmed snapshot; newly published
            # results become eligible on a subsequent refreshed turn.
            existing = remote.get(path.stem)
            if existing is None:
                continue
            before = self._publication_fingerprint(path, existing)
            data = self._verified_spool_bytes(path)
            envelope = json.loads(data, object_pairs_hook=_unique_pairs)
            if envelope["status"] not in {"done", "failed"}:
                continue
            oid = self._verified_publication_oid(path.stem, data, existing)
            if before != self._publication_fingerprint(path, existing):
                raise ValueError("invalid durable result: state changed during compaction")
            terminal.append((path.stat().st_mtime_ns, path.stem, before, {
                "version": 1, "id": path.stem, "task_digest": envelope["task_digest"],
                "status": envelope["status"], "target_host_id": self.config["host_id"],
                "target_installation_id": self.config["installation_id"], "result_oid": oid,
            }))
        terminal.sort(key=lambda row: (row[0], row[1]), reverse=True)
        removed = 0
        for _, task_id, fingerprint, receipt in terminal[keep:]:
            path = self._spool_path(task_id)
            if fingerprint != self._publication_fingerprint(path, remote[task_id]):
                raise ValueError("invalid durable result: state changed before retirement")
            receipt_path = self._retired_path(task_id)
            old = self._retired_receipt(task_id)
            if old is not None and old != receipt:
                raise ValueError("immutable retired result conflict")
            if old is None:
                receipt_path.parent.mkdir(mode=0o700, exist_ok=True)
                atomic_write_text(receipt_path, json.dumps(receipt, sort_keys=True,
                                                           separators=(",", ":")) + "\n")
                # Persist the directory entry as well as its file contents.
                fsync_directory(self.state)
            if fingerprint != self._publication_fingerprint(path, remote[task_id]):
                raise ValueError("invalid durable result: state changed before unlink")
            path.unlink()
            fsync_directory(path.parent)
            self._publication_cache.pop(task_id, None)
            removed += 1
        return removed

    def _task_lease_dir(self) -> Path:
        return self.state / "locks" / "host-execution"

    def _task_lease_key(self, task_id: str) -> str:
        return f"host-task:{task_id}"

    def claim(self, task_id: str, digest: str) -> None:
        if self._retired_receipt(task_id) is not None:
            raise ValueError("retired task cannot be claimed again")
        path = self._claim_path(task_id)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = {"version": 1, "id": task_id, "task_digest": digest,
                   "status": "execution_may_have_started"}
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(json.dumps(payload, sort_keys=True) + "\n")
            fp.flush()
            os.fsync(fp.fileno())
        fsync_directory(path.parent)

    def spool(self, envelope: dict[str, Any]) -> None:
        path = self._spool_path(envelope["id"])
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A dangling symlink also counts as an unsafe pre-existing spool.
        # Never replace it with a synthetic result during recovery.
        if path.is_symlink():
            raise ValueError("invalid durable result spool path")
        if not path.exists() and self._retired_receipt(envelope["id"]) is not None:
            raise ValueError("retired result cannot be recreated")
        if path.exists():
            if json.loads(read_bounded_state_file(
                path, MAX_RESULT_BYTES, label="invalid durable result spool"
            )) != envelope:
                raise RuntimeError("immutable local result conflict")
            return
        atomic_write_text(path, json.dumps(envelope, sort_keys=True, ensure_ascii=False,
                                          separators=(",", ":")) + "\n")

    def _retired_recovery_verified(self, task_id: str, now: float) -> bool:
        """Avoid repeated JSON reads; never use this cache for claim/admission."""
        path = self._retired_path(task_id)
        cache = self._recovery_cache
        try:
            directory = path.parent.lstat()
        except FileNotFoundError:
            cache.pop(task_id, None)
            return False
        if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid()
                or directory.st_mode & 0o077):
            cache.pop(task_id, None)
            raise ValueError("unsafe retired result directory")
        try:
            path.lstat()
        except FileNotFoundError:
            cache.pop(task_id, None)
            return False

        def fingerprint() -> tuple[Any, ...]:
            return (directory.st_dev, directory.st_ino,
                    self.config["host_id"], self.config["installation_id"],
                    self._state_fingerprint(path),
                    self._state_fingerprint(self._claim_path(task_id)))

        try:
            before = fingerprint()
            previous = cache.get(task_id)
            if (previous is not None and previous[0] == before
                    and 0 <= now - previous[1] < RECOVERY_CACHE_TTL):
                return True
            cache.pop(task_id, None)
            receipt = self._retired_receipt(task_id)
            if receipt is None or fingerprint() != before:
                raise ValueError("retired recovery evidence changed during verification")
            if len(cache) < RECOVERY_CACHE_MAX:
                cache[task_id] = (before, now)
            return True
        except (ValueError, OSError):
            cache.pop(task_id, None)
            raise

    def recover(self) -> int:
        """Stale claims become UNKNOWN without replay, regardless of claim phase."""
        count = 0
        claims = sorted((self.state / "claims").glob("*.json"))
        now = time.monotonic()
        if self._recovery_cache:
            present = {claim.stem for claim in claims}
            for tid in tuple(self._recovery_cache):
                if tid not in present:
                    self._recovery_cache.pop(tid, None)
        for claim in claims:
            spool_path = self._spool_path(claim.stem)
            if spool_path.is_symlink():
                raise ValueError("invalid durable result spool path")
            if spool_path.exists():
                continue
            if claim.is_symlink() or not ID.fullmatch(claim.stem):
                raise ValueError("unsafe task claim path")
            if self._retired_recovery_verified(claim.stem, now):
                continue  # durable terminal receipt; never fabricate UNKNOWN
            # Only the exact fsynced pre-effect claim may authorize an
            # UNKNOWN result. Never manufacture one from ambiguous JSON,
            # changed status, extra fields or a truncated claim.
            try:
                claim_bytes = read_bounded_state_file(
                    claim, MAX_CLAIM_BYTES, label="oversized or unsafe claim"
                )
                data = json.loads(claim_bytes, object_pairs_hook=_unique_pairs)
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                raise ValueError("corrupt claim; fail closed") from exc
            if (not isinstance(data, dict)
                    or set(data) != {"version", "id", "task_digest", "status"}
                    or data["version"] != 1 or data["id"] != claim.stem
                    or data["status"] != "execution_may_have_started"
                    or not isinstance(data["task_digest"], str)
                    or not data["task_digest"]):
                raise ValueError("corrupt claim; fail closed")
            # The inherited task-specific Mac-style execution lease is the
            # precise ownership fence for descendants after SIGKILL.
            lease_path = execution_lease_path(
                self._task_lease_dir(), self._task_lease_key(claim.stem)
            )
            recover_task_lease(lease_path)
            result = {"version": 1, "id": claim.stem, "status": "unknown",
                      "reason": "interrupted_or_uncertain_execution_no_replay",
                      "target_host_id": self.config["host_id"],
                      "target_installation_id": self.config["installation_id"],
                      "task_digest": data["task_digest"]}
            self.spool(_result_envelope(claim.stem, self.config, data["task_digest"], result))
            count += 1
        return count

    def _verified_spool_bytes(self, path: Path) -> bytes:
        """Never publish altered/private stale bytes as an authoritative Git result.

        A completed result is immutable and must agree with its durable
        pre-effect claim and exact host/installation. Corruption fails closed;
        recovery must not rewrite a claimed execution or rerun its commands.
        """
        if path.is_symlink() or not path.is_file() or not ID.fullmatch(path.stem):
            raise ValueError("invalid durable result spool path")
        blob = read_bounded_state_file(
            path, MAX_RESULT_BYTES, label="invalid durable result spool"
        )
        claim_path = self._claim_path(path.stem)
        if claim_path.is_symlink() or not claim_path.is_file():
            raise ValueError("invalid durable result: missing or unsafe claim")
        try:
            envelope = json.loads(blob, object_pairs_hook=_unique_pairs)
            claim = json.loads(read_bounded_state_file(
                claim_path, MAX_CLAIM_BYTES, label="invalid durable result claim"
            ), object_pairs_hook=_unique_pairs)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("invalid durable result: corrupt JSON") from exc
        if (not isinstance(envelope, dict) or not isinstance(claim, dict)
                or claim.get("version") != 1 or claim.get("id") != path.stem
                or claim.get("status") != "execution_may_have_started"
                or not isinstance(claim.get("task_digest"), str)
                or envelope.get("version") != 1
                or envelope.get("id") != path.stem
                or envelope.get("target_host_id") != self.config["host_id"]
                or envelope.get("target_installation_id") != self.config["installation_id"]
                or envelope.get("task_digest") != claim["task_digest"]
                or envelope.get("status") not in {"done", "failed", "unknown"}
                or not isinstance(envelope.get("result"), dict)
                or envelope["result"].get("id") != path.stem
                or envelope["result"].get("status") != envelope["status"]
                # Nested fields are optional in the Mac wire subset, but
                # when present cannot contradict the original durable claim.
                or envelope["result"].get("task_digest", claim["task_digest"])
                   != claim["task_digest"]
                or envelope["result"].get("target_host_id", self.config["host_id"])
                   != self.config["host_id"]
                or envelope["result"].get(
                    "target_installation_id", self.config["installation_id"]
                ) != self.config["installation_id"]):
            raise ValueError("invalid durable result: claim/envelope mismatch")
        return blob

    @staticmethod
    def _state_fingerprint(path: Path) -> tuple[int, ...]:
        try:
            info = path.lstat()
        except OSError as exc:
            raise ValueError("invalid durable result or claim path") from exc
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("invalid durable result or claim path")
        return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
                info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def _publication_fingerprint(
        self, path: Path, existing: tuple[str, str, str]
    ) -> tuple[Any, ...]:
        return (existing, self.config["host_id"], self.config["installation_id"],
                self._state_fingerprint(path),
                self._state_fingerprint(self._claim_path(path.stem)))

    def _verified_publication_oid(self, task_id: str, data: bytes,
                                  existing: tuple[str, str, str]) -> str:
        mode, kind, oid = existing
        if mode != "100644" or kind != "blob":
            raise GitError("immutable remote result conflict")
        if self.transport.git_blob_oid(data, oid) == oid:
            return oid
        try:
            remote_bytes = self.transport.remote_result(task_id)
        except GitError as exc:
            raise GitError("immutable remote result conflict: cannot verify remote object") from exc
        if (remote_bytes is None or self.transport.git_blob_oid(remote_bytes, oid) != oid):
            raise GitError("immutable remote result conflict")
        return self.transport.matching_completion_oid(task_id, data, remote_bytes)

    def publish_pending(self, *, remote_refreshed: bool = False) -> int:
        paths = sorted((self.state / "results").glob("*.json"))
        if not paths:
            self._publication_cache.clear()
            return 0
        # Caller may share its freshly fetched snapshot with the inbox probe.
        # Every standalone publication remains independently refreshed.
        if not remote_refreshed:
            self.transport.refresh()
        # Inspect the entire immutable remote result directory with ONE tree
        # command, not three Git subprocesses for every historical result.
        # This matters on Termux after hundreds/thousands of retained tasks.
        remote = self.transport.remote_result_objects()
        count = 0
        cache = self._publication_cache
        now = time.monotonic()
        # Prune absent paths, but never use the cache as execution authority.
        if cache:
            present = {path.stem for path in paths}
            for task_id in tuple(cache):
                if task_id not in present:
                    del cache[task_id]
        for path in paths:
            task_id = path.stem
            existing = remote.get(task_id)
            fingerprint = None
            if existing is not None and (task_id in cache or len(cache) < PUBLICATION_CACHE_MAX):
                # A changed claim, file identity, remote object or host binding
                # invalidates the entry. Missing/unsafe paths still fail closed.
                # No result bytes or task contents are stored in this cache.
                try:
                    fingerprint = self._publication_fingerprint(path, existing)
                except (OSError, ValueError):
                    cache.pop(task_id, None)
                    raise
                previous = cache.get(task_id)
                if (previous is not None and previous[0] == fingerprint
                        and now - previous[1] < PUBLICATION_CACHE_TTL):
                    count += 1
                    continue
            cache.pop(task_id, None)
            data = self._verified_spool_bytes(path)
            if existing is None:
                # publish() still refetches independently and verifies the
                # immutable remote bytes after pushing. No command replay.
                self.transport.publish(task_id, data)
            else:
                self._verified_publication_oid(task_id, data, existing)
                if fingerprint is not None:
                    if fingerprint != self._publication_fingerprint(path, existing):
                        raise ValueError("invalid durable result: state changed during verification")
                    cache[task_id] = (fingerprint, now)
            count += 1
        self._compact_published_results(paths, remote)
        return count

    def _execute(self, task: dict[str, Any]) -> dict[str, Any]:
        cancel = threading.Event()
        interrupted = threading.Event()
        # Share the watcher fence with each command stage. Otherwise a STOP
        # observed between stages can still spawn the next shell after the
        # watcher has already returned.
        executor = RuntimeExecutor(Core(Path(task["cwd"])), interruption=interrupted)

        def watcher() -> None:
            while not cancel.wait(0.10):
                if self.disabled() or self.stop_requested.is_set():
                    interrupted.set()
                    executor.terminate_active_command()
                    return

        observer = threading.Thread(target=watcher, daemon=True)
        observer.start()
        try:
            # The stop file may appear after admission, before process spawn.
            if self.disabled() or self.stop_requested.is_set():
                interrupted.set()
                result = {"version": 1, "id": task["id"], "status": "unknown",
                          "reason": "emergency_stop_after_claim", "task_digest": task_digest(task)}
            else:
                result = executor.process_task(task)
        finally:
            cancel.set()
            observer.join(timeout=1)
        if interrupted.is_set() or self.disabled() or self.stop_requested.is_set():
            result["status"] = "unknown"
            result["reason"] = "emergency_stop_effects_uncertain"
        return result

    def once(self) -> dict[str, Any]:
        with daemon_lock(self.state):
            return self._once_locked()

    @staticmethod
    def adaptive_delay(poll_seconds: float, last_activity_at: float | None,
                       now: float) -> float:
        """2s hot, 5s warm, bounded idle; never faster than explicit cap."""
        if last_activity_at is None:
            return poll_seconds
        age = max(0.0, now - last_activity_at)
        return min(poll_seconds, 2.0 if age < 30 else
                   5.0 if age < 120 else poll_seconds)

    def serve(self, poll_seconds: float = 15.0, *, adaptive: bool = False) -> None:
        """One serial scheduler under a lifetime daemon flock; never auto-start."""
        if not 0.2 <= poll_seconds <= 3600:
            raise ValueError("invalid daemon poll interval")
        with daemon_lock(self.state):
            # Git outages are not fatal scheduler failures. Completed results
            # stay in the durable spool; the next successful poll republishes
            # the original bytes without ever re-executing a claimed task.
            # Corrupt claims, invalid state and unexpected errors still fail
            # closed and let the service manager detect the failure.
            git_unavailable = False
            last_activity_at: float | None = None
            while not self.stop_requested.is_set():
                published_task = False
                try:
                    outcome = self._once_locked()
                    if outcome["status"] not in {"idle", "disabled", "stopping"}:
                        last_activity_at = time.monotonic()
                    # A completed task has already paid the full Git
                    # verification/push cost. Drain a queued next task
                    # immediately rather than sleeping another hot interval.
                    # Busy resources and Git outages still use normal delay.
                    published_task = outcome["status"] in {"done", "failed", "unknown"}
                    git_unavailable = False
                except GitError:
                    if not git_unavailable:
                        import sys
                        print("linux-agent: Git unavailable; retrying durable "
                              "publication/intake without replay",
                              file=sys.stderr, flush=True)
                    git_unavailable = True
                delay = (0.0 if published_task else
                         self.adaptive_delay(poll_seconds, last_activity_at,
                                             time.monotonic()) if adaptive
                         else poll_seconds)
                self.stop_requested.wait(delay)

    def _once_locked(self) -> dict[str, Any]:
        # Recovery and publication remain possible while intake is disabled.
        self.recover()
        # One fresh snapshot covers both durable publication and inbox reads.
        # publish() still refetches independently before every actual push.
        try:
            self.transport.refresh()
            self.publish_pending(remote_refreshed=True)
        except GitError:
            # Host and project are independent Git mailboxes. An opted-in
            # project's turn may proceed despite a host Git outage; host
            # durable results remain in their spool for later retry.
            # The default host-only installation still raises unchanged.
            if self.project_turn is None:
                raise
            if self.stop_requested.is_set():
                return {"status": "stopping"}
            if self.disabled():
                return {"status": "disabled"}
            if self.intake_paused():
                return {"status": "paused"}
            return self.project_turn.once_locked(self)
        if self.stop_requested.is_set():
            return {"status": "stopping"}
        if self.disabled():
            return {"status": "disabled"}
        if self.intake_paused():
            return {"status": "paused"}
        claimed = {path.stem for path in (self.state / "claims").glob("*.json")}
        for task_id, raw in self.transport.task_candidates(skip_ids=claimed):
            if self._claim_path(task_id).exists():
                continue
            try:
                task = json.loads(raw, object_pairs_hook=_unique_pairs)
            except (ValueError, UnicodeDecodeError):
                continue  # Unparseable payload is not evidence of a target match.
            if not isinstance(task, dict):
                continue
            if task.get("target_host_id") != self.config["host_id"] or task.get("target_installation_id") != self.config["installation_id"]:
                continue
            if task.get("id") != task_id:
                continue
            digest = task_digest(task)
            try:
                validate_linux_host_subset(task)
                validate_task(task)
            except ValueError as exc:
                result = {"version": 1, "id": task_id, "status": "failed",
                          "reason": "invalid_task_file", "error": str(exc)[:500],
                          "task_digest": digest}
                self.claim(task_id, digest)
                self.spool(_result_envelope(task_id, self.config, digest, result))
                # The intake snapshot is already fresh; publish() re-fetches
                # immediately before push and independently confirms remote.
                self.publish_pending(remote_refreshed=True)
                return {"status": "failed", "id": task_id, "reason": "invalid_task_file"}
            if self.stop_requested.is_set():
                return {"status": "stopping"}
            if self.disabled():
                return {"status": "disabled"}
            if self.intake_paused():
                return {"status": "paused"}
            # Re-fetch and check same immutable task before writing claim.
            self.transport.refresh()
            stable = self.transport.pending_task(task_id)
            if stable != raw:
                return {"status": "task_changed_before_claim", "id": task_id}
            try:
                # The established Mac lock arbitration protects named
                # resources and "machine" exclusivity. Busy != claimed.
                with machine_resource_lease(
                    task, lock_dir=resource_lock_dir(self.state),
                    command_env=os.environ,
                ):
                    if self.disabled():
                        return {"status": "disabled"}
                    if self.intake_paused():
                        return {"status": "paused"}
                    # Task lease descriptors survive fork/exec. If the Python
                    # supervisor is SIGKILLed, future recovery can identify
                    # and fence only its own orphan command descendants.
                    with closing(acquire_execution_leases(
                        self._task_lease_dir(), (self._task_lease_key(task_id),)
                    )) as execution:
                        previous = os.environ.get("LOCAL_AGENT_LEASE_FDS")
                        previous_digest = os.environ.get("LOCAL_AGENT_LEASE_KEYS_DIGEST")
                        os.environ.update(execution.environment())
                        try:
                            self.claim(task_id, digest)  # fsync before first child spawn
                            try:
                                result = self._execute(task)
                            except BaseException as exc:
                                result = {"version": 1, "id": task_id, "status": "unknown",
                                          "reason": "execution_interrupted_or_uncertain",
                                          "error_type": type(exc).__name__, "task_digest": digest}
                            self.spool(_result_envelope(task_id, self.config, digest, result))
                        finally:
                            for key, value in (
                                ("LOCAL_AGENT_LEASE_FDS", previous),
                                ("LOCAL_AGENT_LEASE_KEYS_DIGEST", previous_digest),
                            ):
                                if value is None:
                                    os.environ.pop(key, None)
                                else:
                                    os.environ[key] = value
            except MachineResourceBusy as exc:
                return {"status": "resource_busy", "resource": exc.resource, "id": task_id}
            # Reuse the pre-claim refresh; the publication itself still
            # independently fetches, detects conflicts and verifies push.
            self.publish_pending(remote_refreshed=True)
            return {"status": result["status"], "id": task_id, "digest": digest}
        if self.project_turn is not None:
            if self.intake_paused():
                return {"status": "paused"}
            return self.project_turn.once_locked(self)
        return {"status": "idle"}


def config_from_file(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError("config must be regular, owner-private (mode 0600)")
    return json.loads(path.read_text(encoding="utf-8"))
