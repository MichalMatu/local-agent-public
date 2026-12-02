"""Out-of-band, fail-closed replacement of a damaged Linux Agent Git transport.

This is an operator-only tool, never invoked by the running agent or a Git
task. The corrupt clone and immutable claims/results are never deleted.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from typing import Iterator

BRANCH = "agent-control"
WORKSPACE_NAME = "transport-repair-v2"
SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,200}\.json$")


class RepairRefused(RuntimeError):
    """A precondition failed; preserve all on-disk evidence."""


def _private_directory(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        raise RepairRefused("missing or linked private directory")
    info = path.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise RepairRefused("private directory ownership/mode mismatch")


def _write_json(path: Path, data: dict) -> None:
    if path.exists() or path.is_symlink():
        raise RepairRefused("immutable repair journal already exists")
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(data, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)
    _sync_directory(path.parent)


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _ledger_digest(root: Path, kind: str) -> dict:
    folder = root / kind
    _private_directory(folder)
    digest = hashlib.sha256()
    count = 0
    for path in sorted(folder.iterdir()):
        if not SAFE_NAME.fullmatch(path.name) or path.is_symlink() or not path.is_file():
            raise RepairRefused("unexpected or unsafe durable ledger entry")
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_size > 4194304:
            raise RepairRefused("unsafe durable ledger file")
        content = path.read_bytes()
        digest.update(path.name.encode("ascii") + b"\x00")
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
        count += 1
    return {"count": count, "sha256": digest.hexdigest()}


def _ledger(root: Path) -> dict:
    return {kind: _ledger_digest(root, kind) for kind in ("claims", "results")}


def _git(config: dict, args: list[str], *, timeout: int = 120) -> str:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    if config.get("ssh_command"):
        env["GIT_SSH_COMMAND"] = config["ssh_command"]
    try:
        result = subprocess.run(["git", *args], capture_output=True, text=True,
                                timeout=timeout, env=env, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RepairRefused("Git operation unavailable or timed out") from exc
    if result.returncode:
        raise RepairRefused("Git operation failed: " + args[0])
    return result.stdout.strip()


def _check_clone(config: dict, folder: Path) -> str:
    if folder.is_symlink() or not (folder / ".git").is_dir():
        raise RepairRefused("candidate Git checkout missing or linked")
    if _git(config, ["-C", str(folder), "remote", "get-url", "origin"]) != config["repository"]:
        raise RepairRefused("candidate origin changed")
    if _git(config, ["-C", str(folder), "symbolic-ref", "--short", "HEAD"]) != BRANCH:
        raise RepairRefused("candidate branch changed")
    head = _git(config, ["-C", str(folder), "rev-parse", "--verify", "HEAD^{commit}"])
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise RepairRefused("candidate HEAD invalid")
    if _git(config, ["-C", str(folder), "status", "--porcelain=v1"]):
        raise RepairRefused("candidate checkout is dirty")
    _git(config, ["-C", str(folder), "fsck", "--no-reflogs", "--connectivity-only"])
    zero = [p for p in (folder / ".git" / "objects").glob("[0-9a-f][0-9a-f]/*")
            if p.is_file() and p.stat().st_size == 0]
    if zero:
        raise RepairRefused("candidate contains empty loose objects")
    return head


def _context(config_path: Path, root: Path, host: str, installation: str) -> tuple[dict, Path, Path]:
    if os.getuid() == 0:
        raise RepairRefused("repair must run as unprivileged installation owner")
    _private_directory(root)
    if config_path.is_symlink() or not config_path.is_file():
        raise RepairRefused("unsafe or absent config")
    config = json.loads(config_path.read_text())
    if (config.get("host_id") != host or config.get("installation_id") != installation
            or config.get("branch") != BRANCH or not config.get("repository")):
        raise RepairRefused("installation identity or branch mismatch")
    transport = root / "transport"
    if transport.is_symlink() or not transport.is_dir() or transport.stat().st_uid != os.getuid():
        raise RepairRefused("unowned transport root")
    live = transport / BRANCH
    if live.is_symlink() or not (live / ".git").is_dir() or live.stat().st_uid != os.getuid():
        raise RepairRefused("unowned or absent live checkout")
    marker = transport / "OWNED_BY_LINUX_AGENT.json"
    if marker.is_symlink() or not marker.is_file():
        raise RepairRefused("missing or linked transport ownership marker")
    expected = {"version": 1, "repository": config["repository"], "branch": BRANCH,
                "checkout": str(live.resolve())}
    if json.loads(marker.read_text()) != expected:
        raise RepairRefused("transport ownership marker/identity mismatch")
    if _git(config, ["-C", str(live), "remote", "get-url", "origin"]) != config["repository"]:
        raise RepairRefused("installed transport origin mismatch")
    return config, live, root / WORKSPACE_NAME


def _journal(work: Path) -> dict:
    _private_directory(work)
    path = work / "journal.json"
    if path.is_symlink() or not path.is_file():
        raise RepairRefused("immutable repair journal absent or linked")
    data = json.loads(path.read_text())
    if data.get("version") != 1 or data.get("phase") not in ("prepared", "activating", "switched"):
        raise RepairRefused("unrecognized repair transaction")
    return data


def _replace_journal(work: Path, old: dict, updated: dict) -> None:
    path = work / "journal.json"
    if json.loads(path.read_text()) != old:
        raise RepairRefused("concurrent repair journal change")
    tmp = work / "journal-next.json"
    _write_json(tmp, updated)
    os.replace(tmp, path)
    _sync_directory(work)


def prepare(config_path: Path, root: Path, host: str, installation: str) -> dict:
    config, live, work = _context(config_path, root, host, installation)
    if work.exists() or work.is_symlink():
        raise RepairRefused("prior repair transaction exists; inspect, never overwrite")
    before = _ledger(root)
    if not before["claims"]["count"] or before["claims"]["count"] != before["results"]["count"]:
        raise RepairRefused("durable claims/results incomplete")
    work.mkdir(mode=0o700)
    for kind in ("claims", "results"):
        backup = work / kind
        backup.mkdir(mode=0o700)
        for source in sorted((root / kind).iterdir()):
            shutil.copyfile(source, backup / source.name, follow_symlinks=False)
            (backup / source.name).chmod(0o600)
        _sync_directory(backup)
    if {kind: _ledger_digest(work, kind) for kind in before} != before:
        raise RepairRefused("durable ledger copy differs; preserve staging")
    candidate = work / "candidate"
    _git(config, ["clone", "--no-tags", "--single-branch", "--branch", BRANCH,
                  config["repository"], str(candidate)], timeout=180)
    candidate.chmod(0o700)
    head = _check_clone(config, candidate)
    if _ledger(root) != before:
        raise RepairRefused("durable ledger changed during preparation")
    receipt = {"version": 1, "phase": "prepared", "host_id": host,
               "installation_id": installation, "origin": config["repository"],
               "head": head, "ledger": before}
    _write_json(work / "journal.json", receipt)
    return {"phase": "prepared", "head": head, "ledger": before}


def _service_stopped() -> bool:
    try:
        p = subprocess.run(["systemctl", "--user", "show", "local-agent-linux.service",
                            "-p", "ActiveState", "-p", "MainPID"],
                           capture_output=True, text=True, timeout=12)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return p.returncode == 0 and set(p.stdout.splitlines()) == {"ActiveState=inactive", "MainPID=0"}


@contextmanager
def _agent_fence(root: Path) -> Iterator[None]:
    lock = root / "agent.lock"
    if lock.is_symlink() or not lock.is_file():
        raise RepairRefused("agent daemon lock missing or unsafe")
    fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        item = os.fstat(fd)
        if (not stat.S_ISREG(item.st_mode) or item.st_uid != os.getuid()
                or item.st_nlink != 1 or item.st_mode & 0o022):
            raise RepairRefused("agent daemon lock metadata unsafe")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RepairRefused("agent lease still active") from exc
        yield
    finally:
        os.close(fd)


def activate(config_path: Path, root: Path, host: str, installation: str) -> dict:
    config, live, work = _context(config_path, root, host, installation)
    before = _journal(work)
    if before["phase"] != "prepared" or before["host_id"] != host or before["installation_id"] != installation:
        raise RepairRefused("repair not prepared for this installation")
    with _agent_fence(root):
        if not _service_stopped():
            raise RepairRefused("stop service from independent operator console first")
        if _ledger(root) != before["ledger"]:
            raise RepairRefused("durable ledger changed; reprepare with new transaction")
        if ({kind: _ledger_digest(work, kind) for kind in ("claims", "results")}
                != before["ledger"]):
            raise RepairRefused("immutable backup digest mismatch")
        candidate = work / "candidate"
        if _check_clone(config, candidate) != before["head"]:
            raise RepairRefused("candidate revision changed")
        old = work / "damaged-checkout-preserved"
        if old.exists() or old.is_symlink():
            raise RepairRefused("old checkout backup path already exists")
        transitioning = dict(before, phase="activating")
        _replace_journal(work, before, transitioning)
        live.rename(old)
        _sync_directory(live.parent)
        try:
            candidate.rename(live)
            _sync_directory(live.parent)
        except BaseException:
            if not live.exists():
                old.rename(live)
                _sync_directory(live.parent)
                _replace_journal(work, transitioning, before)
            raise
        after = dict(before, phase="switched")
        _replace_journal(work, transitioning, after)
        return {"phase": "switched", "head": before["head"], "ledger": before["ledger"]}


def verify(config_path: Path, root: Path, host: str, installation: str) -> dict:
    config, live, work = _context(config_path, root, host, installation)
    receipt = _journal(work)
    if receipt["phase"] != "switched" or receipt["host_id"] != host or receipt["installation_id"] != installation:
        raise RepairRefused("repair has not been activated")
    if not (work / "damaged-checkout-preserved" / ".git").is_dir():
        raise RepairRefused("old corrupt transport not preserved")
    if _ledger(root) != receipt["ledger"]:
        raise RepairRefused("durable ledger changed since cutover")
    head = _check_clone(config, live)
    if head != receipt["head"]:
        raise RepairRefused("candidate commit changed before verification")
    return {"phase": "verified", "head": head, "ledger": receipt["ledger"]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "activate", "verify"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--host-id", required=True)
    parser.add_argument("--installation-id", required=True)
    arguments = parser.parse_args()
    try:
        result = globals()[arguments.action](arguments.config, arguments.state,
                                              arguments.host_id, arguments.installation_id)
    except (RepairRefused, OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, "REPAIR_REFUSED: " + type(exc).__name__ + "\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
