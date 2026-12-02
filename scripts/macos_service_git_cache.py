"""Rebuild only a disposable, blocked independent Mac service Git cache.

The caller must own the independent updater's watch.lock. Durable intents,
request/ack ledgers, installed releases and project checkouts live elsewhere
and are never touched. A fresh fully fetched bare cache is prepared before
the old one is retired. A failed preparation leaves the original intact.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import fcntl
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Callable

_GIT = "/usr/bin/git"
_REF = "refs/remotes/origin/agent-control"
_SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
GitRun = Callable[..., str]


def _private_dir(path: Path) -> None:
    meta = path.lstat()
    if (not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid()
            or meta.st_mode & 0o077 or path.is_symlink()):
        raise RuntimeError("untrusted independent updater cache directory")


def _lock_identity(path: Path) -> tuple[int, ...]:
    meta = path.lstat()
    if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
            or meta.st_mode & 0o022 or meta.st_nlink != 1 or path.is_symlink()):
        raise RuntimeError("untrusted independent updater Git lock")
    return (meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns,
            meta.st_ctime_ns, meta.st_mode, meta.st_uid)


def _no_lock_holder(path: Path) -> bool:
    result = subprocess.run(
        ["/usr/sbin/lsof", "-n", "-P", "--", str(path)],
        capture_output=True, text=True, timeout=10, check=False,
    )
    return result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip()


def rebuild_blocked_cache(cache: Path, origin: str, run: GitRun) -> bool:
    """Reconstruct a failed fetch's bare cache under the external watcher lease.

    Only a real, owner-controlled shallow.lock qualifies. No cache data is
    used as source of truth: the new bare repo must fetch the expected remote
    branch successfully before replacing the current cache. One attempt only.
    """
    lock = cache / "shallow.lock"
    if not lock.exists() and not lock.is_symlink():
        return False
    _private_dir(cache.parent)
    _private_dir(cache)
    before = _lock_identity(lock)
    if not _no_lock_holder(lock):
        raise RuntimeError("independent updater cache lock may have an active owner")
    if run([_GIT, "-C", str(cache), "rev-parse", "--is-bare-repository"]) != "true":
        raise RuntimeError("independent updater cache is not bare")
    if run([_GIT, "-C", str(cache), "remote", "get-url", "origin"]) != origin:
        raise RuntimeError("independent updater Git origin mismatch")

    with tempfile.TemporaryDirectory(prefix=".service-cache-prepare-", dir=cache.parent) as name:
        candidate = Path(name) / "service.git"
        run([_GIT, "init", "--bare", str(candidate)])
        candidate.chmod(0o700)
        run([_GIT, "-C", str(candidate), "remote", "add", "origin", origin])
        run([_GIT, "-C", str(candidate), "fetch", "--quiet", "--depth=64", "--no-tags",
             "origin", "+refs/heads/agent-control:" + _REF], timeout=60)
        revision = run([_GIT, "-C", str(candidate), "rev-parse", "--verify", _REF])
        if _SHA_RE.fullmatch(revision) is None:
            raise RuntimeError("rebuilt independent updater cache has no pinned remote commit")
        if run([_GIT, "-C", str(candidate), "remote", "get-url", "origin"]) != origin:
            raise RuntimeError("rebuilt independent updater origin changed")
        if _lock_identity(lock) != before or not _no_lock_holder(lock):
            raise RuntimeError("independent updater cache lock changed while rebuilding")

        retired = cache.parent / (".service-cache-retired-" + secrets.token_hex(12))
        if retired.exists() or retired.is_symlink():
            raise RuntimeError("independent updater retirement path conflict")
        cache.rename(retired)
        try:
            candidate.rename(cache)
        except BaseException:
            retired.rename(cache)
            raise
        directory = os.open(cache.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    # The previous directory contained Git transport objects only. Never
    # remove service request ledgers or durable results, which are siblings.
    shutil.rmtree(retired)
    return True


def repair_once(home: Path) -> dict[str, object]:
    """Owner-only on-demand recovery using the *same* watcher lease."""
    if sys.platform != "darwin" or os.geteuid() != os.getuid() or os.getuid() == 0:
        raise RuntimeError("Mac cache recovery requires the real non-root service owner")
    from scripts import macos_host_self_update as updater
    from scripts import macos_host_service as service

    state = home / "Library/Application Support/local-agent"
    root = home / updater.UPDATER_ROOT
    _private_dir(root)
    identity = service._read(state / "host-identity.json")
    config = service._read(state / "supervisor-control.json")
    if (config.get("enabled") is not True
            or config.get("host_id") != identity.get("host_id")):
        raise RuntimeError("independent updater identity is not accepted")
    watch = root / "watch.lock"
    fd = os.open(watch, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    with ExitStack() as stack:
        stack.callback(os.close, fd)
        meta = os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
            raise RuntimeError("untrusted independent updater watcher lease")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cache = service._mailbox(home, config)
        origin = service._run([_GIT, "-C", str(cache), "remote", "get-url", "origin"])
        repaired = rebuild_blocked_cache(cache, origin, service._run)
    return {"status": "cache_rebuilt" if repaired else "no_blocked_cache", "task_replay": False}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", type=Path, required=True)
    args = parser.parse_args()
    import json
    print(json.dumps(repair_once(args.home), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
