"""Offline real-Git Linux retention acceptance, no live service changes."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from linux_agent.agent import Agent, daemon_lock
from linux_agent.git_transport import GitError
from linux_agent.host_git_retention import (
    plan_remote_host_retention, retention_plan_digest, compact_remote_host_retention,
)
from linux_agent.runtime.task_contract import task_digest


class LinuxHostGitRetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.tmp)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.writer = self.root / "writer"
        self.writer.mkdir()
        self.remote = self.root / "remote.git"
        self.git("init", "--bare", str(self.remote))
        self.git("init", "-b", "agent-control")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@local.invalid")
        self.git("remote", "add", "origin", str(self.remote))
        self.config = {"version": 1, "host_id": "test-linux",
                       "installation_id": "123e4567-e89b-12d3-a456-426614174000",
                       "repository": str(self.remote), "branch": "agent-control",
                       "enabled": True, "host_intake": {"enabled": True, "authorization": "github_writers"},
                       "host_result_retention": 1, "host_result_compaction_enabled": True}
        self.agent = Agent(self.config, self.state)
        self.namespace = self.writer / self.agent.transport.prefix
        self.originals = {}
        for i, (tid, status) in enumerate((("changed", "done"), ("old", "done"),
                                            ("partial", "done"), ("keep", "done"), ("unknown", "unknown"))):
            fields = {"id": tid, "target_host_id": self.config["host_id"],
                      "target_installation_id": self.config["installation_id"]}
            task = {"version": 1, **fields, "cwd": str(self.root), "commands": ["true"]}
            digest = task_digest(task)
            self.agent.claim(tid, digest)
            self.agent.spool({"version": 1, **fields, "status": status, "task_digest": digest,
                              "result": {"id": tid, "status": status, "output": "x"*1024}})
            spool = self.agent._spool_path(tid)
            os.utime(spool, ns=(i+1, i+1))
            self.originals[tid] = spool.read_bytes()
            for folder, data in (("tasks", json.dumps(task).encode()), ("task-results", spool.read_bytes())):
                target = self.namespace / folder / f"{tid}.json"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        self.commit("full fixture")
        self.git("push", "-u", "origin", "agent-control")
        self.agent.transport.refresh()
        self.agent.publish_pending(remote_refreshed=True)
        self.assertFalse(self.agent._spool_path("old").exists())
        # Mismatched original request and interrupted local retirement must
        # never enter the remote writer.
        (self.namespace / "tasks/changed.json").write_text("{}")
        partial = self.agent._spool_path("partial")
        partial.write_bytes(self.originals["partial"])
        partial.chmod(0o600)
        self.commit("protected fixture")
        self.git("push")
        self.agent.transport.refresh()

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.writer,
                              check=True, capture_output=True, text=True, timeout=20).stdout.strip()

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)

    def apply(self, plan):
        return compact_remote_host_retention(self.agent, expected_snapshot=plan["snapshot"],
                                             expected_plan_digest=retention_plan_digest(plan),
                                             keep=plan["keep"], batch=plan["batch"])

    def test_exact_remote_retention_and_original_history(self):
        plan = plan_remote_host_retention(self.agent)
        self.assertEqual(plan["retained_verified_pairs"], 1)
        self.assertEqual([c["id"] for c in plan["candidates"]], ["old"])
        self.assertEqual(plan["protected"], 2)
        self.assertGreater(plan["estimated_payload_bytes_removed"], 0)
        checkout = self.agent.transport.checkout
        before = self.git("rev-parse", "HEAD", cwd=checkout)
        result = self.apply(plan)
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["retired"], 1)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=checkout), before)
        self.git("pull", "--ff-only")
        self.assertEqual(self.git("rev-parse", "HEAD^"), plan["snapshot"])
        old_result = self.agent.transport.prefix + "/task-results/old.json"
        self.assertEqual(self.git("show", f"{plan['snapshot']}:{old_result}"),
                         self.originals["old"].decode().strip())
        self.assertEqual(json.loads((self.writer / old_result).read_bytes()),
                         plan["candidates"][0]["compact"])
        self.assertFalse((self.namespace / "tasks/old.json").exists())
        for tid in ("keep", "unknown", "changed", "partial"):
            self.assertTrue((self.namespace / "tasks" / f"{tid}.json").exists())
        self.assertEqual(self.agent.recover(), 0)
        self.agent.transport.refresh()
        current = plan_remote_host_retention(self.agent)
        self.assertEqual(current["already_compact"], 1)
        self.assertEqual(current["candidates"], [])

    def test_stale_snapshot_and_changed_receipt_are_refused(self):
        plan = plan_remote_host_retention(self.agent)
        path = self.agent._retired_path("old")
        original = path.read_bytes()
        path.write_text("{}")
        with self.assertRaisesRegex(ValueError, "preview changed"):
            self.apply(plan)
        path.write_bytes(original)
        (self.writer / "unrelated").write_text("other writer")
        self.commit("concurrent writer")
        self.git("push")
        with self.assertRaisesRegex(GitError, "remote HEAD advanced"):
            self.apply(plan)

    def test_floor_and_daemon_lock(self):
        self.assertEqual(plan_remote_host_retention(self.agent, keep=2)["candidates"], [])
        plan = plan_remote_host_retention(self.agent)
        with daemon_lock(self.state):
            with self.assertRaises(BlockingIOError):
                self.apply(plan)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/agent-control").split()[0],
                         plan["snapshot"])
