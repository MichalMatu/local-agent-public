#!/usr/bin/env python3
"""Bounded, opt-in OpenVisio CLI access for exact Local Agent repositories.

No implicit init, MCP transport, watchers, telemetry, HTTP, viewer, or hooks.
The selected Git checkout is never a cache/output destination.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def fail(message: str) -> None:
    raise SystemExit(f"la-openvisio: {message}")


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True, text=True, timeout=15, check=False,
    )
    if result.returncode:
        fail("Git inspection failed; select an existing repository")
    return result.stdout.strip()


def selected_repo(raw: str) -> Path:
    input_path = Path(raw)
    if not input_path.is_absolute():
        fail("repository path must be absolute")
    root = input_path.resolve(strict=True)
    if not root.is_dir() or root == Path(root.anchor) or root == Path.home().resolve():
        fail("unsafe or missing repository root")
    canonical_git_root = Path(git(root, "rev-parse", "--show-toplevel")).resolve()
    if canonical_git_root != root:
        fail("select the exact Git repository root, not a parent/subdirectory")
    return root


def cache_dir(root: Path) -> Path:
    configured = os.environ.get("OPENVISIO_CACHE_ROOT")
    if configured:
        base = Path(configured)
        if not base.is_absolute():
            fail("cache root must be absolute")
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Application Support/local-agent/openvisio"
    else:
        base = Path.home() / ".cache/local-agent/openvisio"
    base = base.resolve(strict=False)
    if base == root or root in base.parents:
        fail("cache root cannot be inside the repository")
    return base / hashlib.sha256(os.fsencode(root)).hexdigest()[:24]


def cli() -> str:
    requested = os.environ.get("OPENVISIO_CLI", "").strip()
    if requested:
        candidate = Path(requested)
        if not candidate.is_absolute() or not candidate.is_file() or not os.access(candidate, os.X_OK):
            fail("OPENVISIO_CLI must be an executable absolute file")
        return str(candidate)
    path = shutil.which("openvisio")
    if path is None:
        fail("OpenVisio is not installed on this host")
    return path


def require_clean(root: Path) -> str:
    sha = git(root, "rev-parse", "HEAD")
    if git(root, "status", "--porcelain", "--untracked-files=all"):
        fail("checkout is dirty; no source freshness claim possible")
    return sha


def run_command(arguments: list[str], root: Path, seconds: int) -> subprocess.CompletedProcess[str]:
    try:
        completed = subprocess.run(
            [cli(), *arguments], cwd=root, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=seconds, check=False,
            env=os.environ.copy(),
        )
    except subprocess.TimeoutExpired:
        fail(f"OpenVisio timed out after {seconds} seconds")
    if completed.returncode:
        print(completed.stderr[-1800:], file=sys.stderr)
        fail(f"OpenVisio returned exit code {completed.returncode}")
    return completed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["status", "skeleton", "export"])
    parser.add_argument("repo", help="absolute, exact Git repository root")
    parser.add_argument("query", nargs="?", help="task description for skeleton")
    args = parser.parse_args()
    root = selected_repo(args.repo)
    if args.action != "skeleton" and args.query:
        fail("unexpected query argument")
    cache = cache_dir(root)
    manifest = cache / "source.json"
    graph = cache / "graph.json"

    if args.action == "status":
        head = git(root, "rev-parse", "HEAD")
        dirty = bool(git(root, "status", "--porcelain", "--untracked-files=all"))
        try:
            indexed = json.loads(manifest.read_text()).get("source_sha", "")
        except (FileNotFoundError, ValueError, OSError):
            indexed = ""
        freshness = (
            "MISSING" if not indexed or not graph.is_file()
            else "DIRTY_UNVERIFIED" if dirty else
            "FRESH" if indexed == head else "STALE"
        )
        print(f"REPO={root}\nGRAPH={graph}\nHEAD={head}\nFRESHNESS={freshness}")
        return

    head = require_clean(root)
    if args.action == "skeleton":
        if not args.query:
            fail("skeleton requires an explicit task description")
        output = run_command(
            ["skeleton", str(root), "--budget=1200", "--task=" + args.query],
            root, 180,
        )
        print(output.stdout[:10000], end="" if output.stdout.endswith("\n") else "\n")
        print(f"OPENVISIO_SKELETON=PASS\nSOURCE_SHA={head}\nOUTPUT_BYTES={len(output.stdout.encode())}")
    else:
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".graph-", suffix=".json", dir=cache)
        os.close(fd)
        try:
            output = run_command(["export", str(root), "--out=" + tmp], root, 300)
            if not Path(tmp).is_file() or not Path(tmp).stat().st_size:
                fail("OpenVisio did not create a graph")
            if require_clean(root) != head:
                fail("selected checkout changed during index")
            os.replace(tmp, graph)
            manifest.write_text(json.dumps({"source_sha": head}) + "\n")
            print(f"OPENVISIO_EXPORT=PASS\nSOURCE_SHA={head}\nGRAPH={graph}\nBYTES={graph.stat().st_size}")
            if output.stderr:
                print("OPENVISIO_SUMMARY=" + output.stderr[-350:].replace("\n", " | "))
        finally:
            Path(tmp).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
