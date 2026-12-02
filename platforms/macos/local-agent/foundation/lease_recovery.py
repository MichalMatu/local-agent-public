"""Fail-closed recovery for orphaned repository execution-lease holders."""

from __future__ import annotations

import ctypes
import fcntl
import json
import os
import re
import shutil
import signal
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from local_agent.foundation.process import (
    LEASE_FDS_ENV,
    LEASE_KEYS_DIGEST_ENV,
    LEASE_OWNER_PROOF_ENV,
    RESOURCE_LEASE_FDS_ENV,
    execution_lease_path,
    run_argv_bounded,
)
from local_agent.repository.context import RepositoryContext, repository_lease_keys

DEFAULT_TERMINATION_GRACE_SECONDS = 1.0
HOLDER_SCAN_TIMEOUT_SECONDS = 3.0
HOLDER_SCAN_OUTPUT_LIMIT = 16384
DARWIN_PROCARGS_LIMIT_BYTES = 1024 * 1024
OWNER_PROOF_RE = re.compile(r"^[0-9a-f]{32}$")
MAX_DARWIN_CANDIDATES_PER_PATH = 64
# Darwin's fileglob flag historically named FHASLOCK and now FWASLOCKED.
# This bit is historical: macOS may keep it set after flock(LOCK_UN).
# It is only a candidate filter. Signal eligibility requires a matching
# per-turn proof from the current lease file and the candidate's process env.
DARWIN_FHASLOCK = 0x00004000


def repository_lease_paths(
    repositories: Iterable[RepositoryContext],
    *,
    state_dir: Path,
) -> tuple[Path, ...]:
    """Return every configured repository identity-lock path exactly once."""
    lock_dir = state_dir / "locks" / "repositories"
    paths = {
        execution_lease_path(lock_dir, key)
        for repository in repositories
        for key in repository_lease_keys(repository)
    }
    return tuple(sorted(paths))


def repository_leases_busy(paths: Iterable[Path]) -> bool:
    """Probe repository locks without rewriting their ownership metadata."""
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+", encoding="utf-8")
        try:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
    return False


def _proc_holder_pids(paths: tuple[Path, ...]) -> set[int]:
    """Resolve processes whose matching Linux fdinfo still carries a FLOCK.

    `/proc/locks` records the PID that originally acquired a BSD flock. After
    that descriptor is inherited and the original process closes its copy, the
    recorded PID may be stale while a descendant still keeps the open-file
    description locked. Per-process fdinfo follows the inherited descriptor and
    therefore identifies the process that can actually keep the lease alive.
    """
    targets: set[tuple[int, int]] = set()
    for path in paths:
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        targets.add((stat.st_dev, stat.st_ino))
    if not targets:
        return set()

    holders: set[int] = set()
    proc_root = Path("/proc")
    for process_dir in proc_root.iterdir():
        if not process_dir.name.isdigit():
            continue
        pid = int(process_dir.name)
        fd_dir = process_dir / "fd"
        try:
            descriptors = tuple(fd_dir.iterdir())
        except (FileNotFoundError, NotADirectoryError, PermissionError, OSError):
            continue
        for descriptor in descriptors:
            try:
                stat = descriptor.stat()
            except (FileNotFoundError, PermissionError, OSError):
                continue
            if (stat.st_dev, stat.st_ino) not in targets:
                continue
            try:
                info = (process_dir / "fdinfo" / descriptor.name).read_text(
                    encoding="utf-8"
                )
            except (FileNotFoundError, PermissionError, OSError):
                continue
            if any(
                line.startswith("lock:") and " FLOCK " in line
                for line in info.splitlines()
            ):
                holders.add(pid)
                break
    return holders


def _lease_owner_proof(path: Path) -> str | None:
    """Read a bounded durable proof; legacy/unknown lock owners fail closed."""
    try:
        if path.stat().st_size > 1024:
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(payload, dict):
        return None
    proof = payload.get("owner_proof")
    return proof if isinstance(proof, str) and OWNER_PROOF_RE.fullmatch(proof) else None


def _darwin_procargs_contains_owner_proof(data: bytes, proof: str) -> bool:
    """Check only Darwin KERN_PROCARGS2's environment, never executable argv.

    The kernel layout is: native int argc, NUL-terminated executable path,
    optional NUL padding, exactly argc NUL-terminated arguments, optional
    padding, then NUL-terminated environment assignments. Searching the
    complete byte buffer can mistake an argument for an ownership proof.
    Malformed or truncated snapshots fail closed.
    """
    if not 6 <= len(data) <= DARWIN_PROCARGS_LIMIT_BYTES:
        return False
    argc = int.from_bytes(data[:4], byteorder=sys.byteorder, signed=True)
    if not 1 <= argc <= 4096:
        return False

    cursor = 4
    path_end = data.find(b"\x00", cursor)
    if path_end <= cursor:
        return False
    cursor = path_end + 1
    while cursor < len(data) and data[cursor] == 0:
        cursor += 1

    for _ in range(argc):
        if cursor >= len(data):
            return False
        arg_end = data.find(b"\x00", cursor)
        if arg_end < 0:
            return False
        cursor = arg_end + 1

    while cursor < len(data) and data[cursor] == 0:
        cursor += 1

    marker = (LEASE_OWNER_PROOF_ENV + "=" + proof).encode("ascii")
    while cursor < len(data):
        env_end = data.find(b"\x00", cursor)
        if env_end < 0 or env_end == cursor:
            return False
        if data[cursor:env_end] == marker:
            return True
        cursor = env_end + 1
    return False


def _darwin_process_has_owner_proof(pid: int, proof: str) -> bool:
    """Read a bounded Darwin kernel process-argument snapshot, fail closed.

    Mac ps -eww may present an unrelated/incomplete environment; use the
    kernel KERN_PROCARGS2 snapshot instead. Only same-user readable PIDs pass.
    Never print or persist this snapshot: it may contain private environment.
    """
    # Darwin: CTL_KERN=1, KERN_PROCARGS2=49.
    mib = (ctypes.c_int * 3)(1, 49, pid)
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        libc.sysctl.argtypes = [
            ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t,
        ]
        libc.sysctl.restype = ctypes.c_int
        size = ctypes.c_size_t(0)
        if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0:
            return False
        if not 4 < size.value <= DARWIN_PROCARGS_LIMIT_BYTES:
            return False
        buf = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
            return False
        if not 4 < size.value <= len(buf):
            return False
        return _darwin_procargs_contains_owner_proof(buf.raw[:size.value], proof)
    except (OSError, AttributeError, ValueError):
        return False


def _lsof_holder_pids(
    paths: tuple[Path, ...],
    *,
    log: Callable[[str], None],
) -> set[int]:
    """Select Mac orphan candidates only with the exact current owner proof.

    Darwin lsof's lock field can be blank even while flock is held, and
    FWASLOCKED may persist after unlock. Neither is sufficient to authorize
    termination. An absent/old owner proof leaves recovery safely unresolved.
    """
    executable = shutil.which("lsof")
    if executable is None:
        raise RuntimeError("cannot inspect orphaned lease holders: lsof is unavailable")

    env = os.environ.copy()
    for name in (
        LEASE_FDS_ENV, LEASE_KEYS_DIGEST_ENV, RESOURCE_LEASE_FDS_ENV,
        LEASE_OWNER_PROOF_ENV,
    ):
        env.pop(name, None)

    holders: set[int] = set()
    for path in paths:
        if not path.exists():
            continue
        # Historical lsof flags on a free file must never trigger recovery.
        if not repository_leases_busy((path,)):
            continue
        proof = _lease_owner_proof(path)
        if proof is None:
            # Historical metadata cannot establish process ownership.
            continue
        result = run_argv_bounded(
            [executable, "-n", "+fG", "-FpfGl", "--", str(path)],
            cwd=path.parent, env=env, timeout=HOLDER_SCAN_TIMEOUT_SECONDS,
            output_limit=HOLDER_SCAN_OUTPUT_LIMIT, log=log,
        )
        exit_code = int(result.get("exit_code", 1))
        if exit_code not in (0, 1) or result.get("output_truncated"):
            raise RuntimeError(
                f"lease-holder inspection failed path={path} exit={exit_code}"
            )

        current_pid: int | None = None
        in_file = False
        fileglob_has_lock = False
        candidates: set[int] = set()
        for line in str(result.get("output", "")).splitlines():
            if line.startswith("p") and line[1:].isdigit():
                if fileglob_has_lock and current_pid is not None:
                    candidates.add(current_pid)
                current_pid = int(line[1:])
                in_file = False
                fileglob_has_lock = False
                continue
            if line.startswith("f"):
                if fileglob_has_lock and current_pid is not None:
                    candidates.add(current_pid)
                in_file = True
                fileglob_has_lock = False
                continue
            if not in_file or current_pid is None:
                continue
            if line.startswith("G"):
                try:
                    flags = int(line[1:].split(";", 1)[0], 0)
                except ValueError as exc:
                    raise RuntimeError(
                        f"invalid lsof file flags for lease-holder inspection: {line!r}"
                    ) from exc
                fileglob_has_lock = bool(flags & DARWIN_FHASLOCK)
        if fileglob_has_lock and current_pid is not None:
            candidates.add(current_pid)
        if len(candidates) > MAX_DARWIN_CANDIDATES_PER_PATH:
            raise RuntimeError("too many Darwin lease candidates; refusing recovery")
        # FWASLOCKED can remain set after LOCK_UN. If another process also
        # has a flagged fileglob, the proof tells us only the original turn,
        # not which process currently holds this kernel lock. Do not signal
        # any process until the evidence is unambiguous.
        if len(candidates) > 1:
            raise RuntimeError("ambiguous Darwin lease holders; refusing recovery")
        for pid in sorted(candidates):
            if not _darwin_process_has_owner_proof(pid, proof):
                raise RuntimeError("Darwin lease holder lacks current owner proof")
            holders.add(pid)
    return holders


def lease_holder_pids(
    paths: Iterable[Path],
    *,
    log: Callable[[str], None],
) -> set[int]:
    """Find processes that actually hold a lock on a configured repository lease."""
    resolved = tuple(dict.fromkeys(Path(path) for path in paths))
    if Path("/proc").is_dir():
        return _proc_holder_pids(resolved)
    return _lsof_holder_pids(resolved, log=log)


def _signal_process(pid: int, signum: int) -> None:
    try:
        os.kill(pid, signum)
    except ProcessLookupError:
        pass


def recover_orphaned_repository_leases(
    paths: Iterable[Path],
    *,
    log: Callable[[str], None],
    grace_seconds: float = DEFAULT_TERMINATION_GRACE_SECONDS,
) -> tuple[int, ...]:
    """Terminate stale lock holders after the supervisor and workers are stopped.

    This function is intentionally fail-closed. Callers must first stop the
    supervisor so every remaining holder is an orphaned command descendant.
    """
    resolved = tuple(dict.fromkeys(Path(path) for path in paths))
    if not resolved or not repository_leases_busy(resolved):
        return ()

    protected = {os.getpid(), os.getppid(), 0, 1}
    holders = lease_holder_pids(resolved, log=log)
    victims = tuple(sorted(pid for pid in holders if pid not in protected and pid > 1))
    if not victims:
        raise RuntimeError("repository lease is busy but no recoverable holder was found")

    log(f"recovering orphaned repository lease holders pids={list(victims)}")
    for pid in victims:
        _signal_process(pid, signal.SIGTERM)

    deadline = time.monotonic() + max(0.0, grace_seconds)
    remaining: set[int] = set(victims)
    while remaining and time.monotonic() < deadline:
        time.sleep(0.05)
        current = lease_holder_pids(resolved, log=log) - protected
        remaining.intersection_update(current)

    if remaining:
        log(f"killing orphaned repository lease holders pids={sorted(remaining)}")
        for pid in sorted(remaining):
            _signal_process(pid, signal.SIGKILL)

    verify_deadline = time.monotonic() + 1.0
    while time.monotonic() < verify_deadline:
        current = lease_holder_pids(resolved, log=log) - protected
        if not current and not repository_leases_busy(resolved):
            return victims
        time.sleep(0.05)

    current = lease_holder_pids(resolved, log=log) - protected
    if current:
        raise RuntimeError(
            f"orphaned repository lease holders survived recovery pids={sorted(current)}"
        )
    if repository_leases_busy(resolved):
        raise RuntimeError("repository lease remained busy after orphan recovery")
    return victims
