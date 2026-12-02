"""Bounded, no-follow reads for durable Linux agent state files."""
from __future__ import annotations

import os
import stat
from pathlib import Path


def read_bounded_state_file(path: Path, limit: int, *, label: str) -> bytes:
    """Read a regular state file without following its final symlink or blocking on a FIFO."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ValueError(f"{label}: missing or unsafe file") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{label}: not a regular file")
        if info.st_size > limit:
            raise ValueError(f"{label}: size exceeds limit")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            # A file can grow after fstat; the read itself must remain bounded.
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"{label}: size exceeds limit")
        return data
    except OSError as exc:
        raise ValueError(f"{label}: read failed") from exc
    finally:
        os.close(fd)
