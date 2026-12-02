from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from local_agent.repository import pack_maintenance as maintenance


class PackMaintenanceTests(unittest.TestCase):
    def git(self, repo, *args, input_text=None):
        return subprocess.run(
            ["git", *args], cwd=repo, input=input_text, text=True,
            capture_output=True, check=True, timeout=30,
        ).stdout.strip()

    def fixture(self, root):
        repo = root / "control"
        repo.mkdir()
        self.git(repo, "init", "-q")
        self.git(repo, "config", "user.name", "Pack test")
        self.git(repo, "config", "user.email", "pack@example.invalid")
        self.git(repo, "remote", "add", "origin", "https://github.com/example/project.git")
        for i in range(3):
            (repo / "data").write_text(str(i))
            self.git(repo, "add", "data")
            self.git(repo, "commit", "-qm", str(i))
            self.git(repo, "repack", "-d", "-q")
        return repo

    def core(self, repo):
        def process(args, cwd, **kwargs):
            result = subprocess.run(
                args, cwd=cwd, env=kwargs.get("environment"),
                capture_output=True, text=True, timeout=kwargs["timeout"],
            )
            return {"exit_code": result.returncode, "output": result.stdout + result.stderr}
        return SimpleNamespace(CONTROL=repo, ENV=dict(os.environ), process=mock.Mock(side_effect=process))

    def test_consolidation_keeps_refs_and_unreachable_packed_object(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self.fixture(root)
            ident = SimpleNamespace(control=repo, work=root / "work", repository="example/project")
            head = self.git(repo, "rev-parse", "HEAD")
            orphan = self.git(repo, "hash-object", "-w", "--stdin", input_text="unpublished evidence")
            self.git(repo, "pack-objects", str(repo / ".git/objects/pack/pack"), input_text=orphan + "\n")
            self.git(repo, "prune-packed")
            before = maintenance.inspect_packs(repo)
            self.assertGreaterEqual(before["packs"], 3)
            with mock.patch.object(maintenance, "PACK_LIMIT", 2):
                outcome = maintenance.maintain_control_packs(self.core(repo), ident)
            self.assertEqual(outcome["status"], "consolidated")
            self.assertEqual(self.git(repo, "rev-parse", "HEAD"), head)
            self.assertEqual(self.git(repo, "cat-file", "-p", orphan), "unpublished evidence")
            self.assertEqual(self.git(repo, "status", "--porcelain"), "")

    def test_lock_and_dirty_state_prevent_repack(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self.fixture(root)
            ident = SimpleNamespace(control=repo, work=root / "work", repository="example/project")
            core = self.core(repo)
            lock = repo / ".git/index.lock"
            lock.write_text("owner")
            with mock.patch.object(maintenance, "PACK_LIMIT", 2):
                outcome = maintenance.maintain_control_packs(core, ident)
                self.assertEqual(outcome["status"], "blocked_metadata")
                core.process.assert_not_called()
                self.assertEqual(lock.read_text(), "owner")
                lock.unlink()
                (repo / "data").write_text("dirty")
                outcome = maintenance.maintain_control_packs(core, ident)
                self.assertEqual(outcome["status"], "blocked_dirty_or_unreadable")
                self.assertEqual((repo / "data").read_text(), "dirty")
                self.assertFalse(any("repack" in call.args[0] for call in core.process.call_args_list))

    def test_insufficient_disk_space_prevents_repack(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self.fixture(root)
            ident = SimpleNamespace(control=repo, work=root / "work", repository="example/project")
            core = self.core(repo)
            with mock.patch.object(maintenance, "PACK_LIMIT", 2), mock.patch.object(
                maintenance.os, "statvfs", return_value=SimpleNamespace(f_bavail=0, f_frsize=4096),
            ):
                outcome = maintenance.maintain_control_packs(core, ident)
            self.assertEqual(outcome["status"], "blocked_disk_space")
            core.process.assert_not_called()

    def test_shallow_partial_clone_preserves_head_and_promisor_objects(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = self.fixture(root)
            self.git(source, "config", "uploadpack.allowFilter", "true")
            self.git(source, "config", "uploadpack.allowAnySHA1InWant", "true")
            # Keep enough ancestors that three deepen=1 fetches cannot
            # exhaust the shallow boundary before the actual repack test.
            for i in range(6):
                (source / "history").write_text(str(i))
                self.git(source, "add", "history")
                self.git(source, "commit", "-qm", f"history {i}")
            target = root / "partial"
            self.git(root, "clone", "-q", "--depth=1", "--filter=blob:none",
                     source.as_uri(), str(target))
            for i in range(3, 6):
                (source / "data").write_text(str(i))
                self.git(source, "add", "data")
                self.git(source, "commit", "-qm", str(i))
                self.git(target, "pull", "-q", "--ff-only", "--deepen=1")
            self.assertEqual(self.git(target, "rev-parse", "--is-shallow-repository"), "true")
            shallow_boundary = (target / ".git/shallow").read_bytes()
            before = maintenance.inspect_packs(target)
            self.assertGreater(before["promisor_packs"], 1)
            head = self.git(target, "rev-parse", "HEAD")
            data = self.git(target, "show", "HEAD:data")
            self.git(target, "remote", "set-url", "origin", "https://github.com/example/project.git")
            ident = SimpleNamespace(control=target, work=root / "work", repository="example/project")
            with mock.patch.object(maintenance, "PACK_LIMIT", 2):
                outcome = maintenance.maintain_control_packs(self.core(target), ident)
            self.assertIn(outcome["status"], {"consolidated", "still_over_limit"})
            self.assertLess(outcome["after"]["packs"], before["packs"])
            self.assertGreaterEqual(outcome["after"]["promisor_packs"], 1)
            self.assertEqual(self.git(target, "rev-parse", "HEAD"), head)
            self.assertEqual(self.git(target, "rev-parse", "--is-shallow-repository"), "true")
            self.assertEqual((target / ".git/shallow").read_bytes(), shallow_boundary)
            self.assertEqual(self.git(target, "show", "HEAD:data"), data)

    def test_idle_maintenance_cooldown_and_severe_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self.fixture(root)
            ident = SimpleNamespace(control=repo, work=root / "work",
                                    repository="example/project", repository_id="example")
            core = self.core(repo)
            core.log = mock.Mock()
            receipt = root / "maintenance.json"
            outcomes = []

            def write(path, outcome):
                outcomes.append(outcome)
                path.touch()

            with mock.patch.object(maintenance, "PACK_LIMIT", 2):
                maintenance.maintain_idle_control_packs(core, ident, receipt, write)
                self.assertEqual(outcomes[-1]["status"], "consolidated")
                count = core.process.call_count
                maintenance.maintain_idle_control_packs(core, ident, receipt, write)
                self.assertEqual(core.process.call_count, count)

            receipt.unlink()
            severe = {"packs": 9748, "bytes": 1778276104, "promisor_packs": 9746,
                      "markers": (), "over_limit": True, "large": True}
            with mock.patch.object(maintenance, "inspect_packs", return_value=severe):
                maintenance.maintain_idle_control_packs(core, ident, receipt, write)
            self.assertEqual(outcomes[-1]["status"], "requires_cache_review")
            self.assertEqual(core.process.call_count, count)

    def test_severe_idle_recovery_dispatch_is_bounded_and_propagates_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self.fixture(root)
            ident = SimpleNamespace(control=repo, work=root / "work",
                                    repository="example/project", repository_id="example")
            core = self.core(repo)
            core.log = mock.Mock()
            receipt = root / "maintenance.json"
            outcomes = []

            def write(path, outcome):
                outcomes.append(outcome)
                path.touch()

            severe = {"packs": 9748, "bytes": 1778276104, "promisor_packs": 9746,
                      "markers": (), "over_limit": True, "large": True}
            recover = mock.Mock(return_value={"status": "cache_rebuilt"})
            with mock.patch.object(maintenance, "inspect_packs", return_value=severe):
                maintenance.maintain_idle_control_packs(
                    core, ident, receipt, write, recover_cache=recover)
                self.assertEqual(outcomes[-1]["status"], "cache_rebuilt")
                maintenance.maintain_idle_control_packs(
                    core, ident, receipt, write, recover_cache=recover)
                recover.assert_called_once_with()
                receipt.unlink()
                recover.side_effect = RuntimeError("ambiguous exchange")
                with self.assertRaisesRegex(RuntimeError, "ambiguous exchange"):
                    maintenance.maintain_idle_control_packs(
                        core, ident, receipt, write, recover_cache=recover)
                self.assertEqual(outcomes[-1]["status"], "checking")
            core.process.assert_not_called()

    def test_sync_failure_diagnosis_is_local_and_rate_limited(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self.fixture(root)
            ident = SimpleNamespace(control=repo, work=root / "work",
                                    repository="example/project", repository_id="example")
            core = self.core(repo)
            core.log = mock.Mock()
            receipt = root / "sync-diagnosis.json"
            outcomes = []

            def write(path, outcome):
                outcomes.append(outcome)
                path.touch()

            with mock.patch.object(maintenance, "PACK_LIMIT", 2):
                maintenance.diagnose_control_sync_failure(core, ident, receipt, write)
                self.assertEqual(outcomes[-1]["status"], "object_store_degraded")
                maintenance.diagnose_control_sync_failure(core, ident, receipt, write)
                self.assertEqual(len(outcomes), 1)
            receipt.unlink()
            lock = repo / ".git/index.lock"
            lock.write_text("owner")
            maintenance.diagnose_control_sync_failure(core, ident, receipt, write)
            self.assertEqual(outcomes[-1]["status"], "blocked_metadata")
            self.assertEqual(lock.read_text(), "owner")
            core.process.assert_not_called()

    def test_healthy_store_does_not_run_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = self.fixture(root)
            ident = SimpleNamespace(control=repo, work=root / "work", repository="example/project")
            core = self.core(repo)
            outcome = maintenance.maintain_control_packs(core, ident)
            self.assertEqual(outcome["status"], "healthy")
            core.process.assert_not_called()


if __name__ == "__main__":
    unittest.main()
