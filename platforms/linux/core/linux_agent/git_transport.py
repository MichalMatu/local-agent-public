"""Git v1 host task/result transport; the dedicated control clone is disposable."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path
import subprocess
from typing import Any, Iterator

from linux_agent.foundation.process import atomic_write_text

BRANCH = "agent-control"
TASK_ID_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
)


def valid_task_id(value: str) -> bool:
    """Git inbox names must be safe for immutable claims, spools and results."""
    return (isinstance(value, str) and 1 <= len(value) <= 200
            and all(char in TASK_ID_CHARS for char in value))


class GitError(RuntimeError):
    pass


def _strict_object(raw: bytes) -> dict[str, Any]:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate completion field")
            result[key] = value
        return result
    value = json.loads(raw, object_pairs_hook=pairs)
    if not isinstance(value, dict):
        raise ValueError("invalid completion object")
    return value


class GitTransport:
    def __init__(self, config: dict[str, Any], state: Path):
        self.config = config
        self.state = state
        self.checkout = state / "transport" / "agent-control"
        self.marker = state / "transport" / "OWNED_BY_LINUX_AGENT.json"
        self.host = config["host_id"]
        self.installation = config["installation_id"]
        self.prefix = f".agent/hosts/{self.host}/supervisor/{self.installation}"
        self.remote = config["repository"]

    def git(self, *args: str, cwd: Path | None = None, timeout: int = 30) -> str:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        if self.config.get("ssh_command"):
            env["GIT_SSH_COMMAND"] = self.config["ssh_command"]
        cmd = ["git", *(["-C", str(cwd)] if cwd else []), *args]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, env=env,
                                    timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GitError(f"Git operation failed or timed out: {args[0]}") from exc
        if result.returncode:
            # Never include arbitrary remote stderr (could contain secrets or task paths).
            raise GitError(f"Git {args[0]} failed with exit {result.returncode}")
        return result.stdout

    def initialize(self) -> None:
        if not self.checkout.exists():
            if self.marker.exists():
                raise GitError("control marker present but checkout missing; inspect manually")
            self.checkout.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.git("clone", "--branch", BRANCH, "--single-branch", self.remote,
                     str(self.checkout), cwd=self.checkout.parent, timeout=90)
            atomic_write_text(self.marker, json.dumps(
                {"version": 1, "repository": self.remote, "branch": BRANCH,
                 "checkout": str(self.checkout.resolve())}) + "\n")
        if not self.checkout.is_dir() or self.checkout.is_symlink() or not (self.checkout / ".git").is_dir():
            raise GitError("invalid control checkout")
        if not self.marker.is_file() or self.marker.is_symlink():
            raise GitError("unowned control checkout; refusing to reset or reuse")
        try:
            marker = json.loads(self.marker.read_text())
        except (OSError, ValueError) as exc:
            raise GitError("corrupt control marker") from exc
        if marker != {"version": 1, "repository": self.remote, "branch": BRANCH,
                       "checkout": str(self.checkout.resolve())}:
            raise GitError("control origin/identity marker mismatch")
        if self.git("remote", "get-url", "origin", cwd=self.checkout).strip() != self.remote:
            raise GitError("control origin mismatch")

    def _reject_truncated_objects(self) -> None:
        # Interrupted fetches can leave zero-byte loose objects and temporary
        # packs. Do not launch another fetch/pack over a known-bad clone: the
        # independent operator tool retains the old evidence and replaces it.
        root = self.checkout / ".git" / "objects"
        hex_chars = frozenset("0123456789abcdef")
        try:
            if not stat.S_ISDIR(root.lstat().st_mode):
                raise GitError("unsafe local Git object directory")
            with os.scandir(root) as prefixes:
                for prefix in prefixes:
                    if len(prefix.name) != 2 or not all(ch in hex_chars for ch in prefix.name):
                        continue
                    if not prefix.is_dir(follow_symlinks=False):
                        raise GitError("unsafe local Git object directory")
                    with os.scandir(prefix.path) as entries:
                        for entry in entries:
                            if len(entry.name) not in (38, 62) or not all(
                                    ch in hex_chars for ch in entry.name):
                                continue
                            # One non-following stat per candidate, instead of
                            # separate symlink, regular-file and size probes.
                            info = entry.stat(follow_symlinks=False)
                            if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
                                raise GitError(
                                    "corrupt local Git object; independent operator repair required")
        except OSError as exc:
            raise GitError("cannot safely inspect local Git objects") from exc

    def refresh(self) -> None:
        self.initialize()
        self._reject_truncated_objects()
        # The selected remote branch may be rewritten by an authorized
        # publisher. Refresh ONLY the disposable local remote-tracking ref;
        # never force-push or discard independent durable claims/results.
        # The owner-private marker and exact origin have been verified first.
        self.git("fetch", "--no-tags", "origin", "+refs/heads/" + BRANCH +
                 ":refs/remotes/origin/" + BRANCH, cwd=self.checkout, timeout=90)

    def _blob(self, path: str) -> bytes | None:
        mode = self.git("ls-tree", "origin/" + BRANCH, "--", path, cwd=self.checkout)
        if not mode.strip():
            return None
        if not mode.startswith("100644 blob ") or "\n" in mode.strip("\n"):
            raise GitError("unsafe or ambiguous transport blob mode")
        # Blob size is bounded before content enters JSON decoder.
        objid = mode.split()[2]
        size = int(self.git("cat-file", "-s", objid, cwd=self.checkout).strip())
        if size > 4 * 1024 * 1024:
            raise GitError("oversized Git task/result blob")
        try:
            r = subprocess.run(["git", "-C", str(self.checkout), "cat-file", "blob", objid],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               check=True, timeout=20)
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            raise GitError("cannot read transport blob") from exc
        return r.stdout

    def pending_task(self, task_id: str) -> bytes | None:
        """Read only the selected task, rejecting already published results."""
        if not valid_task_id(task_id):
            raise GitError("unsafe task id")
        if self._blob(f"{self.prefix}/task-results/{task_id}.json") is not None:
            return None
        return self._blob(f"{self.prefix}/tasks/{task_id}.json")

    def task_candidates(self, *, skip_ids: set[str] | None = None) -> Iterator[tuple[str, bytes]]:
        """Read eligible payloads lazily in the existing deterministic task order."""
        root = self.prefix + "/tasks/"
        names = self.git("ls-tree", "-r", "--name-only", "origin/" + BRANCH,
                         "--", root, cwd=self.checkout)
        for name in sorted(names.splitlines()):
            if not name.startswith(root) or not name.endswith(".json"):
                continue
            task_id = name[len(root):-5]
            if not valid_task_id(task_id):
                continue
            # Claimed tasks have durable local authority; they can never be
            # re-executed, even after remote Git history rewrite.
            if skip_ids is not None and task_id in skip_ids:
                continue
            raw = self.pending_task(task_id)
            if raw is not None:
                yield task_id, raw

    def remote_result_objects(self) -> dict[str, tuple[str, str, str]]:
        """One Git tree read for all prior result identities, no per-result forks.

        Snapshot is already refreshed by the caller. Only exact installation
        result paths are selected; callers still verify each durable spool
        against its pre-effect claim. A mismatched object refuses publication.
        """
        root = f"{self.prefix}/task-results/"
        listing = self.git("ls-tree", "-r", "-z", "origin/" + BRANCH,
                           "--", root, cwd=self.checkout)
        objects: dict[str, tuple[str, str, str]] = {}
        for record in listing.split("\0"):
            if not record:
                continue
            left, separator, name = record.partition("\t")
            parts = left.split()
            if not separator or len(parts) != 3:
                raise GitError("invalid remote result tree record")
            if not name.startswith(root) or not name.endswith(".json"):
                continue
            task_id = name[len(root):-5]
            if not valid_task_id(task_id):
                continue
            if task_id in objects:
                raise GitError("duplicate remote result identity")
            mode, kind, oid = parts
            objects[task_id] = mode, kind, oid
        return objects

    @staticmethod
    def git_blob_oid(data: bytes, remote_oid: str) -> str:
        """Compare exact Git blob identity without spawning Git for each spool.

        Git repositories can use SHA-1 or SHA-256 object storage; the remote
        object ID's length selects the repository's object format.
        """
        if len(remote_oid) == 40:
            digest = hashlib.sha1()
        elif len(remote_oid) == 64:
            digest = hashlib.sha256()
        else:
            raise GitError("invalid remote result object id")
        digest.update(b"blob " + str(len(data)).encode("ascii") + b"\0" + data)
        return digest.hexdigest()

    def matching_completion_oid(self, task_id: str, data: bytes, existing: bytes) -> str:
        """Verify exact full bytes or an exact v2 retirement of those bytes.

        A compact record is not permission to replace or republish the old
        payload. It must bind the same host, task, terminal status and blob.
        """
        if existing == data:
            return self.git_blob_oid(data, "0" * 40)
        try:
            if len(existing) > 4096:
                raise ValueError("oversized compact completion")
            compact = _strict_object(existing)
            full = _strict_object(data)
            fields = ("id", "status", "target_host_id", "target_installation_id", "task_digest")
            oid = compact.get("result_oid")
            if (set(compact) != {*fields, "version", "result_oid"}
                    or type(compact["version"]) is not int or compact["version"] != 2
                    or full.get("version") != 1
                    or compact["id"] != task_id
                    or compact["status"] not in ("done", "failed")
                    or compact["target_host_id"] != self.host
                    or compact["target_installation_id"] != self.installation
                    or not isinstance(compact["task_digest"], str)
                    or not re.fullmatch("[0-9a-f]{64}", compact["task_digest"])
                    or any(compact[key] != full.get(key) for key in fields)
                    or not isinstance(oid, str)
                    or not re.fullmatch("(?:[0-9a-f]{40}|[0-9a-f]{64})", oid)
                    or self.git_blob_oid(data, oid) != oid):
                raise ValueError("compact completion does not match durable result")
            return oid
        except (ValueError, UnicodeError, TypeError) as exc:
            raise GitError("immutable remote result conflict") from exc

    def remote_result(self, task_id: str) -> bytes | None:
        """Read a result from the already refreshed remote-tracking tree."""
        if not valid_task_id(task_id):
            raise GitError("unsafe result id")
        return self._blob(f"{self.prefix}/task-results/{task_id}.json")

    def publish(self, task_id: str, data: bytes) -> None:
        path = f"{self.prefix}/task-results/{task_id}.json"
        if not valid_task_id(task_id):
            raise GitError("unsafe result id")
        for _attempt in range(4):
            self.refresh()
            existing = self._blob(path)
            if existing is not None:
                self.matching_completion_oid(task_id, data, existing)
                return
            # Safe to reset: clone is marked dedicated disposable Linux Agent transport,
            # and durable result is stored outside it before this method is called.
            self.git("reset", "--hard", "origin/" + BRANCH, cwd=self.checkout)
            dest = self.checkout / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(dest, data.decode("utf-8"))
            self.git("add", "--", path, cwd=self.checkout)
            self.git("-c", "user.name=Debian Linux Agent", "-c",
                     "user.email=linux-agent@local.invalid",
                     "commit", "-m", "linux-agent: publish " + task_id,
                     cwd=self.checkout)
            try:
                self.git("push", "origin", "HEAD:refs/heads/" + BRANCH,
                         cwd=self.checkout, timeout=90)
            except GitError:
                # An ambiguous push must be resolved by reading origin on retry.
                continue
            self.refresh()
            confirmed = self._blob(path)
            if confirmed is not None:
                self.matching_completion_oid(task_id, data, confirmed)
                return
        raise GitError("result publication unconfirmed; durable spool retained")
