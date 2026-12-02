"""Offline Git transport / durable publication / no-replay contract tests."""
from __future__ import annotations

# ruff: noqa: E402 -- local source import setup in standalone test
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
# Child processes need the shared Linux core even in a minimal source fixture
# without the optional Debian adapter package under local-agent/linux_agent.
CHILD_PYTHONPATH = os.pathsep.join((str(ROOT.parent / "core"), str(ROOT)))
sys.path.insert(0, str(ROOT))
from linux_agent.agent import Agent
from linux_agent.git_transport import GitError
from linux_agent.foundation.state_io import read_bounded_state_file


def git(*args, cwd=None):
    return subprocess.run(["git", *(["-C", str(cwd)] if cwd else []), *args],
                          capture_output=True, text=True, check=True).stdout.strip()


class LinuxGitPilotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bare = self.root / "remote.git"
        self.writer = self.root / "writer"
        git("init", "--bare", str(self.bare))
        git("clone", str(self.bare), str(self.writer))
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@local.invalid",
            "commit", "--allow-empty", "-m", "init", cwd=self.writer)
        git("branch", "-M", "agent-control", cwd=self.writer)
        git("push", "-u", "origin", "agent-control", cwd=self.writer)
        self.config = {"version": 1, "host_id": "debian-n5105",
                       "installation_id": "123e4567-e89b-12d3-a456-426614174000",
                       "repository": str(self.bare), "branch": "agent-control",
                       "enabled": True,
                       "host_intake": {"enabled": True, "authorization": "github_writers"}}
        self.state = self.root / "state"
        self.agent = Agent(self.config, self.state)

    def send(self, task_id="linux-pilot-1", commands=None, output_policy="summary"):
        path = self.writer / f".agent/hosts/debian-n5105/supervisor/{self.config['installation_id']}/tasks/{task_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        task = {"version": 1, "id": task_id, "target_host_id": "debian-n5105",
                "target_installation_id": self.config["installation_id"],
                "cwd": str(self.root), "commands": commands or ["printf done"],
                "resources": [], "command_timeout": 3, "idle_timeout": 3,
                "task_timeout": 65, "memory_limit_mb": 256,
                "output_policy": output_policy}
        path.write_text(json.dumps(task))
        git("add", str(path.relative_to(self.writer)), cwd=self.writer)
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@local.invalid",
            "commit", "-m", "enqueue " + task_id, cwd=self.writer)
        git("push", cwd=self.writer)
        return task

    def test_compact_git_result_fences_new_ledger_even_with_reintroduced_task(self):
        from linux_agent.runtime.task_contract import task_digest
        marker = self.root / "do-not-replay"
        task = self.send(task_id="retired", commands=[f"printf x >> '{marker}'"])
        self.assertEqual(self.agent.once()["status"], "done")
        git("pull", "--ff-only", cwd=self.writer)
        root = self.writer / self.agent.transport.prefix
        result_path = root / "task-results/retired.json"
        oid = git("hash-object", str(result_path), cwd=self.writer)
        result_path.write_text(json.dumps({
            "version": 2, "id": "retired", "status": "done",
            "target_host_id": self.config["host_id"],
            "target_installation_id": self.config["installation_id"],
            "task_digest": task_digest(task), "result_oid": oid,
        }))
        (root / "tasks/retired.json").unlink()
        git("add", "-A", cwd=self.writer)
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@local.invalid",
            "commit", "-m", "fixture compact completion", cwd=self.writer)
        git("push", cwd=self.writer)
        self.send(task_id="retired", commands=[f"printf x >> '{marker}'"])
        # Independent state has no old local claim or receipt, so the
        # remote completion itself must prevent execution.
        fresh_state = self.root / "fresh"
        fresh_state.mkdir(mode=0o700)
        agent = Agent(self.config, fresh_state)
        self.assertEqual(agent.once()["status"], "idle")
        self.assertFalse(agent._claim_path("retired").exists())
        self.assertEqual(marker.read_text(), "x")

    def test_compact_completion_matches_local_spool_without_republication(self):
        marker = self.root / "compact-no-replay"
        self.send(task_id="compact", commands=[f"printf x >> '{marker}'"])
        self.assertEqual(self.agent.once()["status"], "done")
        git("pull", "--ff-only", cwd=self.writer)
        path = self.writer / self.agent.transport.prefix / "task-results/compact.json"
        original = path.read_bytes()
        full = json.loads(original)
        receipt = {k: full[k] for k in ("id", "status", "target_host_id",
                                       "target_installation_id", "task_digest")}
        receipt.update(version=2, result_oid=git("hash-object", str(path), cwd=self.writer))
        def publish_receipt(record):
            path.write_text(json.dumps(record))
            git("add", str(path.relative_to(self.writer)), cwd=self.writer)
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@local.invalid",
                "commit", "-m", "compact completion", cwd=self.writer)
            git("push", cwd=self.writer)
        publish_receipt(receipt)
        self.agent.transport.refresh()
        self.assertEqual(self.agent.publish_pending(remote_refreshed=True), 1)
        self.agent.transport.publish("compact", original)
        self.assertEqual(self.agent.transport.remote_result("compact"), path.read_bytes())
        self.assertEqual(marker.read_text(), "x")
        self.assertEqual(self.agent._spool_path("compact").read_bytes(), original)
        publish_receipt({**receipt, "result_oid": "0" * 40})
        with self.assertRaisesRegex(GitError, "immutable remote result conflict"):
            self.agent.publish_pending()
        self.assertEqual(marker.read_text(), "x")

    def test_unsupported_output_policy_is_failed_before_executor_and_never_replayed(self):
        marker = self.root / "forbidden-output-policy"
        self.send(commands=[f"touch {marker}"], output_policy="full")
        with mock.patch.object(self.agent, "_execute") as execute:
            self.assertEqual(self.agent.once()["status"], "failed")
            self.assertEqual(self.agent.once()["status"], "idle")
        execute.assert_not_called()
        result = json.loads(self.agent._spool_path("linux-pilot-1").read_bytes())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["result"]["reason"], "invalid_task_file")
        self.assertFalse(marker.exists())

    def test_dangling_stop_symlink_blocks_git_task_without_claim(self):
        marker = self.root / "forbidden.txt"
        self.send(commands=[f"touch {marker}"])
        self.state.mkdir(mode=0o700)
        (self.state / "EMERGENCY_STOP").symlink_to(self.root / "missing-stop-target")
        self.assertEqual(self.agent.once()["status"], "disabled")
        self.assertFalse(marker.exists())
        self.assertFalse(self.agent._claim_path("linux-pilot-1").exists())

    def test_daemon_lock_symlink_is_refused_without_touching_target(self):
        self.state.mkdir(mode=0o700)
        target = self.root / "unrelated"
        target.write_text("preserve me")
        (self.state / "agent.lock").symlink_to(target)
        with self.assertRaises((ValueError, OSError)):
            self.agent.once()
        self.assertEqual(target.read_text(), "preserve me")

    def test_daemon_lock_fifo_and_writable_or_linked_file_are_refused(self):
        self.state.mkdir(mode=0o700)
        lock = self.state / "agent.lock"
        os.mkfifo(lock, 0o600)
        with self.assertRaisesRegex(ValueError, "unsafe daemon lock"):
            self.agent.once()
        lock.unlink()
        lock.write_text("")
        lock.chmod(0o620)
        with self.assertRaisesRegex(ValueError, "unsafe daemon lock"):
            self.agent.once()
        lock.chmod(0o600)
        os.link(lock, self.root / "other-lock")
        with self.assertRaisesRegex(ValueError, "unsafe daemon lock"):
            self.agent.once()

    def test_stop_inspection_error_fails_closed(self):
        with mock.patch.object(Path, "lstat", side_effect=PermissionError("denied")):
            with self.assertRaises(PermissionError):
                self.agent.disabled()

    def test_published_spools_need_one_remote_fetch_per_pass(self):
        """N retained results must not trigger N network fetches each poll."""
        from unittest import mock

        for n in range(3):
            if n:
                git("pull", "--ff-only", cwd=self.writer)
            self.send(task_id=f"batch-publish-{n}", commands=["printf done"])
            self.assertEqual(self.agent.once()["status"], "done")

        spools = sorted((self.state / "results").glob("*.json"))
        self.assertEqual(len(spools), 3)
        before = [p.read_bytes() for p in spools]
        # Retained results must be compared by one remote tree listing, NOT
        # by N individual ls-tree/cat-file subprocesses on every idle poll.
        with (mock.patch.object(
            self.agent.transport, "refresh", wraps=self.agent.transport.refresh
        ) as refresh,
              mock.patch.object(
                  self.agent.transport, "remote_result_objects",
                  wraps=self.agent.transport.remote_result_objects
              ) as tree,
              mock.patch.object(
                  self.agent.transport, "_blob",
                  side_effect=AssertionError("per-result Git lookup")
              )):
            self.assertEqual(self.agent.publish_pending(), 3)
            self.assertEqual(refresh.call_count, 1)
            self.assertEqual(tree.call_count, 1)
        self.assertEqual([p.read_bytes() for p in spools], before)

    def _retention_fixture(self, statuses):
        self.state.mkdir(mode=0o700, exist_ok=True)
        remote = {}
        for index, status in enumerate(statuses):
            tid = f"retention-{index:03d}"
            digest = "a" * 64
            self.agent.claim(tid, digest)
            self.agent.spool({
                "version": 1, "id": tid, "status": status,
                "target_host_id": self.config["host_id"],
                "target_installation_id": self.config["installation_id"],
                "task_digest": digest, "result": {"id": tid, "status": status},
            })
            path = self.agent._spool_path(tid)
            os.utime(path, ns=(index + 1, index + 1))
            data = path.read_bytes()
            remote[tid] = ("100644", "blob", self.agent.transport.git_blob_oid(data, "0" * 40))
        return remote

    def test_host_retention_50_keeps_unknown_claims_and_newest_terminal(self):
        remote = self._retention_fixture(["done"] * 54 + ["unknown", "failed"])
        with mock.patch.object(self.agent.transport, "remote_result_objects", return_value=remote):
            self.agent.publish_pending(remote_refreshed=True)
            self.assertEqual(len(list((self.state / "results").glob("*.json"))), 56)
            self.config["host_result_compaction_enabled"] = True
            self.agent.publish_pending(remote_refreshed=True)
        self.assertEqual(len(list((self.state / "results").glob("*.json"))), 51)
        self.assertEqual(len(list((self.state / "retired-results").glob("*.json"))), 5)
        self.assertEqual(len(list((self.state / "claims").glob("*.json"))), 56)
        self.assertTrue(self.agent._spool_path("retention-054").exists())
        self.assertFalse(self.agent._spool_path("retention-004").exists())
        self.assertTrue(self.agent._spool_path("retention-005").exists())
        restarted = Agent(self.config, self.state)
        self.assertEqual(restarted.recover(), 0)
        self.assertEqual(restarted._retired_receipt("retention-000")["status"], "done")
        with self.assertRaisesRegex(ValueError, "cannot be recreated"):
            restarted.spool({"id": "retention-000", "status": "unknown"})

    def test_host_retention_missing_claim_does_not_allow_replay(self):
        self.config.update(host_result_compaction_enabled=True, host_result_retention=1)
        remote = self._retention_fixture(["done", "done"])
        with mock.patch.object(self.agent.transport, "remote_result_objects", return_value=remote):
            self.agent.publish_pending(remote_refreshed=True)
        task_id = "retention-000"
        with self.assertRaisesRegex(ValueError, "cannot be claimed again"):
            self.agent.claim(task_id, "b" * 64)
        self.agent._claim_path(task_id).unlink()
        with self.assertRaisesRegex(ValueError, "invalid retired result or claim"):
            Agent(self.config, self.state).claim(task_id, "b" * 64)
        self.assertFalse(self.agent._claim_path(task_id).exists())
        self.assertFalse(self.agent._spool_path(task_id).exists())

    def test_host_retention_unconfirmed_result_is_not_removed(self):
        self.config.update(host_result_compaction_enabled=True, host_result_retention=1)
        remote = self._retention_fixture(["done", "done", "done"])
        remote.pop("retention-000")
        with (mock.patch.object(self.agent.transport, "remote_result_objects", return_value=remote),
              mock.patch.object(self.agent.transport, "publish") as publish):
            self.agent.publish_pending(remote_refreshed=True)
        publish.assert_called_once()
        self.assertTrue(self.agent._spool_path("retention-000").exists())
        self.assertFalse(self.agent._spool_path("retention-001").exists())
        self.assertTrue(self.agent._spool_path("retention-002").exists())

    def test_host_retention_crash_after_receipt_and_corrupt_receipt(self):
        self.config.update(host_result_compaction_enabled=True, host_result_retention=1)
        remote = self._retention_fixture(["done", "done"])
        original = Path.unlink
        def fail_one(path, *args, **kwargs):
            if path == self.agent._spool_path("retention-000"):
                raise OSError("simulated interruption before unlink")
            return original(path, *args, **kwargs)
        with mock.patch.object(self.agent.transport, "remote_result_objects", return_value=remote):
            with mock.patch.object(Path, "unlink", fail_one):
                with self.assertRaisesRegex(OSError, "simulated interruption"):
                    self.agent.publish_pending(remote_refreshed=True)
            self.assertTrue(self.agent._spool_path("retention-000").exists())
            self.assertIsNotNone(self.agent._retired_receipt("retention-000"))
            self.agent.publish_pending(remote_refreshed=True)
        self.assertFalse(self.agent._spool_path("retention-000").exists())
        receipt = self.agent._retired_path("retention-000")
        receipt.write_text("{}")
        with self.assertRaisesRegex(ValueError, "invalid retired result"):
            Agent(self.config, self.state).recover()
        self.assertFalse(self.agent._spool_path("retention-000").exists())

    def test_retired_recovery_cache_avoids_reads_and_revalidates_changes(self):
        self.config.update(host_result_compaction_enabled=True, host_result_retention=1)
        remote = self._retention_fixture(["done"] * 55)
        with mock.patch.object(self.agent.transport, "remote_result_objects", return_value=remote):
            self.agent.publish_pending(remote_refreshed=True)
        from linux_agent import agent as module
        with mock.patch.object(module, "read_bounded_state_file",
                               wraps=module.read_bounded_state_file) as read:
            self.assertEqual(self.agent.recover(), 0)
            self.assertEqual(read.call_count, 108)
            read.reset_mock()
            self.assertEqual(self.agent.recover(), 0)
            self.assertEqual(read.call_count, 0)
            receipt = self.agent._retired_path("retention-000")
            receipt.write_text("{}")
            with self.assertRaisesRegex(ValueError, "invalid retired result"):
                self.agent.recover()
            self.assertFalse(self.agent._spool_path("retention-000").exists())

    def test_retired_recovery_cache_bounded_and_expires(self):
        self.config.update(host_result_compaction_enabled=True, host_result_retention=1)
        remote = self._retention_fixture(["done"] * 5)
        with mock.patch.object(self.agent.transport, "remote_result_objects", return_value=remote):
            self.agent.publish_pending(remote_refreshed=True)
        from linux_agent import agent as module
        with (mock.patch.object(module, "RECOVERY_CACHE_MAX", 2),
              mock.patch.object(module.time, "monotonic", return_value=100.0) as clock,
              mock.patch.object(module, "read_bounded_state_file",
                                wraps=module.read_bounded_state_file) as read):
            self.assertEqual(self.agent.recover(), 0)
            self.assertEqual(len(self.agent._recovery_cache), 2)
            self.assertEqual(read.call_count, 8)
            read.reset_mock()
            self.assertEqual(self.agent.recover(), 0)
            self.assertEqual(read.call_count, 4)
            clock.return_value += module.RECOVERY_CACHE_TTL + 1
            read.reset_mock()
            self.assertEqual(self.agent.recover(), 0)
            self.assertEqual(read.call_count, 8)
        self.agent._claim_path("retention-000").write_text("{}")
        with self.assertRaisesRegex(ValueError, "invalid retired result"):
            self.agent.recover()

    def test_host_retention_config_and_remote_conflict(self):
        for invalid in (True, 0, -1, 1001, "50"):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ValueError, "host_result_retention"):
                    Agent({**self.config, "host_result_retention": invalid}, self.state)
        self.config.update(host_result_compaction_enabled=True, host_result_retention=1)
        remote = self._retention_fixture(["done", "done"])
        remote["retention-000"] = ("100644", "blob", "0" * 40)
        with mock.patch.object(self.agent.transport, "remote_result_objects", return_value=remote):
            with self.assertRaisesRegex(GitError, "immutable remote result conflict"):
                self.agent.publish_pending(remote_refreshed=True)
        self.assertTrue(self.agent._spool_path("retention-000").exists())
        self.assertFalse(self.agent._retired_path("retention-000").exists())

    def test_publication_cache_rechecks_metadata_remote_and_expiry(self):
        self.send(task_id="cached")
        self.assertEqual(self.agent.once()["status"], "done")
        self.assertEqual(self.agent.publish_pending(), 1)
        self.assertIn("cached", self.agent._publication_cache)
        with mock.patch.object(self.agent, "_verified_spool_bytes",
                               wraps=self.agent._verified_spool_bytes) as verify:
            self.assertEqual(self.agent.publish_pending(), 1)
            verify.assert_not_called()
            # Expiry requires full byte/claim verification even if unchanged.
            fp, _ = self.agent._publication_cache["cached"]
            self.agent._publication_cache["cached"] = (fp, -1e12)
            self.assertEqual(self.agent.publish_pending(), 1)
            self.assertEqual(verify.call_count, 1)
        claim = self.agent._claim_path("cached")
        old = claim.stat()
        original = claim.read_bytes()
        changed = original.replace(b"execution_may_have_started", b"execution_may_have_stoppED")
        self.assertNotEqual(changed, original)
        self.assertEqual(len(changed), len(original))
        claim.write_bytes(changed)
        os.utime(claim, ns=(old.st_atime_ns, old.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, "invalid durable result"):
            self.agent.publish_pending()
        self.assertNotIn("cached", self.agent._publication_cache)
        claim.write_bytes(original)
        self.assertEqual(self.agent.publish_pending(), 1)
        with mock.patch.object(self.agent.transport, "remote_result_objects",
                               return_value={"cached": ("100644", "blob", "0" * 40)}):
            with self.assertRaisesRegex(GitError, "immutable remote result conflict"):
                self.agent.publish_pending()

    def test_publication_cache_missing_remote_republishes_without_replay(self):
        self.send(task_id="cached")
        self.assertEqual(self.agent.once()["status"], "done")
        self.assertEqual(self.agent.publish_pending(), 1)
        original = self.agent._spool_path("cached").read_bytes()
        with (mock.patch.object(self.agent.transport, "remote_result_objects",
                                return_value={}),
              mock.patch.object(self.agent.transport, "publish") as publish):
            self.assertEqual(self.agent.publish_pending(), 1)
            publish.assert_called_once_with("cached", original)
        self.assertNotIn("cached", self.agent._publication_cache)
        self.assertEqual(Agent(self.config, self.state)._publication_cache, {})

    def test_publication_cache_rejects_missing_claim_and_modified_result(self):
        self.send(task_id="cached")
        self.assertEqual(self.agent.once()["status"], "done")
        self.assertEqual(self.agent.publish_pending(), 1)
        claim = self.agent._claim_path("cached")
        original = claim.read_bytes()
        claim.unlink()
        with self.assertRaisesRegex(ValueError, "invalid durable result"):
            self.agent.publish_pending()
        self.assertNotIn("cached", self.agent._publication_cache)
        claim.write_bytes(original)
        self.assertEqual(self.agent.publish_pending(), 1)
        spool = self.agent._spool_path("cached")
        value = json.loads(spool.read_bytes())
        value["result"]["unexpected"] = "changed"
        spool.write_text(json.dumps(value))
        with self.assertRaisesRegex(GitError, "immutable remote result conflict"):
            self.agent.publish_pending()
        self.assertNotIn("cached", self.agent._publication_cache)

    def test_publication_cache_is_bounded_and_rejects_replaced_spool(self):
        for n in range(2):
            if n:
                git("pull", "--ff-only", cwd=self.writer)
            self.send(task_id=f"cap-{n}")
            self.assertEqual(self.agent.once()["status"], "done")
        self.agent._publication_cache.clear()
        with mock.patch("linux_agent.agent.PUBLICATION_CACHE_MAX", 1):
            self.assertEqual(self.agent.publish_pending(), 2)
            self.assertEqual(len(self.agent._publication_cache), 1)
            with mock.patch.object(self.agent, "_verified_spool_bytes",
                                   wraps=self.agent._verified_spool_bytes) as verify:
                self.assertEqual(self.agent.publish_pending(), 2)
                self.assertEqual(verify.call_count, 1)
        cached_id, = self.agent._publication_cache
        spool = self.agent._spool_path(cached_id)
        spool.unlink()
        spool.symlink_to(self.root / "missing")
        with self.assertRaisesRegex(ValueError, "invalid durable result"):
            self.agent.publish_pending()
        self.assertNotIn(cached_id, self.agent._publication_cache)

    def test_result_tree_object_mismatch_fails_closed_without_replay(self):
        marker = self.root / "do-not-repeat"
        self.send(task_id="sealed", commands=[f"printf x >> '{marker}'"])
        self.assertEqual(self.agent.once()["status"], "done")
        spool = self.agent._spool_path("sealed")
        original = spool.read_bytes()
        with mock.patch.object(
            self.agent.transport, "remote_result_objects",
            return_value={"sealed": ("100644", "blob", "0" * 40)},
        ):
            with self.assertRaisesRegex(GitError, "immutable remote result conflict"):
                self.agent.publish_pending()
        self.assertEqual(spool.read_bytes(), original)
        self.assertEqual(marker.read_text(), "x")
        self.assertEqual(self.agent.once()["status"], "idle")
        self.assertEqual(marker.read_text(), "x")

    def test_result_tree_symlink_refused_without_republishing(self):
        self.send(task_id="sealed")
        self.assertEqual(self.agent.once()["status"], "done")
        with mock.patch.object(
            self.agent.transport, "remote_result_objects",
            return_value={"sealed": ("120000", "blob", "0" * 40)},
        ):
            with self.assertRaisesRegex(GitError, "immutable remote result conflict"):
                self.agent.publish_pending()

    def test_idle_cycle_uses_one_refresh_and_does_not_reinspect_claimed(self):
        self.send(task_id="existing")
        self.assertEqual(self.agent.once()["status"], "done")
        self.assertEqual(self.agent.once()["status"], "idle")
        with (mock.patch.object(self.agent.transport, "refresh",
                                wraps=self.agent.transport.refresh) as refresh,
              mock.patch.object(self.agent.transport, "_blob",
                                wraps=self.agent.transport._blob) as blobs):
            self.assertEqual(self.agent.once()["status"], "idle")
        self.assertEqual(refresh.call_count, 1)
        self.assertFalse(any("/tasks/existing.json" in c.args[0]
                             for c in blobs.call_args_list))

    def test_pending_payloads_are_read_only_as_consumed(self):
        for task_id in ("batch-c", "batch-a", "batch-b"):
            self.send(task_id=task_id)
        self.agent.transport.refresh()
        with mock.patch.object(
            self.agent.transport, "pending_task", wraps=self.agent.transport.pending_task
        ) as pending:
            candidates = self.agent.transport.task_candidates(skip_ids={"batch-a"})
            self.assertEqual(pending.call_count, 0)
            first_id, raw = next(candidates)
            self.assertEqual(first_id, "batch-b")
            self.assertEqual(json.loads(raw)["id"], first_id)
            self.assertEqual(pending.call_count, 1)
            second_id, _ = next(candidates)
            self.assertEqual(second_id, "batch-c")
            self.assertEqual(pending.call_count, 2)
            with self.assertRaises(StopIteration):
                next(candidates)

    def test_large_backlog_does_not_read_later_payloads_before_first_task(self):
        for task_id in ("queued-c", "queued-b", "queued-a"):
            self.send(task_id=task_id)
        with mock.patch.object(
            self.agent.transport, "_blob", wraps=self.agent.transport._blob
        ) as blobs:
            self.assertEqual(self.agent.once()["id"], "queued-a")
        paths = [call.args[0] for call in blobs.call_args_list]
        self.assertFalse(any(p.endswith("/queued-b.json") or p.endswith("/queued-c.json")
                             for p in paths))
        self.assertEqual(self.agent.once()["id"], "queued-b")
        self.assertEqual(self.agent.once()["id"], "queued-c")
        self.assertEqual(self.agent.once()["status"], "idle")

    def test_single_pending_task_recheck_avoids_full_rescan(self):
        self.send(task_id="fresh")
        with mock.patch.object(
            self.agent.transport, "task_candidates",
            wraps=self.agent.transport.task_candidates
        ) as scan:
            self.assertEqual(self.agent.once()["status"], "done")
        self.assertEqual(scan.call_count, 1)

    def test_task_completion_reuses_preclaim_refresh_without_weakening_publish(self):
        self.send(task_id="fastpath-fresh-publish", commands=["printf safe"])
        with mock.patch.object(
            self.agent.transport, "refresh", wraps=self.agent.transport.refresh
        ) as refresh:
            out = self.agent.once()
        self.assertEqual(out["status"], "done")
        # One intake fetch, one preclaim verification, one independent
        # prepush refresh and one postpush confirmation; no fifth fetch
        # solely for the newly-created durable spool.
        self.assertEqual(refresh.call_count, 4)
        git("pull", "--ff-only", cwd=self.writer)
        path = self.writer / (
            f".agent/hosts/debian-n5105/supervisor/"
            f"{self.config['installation_id']}/task-results/fastpath-fresh-publish.json"
        )
        self.assertEqual(json.loads(path.read_text())["status"], "done")
        self.assertEqual(self.agent.once()["status"], "idle")

    def test_adaptive_poll_tiers_are_bounded(self):
        self.assertEqual(Agent.adaptive_delay(8, None, 100), 8)
        self.assertEqual(Agent.adaptive_delay(8, 99, 100), 2)
        self.assertEqual(Agent.adaptive_delay(8, 60, 100), 5)
        self.assertEqual(Agent.adaptive_delay(8, 0, 1000), 8)
        self.assertEqual(Agent.adaptive_delay(2, 60, 100), 2)

    def test_serve_drains_completed_backlog_without_sleep_or_outage_spin(self):
        seen = []
        statuses = iter([
            {"status": "done"}, {"status": "failed"},
            {"status": "idle"}, {"status": "done"},
        ])
        def pause(seconds):
            seen.append(seconds)
            if len(seen) == 4:
                self.agent.request_stop()
            return False
        with (
            mock.patch.object(self.agent, "_once_locked",
                              side_effect=lambda: next(statuses)),
            mock.patch.object(self.agent.stop_requested, "wait", side_effect=pause),
        ):
            self.agent.serve(poll_seconds=8, adaptive=True)
        self.assertEqual(seen[:2], [0.0, 0.0])
        self.assertGreater(seen[2], 0)
        self.assertEqual(seen[3], 0.0)

    def test_serve_git_outage_still_backs_off(self):
        seen = []
        def pause(seconds):
            seen.append(seconds)
            self.agent.request_stop()
            return False
        with (
            mock.patch.object(self.agent, "_once_locked", side_effect=GitError("offline")),
            mock.patch.object(self.agent.stop_requested, "wait", side_effect=pause),
        ):
            self.agent.serve(poll_seconds=8, adaptive=True)
        self.assertEqual(seen, [8])

    def test_git_roundtrip_and_no_replay(self):
        marker = self.root / "marker"
        self.send(commands=[f"printf x >> '{marker}'"])
        first = self.agent.once()
        self.assertEqual(first["status"], "done")
        self.assertEqual(self.agent.once()["status"], "idle")
        self.assertEqual(marker.read_text(), "x")
        git("pull", "--ff-only", cwd=self.writer)
        result = self.writer / f".agent/hosts/debian-n5105/supervisor/{self.config['installation_id']}/task-results/linux-pilot-1.json"
        self.assertEqual(json.loads(result.read_text())["status"], "done")

    def test_stale_claim_unknown_not_reexecuted(self):
        marker = self.root / "marker"
        self.send(commands=[f"printf x >> '{marker}'"])
        self.state.mkdir(mode=0o700, parents=True)
        self.agent.claim("linux-pilot-1", "1234")
        result = self.agent.once()
        self.assertEqual(result["status"], "idle")
        self.assertFalse(marker.exists())
        git("pull", "--ff-only", cwd=self.writer)
        path = self.writer / f".agent/hosts/debian-n5105/supervisor/{self.config['installation_id']}/task-results/linux-pilot-1.json"
        self.assertEqual(json.loads(path.read_text())["status"], "unknown")

    def test_unsupported_mutation_rejected_before_effects(self):
        marker = self.root / "marker"
        self.send(commands=[f"printf x >> '{marker}'"])
        path = self.writer / f".agent/hosts/debian-n5105/supervisor/{self.config['installation_id']}/tasks/linux-pilot-1.json"
        t = json.loads(path.read_text())
        t["writes"] = [{"path":"x","content":"y"}]
        path.write_text(json.dumps(t))
        git("add", str(path.relative_to(self.writer)), cwd=self.writer)
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@local.invalid",
            "commit", "-m", "invalid task", cwd=self.writer)
        git("push", cwd=self.writer)
        out = self.agent.once()
        self.assertEqual(out["reason"], "invalid_task_file")
        self.assertFalse(marker.exists())

    def test_unimplemented_stages_rejected_before_effects(self):
        marker = self.root / "unsafe-stage"
        self.send(commands=["printf allowed"])
        path = self.writer / f".agent/hosts/debian-n5105/supervisor/{self.config['installation_id']}/tasks/linux-pilot-1.json"
        task = json.loads(path.read_text())
        task["verify_commands"] = [f"touch '{marker}'"]
        path.write_text(json.dumps(task))
        git("add", str(path.relative_to(self.writer)), cwd=self.writer)
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@local.invalid",
            "commit", "-m", "unimplemented verification", cwd=self.writer)
        git("push", cwd=self.writer)
        out = self.agent.once()
        self.assertEqual(out["reason"], "invalid_task_file")
        self.assertFalse(marker.exists())

    def test_named_resource_conflict_fails_before_claim_and_retries(self):
        from linux_agent.resources import machine_resource_lease, resource_lock_dir
        marker = self.root / "resource-effects"
        self.send(commands=[f"touch '{marker}'"])
        path = self.writer / f".agent/hosts/debian-n5105/supervisor/{self.config['installation_id']}/tasks/linux-pilot-1.json"
        task = json.loads(path.read_text())
        task["resources"] = ["usb"]
        path.write_text(json.dumps(task))
        git("add", str(path.relative_to(self.writer)), cwd=self.writer)
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@local.invalid",
            "commit", "-m", "resource task", cwd=self.writer)
        git("push", cwd=self.writer)
        self.state.mkdir(mode=0o700, parents=True)
        with machine_resource_lease(task, lock_dir=resource_lock_dir(self.state), command_env={}):
            status = self.agent.once()
            self.assertEqual(status["status"], "resource_busy")
            self.assertFalse(marker.exists())
            self.assertFalse(self.agent._claim_path(task["id"]).exists())
        self.assertEqual(self.agent.once()["status"], "done")
        self.assertTrue(marker.exists())

    def test_machine_lease_excludes_named_resource_task(self):
        from linux_agent.resources import machine_resource_lease, resource_lock_dir
        self.send()
        self.state.mkdir(mode=0o700, parents=True)
        with machine_resource_lease(
            {"resources": ["machine"]},
            lock_dir=resource_lock_dir(self.state), command_env={}
        ):
            self.assertEqual(self.agent.once()["status"], "resource_busy")
            self.assertFalse(self.agent._claim_path("linux-pilot-1").exists())
        self.assertEqual(self.agent.once()["status"], "done")

    @unittest.skipUnless(sys.platform.startswith('linux'),
                         'requires native Linux process and Git outage semantics')
    def test_real_worker_sigkill_recovers_orphan_without_replay(self):
        """Kill actual Python runner while a child holds the inherited task lease."""
        import time
        from linux_agent.execution_recovery import lease_is_busy, recover_task_lease
        from linux_agent.foundation.process import execution_lease_path
        marker = self.root / "sigkill-executed"
        started = self.root / "sigkill-started"
        self.send(commands=[f"printf x >> '{marker}'; touch '{started}'; sleep 25"])
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        lease = execution_lease_path(
            self.state / "locks" / "host-execution", "host-task:linux-pilot-1"
        )
        env = dict(os.environ, PYTHONPATH=CHILD_PYTHONPATH)
        code = (
            "from pathlib import Path; from linux_agent.agent import Agent; "
            f"config={self.config!r}; state=Path({str(self.state)!r}); "
            "Agent(config,state).once()"
        )
        runner = subprocess.Popen(
            [sys.executable, "-c", code], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 12
            while not started.exists() and time.monotonic() < deadline:
                if runner.poll() is not None:
                    break
                time.sleep(0.05)
            self.assertTrue(started.exists(), "child command never started")
            runner.kill()
            runner.wait(timeout=5)
            deadline = time.monotonic() + 3
            while not lease_is_busy(lease) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(lease_is_busy(lease), "orphan lock did not survive SIGKILL")
            self.assertEqual(self.agent.once()["status"], "idle")
            self.assertFalse(lease_is_busy(lease))
            self.assertEqual(marker.read_text(), "x")
            git("pull", "--ff-only", cwd=self.writer)
            result_path = self.writer / (
                ".agent/hosts/debian-n5105/supervisor/"
                f"{self.config['installation_id']}/task-results/linux-pilot-1.json"
            )
            self.assertEqual(json.loads(result_path.read_text())["status"], "unknown")
            self.assertEqual(self.agent.once()["status"], "idle")
            self.assertEqual(marker.read_text(), "x")
        finally:
            if runner.poll() is None:
                runner.kill()
                runner.wait(timeout=5)
            if lease_is_busy(lease):
                recover_task_lease(lease)

    def test_corrupt_claim_never_fabricates_unknown_or_replays(self):
        marker = self.root / "claim-corruption-effect"
        self.send(commands=[f"touch '{marker}'"])
        self.state.mkdir(mode=0o700, parents=True)
        self.agent.claim("linux-pilot-1", "1234")
        claim = self.agent._claim_path("linux-pilot-1")
        valid = json.loads(claim.read_text())
        cases = {
            "duplicate_digest": (
                '{"version":1,"id":"linux-pilot-1","status":'
                '"execution_may_have_started","task_digest":"1234",'
                '"task_digest":"replaced"}'
            ),
            "altered_status": json.dumps({**valid, "status": "done"}),
            "altered_version": json.dumps({**valid, "version": 2}),
            "extra_field": json.dumps({**valid, "unexpected": True}),
            "non_object": "[]",
            "truncated": '{"version":',
            "oversized": " " * 5000,
        }
        for label, invalid in cases.items():
            with self.subTest(case=label):
                claim.write_text(invalid)
                with self.assertRaisesRegex(ValueError, "corrupt claim"):
                    Agent(self.config, self.state).once()
                self.assertFalse(self.agent._spool_path("linux-pilot-1").exists())
                self.assertFalse(marker.exists())
        claim.write_text(json.dumps(valid))
        self.assertEqual(Agent(self.config, self.state).once()["status"], "idle")
        self.assertFalse(marker.exists())
        git("pull", "--ff-only", cwd=self.writer)
        remote = self.writer / (
            ".agent/hosts/debian-n5105/supervisor/"
            f"{self.config['installation_id']}/task-results/linux-pilot-1.json"
        )
        self.assertEqual(json.loads(remote.read_text())["status"], "unknown")

    def test_remote_result_collision_keeps_original_spool_and_no_replay(self):
        marker = self.root / "conflicting-remote-effect"
        self.send(commands=[f"printf x >> '{marker}'"])
        original_publish = self.agent.transport.publish
        self.agent.transport.publish = lambda *_: (_ for _ in ()).throw(
            GitError("simulated offline publication")
        )
        try:
            with self.assertRaises(GitError):
                self.agent.once()
        finally:
            self.agent.transport.publish = original_publish
        spool = self.agent._spool_path("linux-pilot-1")
        original_bytes = spool.read_bytes()
        self.assertEqual(marker.read_text(), "x")
        remote = self.writer / (
            ".agent/hosts/debian-n5105/supervisor/"
            f"{self.config['installation_id']}/task-results/linux-pilot-1.json"
        )
        remote.parent.mkdir(parents=True, exist_ok=True)
        remote.write_text('{"status":"conflict"}\\n')
        git("add", str(remote.relative_to(self.writer)), cwd=self.writer)
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@local.invalid",
            "commit", "-m", "independent conflicting result", cwd=self.writer)
        git("push", cwd=self.writer)
        with self.assertRaisesRegex(GitError, "immutable remote result conflict"):
            Agent(self.config, self.state).once()
        self.assertEqual(spool.read_bytes(), original_bytes)
        self.assertTrue(self.agent._claim_path("linux-pilot-1").exists())
        self.assertEqual(marker.read_text(), "x")
        self.assertEqual(remote.read_text(), '{"status":"conflict"}\\n')

    @unittest.skipUnless(sys.platform.startswith('linux'),
                         'requires native Linux process and Git outage semantics')
    def test_serve_sigterm_cancels_inflight_to_unknown(self):
        import signal
        import time
        started = self.root / "service-started"
        marker = self.root / "service-effect"
        self.send(commands=[f"printf x >> '{marker}'; touch '{started}'; sleep 20"])
        config = self.root / "private-config.json"
        config.write_text(json.dumps(self.config))
        config.chmod(0o600)
        env = dict(os.environ, PYTHONPATH=CHILD_PYTHONPATH)
        runner = subprocess.Popen(
            [sys.executable, "-m", "linux_agent", "--config", str(config),
             "--state", str(self.state), "serve"],
            env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 10
            while not started.exists() and time.monotonic() < deadline:
                if runner.poll() is not None:
                    break
                time.sleep(0.05)
            self.assertTrue(started.exists(), "service child did not start")
            runner.send_signal(signal.SIGTERM)
            self.assertEqual(runner.wait(timeout=10), 0)
            self.assertEqual(marker.read_text(), "x")
            git("pull", "--ff-only", cwd=self.writer)
            result = self.writer / (
                ".agent/hosts/debian-n5105/supervisor/"
                f"{self.config['installation_id']}/task-results/linux-pilot-1.json"
            )
            self.assertEqual(json.loads(result.read_text())["status"], "unknown")
            self.assertEqual(self.agent.once()["status"], "idle")
        finally:
            if runner.poll() is None:
                runner.kill()
                runner.wait(timeout=5)
            from linux_agent.execution_recovery import recover_task_lease, lease_is_busy
            from linux_agent.foundation.process import execution_lease_path
            lock = execution_lease_path(
                self.state / "locks" / "host-execution", "host-task:linux-pilot-1"
            )
            if lease_is_busy(lock):
                recover_task_lease(lock)

    @unittest.skipUnless(sys.platform.startswith('linux'),
                         'requires native Linux process and Git outage semantics')
    def test_separate_serve_process_survives_real_local_git_outage(self):
        """No systemd: real Python serve process, missing bare Git, same PID recovers."""
        import signal
        import time

        marker = self.root / "external-process-effect"
        missing_remote = self.root / "remote-unavailable.git"
        self.send(commands=[
            f"printf x >> '{marker}'; mv '{self.bare}' '{missing_remote}'"
        ])
        config = self.root / "private-serve-config.json"
        config.write_text(json.dumps(self.config))
        config.chmod(0o600)
        script = (
            "import json,signal,sys; from pathlib import Path; "
            "from linux_agent.agent import Agent; "
            "agent=Agent(json.loads(Path(sys.argv[1]).read_text()),"
            "Path(sys.argv[2])); "
            "signal.signal(signal.SIGTERM,lambda *_:agent.request_stop()); "
            "agent.serve(poll_seconds=0.2)"
        )
        runner = subprocess.Popen(
            [sys.executable, "-c", script, str(config), str(self.state)],
            env=dict(os.environ, PYTHONPATH=CHILD_PYTHONPATH),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        spool = self.state / "results/linux-pilot-1.json"
        remote_result = self.writer / (
            ".agent/hosts/debian-n5105/supervisor/"
            f"{self.config['installation_id']}/task-results/linux-pilot-1.json"
        )
        try:
            deadline = time.monotonic() + 12
            while (not missing_remote.exists() or not spool.is_file()) and time.monotonic() < deadline:
                if runner.poll() is not None:
                    break
                time.sleep(0.05)
            self.assertTrue(missing_remote.is_dir(), "isolated Git outage did not start")
            self.assertTrue(spool.is_file(), "durable result not persisted")
            self.assertIsNone(runner.poll(), "serve process died during Git outage")
            self.assertEqual(marker.read_text(), "x")
            original_bytes = spool.read_bytes()
            missing_remote.rename(self.bare)
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                if runner.poll() is not None:
                    break
                git("fetch", "origin", "agent-control", cwd=self.writer)
                remote_blob = git("show", "FETCH_HEAD:" + str(remote_result.relative_to(self.writer)),
                                  cwd=self.writer) if "task-results/linux-pilot-1.json" in git(
                                      "ls-tree", "-r", "--name-only", "FETCH_HEAD",
                                      cwd=self.writer) else None
                if remote_blob is not None:
                    break
                time.sleep(0.2)
            self.assertIsNone(runner.poll(), "serve process died after Git recovery")
            self.assertIsNotNone(remote_blob, "remote Git result not published after reconnection")
            self.assertEqual(json.loads(remote_blob)["status"], "done")
            self.assertEqual(spool.read_bytes(), original_bytes)
            self.assertEqual(marker.read_text(), "x")
            runner.send_signal(signal.SIGTERM)
            self.assertEqual(runner.wait(timeout=5), 0)
            self.assertEqual(marker.read_text(), "x")
        finally:
            if missing_remote.exists() and not self.bare.exists():
                missing_remote.rename(self.bare)
            if runner.poll() is None:
                runner.send_signal(signal.SIGTERM)
                try:
                    runner.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    runner.kill()
                    runner.wait(timeout=4)

    def test_serve_retries_git_outage_without_daemon_restart_or_task_replay(self):
        import threading
        import time
        marker = self.root / "outage-once"
        self.send(commands=[f"printf x >> '{marker}'"])
        original = self.agent.transport.refresh
        seen = threading.Event()
        restored = threading.Event()
        failures = []

        def outage():
            seen.set()
            if not restored.is_set():
                raise GitError("simulated transient offline transport")
            return original()

        def run():
            try:
                self.agent.serve(poll_seconds=0.2)
            except BaseException as exc:
                failures.append(exc)

        self.agent.transport.refresh = outage
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        try:
            self.assertTrue(seen.wait(4), "scheduler did not attempt Git refresh")
            self.assertTrue(worker.is_alive(), "Git outage killed the scheduler")
            self.assertFalse(marker.exists(), "task must not run before Git recovers")
            restored.set()
            deadline = time.monotonic() + 8
            while not (self.state / "results/linux-pilot-1.json").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue((self.state / "results/linux-pilot-1.json").exists())
            self.assertEqual(marker.read_text(), "x")
        finally:
            self.agent.request_stop()
            worker.join(timeout=4)
            self.agent.transport.refresh = original
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        # Restart must be a fresh Agent; stop_requested is intentionally sticky.
        self.assertEqual(Agent(self.config, self.state).once()["status"], "idle")
        self.assertEqual(marker.read_text(), "x")

    def test_stop_between_stages_fences_next_command_before_spawn(self):
        """Deterministically observe STOP after admission, before next spawn."""
        import threading
        from linux_agent.runtime.executor import RuntimeExecutor

        marker = self.root / "stop-must-not-execute"
        task = self.send(commands=[f"touch '{marker}'"])
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        observed = threading.Event()
        real_process_task = RuntimeExecutor.process_task

        def after_stop(executor, pending):
            (self.state / "EMERGENCY_STOP").write_text("disabled\\n")
            self.assertTrue(observed.wait(3), "STOP watcher did not run")
            return real_process_task(executor, pending)

        with (
            mock.patch.object(
                RuntimeExecutor, "terminate_active_command", autospec=True,
                side_effect=lambda _executor: observed.set(),
            ),
            mock.patch.object(
                RuntimeExecutor, "process_task", autospec=True,
                side_effect=after_stop,
            ),
        ):
            result = self.agent._execute(task)
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(marker.exists(), "STOP must fence unstarted command")
        self.assertTrue(result["commands"][0].get("not_started"))

    def test_emergency_stop(self):
        self.send()
        self.state.mkdir(mode=0o700, parents=True)
        (self.state / "EMERGENCY_STOP").write_text("disabled\n")
        self.assertEqual(self.agent.once()["status"], "disabled")

    def test_private_state_and_claim_permissions(self):
        self.send()
        self.agent.once()
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.state / "claims" / "linux-pilot-1.json").stat().st_mode & 0o777, 0o600)

    def test_insecure_state_rejected(self):
        self.state.mkdir(mode=0o755)
        self.state.chmod(0o755)
        with self.assertRaises(ValueError):
            self.agent.once()

    def test_rewritten_remote_tracking_branch_republishes_without_replay(self):
        marker = self.root / "rewrite-marker"
        self.send(commands=[f"printf x >> '{marker}'"])
        remote_before = git("rev-parse", "HEAD", cwd=self.writer)
        self.assertEqual(self.agent.once()["status"], "done")
        self.assertEqual(marker.read_text(), "x")
        # Model an authorized transport history rewrite with the task intact,
        # but the previously published result omitted.
        git("reset", "--hard", remote_before, cwd=self.writer)
        git("push", "--force", "origin", "HEAD:refs/heads/agent-control", cwd=self.writer)
        self.assertEqual(self.agent.once()["status"], "idle")
        self.assertEqual(marker.read_text(), "x")
        git("pull", "--ff-only", cwd=self.writer)
        result = self.writer / (
            ".agent/hosts/debian-n5105/supervisor/"
            f"{self.config['installation_id']}/task-results/linux-pilot-1.json"
        )
        self.assertEqual(json.loads(result.read_text())["status"], "done")

    def test_lost_push_ack_confirms_original_result_without_second_effect(self):
        """A successful remote push with a lost ACK needs readback, not replay."""
        marker = self.root / "ack-effect"
        self.send(commands=[f"printf x >> '{marker}'"])
        transport = self.agent.transport
        original_git = transport.git
        pushes = []

        def lost_ack(*args, **kwargs):
            result = original_git(*args, **kwargs)
            if args and args[0] == "push":
                pushes.append(args)
                if len(pushes) == 1:
                    raise GitError("simulated ACK lost after completed push")
            return result

        transport.git = lost_ack
        try:
            self.assertEqual(self.agent.once()["status"], "done")
        finally:
            transport.git = original_git
        self.assertEqual(len(pushes), 1)
        self.assertEqual(marker.read_text(), "x")
        self.assertEqual(Agent(self.config, self.state).once()["status"], "idle")
        self.assertEqual(marker.read_text(), "x")
        git("pull", "--ff-only", cwd=self.writer)
        remote = self.writer / (
            ".agent/hosts/debian-n5105/supervisor/"
            f"{self.config['installation_id']}/task-results/linux-pilot-1.json"
        )
        local = self.state / "results/linux-pilot-1.json"
        self.assertEqual(remote.read_bytes(), local.read_bytes())

    def test_bounded_state_reader_rejects_sparse_fifo_and_symlink(self):
        path = self.root / "bounded-state"
        path.write_bytes(b"abcd")
        self.assertEqual(read_bounded_state_file(path, 4, label="state"), b"abcd")
        with path.open("wb") as stream:
            stream.truncate(128 * 1024 * 1024)
        with self.assertRaisesRegex(ValueError, "size exceeds limit"):
            read_bounded_state_file(path, 4, label="state")
        path.unlink()
        os.mkfifo(path)
        with self.assertRaisesRegex(ValueError, "not a regular file"):
            read_bounded_state_file(path, 4, label="state")
        path.unlink()
        outside = self.root / "outside"
        outside.write_bytes(b"keep")
        path.symlink_to(outside)
        with self.assertRaises(ValueError):
            read_bounded_state_file(path, 4, label="state")
        self.assertEqual(outside.read_bytes(), b"keep")

    def test_oversized_host_claim_and_spool_are_never_published(self):
        task_id = "oversized"
        self.agent.claim(task_id, "a" * 64)
        self.agent.spool({"id": task_id, "status": "done"})
        claim = self.agent._claim_path(task_id)
        spool = self.agent._spool_path(task_id)
        with claim.open("wb") as stream:
            stream.truncate(4097)
        with self.assertRaisesRegex(ValueError, "invalid durable result"):
            self.agent._verified_spool_bytes(spool)
        with spool.open("wb") as stream:
            stream.truncate(4 * 1024 * 1024 + 1)
        with self.assertRaisesRegex(ValueError, "invalid durable result"):
            self.agent._verified_spool_bytes(spool)
        with self.assertRaisesRegex(ValueError, "invalid durable result"):
            self.agent.spool({"id": task_id, "status": "done"})
        self.assertEqual(spool.stat().st_size, 4 * 1024 * 1024 + 1)
        self.assertEqual(claim.stat().st_size, 4097)

    def test_corrupt_durable_spool_never_published_or_reexecuted(self):
        marker = self.root / "corrupt-spool-effect"
        self.send(commands=[f"printf x >> '{marker}'"])
        transport = self.agent.transport
        original = transport.publish
        transport.publish = lambda *_: (_ for _ in ()).throw(GitError("offline"))
        try:
            with self.assertRaises(GitError):
                self.agent.once()
        finally:
            transport.publish = original
        spool = self.state / "results/linux-pilot-1.json"
        spool.write_text('{"truncated":')
        with self.assertRaisesRegex(ValueError, "invalid durable result"):
            Agent(self.config, self.state).once()
        self.assertEqual(marker.read_text(), "x")
        git("pull", "--ff-only", cwd=self.writer)
        remote = self.writer / (
            ".agent/hosts/debian-n5105/supervisor/"
            f"{self.config['installation_id']}/task-results/linux-pilot-1.json"
        )
        self.assertFalse(remote.exists())
        self.assertTrue(self.agent._claim_path("linux-pilot-1").exists())

    def test_spooled_result_target_mismatch_refused_before_publish(self):
        self.send()
        transport = self.agent.transport
        original = transport.publish
        transport.publish = lambda *_: (_ for _ in ()).throw(GitError("offline"))
        try:
            with self.assertRaises(GitError):
                self.agent.once()
        finally:
            transport.publish = original
        spool = self.state / "results/linux-pilot-1.json"
        value = json.loads(spool.read_text())
        value["target_installation_id"] = str(uuid.uuid4())
        spool.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, "invalid durable result"):
            Agent(self.config, self.state).once()
        git("pull", "--ff-only", cwd=self.writer)
        self.assertFalse((self.writer / (
            ".agent/hosts/debian-n5105/supervisor/"
            f"{self.config['installation_id']}/task-results/linux-pilot-1.json"
        )).exists())

    def test_symlink_spooled_result_refused_before_publish(self):
        self.send()
        transport = self.agent.transport
        original = transport.publish
        transport.publish = lambda *_: (_ for _ in ()).throw(GitError("offline"))
        try:
            with self.assertRaises(GitError):
                self.agent.once()
        finally:
            transport.publish = original
        spool = self.state / "results/linux-pilot-1.json"
        outside = self.root / "unrelated.json"
        spool.rename(outside)
        spool.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "invalid durable result"):
            Agent(self.config, self.state).once()

    def test_dangling_spool_symlink_never_replaced_by_unknown(self):
        marker = self.root / "dangling-symlink-effect"
        self.send(commands=[f"touch '{marker}'"])
        self.state.mkdir(mode=0o700, parents=True)
        self.agent.claim("linux-pilot-1", "a" * 64)
        results = self.state / "results"
        results.mkdir(mode=0o700)
        spool = results / "linux-pilot-1.json"
        outside = self.root / "missing-outside.json"
        spool.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "invalid durable result spool"):
            Agent(self.config, self.state).once()
        self.assertTrue(spool.is_symlink())
        self.assertFalse(outside.exists())
        self.assertFalse(marker.exists())

    def test_nested_durable_identity_mismatch_never_published(self):
        marker = self.root / "nested-spool-effect"
        self.send(commands=[f"printf x >> '{marker}'"])
        transport = self.agent.transport
        original = transport.publish
        transport.publish = lambda *_: (_ for _ in ()).throw(GitError("offline"))
        try:
            with self.assertRaises(GitError):
                self.agent.once()
        finally:
            transport.publish = original
        spool = self.state / "results/linux-pilot-1.json"
        original_data = json.loads(spool.read_text())
        for field, bad_value in (
            ("task_digest", "bad-digest"),
            ("target_host_id", "wrong-host"),
            ("target_installation_id", "wrong-installation"),
        ):
            with self.subTest(field=field):
                changed = json.loads(json.dumps(original_data))
                changed["result"][field] = bad_value
                spool.write_text(json.dumps(changed))
                with self.assertRaisesRegex(ValueError, "claim/envelope mismatch"):
                    Agent(self.config, self.state).once()
        self.assertEqual(marker.read_text(), "x")
        git("pull", "--ff-only", cwd=self.writer)
        remote = self.writer / (
            ".agent/hosts/debian-n5105/supervisor/"
            f"{self.config['installation_id']}/task-results/linux-pilot-1.json"
        )
        self.assertFalse(remote.exists())

    def test_serve_outage_then_emergency_publishes_without_new_execution(self):
        """In-process service loop: offline result survives an emergency stop."""
        import threading
        import time

        first = self.root / "service-outage-first"
        second = self.root / "service-outage-second"
        self.send(commands=[f"printf x >> '{first}'"])
        attempted = threading.Event()
        restored = threading.Event()
        published = threading.Event()
        failures = []
        transport = self.agent.transport
        original = transport.publish

        def flaky_publish(task_id, data):
            attempted.set()
            if not restored.is_set():
                raise GitError("simulated publish outage")
            original(task_id, data)
            published.set()

        def run():
            try:
                self.agent.serve(poll_seconds=0.2)
            except BaseException as exc:
                failures.append(exc)

        transport.publish = flaky_publish
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        try:
            self.assertTrue(attempted.wait(8), "service did not attempt publication")
            self.assertEqual(first.read_text(), "x")
            spool = self.state / "results/linux-pilot-1.json"
            self.assertTrue(spool.is_file())
            (self.state / "EMERGENCY_STOP").write_text("disabled\\n")
            self.send(task_id="linux-pilot-second",
                      commands=[f"touch '{second}'"])
            restored.set()
            self.assertTrue(published.wait(8), "durable result not republished")
            time.sleep(0.3)
            self.assertFalse(second.exists(), "emergency stop admitted new task")
            self.assertFalse(self.agent._claim_path("linux-pilot-second").exists())
        finally:
            self.agent.request_stop()
            worker.join(timeout=5)
            transport.publish = original

        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(first.read_text(), "x")
        git("pull", "--ff-only", cwd=self.writer)
        result = self.writer / (
            ".agent/hosts/debian-n5105/supervisor/"
            f"{self.config['installation_id']}/task-results/linux-pilot-1.json"
        )
        self.assertEqual(result.read_bytes(), spool.read_bytes())
        self.assertEqual(Agent(self.config, self.state).once()["status"], "disabled")
        self.assertFalse(second.exists())

    def test_publication_outage_no_replay(self):
        marker = self.root / "marker"
        self.send(commands=[f"printf x >> '{marker}'"])
        original = self.agent.transport.publish
        def offline(_task_id, _data):
            raise GitError("simulated Git outage")
        self.agent.transport.publish = offline
        with self.assertRaises(GitError):
            self.agent.once()
        self.assertEqual(marker.read_text(), "x")
        self.assertTrue((self.state / "results" / "linux-pilot-1.json").exists())
        self.agent.transport.publish = original
        self.assertEqual(self.agent.once()["status"], "idle")
        self.assertEqual(marker.read_text(), "x")

    def test_emergency_watch_is_not_reused_from_previous_task(self):
        import threading
        import time
        task = self.send(commands=["printf first"])
        self.agent._execute(task)
        self.assertFalse(self.agent.disabled())
        next_task = dict(task, id="linux-pilot-second", commands=["sleep 3"])
        def stop():
            time.sleep(0.35)
            self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
            (self.state / "EMERGENCY_STOP").write_text("disabled")
        watcher = threading.Thread(target=stop, daemon=True)
        watcher.start()
        result = self.agent._execute(next_task)
        watcher.join(timeout=2)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["reason"], "emergency_stop_effects_uncertain")

    def test_durable_result_publishes_with_emergency_intake_disabled(self):
        self.send()
        original = self.agent.transport.publish
        def offline(_task_id, _data):
            raise GitError("simulated Git outage")
        self.agent.transport.publish = offline
        with self.assertRaises(GitError):
            self.agent.once()
        self.agent.transport.publish = original
        (self.state / "EMERGENCY_STOP").write_text("disabled")
        self.assertEqual(self.agent.once()["status"], "disabled")
        git("pull", "--ff-only", cwd=self.writer)
        path = self.writer / f".agent/hosts/debian-n5105/supervisor/{self.config['installation_id']}/task-results/linux-pilot-1.json"
        self.assertEqual(json.loads(path.read_text())["status"], "done")

    def test_duplicate_wire_json_fails_before_effects(self):
        marker = self.root / "duplicate-json-effect"
        self.send(commands=[f"touch '{marker}'"])
        path = self.writer / f".agent/hosts/debian-n5105/supervisor/{self.config['installation_id']}/tasks/linux-pilot-1.json"
        data = path.read_text()
        path.write_text(data[:-1] + ', "version": 1}')
        git("add", str(path.relative_to(self.writer)), cwd=self.writer)
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@local.invalid",
            "commit", "-m", "ambiguous fields", cwd=self.writer)
        git("push", cwd=self.writer)
        self.assertEqual(self.agent.once()["status"], "idle")
        self.assertFalse(marker.exists())

    def test_overlong_git_task_filename_cannot_poison_durable_claims(self):
        """A malformed Git inbox name must not block valid tasks or future polls."""
        invalid_id = "a" * 210  # valid Git basename, exceeds durable 200-char ID
        self.send(task_id=invalid_id, commands=["printf ignored"])
        marker = self.root / "valid-after-malformed-task"
        git("pull", "--ff-only", cwd=self.writer)
        self.send(task_id="z-valid-after-malformed", commands=[
            f"printf x >> '{marker}'"
        ])
        self.assertEqual(self.agent.once()["status"], "done")
        self.assertEqual(marker.read_text(), "x")
        self.assertFalse(self.agent._claim_path(invalid_id).exists())
        self.assertEqual(Agent(self.config, self.state).once()["status"], "idle")
        self.assertEqual(marker.read_text(), "x")

    def test_wrong_installation_ignored(self):
        task = self.send()
        path = self.writer / f".agent/hosts/debian-n5105/supervisor/{self.config['installation_id']}/tasks/linux-pilot-1.json"
        task["target_installation_id"] = str(uuid.uuid4())
        path.write_text(json.dumps(task))
        git("add", str(path.relative_to(self.writer)), cwd=self.writer)
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@local.invalid",
            "commit", "-m", "wrong target", cwd=self.writer)
        git("push", cwd=self.writer)
        self.assertEqual(self.agent.once()["status"], "idle")
        self.assertFalse((self.state / "claims" / "linux-pilot-1.json").exists())

    def test_result_conflict_fails_closed(self):
        self.send()
        self.agent.transport.refresh()
        self.agent.transport.publish("linux-pilot-1", b'{"status":"done"}\n')
        with self.assertRaises(GitError):
            self.agent.transport.publish("linux-pilot-1", b'{"status":"unknown"}\n')


if __name__ == "__main__":
    unittest.main()
