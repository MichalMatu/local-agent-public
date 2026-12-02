"""Regression coverage: Git corruption must block fetch before all task effects."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core"))
from linux_agent.git_transport import GitError, GitTransport


def git(*args: str) -> None:
    subprocess.run(["git", *args], capture_output=True, check=True, timeout=15)


class TransportCorruptionGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bare = self.root / "remote.git"
        self.writer = self.root / "writer"
        git("init", "--bare", str(self.bare))
        git("clone", str(self.bare), str(self.writer))
        git("-C", str(self.writer), "-c", "user.name=Fixture",
            "-c", "user.email=test@example.invalid", "commit", "--allow-empty",
            "-m", "baseline")
        git("-C", str(self.writer), "branch", "-M", "agent-control")
        git("-C", str(self.writer), "push", "origin", "agent-control")
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.transport = GitTransport({
            "host_id": "debian-test",
            "installation_id": "123e4567-e89b-12d3-a456-426614174000",
            "repository": str(self.bare),
        }, self.state)
        self.transport.initialize()

    def assert_no_fetch(self):
        with mock.patch.object(self.transport, "git",
                               wraps=self.transport.git) as calls:
            with self.assertRaises(GitError):
                self.transport.refresh()
        self.assertFalse(any(call.args and call.args[0] == "fetch"
                             for call in calls.call_args_list))

    def test_zero_length_object_stops_fetch_and_preserves_evidence(self):
        damaged = self.transport.checkout / ".git/objects/ab" / ("0" * 38)
        damaged.parent.mkdir(exist_ok=True)
        damaged.write_bytes(b"")
        self.assert_no_fetch()
        self.assertEqual(damaged.stat().st_size, 0)
        damaged.unlink()  # disposable fixture only
        self.transport.refresh()

    def test_linked_loose_object_stops_fetch_without_repairing_it(self):
        damaged = self.transport.checkout / ".git/objects/ac" / ("1" * 38)
        damaged.parent.mkdir(exist_ok=True)
        damaged.symlink_to(self.root / "absent-file")
        self.assert_no_fetch()
        self.assertTrue(damaged.is_symlink())


    def test_object_directory_symlink_is_refused_without_fetch(self):
        prefix = self.transport.checkout / ".git/objects/ad"
        prefix.symlink_to(self.root, target_is_directory=True)
        self.assert_no_fetch()
        self.assertTrue(prefix.is_symlink())

    def test_nonregular_object_never_blocks_on_fifo_or_reads_directory(self):
        prefix = self.transport.checkout / ".git/objects/ae"
        prefix.mkdir(exist_ok=True)
        for kind in ("fifo", "directory"):
            path = prefix / ("2" * 38)
            if kind == "fifo":
                os.mkfifo(path)
            else:
                path.mkdir()
            try:
                self.assert_no_fetch()
            finally:
                if kind == "fifo":
                    path.unlink()
                else:
                    path.rmdir()

    def test_sha256_shape_and_non_object_names(self):
        prefix = self.transport.checkout / ".git/objects/af"
        prefix.mkdir(exist_ok=True)
        (prefix / "tmp_obj_ignore").write_bytes(b"")
        damaged = prefix / ("3" * 62)
        damaged.write_bytes(b"")
        self.assert_no_fetch()
        damaged.unlink()
        self.transport.refresh()

    def test_scan_error_blocks_fetch(self):
        with mock.patch("linux_agent.git_transport.os.scandir", side_effect=PermissionError):
            self.assert_no_fetch()


if __name__ == "__main__":
    unittest.main()
