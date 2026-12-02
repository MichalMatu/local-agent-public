from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from local_agent.repository import control_cache_recovery as recovery


@unittest.skipUnless(sys.platform == "darwin", "native macOS atomic exchange")
class ControlCacheRecoveryTests(unittest.TestCase):
    def fixture(self, root):
        control = root / "control"
        staging = root / "recovery"
        staged = staging / "checkout"
        for path, label in ((control, "old"), (staged, "new")):
            (path / ".git").mkdir(parents=True)
            (path / "identity").write_text(label)
        repository = SimpleNamespace(control=control, work=root / "work",
                                     checkpoints=root / "checkpoints")
        return repository, staged

    def test_atomic_exchange_preserves_displaced_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            repository, staged = self.fixture(Path(tmp))
            def before():
                self.assertEqual((repository.control / "identity").read_text(), "old")
            def after():
                self.assertEqual((repository.control / "identity").read_text(), "new")
            recovery.exchange_verified_control_cache(
                repository, staged, verify_before=before, verify_after=after)
            self.assertEqual((staged / "identity").read_text(), "old")

    def test_post_exchange_failure_restores_old_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            repository, staged = self.fixture(Path(tmp))
            with self.assertRaisesRegex(RuntimeError, "remote moved"):
                recovery.exchange_verified_control_cache(
                    repository, staged, verify_before=lambda: None,
                    verify_after=mock.Mock(side_effect=RuntimeError("remote moved")))
            self.assertEqual((repository.control / "identity").read_text(), "old")
            self.assertEqual((staged / "identity").read_text(), "new")

    def test_precheck_failure_never_changes_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            repository, staged = self.fixture(Path(tmp))
            with mock.patch.object(recovery, "_exchange") as exchange:
                with self.assertRaisesRegex(RuntimeError, "publication pending"):
                    recovery.exchange_verified_control_cache(
                        repository, staged,
                        verify_before=mock.Mock(side_effect=RuntimeError("publication pending")),
                        verify_after=lambda: None)
                exchange.assert_not_called()
            self.assertEqual((repository.control / "identity").read_text(), "old")

    def test_published_cache_gate_refuses_stale_remote_or_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            repository, _ = self.fixture(Path(tmp))
            repository.repository = "example/project"
            repository.control_branch = "agent-control"
            head = "a" * 40
            remote_ref = "refs/heads/agent-control"
            outputs = ["https://github.com/example/project.git", "agent-control",
                       head, head, "", f"{head}\t{remote_ref}"]
            core = SimpleNamespace(ENV={}, process=mock.Mock(side_effect=[
                {"exit_code": 0, "output": output} for output in outputs
            ]))
            with mock.patch.object(recovery, "inspect_packs", return_value={"markers": ()}):
                self.assertEqual(recovery.verify_published_cache(
                    core, repository, repository.control,
                    has_pending_publications=lambda: False,
                    has_pending_tasks=lambda: False), head)
                core.process.reset_mock()
                with self.assertRaisesRegex(RuntimeError, "pending work"):
                    recovery.verify_published_cache(
                        core, repository, repository.control,
                        has_pending_publications=lambda: True,
                        has_pending_tasks=lambda: False)
                core.process.assert_not_called()
                outputs[-1] = f"{'b' * 40}\t{remote_ref}"
                core.process.side_effect = [
                    {"exit_code": 0, "output": output} for output in outputs
                ]
                with self.assertRaisesRegex(RuntimeError, "remote tip mismatch"):
                    recovery.verify_published_cache(
                        core, repository, repository.control,
                        has_pending_publications=lambda: False,
                        has_pending_tasks=lambda: False)

    def test_existing_recovery_directory_prevents_unbounded_backups(self):
        with tempfile.TemporaryDirectory() as tmp:
            repository, _ = self.fixture(Path(tmp))
            root = repository.control.parent / ".control-cache-recovery"
            root.mkdir()
            (root / "previous-receipt").write_text("preserved")
            core = SimpleNamespace(CONTROL=repository.control, ENV={}, process=mock.Mock())
            inventory = {"packs": 9748, "over_limit": True, "bytes": 1778276104}
            with mock.patch.object(recovery, "inspect_packs", return_value=inventory):
                result = recovery.rebuild_published_cache(
                    core, repository,
                    has_pending_publications=lambda: False,
                    has_pending_tasks=lambda: False,
                    verify_binding=mock.Mock(), write_json=mock.Mock())
            self.assertEqual(result["status"], "recovery_backup_retained")
            self.assertEqual((root / "previous-receipt").read_text(), "preserved")
            core.process.assert_not_called()

    def test_rebuild_uses_full_blob_clone_and_preserves_old_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            repository, _ = self.fixture(Path(tmp))
            repository.repository = "example/project"
            repository.control_branch = "agent-control"
            head = "a" * 40
            tree = "b" * 40
            commands = []

            def process(args, path, **kwargs):
                commands.append(args)
                if args[1] == "clone":
                    staged = Path(args[-1])
                    (staged / ".git/info").mkdir(parents=True)
                    (staged / "identity").write_text("fresh")
                    self.assertFalse(any("--filter" in arg for arg in args))
                elif args[1:4] == ["remote", "get-url", "origin"]:
                    return {"exit_code": 0, "output": "https://github.com/example/project.git"}
                elif args[1:] == ["rev-parse", "HEAD^{tree}"]:
                    return {"exit_code": 0, "output": tree}
                elif args[1:4] == ["config", "--local", "--get"]:
                    return {"exit_code": 1, "output": ""}
                return {"exit_code": 0, "output": ""}

            def inventory(path):
                old = (path / "identity").read_text() == "old"
                return {"packs": 9748 if old else 1, "over_limit": old,
                        "bytes": 1000, "promisor_packs": 9746 if old else 0}

            core = SimpleNamespace(CONTROL=repository.control, ENV={}, process=process)
            write_json = mock.Mock()
            with mock.patch.object(recovery, "inspect_packs", side_effect=inventory), mock.patch.object(
                recovery, "verify_published_cache", return_value=head,
            ):
                result = recovery.rebuild_published_cache(
                    core, repository, has_pending_publications=lambda: False,
                    has_pending_tasks=lambda: False, verify_binding=mock.Mock(),
                    write_json=write_json)
            self.assertEqual(result["status"], "cache_rebuilt")
            self.assertEqual((repository.control / "identity").read_text(), "fresh")
            self.assertEqual((Path(result["rollback"]) / "identity").read_text(), "old")
            self.assertEqual(write_json.call_args_list[-1].args[1]["status"], "cache_rebuilt")

    def test_interrupted_exchange_fences_only_ambiguous_live_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            repository, staged = self.fixture(Path(tmp))
            root = repository.control.parent / ".control-cache-recovery"
            staged.parent.rename(root)
            staged = root / "checkout"
            journal = root / "recovery.json"
            record = {"status": "prepared",
                      "old_identity": list(recovery._directory_identity(repository.control)),
                      "new_identity": list(recovery._directory_identity(staged))}
            journal.write_text(json.dumps(record))
            recovery.require_recovery_journal_clear(repository)
            recovery._exchange(repository.control, staged)
            with self.assertRaisesRegex(RuntimeError, "ambiguous"):
                recovery.require_recovery_journal_clear(repository)
            self.assertEqual((repository.control / "identity").read_text(), "new")
            self.assertEqual((staged / "identity").read_text(), "old")
            record["status"] = "cache_rebuilt"
            journal.write_text(json.dumps(record))
            recovery.require_recovery_journal_clear(repository)
            journal.write_text("{broken")
            with self.assertRaisesRegex(RuntimeError, "unreadable"):
                recovery.require_recovery_journal_clear(repository)

    def test_outside_staging_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            repository, staged = self.fixture(Path(tmp))
            with mock.patch.object(recovery, "_exchange") as exchange:
                with self.assertRaisesRegex(RuntimeError, "outside recovery scope"):
                    recovery.exchange_verified_control_cache(
                        repository, repository.work,
                        verify_before=lambda: None, verify_after=lambda: None)
                exchange.assert_not_called()


if __name__ == "__main__":
    unittest.main()
