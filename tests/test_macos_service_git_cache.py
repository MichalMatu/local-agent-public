"""Real disposable bare Git tests for independent updater cache self-healing."""
from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from scripts import macos_host_service as service
from scripts import macos_service_git_cache as rebuild


class DisposableServiceGitCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="service-cache-rebuild-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.root.chmod(0o700)
        self.remote = self.root / "remote.git"
        self.source = self.root / "source"
        self.control = self.root / "host-updater"
        self.control.mkdir(mode=0o700)
        self.cache = self.control / "service.git"
        self.request = self.control / "requests" / "pending.json"
        self.request.parent.mkdir(mode=0o700)
        self.request.write_text('{"status":"claimed"}\n', encoding="utf-8")
        self.git("init", "--bare", "--initial-branch=agent-control", str(self.remote))
        self.git("clone", str(self.remote), str(self.source))
        self.git("config", "user.name", "Test", cwd=self.source)
        self.git("config", "user.email", "test@example.invalid", cwd=self.source)
        task = self.source / ".agent" / "tasks" / "immutable.json"
        task.parent.mkdir(parents=True)
        task.write_text('{"id":"immutable"}\n', encoding="utf-8")
        self.git("add", ".agent/tasks/immutable.json", cwd=self.source)
        self.git("commit", "-m", "original task", cwd=self.source)
        self.git("push", "origin", "agent-control", cwd=self.source)
        self.origin = str(self.remote)
        self.git("init", "--bare", str(self.cache))
        self.cache.chmod(0o700)
        self.git("-C", str(self.cache), "remote", "add", "origin", self.origin)
        self.git("-C", str(self.cache), "fetch", "--depth=1", "origin",
                 "+refs/heads/agent-control:refs/remotes/origin/agent-control")
        (self.cache / "shallow.lock").write_bytes(b"this is a broken disposable cache\n")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        result = subprocess.run(["git", *args], cwd=cwd or self.root,
                                capture_output=True, text=True, check=True, timeout=15)
        return result.stdout.strip()

    def test_current_boot_different_shallow_is_rebuilt_without_losing_requests(self) -> None:
        with mock.patch.object(rebuild, "_no_lock_holder", return_value=True):
            self.assertTrue(rebuild.rebuild_blocked_cache(self.cache, self.origin, service._run))
        self.assertFalse((self.cache / "shallow.lock").exists())
        self.assertEqual(self.request.read_text(), '{"status":"claimed"}\n')
        self.assertEqual(service._blob(self.cache, service._fetch(self.cache),
                                       ".agent/tasks/immutable.json"), {"id": "immutable"})
        self.assertEqual(list(self.control.glob(".service-cache-retired-*")), [])
        self.assertEqual(list(self.control.glob(".service-cache-prepare-*")), [])

    def test_rebuilt_cache_can_publish_without_replaying_original_task(self) -> None:
        with mock.patch.object(rebuild, "_no_lock_holder", return_value=True):
            rebuild.rebuild_blocked_cache(self.cache, self.origin, service._run)
        service._publish(self.cache, {".agent/service/response.json": {"status": "done"}})
        self.git("fetch", "origin", "agent-control", cwd=self.source)
        sha = self.git("rev-parse", "FETCH_HEAD", cwd=self.source)
        self.assertEqual(self.git("show", sha + ":.agent/tasks/immutable.json",
                                  cwd=self.source), '{"id":"immutable"}')
        self.assertEqual(self.git("show", sha + ":.agent/service/response.json",
                                  cwd=self.source), '{"status": "done"}')

    def test_network_failure_preserves_original_cache_and_request(self) -> None:
        original = (self.cache / "shallow.lock").stat().st_ino
        self.remote.rename(self.root / "unreachable.git")
        with mock.patch.object(rebuild, "_no_lock_holder", return_value=True):
            with self.assertRaises(RuntimeError):
                rebuild.rebuild_blocked_cache(self.cache, self.origin, service._run)
        self.assertEqual((self.cache / "shallow.lock").stat().st_ino, original)
        self.assertEqual(self.request.read_text(), '{"status":"claimed"}\n')
        self.assertEqual(list(self.control.glob(".service-cache-retired-*")), [])

    def test_wrong_origin_fails_without_replacing_cache(self) -> None:
        with mock.patch.object(rebuild, "_no_lock_holder", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "origin mismatch"):
                rebuild.rebuild_blocked_cache(self.cache, "https://github.com/other/repo.git",
                                             service._run)
        self.assertTrue((self.cache / "shallow.lock").exists())

    def test_active_lock_owner_blocks_recovery(self) -> None:
        with mock.patch.object(rebuild, "_no_lock_holder", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "active owner"):
                rebuild.rebuild_blocked_cache(self.cache, self.origin, service._run)
        self.assertTrue((self.cache / "shallow.lock").exists())

    def test_symlink_lock_never_unlinked(self) -> None:
        outside = self.root / "valuable.txt"
        outside.write_text("preserve", encoding="utf-8")
        (self.cache / "shallow.lock").unlink()
        (self.cache / "shallow.lock").symlink_to(outside)
        with self.assertRaisesRegex(RuntimeError, "untrusted"):
            rebuild.rebuild_blocked_cache(self.cache, self.origin, service._run)
        self.assertEqual(outside.read_text(encoding="utf-8"), "preserve")

    def test_unblocked_cache_does_not_rebuild(self) -> None:
        (self.cache / "shallow.lock").unlink()
        with mock.patch.object(rebuild, "_no_lock_holder") as ownership:
            self.assertFalse(rebuild.rebuild_blocked_cache(self.cache, self.origin, service._run))
        ownership.assert_not_called()

    def test_non_private_cache_is_not_reconstructed(self) -> None:
        self.cache.chmod(0o755)
        with self.assertRaisesRegex(RuntimeError, "untrusted"):
            rebuild.rebuild_blocked_cache(self.cache, self.origin, service._run)


class IndependentServicePollCacheRetryTests(unittest.TestCase):
    def test_only_watch_owned_turn_may_rebuild_after_git_128(self) -> None:
        cache = Path("/private/tmp/disposable-test-cache")
        with mock.patch.object(service, "_fetch", side_effect=[
            RuntimeError("service command failed: /usr/bin/git exit=128"),
            "a" * 40,
        ]) as fetch, mock.patch.object(
            rebuild, "rebuild_blocked_cache", return_value=True,
        ) as recovery:
            self.assertEqual(
                service._fetch_with_repair(cache, "https://github.com/owner/repo.git"),
                "a" * 40,
            )
        self.assertEqual(fetch.call_count, 2)
        recovery.assert_called_once()

    def test_no_lock_rethrows_original_git_error(self) -> None:
        cache = Path("/private/tmp/disposable-test-cache")
        with mock.patch.object(service, "_fetch",
                               side_effect=RuntimeError("service command failed: /usr/bin/git exit=128")
                               ) as fetch, mock.patch.object(
                                   rebuild, "rebuild_blocked_cache", return_value=False,
                               ):
            with self.assertRaisesRegex(RuntimeError, "exit=128"):
                service._fetch_with_repair(cache, "https://github.com/owner/repo.git")
        fetch.assert_called_once()

    def test_unrelated_git_error_is_not_repaired(self) -> None:
        with mock.patch.object(service, "_fetch", side_effect=RuntimeError("exit=1")
                               ), mock.patch.object(rebuild, "rebuild_blocked_cache") as repair:
            with self.assertRaisesRegex(RuntimeError, "exit=1"):
                service._fetch_with_repair(Path("/tmp/cache"), "origin")
        repair.assert_not_called()


if __name__ == "__main__":
    unittest.main()
