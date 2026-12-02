"""Preserve orphaned control-mailbox files before a guarded rebase recovery.

This module is only called from the managed control checkout while its
repository lease is held. It never touches an owner's source checkout.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path

from local_agent.foundation.process import fsync_directory

_MAX_FILES = 128
_MAX_BYTES_PER_FILE = 2 * 1024 * 1024
_FLAT_RUNTIME_FILE = re.compile(
    r"\.agent/(?:tasks|results|runs|status)/[A-Za-z0-9._-]{1,200}\.json\Z"
)
# Only byte-identical foreign host tasks/results verified against the remote may use this path.
_HOST_PUBLISHED_ENTRY_FILE = re.compile(
    r"\.agent/hosts/[a-z][a-z0-9-]{2,63}/supervisor/"
    r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}/"
    r"(?:task-results|tasks)/[A-Za-z0-9._-]{1,120}\.json\Z"
)


def _private_directory(directory: Path, root: Path) -> None:
    """Create only private, ordinary directory components; reject links."""
    if directory == root:
        if (root.is_symlink() or not root.is_dir()
                or root.stat().st_uid != os.getuid()):
            raise RuntimeError("unsafe managed control Git directory")
        return
    _private_directory(directory.parent, root)
    if directory.exists() or directory.is_symlink():
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or (
            hasattr(os, "getuid") and info.st_uid != os.getuid()
        ):
            raise RuntimeError("unsafe control recovery archive directory")
        if info.st_mode & 0o077:
            raise RuntimeError("control recovery archive has unsafe permissions")
        return
    directory.mkdir(mode=0o700)
    fsync_directory(directory.parent)


def _source_file(control: Path, relative: str) -> Path:
    source = control / relative
    directory = source.parent
    while directory != control:
        if (directory.is_symlink() or not directory.is_dir()
                or directory.stat().st_uid != os.getuid()):
            raise RuntimeError("unsafe untracked control recovery directory")
        directory = directory.parent
    if control.is_symlink() or not control.is_dir():
        raise RuntimeError("unsafe untracked control recovery directory")
    return source


def preserve_orphan_control_files(
    control: Path,
    tip: str,
    untracked: tuple[str, ...],
    *,
    verified_host_publications: frozenset[str] = frozenset(),
) -> int:
    """Archive and detach untracked generated JSON without dropping their bytes.

    On partial interruption an identical archive is reusable. Any unrecognized
    path, symlink, altered archive, oversized file or unsafe directory fails
    closed before deleting that path. The caller owns the managed checkout
    lease, has validated its rebase metadata and has saved the local Git tip.

    Foreign host tasks and results are excluded by default. The only caller
    supplying verified_host_publications first compares exact local and index
    bytes with a fresh remote Git blob, under the same checkout lease.
    """
    if re.fullmatch(r"[a-f0-9]{40}", tip) is None:
        raise RuntimeError("invalid control recovery tip")
    if len(untracked) > _MAX_FILES:
        raise RuntimeError("too many untracked control recovery files")
    if not untracked:
        return 0

    gitdir = control / ".git"
    base = gitdir / "local-agent-recovery" / "orphan-files" / tip
    # Preflight the entire batch before starting, including any existing
    # archives left by an interrupted earlier attempt.
    pending: list[tuple[Path, Path, bytes, str]] = []
    for relative in untracked:
        permitted_publication = (
            relative in verified_host_publications
            and _HOST_PUBLISHED_ENTRY_FILE.fullmatch(relative) is not None
        )
        if not _FLAT_RUNTIME_FILE.fullmatch(relative) and not permitted_publication:
            raise RuntimeError(f"unrecognized untracked control recovery file: {relative}")
        source = _source_file(control, relative)
        if source.is_symlink() or not source.is_file():
            raise RuntimeError("unsafe untracked control recovery file")
        info = source.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES_PER_FILE:
            raise RuntimeError("untracked control recovery file exceeds safe bounds")
        data = source.read_bytes()
        if len(data) != info.st_size:
            raise RuntimeError("untracked control recovery file changed during read")
        digest = hashlib.sha256(data).hexdigest()
        dest = base / relative
        _private_directory(dest.parent, gitdir)
        if dest.exists() or dest.is_symlink():
            if (dest.is_symlink() or not dest.is_file()
                    or dest.stat().st_uid != os.getuid()
                    or dest.stat().st_mode & 0o077
                    or dest.stat().st_size != len(data)
                    or dest.read_bytes() != data):
                raise RuntimeError("existing control recovery archive differs")
        pending.append((source, dest, data, digest))

    for source, dest, data, digest in pending:
        _private_directory(dest.parent, gitdir)
        if not dest.exists():
            # Publish a complete fsynced archive atomically. If the process
            # dies during the write, an unused staging file cannot poison
            # the verified final archive or the next self-heal attempt.
            with tempfile.NamedTemporaryFile(
                mode="wb", prefix=".orphan-stage-", dir=dest.parent, delete=False
            ) as stage:
                staged = Path(stage.name)
                try:
                    os.chmod(stage.name, 0o600)
                    stage.write(data)
                    stage.flush()
                    os.fsync(stage.fileno())
                except BaseException:
                    staged.unlink(missing_ok=True)
                    raise
            try:
                os.link(staged, dest, follow_symlinks=False)
            except FileExistsError:
                pass  # Another copy must still match exactly below.
            finally:
                staged.unlink(missing_ok=True)
        if hashlib.sha256(dest.read_bytes()).hexdigest() != digest:
            raise RuntimeError("control recovery archive verification failed")
        # The directory entry must survive a crash before the original is
        # removed. fsync of the staging file alone does not guarantee that.
        fsync_directory(dest.parent)
        # Revalidate the source before detaching. Do not alter any Git-tracked
        # file; only paths verified untracked at admission reach this function.
        if source.is_symlink() or hashlib.sha256(source.read_bytes()).hexdigest() != digest:
            raise RuntimeError("control recovery source changed during archival")
        source.unlink()
        fsync_directory(source.parent)

    return len(pending)
