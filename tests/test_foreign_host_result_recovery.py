"""Real Git regression for foreign host task/result collisions in shared control branch."""
from __future__ import annotations

from contextlib import nullcontext
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from local_agent.foundation import storage

MAC = ".agent/hosts/mac-example/supervisor/11111111-1111-4111-8111-111111111111/tasks"
FOREIGN = (
    ".agent/hosts/termux-example/supervisor/"
    "22222222-2222-4222-8222-222222222222/task-results/"
    "example-project-readonly-result-v1.json"
)
FOREIGN_TASK = (
    ".agent/hosts/termux-example/supervisor/"
    "22222222-2222-4222-8222-222222222222/tasks/"
    "example-project-candidate-docs-qa-20261107-v2.json"
)
FOREIGN_TASK_2 = FOREIGN_TASK.replace(
    "candidate-docs-qa-20261107-v2.json",
    "candidate-full-qa-20261107-v3.json",
)


class ForeignHostResultRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.remote = root / "remote.git"
        self.control = root / "mac-control"
        self.writer = root / "termux-writer"
        self.git(root, "init", "--bare", str(self.remote))
        self.git(root, "init", "-b", "agent-control", str(self.control))
        self.git(self.control, "config", "user.name", "test-mac")
        self.git(self.control, "config", "user.email", "mac@example.invalid")
        (self.control / "README").write_text("base\n", encoding="utf-8")
        self.git(self.control, "add", "README")
        self.git(self.control, "commit", "-m", "base")
        self.git(self.control, "remote", "add", "origin", str(self.remote))
        self.git(self.control, "push", "-u", "origin", "agent-control")
        self.git(root, "clone", "-b", "agent-control", str(self.remote), str(self.writer))
        self.git(self.writer, "config", "user.name", "test-termux")
        self.git(self.writer, "config", "user.email", "termux@example.invalid")
        self.logs: list[str] = []
        self.core = SimpleNamespace(
            CONTROL=self.control, CONTROL_BRANCH="agent-control",
            process=self.process, log=self.logs.append,
        )

    @staticmethod
    def git(cwd: Path, *args: str) -> str:
        p = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True,
            text=True, timeout=20, check=True,
        )
        return p.stdout.strip()

    @staticmethod
    def process(args: list[str], cwd: Path, **kwargs: object) -> dict:
        p = subprocess.run(
            args, cwd=cwd, capture_output=True, text=True,
            timeout=kwargs.get("timeout", 20), check=False,
        )
        return {"exit_code": p.returncode, "output": p.stdout + p.stderr}

    def publish(self, data: str, *, relative: str = FOREIGN) -> None:
        path = self.writer / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data, encoding="utf-8")
        self.git(self.writer, "add", relative)
        self.git(self.writer, "commit", "-m", "Termux immutable host entry")
        self.git(self.writer, "push", "origin", "agent-control")

    def local(self, data: str, *, relative: str = FOREIGN) -> Path:
        path = self.control / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data, encoding="utf-8")
        return path

    def test_identical_foreign_published_result_is_archived_then_pull_works(self) -> None:
        data = '{"id":"example-project-readonly-result-v1","status":"done"}\n'
        self.publish(data)
        path = self.local(data)
        storage.recover_published_foreign_host_results(self.core, tasks_dir=MAC)
        self.assertFalse(path.exists())
        remote_sha = self.git(self.control, "rev-parse", "origin/agent-control")
        archive = (
            self.control / ".git/local-agent-recovery/orphan-files" / remote_sha / FOREIGN
        )
        self.assertEqual(archive.read_text(encoding="utf-8"), data)
        self.git(
            self.control, "pull", "--rebase", "--depth", "256", "--no-tags",
            "origin", "+refs/heads/agent-control:refs/remotes/origin/agent-control",
        )
        self.assertEqual(self.git(self.control, "status", "--porcelain"), "")
        self.assertEqual(path.read_text(encoding="utf-8"), data)
        self.assertTrue(any("archived" in message for message in self.logs))

    def test_different_remote_bytes_remain_untouched(self) -> None:
        self.publish('{"status":"done"}\n')
        path = self.local('{"status":"different"}\n')
        with self.assertRaisesRegex(RuntimeError, "differs from remote Git blob"):
            storage.recover_published_foreign_host_results(self.core, tasks_dir=MAC)
        self.assertEqual(path.read_text(encoding="utf-8"), '{"status":"different"}\n')

    def test_no_remote_blob_is_not_proof(self) -> None:
        path = self.local('{"status":"done"}\n')
        with self.assertRaisesRegex(RuntimeError, "absent from verified remote"):
            storage.recover_published_foreign_host_results(self.core, tasks_dir=MAC)
        self.assertTrue(path.exists())

    def test_other_dirty_paths_fail_closed_before_archiving(self) -> None:
        self.publish('{"status":"done"}\n')
        path = self.local('{"status":"done"}\n')
        (self.control / "operator-unknown.txt").write_text("unknown", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "unexpected local changes"):
            storage.recover_published_foreign_host_results(self.core, tasks_dir=MAC)
        self.assertTrue(path.exists())

    def test_symlink_is_never_archived_or_detached(self) -> None:
        self.publish('{"status":"done"}\n')
        foreign = self.control / FOREIGN
        foreign.parent.mkdir(parents=True, exist_ok=True)
        target = Path(self.temporary.name) / "target.json"
        target.write_text('{"status":"done"}\n', encoding="utf-8")
        foreign.symlink_to(target)
        with self.assertRaisesRegex(RuntimeError, "unsafe|not a regular"):
            storage.recover_published_foreign_host_results(self.core, tasks_dir=MAC)
        self.assertTrue(foreign.is_symlink())
        self.assertTrue(target.exists())

    def test_legacy_sync_recovers_staged_host_result_without_replaying(self) -> None:
        data = '{"status":"done"}\n'
        self.publish(data)
        path = self.local(data)
        self.git(self.control, "add", FOREIGN)
        self.core.CONTROL_GIT_LOCK = nullcontext()
        with mock.patch("local_agent.repository.cleanup.prune_control_runtime"):
            storage.sync_control(self.core, tasks_dir=".agent/tasks")
        self.assertEqual(self.git(self.control, "status", "--porcelain"), "")
        self.assertEqual(path.read_text(encoding="utf-8"), data)
        self.assertTrue(any("archived" in message for message in self.logs))

    def test_legacy_sync_preserves_unpublished_staged_host_result(self) -> None:
        data = '{"status":"done"}\n'
        path = self.local(data)
        self.git(self.control, "add", FOREIGN)
        before = self.git(self.control, "status", "--porcelain")
        self.core.CONTROL_GIT_LOCK = nullcontext()
        with self.assertRaisesRegex(RuntimeError, "absent from verified remote"):
            storage.sync_control(self.core, tasks_dir=".agent/tasks")
        self.assertEqual(self.git(self.control, "status", "--porcelain"), before)
        self.assertEqual(path.read_text(encoding="utf-8"), data)

    def test_project_mailbox_recovers_only_published_identical_host_result(self) -> None:
        data = '{"status":"done"}\n'
        self.publish(data)
        path = self.local(data)
        storage.recover_published_foreign_host_results(self.core, tasks_dir=".agent/tasks")
        self.assertFalse(path.exists())
        remote_sha = self.git(self.control, "rev-parse", "origin/agent-control")
        archive = self.control / ".git/local-agent-recovery/orphan-files" / remote_sha / FOREIGN
        self.assertEqual(archive.read_text(encoding="utf-8"), data)
        self.git(
            self.control, "pull", "--rebase", "--depth", "256", "--no-tags",
            "origin", "+refs/heads/agent-control:refs/remotes/origin/agent-control",
        )
        self.assertEqual(self.git(self.control, "status", "--porcelain"), "")
        self.assertEqual(path.read_text(encoding="utf-8"), data)

    def test_project_mailbox_recovers_verified_staged_host_result(self) -> None:
        data = '{"status":"done"}\n'
        self.publish(data)
        path = self.local(data)
        self.git(self.control, "add", FOREIGN)
        self.assertTrue(self.git(self.control, "status", "--porcelain").startswith("A "))
        storage.recover_published_foreign_host_results(self.core, tasks_dir=".agent/tasks")
        self.assertFalse(path.exists())
        self.assertEqual(self.git(self.control, "status", "--porcelain"), "")
        remote_sha = self.git(self.control, "rev-parse", "origin/agent-control")
        archive = self.control / ".git/local-agent-recovery/orphan-files" / remote_sha / FOREIGN
        self.assertEqual(archive.read_text(encoding="utf-8"), data)
        self.git(
            self.control, "pull", "--rebase", "--depth", "256", "--no-tags",
            "origin", "+refs/heads/agent-control:refs/remotes/origin/agent-control",
        )
        self.assertEqual(path.read_text(encoding="utf-8"), data)

    def test_project_mailbox_preserves_staged_host_result_with_different_index(self) -> None:
        self.publish('{"status":"done"}\n')
        path = self.local('{"status":"different"}\n')
        self.git(self.control, "add", FOREIGN)
        before = self.git(self.control, "status", "--porcelain")
        with self.assertRaisesRegex(RuntimeError, "differs from remote Git blob"):
            storage.recover_published_foreign_host_results(self.core, tasks_dir=".agent/tasks")
        self.assertEqual(self.git(self.control, "status", "--porcelain"), before)
        self.assertEqual(path.read_text(encoding="utf-8"), '{"status":"different"}\n')

    def test_project_mailbox_interrupted_unstage_keeps_recoverable_bytes(self) -> None:
        data = '{"status":"done"}\n'
        self.publish(data)
        path = self.local(data)
        self.git(self.control, "add", FOREIGN)
        with mock.patch(
            "local_agent.foundation.foreign_host_result_recovery.preserve_orphan_control_files",
            side_effect=RuntimeError("simulated crash before archive"),
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated crash before archive"):
                storage.recover_published_foreign_host_results(
                    self.core, tasks_dir=".agent/tasks",
                )
        self.assertEqual(path.read_text(encoding="utf-8"), data)
        self.assertTrue(self.git(self.control, "status", "--porcelain").startswith("?? "))
        storage.recover_published_foreign_host_results(
            self.core, tasks_dir=".agent/tasks",
        )
        self.assertFalse(path.exists())
        remote_sha = self.git(self.control, "rev-parse", "origin/agent-control")
        archive = self.control / ".git/local-agent-recovery/orphan-files" / remote_sha / FOREIGN
        self.assertEqual(archive.read_text(encoding="utf-8"), data)

    def test_project_mailbox_preserves_modified_staged_host_result(self) -> None:
        data = '{"status":"done"}\n'
        self.publish(data)
        path = self.local(data)
        self.git(self.control, "add", FOREIGN)
        path.write_text('{"status":"worktree-dirty"}\n', encoding="utf-8")
        before = self.git(self.control, "status", "--porcelain")
        with self.assertRaisesRegex(RuntimeError, "unexpected local changes"):
            storage.recover_published_foreign_host_results(self.core, tasks_dir=".agent/tasks")
        self.assertEqual(self.git(self.control, "status", "--porcelain"), before)
        self.assertEqual(path.read_text(encoding="utf-8"), '{"status":"worktree-dirty"}\n')

    def test_project_mailbox_preserves_unpublished_host_result(self) -> None:
        path = self.local('{"status":"done"}\n')
        with self.assertRaisesRegex(RuntimeError, "absent from verified remote"):
            storage.recover_published_foreign_host_results(self.core, tasks_dir=".agent/tasks")
        self.assertTrue(path.exists())
        with self.assertRaisesRegex(RuntimeError, "unexpected local changes"):
            storage.recover_daemon_owned_control_changes(self.core, tasks_dir=MAC)
        self.assertTrue(path.exists())

    def test_project_mailbox_preserves_divergent_published_host_result(self) -> None:
        self.publish('{"status":"done"}\n')
        path = self.local('{"status":"different"}\n')
        with self.assertRaisesRegex(RuntimeError, "differs from remote Git blob"):
            storage.recover_published_foreign_host_results(self.core, tasks_dir=".agent/tasks")
        self.assertEqual(path.read_text(encoding="utf-8"), '{"status":"different"}\n')

    def test_project_mailbox_preserves_unknown_changes_before_archiving(self) -> None:
        self.publish('{"status":"done"}\n')
        path = self.local('{"status":"done"}\n')
        unrelated = self.control / "owner-untracked.txt"
        unrelated.write_text("preserve me\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "unexpected local changes"):
            storage.recover_published_foreign_host_results(self.core, tasks_dir=".agent/tasks")
        self.assertTrue(path.exists())
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "preserve me\n")

    def test_project_sync_recovers_published_android_task_without_reexecution(self) -> None:
        """Real failed production pattern: foreign task was published concurrently."""
        data = '{"id":"example-project-candidate-docs-qa-20261107-v2","target_host_id":"termux-example"}\n'
        self.publish(data, relative=FOREIGN_TASK)
        path = self.local(data, relative=FOREIGN_TASK)
        self.core.CONTROL_GIT_LOCK = nullcontext()
        with mock.patch("local_agent.repository.cleanup.prune_control_runtime"):
            storage.sync_control(self.core, tasks_dir=".agent/tasks")
        self.assertEqual(self.git(self.control, "status", "--porcelain"), "")
        self.assertEqual(path.read_text(encoding="utf-8"), data)
        tip = self.git(self.control, "rev-parse", "HEAD")
        archived = self.control / ".git/local-agent-recovery/orphan-files" / tip / FOREIGN_TASK
        self.assertEqual(archived.read_text(encoding="utf-8"), data)
        self.assertTrue(any("foreign host entry" in log for log in self.logs))
        # Control sync never executes an Android-targeted request on the Mac.
        self.assertFalse((self.control / ".agent/results").exists())

    def test_project_sync_recovers_staged_android_task_from_remote_blob(self) -> None:
        data = '{"id":"example-project-candidate-full-qa-20261107-v3"}\n'
        self.publish(data, relative=FOREIGN_TASK_2)
        path = self.local(data, relative=FOREIGN_TASK_2)
        self.git(self.control, "add", FOREIGN_TASK_2)
        self.assertEqual(self.git(self.control, "status", "--porcelain")[:2], "A ")
        self.core.CONTROL_GIT_LOCK = nullcontext()
        with mock.patch("local_agent.repository.cleanup.prune_control_runtime"):
            storage.sync_control(self.core, tasks_dir=".agent/tasks")
        self.assertEqual(self.git(self.control, "status", "--porcelain"), "")
        self.assertEqual(path.read_text(encoding="utf-8"), data)
        tip = self.git(self.control, "rev-parse", "HEAD")
        archive = self.control / ".git/local-agent-recovery/orphan-files" / tip / FOREIGN_TASK_2
        self.assertEqual(archive.read_text(encoding="utf-8"), data)

    def test_mixed_foreign_android_tasks_are_archived_as_one_verified_batch(self) -> None:
        data1 = '{"id":"docs-qa"}\n'
        data2 = '{"id":"full-qa"}\n'
        self.publish(data1, relative=FOREIGN_TASK)
        self.publish(data2, relative=FOREIGN_TASK_2)
        path1 = self.local(data1, relative=FOREIGN_TASK)
        path2 = self.local(data2, relative=FOREIGN_TASK_2)
        self.git(self.control, "add", FOREIGN_TASK_2)
        storage.recover_published_foreign_host_results(self.core, tasks_dir=".agent/tasks")
        self.assertFalse(path1.exists())
        self.assertFalse(path2.exists())
        tip = self.git(self.control, "rev-parse", "origin/agent-control")
        archive = self.control / ".git/local-agent-recovery/orphan-files" / tip
        self.assertEqual((archive / FOREIGN_TASK).read_text(encoding="utf-8"), data1)
        self.assertEqual((archive / FOREIGN_TASK_2).read_text(encoding="utf-8"), data2)
        self.git(self.control, "pull", "--rebase", "origin", "agent-control")
        self.assertEqual(path1.read_text(encoding="utf-8"), data1)
        self.assertEqual(path2.read_text(encoding="utf-8"), data2)
        self.assertEqual(self.git(self.control, "status", "--porcelain"), "")

    def test_unpublished_android_task_remains_untouched(self) -> None:
        path = self.local('{"status":"not-published"}\n', relative=FOREIGN_TASK)
        before = self.git(self.control, "status", "--porcelain")
        with self.assertRaisesRegex(RuntimeError, "absent from verified remote"):
            storage.recover_published_foreign_host_results(
                self.core, tasks_dir=".agent/tasks",
            )
        self.assertEqual(path.read_text(encoding="utf-8"), '{"status":"not-published"}\n')
        self.assertEqual(self.git(self.control, "status", "--porcelain"), before)

    def test_modified_android_task_remains_untouched(self) -> None:
        self.publish('{"status":"remote"}\n', relative=FOREIGN_TASK)
        path = self.local('{"status":"different"}\n', relative=FOREIGN_TASK)
        before = self.git(self.control, "status", "--porcelain")
        with self.assertRaisesRegex(RuntimeError, "differs from remote Git blob"):
            storage.recover_published_foreign_host_results(
                self.core, tasks_dir=".agent/tasks",
            )
        self.assertEqual(self.git(self.control, "status", "--porcelain"), before)
        self.assertEqual(path.read_text(encoding="utf-8"), '{"status":"different"}\n')

    def test_staged_android_task_with_different_index_fails_closed(self) -> None:
        self.publish('{"status":"remote"}\n', relative=FOREIGN_TASK)
        path = self.local('{"status":"different"}\n', relative=FOREIGN_TASK)
        self.git(self.control, "add", FOREIGN_TASK)
        before = self.git(self.control, "status", "--porcelain")
        with self.assertRaisesRegex(RuntimeError, "differs from remote Git blob"):
            storage.recover_published_foreign_host_results(
                self.core, tasks_dir=".agent/tasks",
            )
        self.assertEqual(self.git(self.control, "status", "--porcelain"), before)
        self.assertEqual(path.read_text(encoding="utf-8"), '{"status":"different"}\n')

    def test_mixed_remote_identical_and_unpublished_android_tasks_preserve_both(self) -> None:
        data = '{"status":"already-published"}\n'
        self.publish(data, relative=FOREIGN_TASK)
        published = self.local(data, relative=FOREIGN_TASK)
        unpublished = self.local('{"status":"private"}\n', relative=FOREIGN_TASK_2)
        with self.assertRaisesRegex(RuntimeError, "absent from verified remote"):
            storage.recover_published_foreign_host_results(
                self.core, tasks_dir=".agent/tasks",
            )
        self.assertTrue(published.is_file())
        self.assertTrue(unpublished.is_file())
        self.assertEqual(published.read_text(encoding="utf-8"), data)

    def test_unrelated_foreign_host_path_prevents_task_cleanup(self) -> None:
        data = '{"status":"remote"}\n'
        self.publish(data, relative=FOREIGN_TASK)
        published = self.local(data, relative=FOREIGN_TASK)
        unknown = self.control / ".agent/hosts/termux-example/unsafe.txt"
        unknown.parent.mkdir(parents=True, exist_ok=True)
        unknown.write_text("preserve\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "unexpected local changes"):
            storage.recover_published_foreign_host_results(
                self.core, tasks_dir=".agent/tasks",
            )
        self.assertEqual(published.read_text(encoding="utf-8"), data)
        self.assertEqual(unknown.read_text(encoding="utf-8"), "preserve\n")

    def test_android_task_symlink_and_external_target_remain_untouched(self) -> None:
        data = '{"status":"remote"}\n'
        self.publish(data, relative=FOREIGN_TASK)
        target = Path(self.temporary.name) / "valuable-task.json"
        target.write_text(data, encoding="utf-8")
        symlink = self.control / FOREIGN_TASK
        symlink.parent.mkdir(parents=True, exist_ok=True)
        symlink.symlink_to(target)
        with self.assertRaisesRegex(RuntimeError, "unsafe|not a regular"):
            storage.recover_published_foreign_host_results(
                self.core, tasks_dir=".agent/tasks",
            )
        self.assertEqual(target.read_text(encoding="utf-8"), data)
        self.assertTrue(symlink.is_symlink())

    def test_interrupted_foreign_task_archive_can_resume_without_replaying(self) -> None:
        data = '{"status":"published"}\n'
        self.publish(data, relative=FOREIGN_TASK)
        path = self.local(data, relative=FOREIGN_TASK)
        self.git(self.control, "add", FOREIGN_TASK)
        with mock.patch(
            "local_agent.foundation.foreign_host_result_recovery.preserve_orphan_control_files",
            side_effect=RuntimeError("simulated archive interruption"),
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated archive interruption"):
                storage.recover_published_foreign_host_results(
                    self.core, tasks_dir=".agent/tasks",
                )
        self.assertTrue(path.is_file())
        self.assertTrue(self.git(self.control, "status", "--porcelain").startswith("?? "))
        storage.recover_published_foreign_host_results(
            self.core, tasks_dir=".agent/tasks",
        )
        self.assertFalse(path.exists())
        tip = self.git(self.control, "rev-parse", "origin/agent-control")
        archive = self.control / ".git/local-agent-recovery/orphan-files" / tip / FOREIGN_TASK
        self.assertEqual(archive.read_text(encoding="utf-8"), data)

    def test_local_host_task_is_not_foreign_to_its_own_mailbox(self) -> None:
        data = '{"id":"local-pending"}\n'
        own = MAC + "/local-pending.json"
        path = self.local(data, relative=own)
        with self.assertRaisesRegex(RuntimeError, "unexpected local changes"):
            storage.recover_published_foreign_host_results(
                self.core, tasks_dir=MAC,
            )
        self.assertEqual(path.read_text(encoding="utf-8"), data)


if __name__ == "__main__":
    unittest.main()
