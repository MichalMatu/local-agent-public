"""Bounded recovery for already-published foreign host entries in a shared Git mailbox.

This module is invoked under the host control checkout lease. It verifies a
fresh remote immutable Git blob and archives exact local bytes before detach.
Unknown or unpublished artifacts remain fail-closed.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path
from typing import Any

from local_agent.foundation.control_rebase_salvage import preserve_orphan_control_files

_FOREIGN_HOST_PUBLICATION_RE = re.compile(
    r"\.agent/hosts/[a-z][a-z0-9-]{2,63}/supervisor/"
    r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}/"
    r"(?:task-results|tasks)/[A-Za-z0-9._-]{1,120}\.json\Z"
)


def recover_published_foreign_host_results(
    core_module: Any, *, tasks_dir: str = ".agent/tasks",
    entries: tuple[tuple[str, str], ...] | None = None,
) -> int:
    """Unblock host control only for already-published identical host entries.

    Independent installations and legacy project workers may share a Git
    control branch, but one worker must never discard another host's
    unpublished data. An interrupted publisher can leave an untracked
    task, result or staged addition in a shared checkout.
    A fresh fetch, exact Git blob comparison and private durable archive are
    all required before detaching that local copy. Other paths fail closed.
    """
    from local_agent.foundation import storage

    # Legacy project and host-service workers may share this control Git clone.
    # Detach only remote-identical foreign host tasks/results, after private archival.
    if (tasks_dir != ".agent/tasks"
            and storage._HOST_SUPERVISOR_TASKS_RE.fullmatch(tasks_dir) is None):
        return 0
    if entries is None:
        entries = storage._control_status_entries(core_module)
    generated, _ = storage._recoverable_control_paths(tasks_dir)
    own_namespace = (
        "" if tasks_dir == ".agent/tasks"
        else tasks_dir.removesuffix("/tasks") + "/"
    )
    foreign = tuple(
        path for code, path in entries
        if code in {"??", "A "}
        and _FOREIGN_HOST_PUBLICATION_RE.fullmatch(path) is not None
        and not storage._recoverable_control_path(path, generated)
        and not (own_namespace and path.startswith(own_namespace))
    )
    if len(foreign) > 128:
        raise RuntimeError("too many foreign control entry collisions")
    unexpected = tuple(
        path for code, path in entries
        if path not in foreign
        and not storage._recoverable_control_path(path, generated)
        and not storage._recoverable_untracked_control_noise(code, path)
    )
    if unexpected:
        raise RuntimeError(
            "control checkout has unexpected local changes: " + ", ".join(unexpected)
        )
    if not foreign:
        return 0

    branch = core_module.CONTROL_BRANCH
    remote_ref = f"refs/remotes/origin/{branch}"
    fetched = storage.run_git_with_network_retry(
        core_module,
        ["git", "fetch", "--depth", str(storage.CONTROL_HISTORY_DEPTH), "--no-tags",
         "origin", f"+refs/heads/{branch}:{remote_ref}"],
        core_module.CONTROL,
        circuit_breaker=storage.control_network_circuit(core_module.CONTROL),
    )
    if fetched["exit_code"] != 0:
        raise RuntimeError(storage.git_failure_diagnostic(fetched))
    head = core_module.process(
        ["git", "rev-parse", "--verify", remote_ref],
        core_module.CONTROL, timeout=30, log_commands=False,
    )
    remote_sha = str(head.get("output", "")).strip()
    if head["exit_code"] != 0 or re.fullmatch(r"[a-f0-9]{40}", remote_sha) is None:
        raise RuntimeError("cannot prove fresh remote control commit")

    control = Path(core_module.CONTROL)
    for relative in foreign:
        source = control / relative
        directory = source.parent
        while directory != control:
            if (directory.is_symlink() or not directory.is_dir()
                    or directory.stat().st_uid != os.getuid()):
                raise RuntimeError("foreign control entry has unsafe parent")
            directory = directory.parent
        if source.is_symlink() or not source.is_file():
            raise RuntimeError("foreign control entry is not a regular file")
        details = source.lstat()
        if (not stat.S_ISREG(details.st_mode)
                or details.st_uid != os.getuid()
                or details.st_size > 2 * 1024 * 1024):
            raise RuntimeError("foreign control entry fails local file bounds")
        data = source.read_bytes()
        if len(data) != details.st_size:
            raise RuntimeError("foreign control entry changed during verification")
        listing = core_module.process(
            ["git", "ls-tree", "--full-tree", remote_sha, "--", relative],
            control, timeout=30, log_commands=False,
        )
        expected = re.fullmatch(
            r"100644 blob ([a-f0-9]{40})\t" + re.escape(relative) + r"\n?",
            str(listing.get("output", "")),
        )
        if listing["exit_code"] != 0 or expected is None:
            raise RuntimeError("foreign control entry absent from verified remote")
        blob = b"blob " + str(len(data)).encode("ascii") + b"\0" + data
        if hashlib.sha1(blob).hexdigest() != expected.group(1):
            raise RuntimeError("foreign control entry differs from remote Git blob")

        # An already-published result can be left as an indexed addition by an
        # interrupted publisher. Verify both the index and the worktree, not
        # only the latter, before changing any staged state.
        if ("A ", relative) in entries:
            index = core_module.process(
                ["git", "ls-files", "--stage", "--", relative],
                control, timeout=30, log_commands=False,
            )
            indexed = re.fullmatch(
                r"100644 ([a-f0-9]{40}) 0\t" + re.escape(relative) + r"\n?",
                str(index.get("output", "")),
            )
            if (index["exit_code"] != 0 or indexed is None
                    or indexed.group(1) != expected.group(1)):
                raise RuntimeError("foreign control entry index differs from remote Git blob")

    if storage._control_status_entries(core_module) != entries:
        raise RuntimeError("foreign entry checkout changed during verification")

    # First remove only verified indexed additions. A crash here leaves
    # ordinary untracked files, which the next turn verifies and archives;
    # never unlink a still-indexed result or clean unrelated Git state.
    staged = tuple(path for code, path in entries if code == "A " and path in foreign)
    if staged:
        restored = core_module.process(
            ["git", "restore", "--source=HEAD", "--staged", "--", *staged],
            control, timeout=30, log_commands=False,
        )
        if restored["exit_code"] != 0:
            raise RuntimeError(storage.git_failure_diagnostic(restored))
        expected_status = tuple(
            ("??" if code == "A " and path in staged else code, path)
            for code, path in entries
        )
        # Git porcelain groups staged and untracked entries differently.
        # Unstaging moves A entries into ?? and can reorder the same paths.
        # Compare the complete multiset: no path/status change may be lost.
        if sorted(storage._control_status_entries(core_module)) != sorted(expected_status):
            raise RuntimeError("foreign control entry index changed unexpectedly")
    archived = preserve_orphan_control_files(
        control, remote_sha, foreign, verified_host_publications=frozenset(foreign),
    )
    logger = getattr(core_module, "log", None)
    if callable(logger):
        logger(
            f"archived {archived} already-published foreign host entry/entries "
            "after exact remote blob verification"
        )
    return archived
