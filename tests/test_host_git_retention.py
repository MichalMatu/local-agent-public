"""Real Git snapshot tests; no network or production state."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from contextlib import nullcontext
from unittest import mock

from local_agent.runtime.task_contract import task_digest
from local_agent.supervisor import host_tasks
from local_agent.supervisor.host_control import HostControlSource
from local_agent.supervisor.host_git_retention import (
    plan_remote_host_retention, retention_plan_digest, compact_remote_host_retention,
    read_retired_pair,
)


class HostGitRetentionPlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.tmp)
        self.checkout = self.root / "git"
        self.checkout.mkdir()
        self.git("init", "-q", "-b", "agent-control")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@local.invalid")
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.base = self.state / "host-tasks"
        self.base.mkdir(mode=0o700)
        self.source = HostControlSource("host", "install", self.checkout)
        self.namespace = self.checkout / self.source.namespace
        for name in ("requests", "results", "claims", "remote-approvals", "retired-results"):
            (self.base / name).mkdir(mode=0o700)
        for name in ("tasks", "task-results"):
            (self.namespace / name).mkdir(parents=True)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.checkout, check=True,
                              capture_output=True, text=True, timeout=15).stdout.strip()

    def pair(self, tid, *, retired=True, status="done"):
        identity = {"id": tid, "target_host_id": "host", "target_installation_id": "install"}
        task = {"version": 1, **identity, "commands": ["true"]}
        digest = task_digest(task)
        result = {**identity, "status": status, "task_digest": digest, "output": "x"*1024}
        envelope = {"version": 1, "id": tid, "status": status, "target_host_id": "host",
                    "target_installation_id": "install", "task_digest": digest, "result": result}
        request_path = self.namespace / "tasks" / f"{tid}.json"
        result_path = self.namespace / "task-results" / f"{tid}.json"
        request_path.write_text(json.dumps(task))
        # Match existing Mac publication encoding exactly.
        result = json.loads(json.dumps(result, sort_keys=True))
        envelope["result"] = result
        result_path.write_text(json.dumps(envelope, indent=2, ensure_ascii=False) + "\n")
        oid = self.git("hash-object", str(result_path))
        def put(folder, record):
            host_tasks._durable_private_result(self.base / folder / f"{tid}.json", record)
        put("remote-approvals", {"id": tid, "host_id": "host", "installation_id": "install",
                                 "task_digest": digest})
        put("claims", {**identity, "status": "claimed", "task_digest": digest})
        if retired:
            put("retired-results", {"version": 1, **identity, "status": status,
                                    "task_digest": digest, "result_oid": oid})
        else:
            put("requests", task)
            put("results", result)
        return request_path, result_path

    def snapshot(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture snapshot")
        sha = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/agent-control", sha)
        return sha

    def test_exact_pairs_only_and_no_git_or_state_mutation(self):
        self.pair("keep", retired=False)
        self.pair("old")
        changed, _ = self.pair("changed")
        changed.write_text("{}")
        self.pair("partial")
        host_tasks._durable_private_result(self.base / "requests/partial.json", {})
        self.pair("uncertain", retired=False, status="unknown")
        sha = self.snapshot()
        before = {p: p.read_bytes() for p in self.base.rglob("*.json")}
        report = plan_remote_host_retention(self.source, self.state, keep=1)
        self.assertEqual(report["snapshot"], sha)
        self.assertEqual(report["retained_verified_pairs"], 1)
        self.assertEqual([c["id"] for c in report["candidates"]], ["old"])
        self.assertEqual(report["protected"], 2)
        self.assertGreater(report["estimated_payload_bytes_removed"], 0)
        self.assertEqual(report["candidates"][0]["compact"]["version"], 2)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("rev-parse", "HEAD"), sha)
        self.assertEqual({p: p.read_bytes() for p in self.base.rglob("*.json")}, before)

    def test_floor_and_batch_and_already_compacted(self):
        self.pair("keep", retired=False)
        self.pair("old-a")
        self.pair("old-b")
        self.snapshot()
        self.assertEqual(plan_remote_host_retention(self.source, self.state)["candidates"], [])
        first = plan_remote_host_retention(self.source, self.state, keep=1, batch=1)
        self.assertEqual(len(first["candidates"]), 1)
        candidate = first["candidates"][0]
        tid = candidate["id"]
        (self.namespace / "tasks" / f"{tid}.json").unlink()
        (self.namespace / "task-results" / f"{tid}.json").write_text(json.dumps(candidate["compact"]))
        self.snapshot()
        second = plan_remote_host_retention(self.source, self.state, keep=1)
        self.assertEqual(second["already_compact"], 1)
        self.assertEqual([c["id"] for c in second["candidates"]], ["old-b"])

    def test_bad_limits(self):
        for options in ({"keep": True}, {"keep": 0}, {"batch": 501}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                plan_remote_host_retention(self.source, self.state, **options)


    def remote_fixture(self):
        self.pair("keep", retired=False)
        self.pair("old")
        self.pair("unknown", retired=False, status="unknown")
        self.snapshot()
        self.remote = self.root / "remote.git"
        self.git("init", "--bare", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "origin", "agent-control")
        return plan_remote_host_retention(self.source, self.state, keep=1)

    def apply(self, plan):
        with (mock.patch("local_agent.supervisor.host_git_retention.validate_host_control_checkout"),
              mock.patch("local_agent.supervisor.host_git_retention.host_supervisor_lease",
                         return_value=nullcontext())):
            return compact_remote_host_retention(
                self.source, self.state, production_checkout=self.root / "installed",
                expected_snapshot=plan["snapshot"], expected_plan_digest=retention_plan_digest(plan),
                keep=1)

    def test_atomic_publish_preserves_local_checkout_and_original_git_bytes(self):
        plan = self.remote_fixture()
        original = self.git("show", f"{plan['snapshot']}:{self.source.namespace}/task-results/old.json")
        result = self.apply(plan)
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["retired"], 1)
        self.assertEqual(self.git("rev-parse", "HEAD"), plan["snapshot"])
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("rev-parse", result["commit"] + "^"), plan["snapshot"])
        self.assertEqual(self.git("show", f"{plan['snapshot']}:{self.source.namespace}/task-results/old.json"), original)
        self.git("fetch", "origin", "agent-control")
        compact = json.loads(self.git("show", f"FETCH_HEAD:{self.source.namespace}/task-results/old.json"))
        self.assertEqual(compact, plan["candidates"][0]["compact"])
        self.assertEqual(self.git("ls-tree", "FETCH_HEAD", "--", f"{self.source.namespace}/tasks/old.json"), "")
        self.assertTrue(self.git("ls-tree", "FETCH_HEAD", "--", f"{self.source.namespace}/tasks/unknown.json"))
        self.assertTrue(self.git("ls-tree", "FETCH_HEAD", "--", f"{self.source.namespace}/tasks/keep.json"))
        with self.assertRaisesRegex(ValueError, "remote HEAD advanced"):
            self.apply(plan)

    def test_restore_from_fresh_clone_after_compaction_is_read_only(self):
        plan = self.remote_fixture()
        candidate = plan["candidates"][0]
        paths = [self.source.namespace + suffix for suffix in
                 ("/tasks/old.json", "/task-results/old.json")]
        originals = tuple((self.checkout / path).read_bytes() for path in paths)
        applied = self.apply(plan)
        clone = self.root / "restore-clone"
        self.git("clone", "--branch", "agent-control", str(self.remote), str(clone))
        source = HostControlSource("host", "install", clone)
        options = {"snapshot": plan["snapshot"], "task_id": "old",
                   "task_oid": candidate["task_oid"], "compact": candidate["compact"]}
        before = {p: p.read_bytes() for p in self.base.rglob("*.json")}
        restored = read_retired_pair(source, **options)
        self.assertEqual(tuple(value.encode("utf-8") for value in restored), originals)
        self.assertFalse((clone / paths[0]).exists())
        self.assertEqual(json.loads((clone / paths[1]).read_text()), candidate["compact"])
        self.assertEqual({p: p.read_bytes() for p in self.base.rglob("*.json")}, before)
        self.assertEqual(subprocess.check_output(
            ["git", "-C", str(clone), "status", "--porcelain"], text=True), "")
        for change in (
            {"snapshot": applied["commit"]},
            {"task_oid": "0" * 40},
            {"compact": {**candidate["compact"], "result_oid": "0" * 40}},
            {"compact": {**candidate["compact"], "task_digest": "0" * 64}},
            {"compact": {**candidate["compact"], "target_host_id": "other"}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                read_retired_pair(source, **{**options, **change})

    def test_changed_receipt_or_dirty_checkout_refuses_publication(self):
        plan = self.remote_fixture()
        receipt = self.base / "retired-results/old.json"
        original = receipt.read_bytes()
        receipt.write_text("{}")
        with self.assertRaisesRegex(ValueError, "preview changed"):
            self.apply(plan)
        receipt.write_bytes(original)
        (self.checkout / "unrelated").write_text("preserve")
        with self.assertRaisesRegex(ValueError, "clean checkout"):
            self.apply(plan)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/agent-control").split()[0],
                         plan["snapshot"])
        self.assertEqual((self.checkout / "unrelated").read_text(), "preserve")

    def test_concurrent_worker_excludes_remote_compaction(self):
        plan = self.remote_fixture()
        with host_tasks.host_payload_lease(self.state):
            with self.assertRaises(host_tasks.HostRetentionBusy):
                self.apply(plan)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/agent-control").split()[0],
                         plan["snapshot"])
