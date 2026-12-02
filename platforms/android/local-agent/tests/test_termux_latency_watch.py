"""Offline regression tests for bounded Termux latency diagnostics.

No device, Git remote, scheduler, service installation or network access.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parents[1] / "linux" / "core"))
from termux_agent.latency_watch import (  # noqa: E402 - platform-local test imports
    HISTORY_LIMIT, FILE_NAME, _duration, _percentile, record_spool,
)


def result(identifier: str, duration: float | None = 10, *,
           status: str = "done", timeout: bool = False,
           moment: datetime | None = None) -> dict:
    finished = moment or datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
    commands = [{"timed_out": timeout, "elapsed_seconds": duration or 0}]
    details = {
        "status": status,
        "finished_at": finished.isoformat(),
        "commands": commands,
    }
    if duration is not None:
        details["started_at"] = (finished - timedelta(seconds=duration)).isoformat()
    return {"id": identifier, "status": status, "result": details}


class LatencyWatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="termux-latency-")
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        self.state.mkdir(mode=0o700)
        self.report = self.state / "observability" / FILE_NAME

    def record(self, number: int, seconds: float | None = 10, *,
               status: str = "done", timeout: bool = False):
        return record_spool(self.state, result(
            f"task-{number}", seconds, status=status, timeout=timeout,
            moment=datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
            + timedelta(minutes=number),
        ))

    def test_first_spool_is_private_bounded_and_sanitized(self):
        report = self.record(0, 12.5)
        self.assertEqual((report["sampleCount"], report["medianSeconds"],
                          report["p95Seconds"]), (1, 12.5, 12.5))
        self.assertEqual(report["latestSeconds"], 12.5)
        self.assertEqual(report["recent"][0]["status"], "done")
        self.assertFalse(any("task-0" in str(value) for value in report.values()))
        self.assertEqual(self.report.stat().st_mode & 0o077, 0)
        self.assertEqual(self.report.parent.stat().st_mode & 0o077, 0)
        self.assertNotIn("task-0", self.report.read_text())

    def test_duplicate_publication_does_not_append_or_rewrite(self):
        original = self.record(1, 12)
        bytes_before = self.report.read_bytes()
        duplicate = self.record(1, 900, status="unknown", timeout=True)
        self.assertEqual(duplicate, original)
        self.assertEqual(self.report.read_bytes(), bytes_before)

    def test_bounded_ring_and_percentile(self):
        for i in range(HISTORY_LIMIT + 8):
            latest = self.record(i, i + 1)
        self.assertEqual(latest["sampleCount"], HISTORY_LIMIT)
        self.assertEqual(latest["medianSeconds"], 28)
        self.assertEqual(latest["p95Seconds"], 46)
        self.assertEqual(len(latest["recent"]), 10)
        self.assertEqual(len(json.loads(self.report.read_text())["samples"]), HISTORY_LIMIT)

    def test_alert_requires_three_of_last_five_not_one_spike(self):
        for i, value in enumerate([10, 10, 400, 10, 401]):
            current = self.record(i, value)
        self.assertNotIn("repeated-long-execution", current["alerts"])
        current = self.record(5, 402)
        self.assertIn("repeated-long-execution", current["alerts"])

    def test_regression_uses_prior_median_not_slow_self_baseline(self):
        for i in range(10):
            self.record(i, 30)
        for i, value in enumerate([31, 90, 31, 91, 92], start=10):
            current = self.record(i, value)
        self.assertIn("execution-regression", current["alerts"])
        self.assertNotIn("repeated-long-execution", current["alerts"])

    def test_unknown_timeout_and_missing_timestamps(self):
        first = self.record(0, None, status="unknown")
        self.assertIsNone(first["latestSeconds"])
        self.assertIn("uncertain-execution", first["alerts"])
        timed_out = self.record(1, 12, status="failed", timeout=True)
        self.assertIn("execution-timeout", timed_out["alerts"])
        self.assertEqual(timed_out["sampleCount"], 2)
        self.assertEqual(timed_out["medianSeconds"], 12)
        self.assertIsNone(_duration({"started_at": "garbage", "finished_at": "now"}))
        self.assertIsNone(_duration({"started_at": "2026-11-14T13:00:00Z",
                                      "finished_at": "2026-11-14T12:00:00Z"}))
        self.assertIsNone(_percentile([], 0.95))

    def test_symlinks_invalid_history_and_permissions_fail_closed(self):
        self.report.parent.mkdir()
        self.report.symlink_to("/etc/passwd")
        with self.assertRaises(ValueError):
            self.record(0)
        self.assertTrue(self.report.is_symlink())
        self.report.unlink()
        self.report.write_text("not-json")
        with self.assertRaises((ValueError, json.JSONDecodeError)):
            self.record(0)
        self.assertEqual(self.report.read_text(), "not-json")
        self.report.unlink()
        self.report.parent.chmod(0o755)
        with self.assertRaises(ValueError):
            self.record(0)

    def test_unknown_never_misrepresented_as_success(self):
        current = self.record(0, None, status="unknown")
        self.assertEqual(current["recent"][-1]["status"], "unknown")
        self.assertIsNone(current["medianSeconds"])
        self.assertIn("uncertain-execution", current["alerts"])

    def test_optional_observer_failure_does_not_corrupt_immutable_spool(self):
        # The real TermuxAgent.spool hook catches diagnostic failures after
        # base Agent.spool succeeds. Verify that ordering without real Git.
        with mock.patch("termux_agent.latency_watch.record_spool",
                        side_effect=PermissionError("mock")):
            from termux_agent.agent import TermuxAgent
            from linux_agent.agent import Agent as LinuxAgent
            root = self.state / "spool"
            root.mkdir(mode=0o700)
            agent = object.__new__(TermuxAgent)
            agent.state = root
            entry = result("sealed-task", 1)
            entry.update(version=1, target_host_id="test", target_installation_id="test",
                         task_digest="a" * 64)
            with mock.patch.object(LinuxAgent, "spool", autospec=True) as base:
                agent.spool(entry)
                base.assert_called_once_with(agent, entry)


if __name__ == "__main__":
    unittest.main()
