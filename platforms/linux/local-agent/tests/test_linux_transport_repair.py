"""Disposable Git and durable-ledger regression tests for operator-only transport repair."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2] / "core"
sys.path.insert(0, str(ROOT))
from linux_agent import transport_repair as repair  # noqa: E402 - path configured above


def git(*args: str, cwd: Path | None = None) -> str:
    cmd = ["git", *(["-C", str(cwd)] if cwd else []), *args]
    return subprocess.run(cmd, check=True, capture_output=True, text=True,
                          timeout=20).stdout.strip()


class TransportRepairTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.remote = self.base / "remote.git"
        self.writer = self.base / "writer"
        git("init", "--bare", str(self.remote))
        git("clone", str(self.remote), str(self.writer))
        git("config", "user.name", "Test Writer", cwd=self.writer)
        git("config", "user.email", "test@example.invalid", cwd=self.writer)
        (self.writer / "README.md").write_text("reference\n")
        git("add", "README.md", cwd=self.writer)
        git("commit", "-m", "initial", cwd=self.writer)
        git("branch", "-M", "agent-control", cwd=self.writer)
        git("push", "-u", "origin", "agent-control", cwd=self.writer)

        self.state = self.base / "state"
        self.state.mkdir(mode=0o700)
        self.transport = self.state / "transport"
        self.transport.mkdir(mode=0o700)
        self.live = self.transport / "agent-control"
        git("clone", "--branch", "agent-control", str(self.remote), str(self.live))
        self.marker = self.transport / "OWNED_BY_LINUX_AGENT.json"
        self.marker.write_text(json.dumps({
            "version": 1, "repository": str(self.remote),
            "branch": "agent-control", "checkout": str(self.live.resolve()),
        }) + "\n")
        self.marker.chmod(0o600)
        self.config_path = self.base / "config.json"
        self.host = "debian-test"
        self.installation = "123e4567-e89b-12d3-a456-426614174000"
        self.config_path.write_text(json.dumps({
            "host_id": self.host, "installation_id": self.installation,
            "repository": str(self.remote), "branch": "agent-control",
        }))
        self.config_path.chmod(0o600)
        for kind in ("claims", "results"):
            folder = self.state / kind
            folder.mkdir(mode=0o700)
            for i in range(3):
                (folder / f"task-{i}.json").write_text(
                    json.dumps({"id": f"task-{i}", "status": "unknown"}) + "\n")
                (folder / f"task-{i}.json").chmod(0o600)
        (self.state / "agent.lock").write_text("")
        (self.state / "agent.lock").chmod(0o600)

    def call(self, name: str):
        return getattr(repair, name)(self.config_path, self.state,
                                     self.host, self.installation)

    def prepare(self):
        return self.call("prepare")

    def activate(self):
        with mock.patch.object(repair, "_service_stopped", return_value=True):
            return self.call("activate")

    def test_clean_candidate_replaces_corrupt_clone_without_losing_ledgers(self):
        # Simulate the physical failure: a valid Git checkout with an empty
        # object and a broken remote-tracking reference.
        object_path = self.live / ".git/objects/aa/" / ("0" * 38)
        object_path.parent.mkdir()
        object_path.write_bytes(b"")
        before = repair._ledger(self.state)
        prepared = self.prepare()
        self.assertEqual(prepared["phase"], "prepared")
        work = self.state / repair.WORKSPACE_NAME
        self.assertEqual(repair._ledger(work), before)
        self.assertEqual(os.stat(work).st_mode & 0o777, 0o700)
        self.assertTrue(object_path.is_file())
        self.assertEqual(object_path.stat().st_size, 0)
        self.assertEqual(self.activate()["phase"], "switched")
        self.assertEqual(self.call("verify")["phase"], "verified")
        self.assertEqual(repair._ledger(self.state), before)
        damaged = work / "damaged-checkout-preserved"
        self.assertTrue((damaged / ".git/objects/aa/" / ("0" * 38)).exists())
        self.assertFalse((self.live / ".git/objects/aa/" / ("0" * 38)).exists())
        self.assertEqual(os.stat(self.live).st_mode & 0o777, 0o700)
        self.assertEqual(len(list((self.state / "claims").glob("*.json"))), 3)

    def test_refuses_switch_while_service_active(self):
        self.prepare()
        with mock.patch.object(repair, "_service_stopped", return_value=False):
            with self.assertRaisesRegex(repair.RepairRefused, "stop service"):
                self.call("activate")
        self.assertTrue(self.live.exists())
        self.assertFalse((self.state / repair.WORKSPACE_NAME
                          / "damaged-checkout-preserved").exists())

    def test_refuses_switch_during_agent_lock(self):
        self.prepare()
        import fcntl
        fd = os.open(self.state / "agent.lock", os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with self.assertRaisesRegex(repair.RepairRefused, "lease still active"):
                self.activate()
        finally:
            os.close(fd)

    def test_refuses_changed_durable_ledger_after_prepare(self):
        self.prepare()
        (self.state / "results/task-0.json").write_text('{"status":"altered"}\n')
        with self.assertRaisesRegex(repair.RepairRefused, "ledger changed"):
            self.activate()
        self.assertTrue(self.live.exists())

    def test_refuses_corrupt_candidate_without_touching_live(self):
        self.prepare()
        candidate = self.state / repair.WORKSPACE_NAME / "candidate"
        (candidate / "README.md").write_text("tampered")
        with self.assertRaisesRegex(repair.RepairRefused, "dirty"):
            self.activate()
        self.assertTrue(self.live.exists())

    def test_refuses_wrong_identity_and_marker(self):
        with self.assertRaisesRegex(repair.RepairRefused, "identity"):
            repair.prepare(self.config_path, self.state, "other", self.installation)
        marker = json.loads(self.marker.read_text())
        marker["checkout"] = "/unexpected"
        self.marker.write_text(json.dumps(marker))
        with self.assertRaisesRegex(repair.RepairRefused, "marker"):
            self.prepare()
        self.assertFalse((self.state / repair.WORKSPACE_NAME).exists())

    def test_refuses_symlink_ledger_without_cloning(self):
        path = self.state / "claims/task-0.json"
        path.unlink()
        path.symlink_to(self.config_path)
        with self.assertRaisesRegex(repair.RepairRefused, "unsafe"):
            self.prepare()
        self.assertFalse((self.state / repair.WORKSPACE_NAME).exists())

    def test_second_prepare_does_not_overwrite_staged_data(self):
        self.prepare()
        with self.assertRaisesRegex(repair.RepairRefused, "prior repair"):
            self.prepare()

    def test_failed_candidate_rename_restores_original_checkout(self):
        self.prepare()
        original = git("rev-parse", "HEAD", cwd=self.live)
        old_rename = Path.rename

        def inject(path, target):
            if path.name == "candidate" and target == self.live:
                raise OSError("simulated rename failure")
            return old_rename(path, target)

        with mock.patch.object(repair, "_service_stopped", return_value=True):
            with mock.patch.object(Path, "rename", new=inject):
                with self.assertRaises(OSError):
                    self.call("activate")
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.live), original)
        self.assertEqual(repair._journal(self.state / repair.WORKSPACE_NAME)["phase"],
                         "prepared")
        self.assertEqual(self.activate()["phase"], "switched")

    def test_verify_requires_completed_activation(self):
        self.prepare()
        with self.assertRaisesRegex(repair.RepairRefused, "not been activated"):
            self.call("verify")


if __name__ == "__main__":
    unittest.main()
