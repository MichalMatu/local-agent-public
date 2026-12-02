"""Bounded local object-store diagnosis and lossless pack consolidation.

Caller must hold the registered repository execution lease. Never call on
the owner's work checkout. No remote writes, prune, reflog expiry or lock
deletion. Git owns pack replacement; retained objects remain addressable.
"""
from __future__ import annotations

import os
import re
import stat
import time
from pathlib import Path
from typing import Any

from local_agent.repository.checkout_identity import require_checkout_origin
from local_agent.repository.context import RepositoryContext

PACK_LIMIT = 128
PACK_SCAN_LIMIT = 100_000
PACK_BYTES_WARNING = 256 * 1024**2
MIN_FREE_BYTES = 256 * 1024**2
REPACK_TIMEOUT_SECONDS = 180
MAINTENANCE_INTERVAL_SECONDS = 3600
AUTOMATIC_PACK_LIMIT = 512
_LOCK_MARKERS = (
    "index.lock", "shallow.lock", "packed-refs.lock", "gc.pid",
    "rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD",
)
_PACK_NAME = re.compile(r"pack-(?:[0-9a-f]{40}|[0-9a-f]{64})\.pack")


def inspect_packs(control: Path) -> dict[str, Any]:
    """Bounded metadata-only scan, including partial-clone promisor packs."""
    for directory in (control, control / ".git", control / ".git/objects",
                      control / ".git/objects/pack"):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError("unsafe control object-store directory")
    git = control / ".git"
    markers = tuple(name for name in _LOCK_MARKERS if os.path.lexists(git / name))
    count = size = promisor = entries = 0
    with os.scandir(git / "objects/pack") as listing:
        for entry in listing:
            entries += 1
            if entries > PACK_SCAN_LIMIT:
                raise RuntimeError("control pack inventory exceeds bounded scan")
            if not _PACK_NAME.fullmatch(entry.name):
                continue
            info = entry.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise RuntimeError("unsafe control pack file")
            count += 1
            size += info.st_size
            promisor += int(os.path.lexists(Path(entry.path).with_suffix(".promisor")))
    return {"packs": count, "bytes": size, "promisor_packs": promisor,
            "markers": markers, "over_limit": count >= PACK_LIMIT,
            "large": size >= PACK_BYTES_WARNING}


def maintain_control_packs(core: Any, repository: RepositoryContext) -> dict[str, Any]:
    """Consolidate only a clean, leased registered control checkout.

    A high byte count alone does not justify deleting unique objects. A busy
    or uncertain store is reported and left intact for the next safe turn.
    """
    control = repository.control
    if control != Path(core.CONTROL) or control == repository.work:
        raise RuntimeError("pack maintenance requires the registered control checkout")
    before = inspect_packs(control)
    if not before["over_limit"]:
        return {"status": "healthy", "before": before}
    if before["markers"]:
        return {"status": "blocked_metadata", "before": before}
    # Repack creates replacement packs before retiring old packs. Reserve room
    # for the existing packed data plus a conservative working margin.
    space = os.statvfs(control)
    free_bytes = space.f_bavail * space.f_frsize
    if free_bytes < before["bytes"] + MIN_FREE_BYTES:
        return {"status": "blocked_disk_space", "before": before,
                "free_bytes": free_bytes}
    origin = core.process(["git", "remote", "get-url", "origin"], control,
                          timeout=10, log_commands=False)
    require_checkout_origin(control, repository, "control",
                            returncode=origin["exit_code"], output=str(origin["output"]))
    environment = dict(core.ENV)
    environment.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1",
                       GIT_TERMINAL_PROMPT="0")
    status = core.process(["git", "status", "--porcelain=v1", "--untracked-files=all"],
                          control, timeout=15, log_commands=False, environment=environment)
    if status["exit_code"] != 0 or str(status["output"]).strip():
        return {"status": "blocked_dirty_or_unreadable", "before": before}
    # Recheck markers immediately before invoking Git. Do not remove any lock.
    if inspect_packs(control)["markers"]:
        return {"status": "blocked_metadata", "before": before}
    result = core.process(
        ["git", "-c", "gc.auto=0", "repack", "-a", "-d", "--keep-unreachable",
         "--no-write-bitmap-index", "--threads=1", "--quiet"],
        control, timeout=REPACK_TIMEOUT_SECONDS, log_commands=False,
        environment=environment,
    )
    after = inspect_packs(control)
    if result["exit_code"] != 0:
        return {"status": "repack_failed", "before": before, "after": after,
                "exit_code": result["exit_code"]}
    return {"status": "consolidated" if not after["over_limit"] else "still_over_limit",
            "before": before, "after": after}


def maintain_idle_control_packs(
    core: Any, repository: RepositoryContext, receipt: Path, write_json: Any,
    *, recover_cache: Any = None,
) -> None:
    """One bounded maintenance attempt per hour, in an idle leased turn.

    Record the attempt before executing Git, including across worker exits.
    A large or partial store needs verified cache replacement, not repeated
    expensive repacks. The local receipt is diagnostic, not a task ledger.
    """
    now = time.time()
    recovering = False
    try:
        try:
            age = now - receipt.stat().st_mtime
            if 0 <= age < MAINTENANCE_INTERVAL_SECONDS:
                return
        except FileNotFoundError:
            pass
        before = inspect_packs(repository.control)
        write_json(receipt, {"status": "checking", "before": before})
        if before["markers"]:
            outcome = {"status": "blocked_metadata", "before": before}
        elif before["promisor_packs"] or before["packs"] > AUTOMATIC_PACK_LIMIT or before["large"]:
            if before["over_limit"] and recover_cache is not None:
                recovering = True
                outcome = recover_cache()
            else:
                outcome = {"status": "requires_cache_review", "before": before}
        elif before["over_limit"]:
            outcome = maintain_control_packs(core, repository)
        else:
            outcome = {"status": "healthy", "before": before}
        write_json(receipt, outcome)
        if outcome["status"] != "healthy":
            core.log(f"control pack maintenance repository={repository.repository_id}: {outcome}")
    except Exception as exc:
        core.log(f"control pack maintenance deferred repository={repository.repository_id}: {type(exc).__name__}: {exc}")
        if recovering:
            # Never report idle or publish from a potentially exchanged cache
            # after an ambiguous recovery failure. Preserve the journal.
            raise


def diagnose_control_sync_failure(
    core: Any, repository: RepositoryContext, receipt: Path, write_json: Any,
) -> None:
    """Capture local evidence even when Git sync itself cannot complete.

    Do not run Git, alter locks, or replace the original sync exception.
    Record at most once per minute across short-lived worker processes.
    """
    try:
        try:
            age = time.time() - receipt.stat().st_mtime
            if 0 <= age < 60:
                return
        except FileNotFoundError:
            pass
        try:
            evidence = inspect_packs(repository.control)
        except (OSError, RuntimeError) as exc:
            outcome = {"status": "inventory_unavailable", "error": str(exc)}
        else:
            if evidence["markers"]:
                status = "blocked_metadata"
            elif evidence["over_limit"] or evidence["large"]:
                status = "object_store_degraded"
            else:
                status = "cause_unconfirmed"
            outcome = {"status": status, "inventory": evidence}
        write_json(receipt, outcome)
        core.log(f"control sync diagnosis repository={repository.repository_id}: {outcome}")
    except Exception as exc:
        core.log(f"control sync diagnosis unavailable repository={repository.repository_id}: {type(exc).__name__}")
