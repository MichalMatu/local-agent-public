"""Atomic replacement primitive for a private Mac control cache.

The caller owns the registered repository execution lease and must verify
clean, published state, binding, remote and replacement tree before calling.
The displaced checkout stays at the staging path; never delete it here.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import stat
from pathlib import Path
from typing import Any, Callable

from local_agent.repository.checkout_identity import require_checkout_origin
from local_agent.repository.context import RepositoryContext
from local_agent.repository.pack_maintenance import MIN_FREE_BYTES, inspect_packs

_RENAME_SWAP = 2


def _exchange(left: Path, right: Path) -> None:
    library = ctypes.CDLL(None, use_errno=True)
    swap = library.renamex_np
    swap.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    swap.restype = ctypes.c_int
    if swap(os.fsencode(left), os.fsencode(right), _RENAME_SWAP) != 0:
        raise OSError(ctypes.get_errno(), "atomic control cache exchange failed")


def _directory_identity(path: Path) -> tuple[int, int]:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError("control cache exchange requires owned real directories")
    return info.st_dev, info.st_ino


def exchange_verified_control_cache(
    repository: RepositoryContext,
    staged: Path,
    *,
    verify_before: Callable[[], None],
    verify_after: Callable[[], None],
) -> None:
    """Exchange two verified directories, with an atomic rollback on rejection.

    No two-step rename fallback: a crash must never leave the registered
    control path absent. An ambiguous post-crash state remains inspectable
    at both paths. The caller must retain the displaced cache and journal.
    """
    control = repository.control
    if (control == repository.work or control == repository.checkpoints
            or staged == control or staged == repository.work
            or staged == repository.checkpoints
            or staged.parent.parent != control.parent):
        raise RuntimeError("control cache staging path is outside recovery scope")
    _directory_identity(control.parent)
    _directory_identity(staged.parent)
    before = _directory_identity(control)
    candidate = _directory_identity(staged)
    if before[0] != candidate[0] or before == candidate:
        raise RuntimeError("control cache exchange requires distinct same-volume directories")
    for path in (control / ".git", staged / ".git"):
        _directory_identity(path)
    verify_before()
    if _directory_identity(control) != before or _directory_identity(staged) != candidate:
        raise RuntimeError("control cache directory changed before exchange")
    _exchange(control, staged)
    try:
        verify_after()
    except BaseException:
        if _directory_identity(control) != candidate or _directory_identity(staged) != before:
            raise RuntimeError("cannot safely roll back changed control cache directories")
        _exchange(control, staged)
        raise


def verify_published_cache(
    core: Any, repository: RepositoryContext, path: Path,
    *, has_pending_publications: Callable[[], bool],
    has_pending_tasks: Callable[[], bool],
    expected_head: str | None = None,
) -> str:
    """Fail closed before replacing a cache; never fetch or change refs.

    Call under the registered repository execution lease. The pending
    callbacks refer to the current registered checkout and private ledger.
    """
    if has_pending_publications() or has_pending_tasks():
        raise RuntimeError("control cache recovery blocked by pending work or publication")
    if inspect_packs(path)["markers"]:
        raise RuntimeError("control cache recovery blocked by Git metadata")
    environment = dict(core.ENV)
    environment.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1",
                       GIT_TERMINAL_PROMPT="0")

    def read(*args: str) -> str:
        result = core.process(["git", *args], path, timeout=15,
                              log_commands=False, environment=environment)
        if result["exit_code"] or result.get("output_truncated"):
            raise RuntimeError(f"control cache verification failed: {args[0]}")
        return str(result["output"]).strip()

    origin = read("remote", "get-url", "origin")
    require_checkout_origin(path, repository, "control", returncode=0, output=origin)
    branch = repository.control_branch
    if read("symbolic-ref", "--short", "HEAD") != branch:
        raise RuntimeError("control cache branch mismatch")
    head = read("rev-parse", "--verify", "HEAD")
    if expected_head is not None and head != expected_head:
        raise RuntimeError("control cache tip changed")
    if read("rev-parse", "--verify", f"refs/remotes/origin/{branch}") != head:
        raise RuntimeError("control cache tracking tip mismatch")
    if read("status", "--porcelain=v1", "--untracked-files=all"):
        raise RuntimeError("control cache contains unpublished changes")
    ref = f"refs/heads/{branch}"
    if read("ls-remote", "--exit-code", "--refs", "origin", ref) != f"{head}\t{ref}":
        raise RuntimeError("control cache remote tip mismatch")
    if has_pending_publications() or has_pending_tasks():
        raise RuntimeError("control cache recovery blocked by newly pending work")
    return head


def require_recovery_journal_clear(repository: RepositoryContext) -> None:
    """Fence subsequent worker turns after an interrupted cache exchange.

    A staged or rolled-back attempt with the original directory still in
    place is safe to leave alone. Never infer that a swapped but uncommitted
    attempt succeeded, or automatically delete either checkout.
    """
    control = repository.control
    root = control.parent / f".{control.name}-cache-recovery"
    if not os.path.lexists(root):
        return
    _directory_identity(root)
    journal = root / "recovery.json"
    try:
        info = journal.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_size > 64 * 1024):
            raise RuntimeError("unsafe control cache recovery journal")
        record = json.loads(journal.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise RuntimeError("invalid control cache recovery journal")
        live = list(_directory_identity(control))
        status = record.get("status")
        if status in ("staging", "prepared") and live == record.get("old_identity"):
            return
        if status == "cache_rebuilt" and live == record.get("new_identity"):
            if list(_directory_identity(root / "checkout")) == record.get("old_identity"):
                return
    except (OSError, ValueError) as exc:
        raise RuntimeError("control cache recovery journal unreadable; review required") from exc
    raise RuntimeError("control cache recovery state ambiguous; review required")


def rebuild_published_cache(
    core: Any, repository: RepositoryContext,
    *, has_pending_publications: Callable[[], bool],
    has_pending_tasks: Callable[[], bool],
    verify_binding: Callable[[Path], None],
    write_json: Callable[[Path, dict[str, Any]], None],
) -> dict[str, Any]:
    """Recover a severely fragmented private cache under its existing lease.

    Keep at most one automatic recovery directory per registered checkout.
    An interrupted attempt or retained backup requires review; never create
    an unbounded sequence of backups. Do not write to the remote.
    """
    control = repository.control
    if (control != Path(core.CONTROL) or control == repository.work
            or control == repository.checkpoints):
        raise RuntimeError("cache recovery requires registered control checkout")
    before = inspect_packs(control)
    if not before["over_limit"]:
        return {"status": "not_degraded", "before": before}
    root = control.parent / f".{control.name}-cache-recovery"
    if os.path.lexists(root):
        return {"status": "recovery_backup_retained", "before": before}
    space = os.statvfs(control)
    if space.f_bavail * space.f_frsize < before["bytes"] + MIN_FREE_BYTES:
        return {"status": "blocked_disk_space", "before": before}
    verify_binding(control)
    head = verify_published_cache(
        core, repository, control,
        has_pending_publications=has_pending_publications,
        has_pending_tasks=has_pending_tasks,
    )
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
        raise RuntimeError("invalid published cache tip")
    environment = dict(core.ENV)
    environment.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1",
                       GIT_TERMINAL_PROMPT="0")

    def git(path: Path, *args: str, timeout: int = 15) -> str:
        result = core.process(["git", *args], path, timeout=timeout,
                              log_commands=False, environment=environment)
        if result["exit_code"] or result.get("output_truncated"):
            raise RuntimeError(f"control cache rebuild failed: {args[0]}")
        return str(result["output"]).strip()

    origin = git(control, "remote", "get-url", "origin")
    require_checkout_origin(control, repository, "control", returncode=0, output=origin)
    tree = git(control, "rev-parse", "HEAD^{tree}")
    root.mkdir(mode=0o700)
    staged = root / "checkout"
    journal = root / "recovery.json"
    old_identity = _directory_identity(control)
    write_json(journal, {"status": "staging", "head": head, "tree": tree,
                         "old_identity": old_identity})
    git(root, "clone", "--depth", "256", "--single-branch", "--no-tags",
        "--branch", repository.control_branch, "--sparse", origin, str(staged),
        timeout=120)
    git(staged, "sparse-checkout", "set", ".agent", timeout=60)
    # Preserve the existing checkout-local ignore rules and commit identity.
    exclude = control / ".git/info/exclude"
    if os.path.lexists(exclude):
        info = exclude.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 1024**2:
            raise RuntimeError("unexpected control cache exclude metadata")
        (staged / ".git/info/exclude").write_bytes(exclude.read_bytes())
    for key in ("user.name", "user.email"):
        result = core.process(["git", "config", "--local", "--get", key], control,
                              timeout=10, log_commands=False, environment=environment)
        if result["exit_code"] == 0 and not result.get("output_truncated"):
            git(staged, "config", "--local", key, str(result["output"]).strip())
        elif result["exit_code"] != 1 or result.get("output_truncated"):
            raise RuntimeError("control cache local identity unreadable")

    def verify(path: Path) -> None:
        verify_binding(path)
        verify_published_cache(
            core, repository, path, expected_head=head,
            has_pending_publications=has_pending_publications,
            has_pending_tasks=has_pending_tasks,
        )
        if git(path, "rev-parse", "HEAD^{tree}") != tree:
            raise RuntimeError("control cache tree mismatch")

    def verify_fresh(path: Path) -> None:
        verify(path)
        inventory = inspect_packs(path)
        if inventory["over_limit"] or inventory["promisor_packs"]:
            raise RuntimeError("replacement control cache is not healthy")

    verify_fresh(staged)
    new_identity = _directory_identity(staged)
    if _directory_identity(control) != old_identity:
        raise RuntimeError("control cache identity changed during staging")
    write_json(journal, {"status": "prepared", "head": head, "tree": tree,
                         "old_identity": old_identity, "new_identity": new_identity})
    exchange_verified_control_cache(
        repository, staged, verify_before=lambda: verify(control),
        verify_after=lambda: verify_fresh(control),
    )
    after = inspect_packs(control)
    outcome = {"status": "cache_rebuilt", "before": before, "after": after,
               "head": head, "rollback": str(staged),
               "old_identity": old_identity, "new_identity": new_identity}
    write_json(journal, outcome)
    return outcome
