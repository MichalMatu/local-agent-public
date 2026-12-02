"""Regression for the concurrent control-GC/task-publish rebase stall."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from local_agent.foundation import storage
from local_agent.foundation import control_rebase_salvage as salvage
from local_agent.foundation.control_rebase_salvage import preserve_orphan_control_files


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=root, text=True, capture_output=True,
        check=True, timeout=15,
    )
    return result.stdout.strip()


class ManagedControlOrphanRecoveryTests(unittest.TestCase):
    def test_rebase_concurrent_gc_and_pending_task_is_salvaged_without_replay(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            git(root, "init", "--bare", "--initial-branch=agent-control", "remote.git")
            git(root, "clone", str(root / "remote.git"), "control")
            control = root / "control"
            git(control, "config", "user.name", "Fixture")
            git(control, "config", "user.email", "fixture@example.invalid")
            status = control / ".agent/status/daemon.json"
            status.parent.mkdir(parents=True)
            status.write_text('{"state":"base"}\n')
            old_task = control / ".agent/tasks/done.json"
            old_task.parent.mkdir(parents=True)
            old_task.write_text('{"id":"done"}\n')
            old_result = control / ".agent/results/done.json"
            old_result.parent.mkdir(parents=True)
            old_result.write_text('{"status":"done"}\n')
            git(control, "add", ".agent")
            git(control, "commit", "-m", "Base mailbox")
            git(control, "push", "origin", "agent-control")
            base = git(control, "rev-parse", "HEAD")

            git(root, "clone", str(root / "remote.git"), "publisher")
            publisher = root / "publisher"
            git(publisher, "config", "user.name", "Publisher")
            git(publisher, "config", "user.email", "publisher@example.invalid")

            # A local GC commit deletes completed records and changes the
            # status; GitHub concurrently publishes the next immutable task.
            old_task.unlink()
            old_result.unlink()
            status.write_text('{"state":"idle"}\n')
            git(control, "add", "-A", ".agent")
            git(control, "commit", "-m", "Agent runtime GC: prune 3 artifacts")
            local_tip = git(control, "rev-parse", "HEAD")

            task = publisher / ".agent/tasks/next.json"
            task.write_text('{"id":"next"}\n')
            (publisher / ".agent/status/daemon.json").write_text('{"state":"remote"}\n')
            git(publisher, "add", ".agent")
            git(publisher, "commit", "-m", "Concurrent owner task")
            git(publisher, "push", "origin", "agent-control")
            remote_tip = git(publisher, "rev-parse", "HEAD")

            # Match the real October 29 Mac observation: stale local GC tip,
            # remote new task, unfinished rebase and orphaned JSON files.
            git(control, "fetch", "origin", "agent-control")
            rebase = control / ".git/rebase-merge"
            rebase.mkdir()
            for name, value in (
                ("head-name", "refs/heads/agent-control"),
                ("orig-head", local_tip),
                ("onto", remote_tip),
            ):
                (rebase / name).write_text(value + "\n")
            files = {
                ".agent/tasks/next.json": b'{"id":"next"}\n',
                ".agent/results/retired.json": b'{"status":"done"}\n',
                ".agent/runs/retired.json": b'{"status":"finished"}\n',
            }
            for relative, data in files.items():
                source = control / relative
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_bytes(data)

            def process(args, cwd, **_kwargs):
                proc = subprocess.run(
                    args, cwd=cwd, capture_output=True, text=True,
                    timeout=15, check=False,
                )
                return {"exit_code": proc.returncode, "output": proc.stdout + proc.stderr}

            core = SimpleNamespace(
                CONTROL=control, CONTROL_BRANCH="agent-control",
                CONTROL_GIT_LOCK=nullcontext(), process=process,
            )
            storage.sync_control(core)
            self.assertFalse(rebase.exists())
            self.assertEqual(git(control, "rev-parse", "HEAD"), remote_tip)
            self.assertEqual((control / ".agent/tasks/next.json").read_bytes(), files[
                ".agent/tasks/next.json"
            ])
            self.assertEqual(git(control, "status", "--porcelain"), "")
            self.assertEqual(
                git(control, "rev-parse",
                    f"refs/local-agent/recovery/interrupted-rebase-{local_tip}"), local_tip
            )
            for relative, data in files.items():
                archive = (
                    control / ".git/local-agent-recovery/orphan-files" / local_tip / relative
                )
                self.assertEqual(archive.read_bytes(), data)
            self.assertEqual(git(control, "merge-base", base, remote_tip), base)

    def test_unknown_or_symlinked_untracked_data_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            control = root / "control"
            (control / ".git").mkdir(parents=True)
            owner = control / "owner-file.json"
            owner.write_text('{"retain":true}\n')
            with self.assertRaisesRegex(RuntimeError, "unrecognized"):
                preserve_orphan_control_files(control, "a" * 40, ("owner-file.json",))
            self.assertTrue(owner.is_file())
            source = control / ".agent/tasks/pending.json"
            source.parent.mkdir(parents=True)
            source.symlink_to(owner)
            with self.assertRaisesRegex(RuntimeError, "unsafe untracked"):
                preserve_orphan_control_files(
                    control, "a" * 40, (".agent/tasks/pending.json",)
                )
            self.assertTrue(source.is_symlink())
            self.assertTrue(owner.is_file())

    def test_existing_divergent_archive_never_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            control = Path(temp) / "control"
            (control / ".git").mkdir(parents=True)
            relative = ".agent/results/finished.json"
            source = control / relative
            source.parent.mkdir(parents=True)
            source.write_bytes(b'{"status":"done"}\n')
            tip = "b" * 40
            archived = control / ".git/local-agent-recovery/orphan-files" / tip / relative
            parent = control / ".git"
            for component in archived.relative_to(parent).parts[:-1]:
                parent /= component
                parent.mkdir(mode=0o700)
            archived.write_bytes(b'{"status":"other"}\n')
            with self.assertRaisesRegex(RuntimeError, "archive differs"):
                preserve_orphan_control_files(control, tip, (relative,))
            self.assertEqual(source.read_bytes(), b'{"status":"done"}\n')

    def _orphan(self, root: Path) -> tuple[Path, str, Path, Path]:
        control = root / "control"
        (control / ".git").mkdir(parents=True)
        relative = ".agent/results/completed.json"
        source = control / relative
        source.parent.mkdir(parents=True)
        source.write_bytes(b'{"status":"done"}\n')
        archive = control / ".git/local-agent-recovery/orphan-files" / ("a" * 40) / relative
        return control, relative, source, archive

    def test_interruption_before_archive_publish_can_be_retried(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            control, relative, source, archive = self._orphan(Path(temp))
            data = source.read_bytes()
            with mock.patch.object(salvage.os, "link", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    preserve_orphan_control_files(control, "a" * 40, (relative,))
            self.assertEqual(source.read_bytes(), data)
            self.assertFalse(archive.exists())
            self.assertEqual(preserve_orphan_control_files(control, "a" * 40, (relative,)), 1)
            self.assertEqual(archive.read_bytes(), data)
            self.assertFalse(source.exists())

    def test_directory_sync_failure_keeps_source_and_complete_reusable_archive(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            control, relative, source, archive = self._orphan(Path(temp))
            data = source.read_bytes()
            real_sync = salvage.fsync_directory

            def fail_published_archive(path):
                if path == archive.parent and archive.exists():
                    raise OSError("injected directory sync failure")
                real_sync(path)

            with mock.patch.object(salvage, "fsync_directory", side_effect=fail_published_archive):
                with self.assertRaisesRegex(OSError, "sync failure"):
                    preserve_orphan_control_files(control, "a" * 40, (relative,))
            self.assertEqual(source.read_bytes(), data)
            self.assertEqual(archive.read_bytes(), data)
            self.assertEqual(preserve_orphan_control_files(control, "a" * 40, (relative,)), 1)
            self.assertFalse(source.exists())

    def test_symlinked_archive_ancestor_is_rejected_even_with_matching_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            control, relative, source, _archive = self._orphan(root)
            outside = root / "outside"
            outside.mkdir(mode=0o700)
            (control / ".git/local-agent-recovery").symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(RuntimeError, "unsafe"):
                preserve_orphan_control_files(control, "a" * 40, (relative,))
            self.assertTrue(source.exists())
            self.assertEqual(tuple(outside.iterdir()), ())

    def test_symlinked_source_parent_and_foreign_host_records_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            control = root / "control"
            (control / ".git").mkdir(parents=True)
            outside = root / "owner"
            outside.mkdir()
            source = outside / "completed.json"
            source.write_bytes(b"owner data")
            (control / ".agent").mkdir()
            (control / ".agent/results").symlink_to(outside, target_is_directory=True)
            for relative in (
                ".agent/results/completed.json",
                ".agent/hosts/other-host/results/completed.json",
            ):
                with self.assertRaisesRegex(RuntimeError, "unsafe|unrecognized"):
                    preserve_orphan_control_files(control, "a" * 40, (relative,))
            self.assertEqual(source.read_bytes(), b"owner data")

    def test_preflight_unknown_file_preserves_entire_batch(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            control, relative, source, archive = self._orphan(Path(temp))
            owner = control / "owner.txt"
            owner.write_bytes(b"keep")
            with self.assertRaisesRegex(RuntimeError, "unrecognized"):
                preserve_orphan_control_files(control, "a" * 40, (relative, "owner.txt"))
            self.assertTrue(source.exists())
            self.assertEqual(owner.read_bytes(), b"keep")
            self.assertFalse(archive.exists())

    def test_host_recovery_cannot_salvage_legacy_or_other_host_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            control, relative, source, archive = self._orphan(Path(temp))
            metadata = {"head-name": "refs/heads/agent-control",
                        "orig-head": "a" * 40, "onto": "b" * 40}

            def process(args, *_args, **_kwargs):
                output = ""
                if args[1] in {"merge-base", "rev-parse"}:
                    output = "a" * 40
                return {"exit_code": 0, "output": output}

            core = SimpleNamespace(CONTROL=control, CONTROL_BRANCH="agent-control",
                                   process=mock.Mock(side_effect=process))
            with (
                mock.patch.object(storage, "interrupted_control_rebase_metadata",
                                  return_value=metadata),
                mock.patch.object(storage, "run_git_with_network_retry",
                                  return_value={"exit_code": 0, "output": ""}),
                mock.patch.object(storage, "_control_status_entries",
                                  return_value=(("??", relative),)),
            ):
                with self.assertRaisesRegex(RuntimeError, "untracked host control"):
                    storage.recover_interrupted_control_rebase(
                        core, tasks_dir=".agent/hosts/pi-zero2w/tasks"
                    )
            self.assertTrue(source.exists())
            self.assertFalse(archive.exists())
            self.assertFalse(any(call.args[0][1] in {"reset", "checkout", "rebase"}
                                 for call in core.process.call_args_list))


if __name__ == "__main__":
    unittest.main()
