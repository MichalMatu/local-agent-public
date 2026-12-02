"""Host retention preview must not mutate durable task state."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from local_agent.runtime.task_contract import task_digest
from local_agent.supervisor.host_control import HostControlSource
from local_agent.supervisor import host_tasks
from local_agent.supervisor.host_retention import _blob_oid, preview_host_payload_retention, compact_host_payloads
from contextlib import nullcontext


class HostRetentionPreviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.base = self.root / "host-tasks"
        self.base.mkdir(mode=0o700)
        for name in ("requests", "results", "claims", "remote-approvals"):
            (self.base / name).mkdir(mode=0o700)
        self.source = HostControlSource("host", "install", self.root)
        self.remote = {}

    def put(self, folder, tid, payload):
        path = self.base / folder / f"{tid}.json"
        path.write_text(json.dumps(payload, sort_keys=True))
        path.chmod(0o600)
        return path

    def pair(self, i, status="done", rejected=False):
        tid = f"t-{i:03}"
        identity = {"id": tid, "target_host_id": "host", "target_installation_id": "install"}
        request = {**identity, "commands": ["true"]}
        digest = task_digest(request)
        self.put("requests", tid, request)
        self.put("remote-approvals", tid, {"id": tid, "host_id": "host",
                                         "installation_id": "install", "task_digest": digest})
        if not rejected:
            self.put("claims", tid, {**identity, "task_digest": digest, "status": "claimed"})
        result = {**identity, "task_digest": digest, "status": status}
        if rejected:
            result.update(failure_reason="invalid_task_file", started_at=None)
        path = self.put("results", tid, result)
        os.utime(path, ns=(i+1, i+1))
        envelope = {"version": 1, "id": tid, "status": status, "target_host_id": "host",
                    "target_installation_id": "install", "task_digest": digest,
                    "result": json.loads(path.read_text())}
        data = (json.dumps(envelope, indent=2, ensure_ascii=False) + "\n").encode()
        self.remote[tid] = _blob_oid(data, "0"*40)
        return tid

    def preview(self, **kwargs):
        with mock.patch("local_agent.supervisor.host_retention._remote_objects",
                        return_value=("a"*40, self.remote)):
            return preview_host_payload_retention(self.source, self.root, **kwargs)

    def test_default_50_preserves_unknown_and_exact_newest_pairs(self):
        for i in range(54):
            self.pair(i)
        self.pair(54, "unknown")
        self.pair(55, "failed", rejected=True)
        before = {p: p.read_bytes() for p in self.base.rglob("*.json")}
        plan = self.preview()
        self.assertEqual(plan["eligible"], 55)
        self.assertEqual(plan["protected"], 1)
        self.assertEqual(plan["candidate_pairs"], 5)
        self.assertEqual(set(plan["candidate_ids"]), {f"t-{i:03}" for i in range(5)})
        self.assertGreater(plan["candidate_bytes"], 0)
        self.assertEqual({p: p.read_bytes() for p in self.base.rglob("*.json")}, before)

    def test_missing_and_altered_records_are_protected(self):
        for i in range(5):
            self.pair(i)
        self.remote.pop("t-000")
        self.remote["t-001"] = "0"*40
        (self.base / "claims/t-002.json").unlink()
        (self.base / "requests/t-003.json").write_text("{}")
        plan = self.preview(keep=1)
        self.assertEqual(plan["eligible"], 1)
        self.assertEqual(plan["protected"], 4)
        self.assertEqual(plan["candidate_pairs"], 0)

    def test_invalid_limits_rejected(self):
        for value in (0, True, 1001, "50"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.preview(keep=value)


    def compact(self, **kwargs):
        with (mock.patch("local_agent.supervisor.host_retention._remote_objects",
                         return_value=("a"*40, self.remote)),
              mock.patch("local_agent.supervisor.host_retention.host_supervisor_lease",
                         return_value=nullcontext()),
              mock.patch("local_agent.supervisor.host_retention.refresh_host_control_checkout")):
            return compact_host_payloads(self.source, self.root, production_checkout=self.root,
                                         expected_snapshot="a"*40, **kwargs)

    def test_compaction_receipt_precedes_unlink_and_recovery(self):
        for i in range(3):
            self.pair(i)
        self.pair(3, "unknown")
        report = self.compact(keep=1)
        self.assertEqual(report["retired"], 2)
        self.assertEqual(report["payload_files_removed"], 4)
        self.assertEqual(host_tasks.recover_interrupted_local_tasks(self.root), 0)
        self.assertTrue((self.base / "results/t-003.json").exists())
        self.assertTrue((self.base / "claims/t-000.json").exists())
        self.assertEqual(host_tasks.retired_host_result(self.base, "t-000")["status"], "done")
        self.assertFalse((self.base / "requests/t-000.json").exists())

    def test_interruption_resumes_and_never_deletes_unconfirmed(self):
        self.pair(0)
        self.pair(1)
        target = self.base / "results/t-000.json"
        original = Path.unlink
        def fail_once(path, *args, **kwargs):
            if path == target:
                raise OSError("simulated interruption")
            return original(path, *args, **kwargs)
        with mock.patch.object(Path, "unlink", fail_once):
            with self.assertRaisesRegex(OSError, "simulated interruption"):
                self.compact(keep=1)
        self.assertIsNotNone(host_tasks.retired_host_result(self.base, "t-000"))
        self.assertTrue(target.exists())
        oid = self.remote.pop("t-000")
        with self.assertRaisesRegex(ValueError, "remote evidence changed"):
            self.compact(keep=1)
        self.assertTrue(target.exists())
        self.remote["t-000"] = oid
        self.assertEqual(self.compact(keep=1)["resumed"], 1)
        self.assertFalse(target.exists())
        self.assertEqual(host_tasks.recover_interrupted_local_tasks(self.root), 0)

    def test_active_worker_blocks_maintenance(self):
        self.pair(0)
        self.pair(1)
        with host_tasks.host_payload_lease(self.root):
            with self.assertRaises(host_tasks.HostRetentionBusy):
                self.compact(keep=1)
        self.assertTrue((self.base / "results/t-000.json").exists())

    def test_rejected_task_without_claim_is_retired_and_protected(self):
        self.pair(0, "failed", rejected=True)
        self.pair(1)
        self.assertEqual(self.compact(keep=1)["retired"], 1)
        self.assertFalse((self.base / "claims/t-000.json").exists())
        self.assertEqual(host_tasks.retired_host_result(self.base, "t-000")["status"], "failed")
        with mock.patch("local_agent.supervisor.host_tasks.operator_local.is_disabled", return_value=False):
            with self.assertRaisesRegex(ValueError, "retired host task"):
                host_tasks.record_rejected_host_task(
                    {"id":"t-000", "target_host_id":"host", "target_installation_id":"install"},
                    state_dir=self.root,
                    identity=type("Identity", (), {"host_id":"host", "installation_id":"install"})(),
                    error="test")

    def test_corrupt_retired_claim_binding_never_recovers_unknown(self):
        self.pair(0)
        self.pair(1)
        self.compact(keep=1)
        path = self.base / "claims/t-000.json"
        claim = json.loads(path.read_text())
        claim["task_digest"] = "b"*64
        path.write_text(json.dumps(claim))
        with self.assertRaisesRegex(ValueError, "claim mismatch"):
            host_tasks.recover_interrupted_local_tasks(self.root)
        self.assertFalse((self.base / "results/t-000.json").exists())
