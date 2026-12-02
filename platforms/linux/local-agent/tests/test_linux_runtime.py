"""Offline Linux Core smoke and safety regressions, no GitHub or service required."""
from __future__ import annotations

# ruff: noqa: E402 -- local source import setup in standalone test
import copy
import os
import shlex
import threading
import time
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from linux_agent.config import load_memory_limit_config
from linux_agent.foundation.process import run_argv_bounded
from linux_agent.runtime.task_contract import MAX_MEMORY_LIMIT_MB, task_digest
from linux_agent.runtime.core import Core
from linux_agent.runtime.executor import RuntimeExecutor
from linux_agent.runtime.telemetry import sample_process_group_rss_mb


class LinuxRuntimeTests(unittest.TestCase):
    def test_termux_memory_default_and_explicit_task_headroom(self):
        termux = {"PREFIX": "/data/data/com.termux/files/usr", "TERMUX_VERSION": "0.119"}
        configured = load_memory_limit_config(termux)
        self.assertEqual(configured.default_mb, 2560)
        self.assertGreaterEqual(configured.maximum_mb, 2560)
        self.assertEqual(load_memory_limit_config({}).default_mb, 4096)
        self.assertEqual(
            load_memory_limit_config({
                **termux,
                "LOCAL_AGENT_MEMORY_LIMIT_MB_DEFAULT": "3072",
            }).default_mb,
            3072,
        )

    def task(self, cwd: pathlib.Path, command: str = "printf hello") -> dict:
        return {"version": 1, "id": "sample-a", "target_host_id": "debian-n5105",
                "target_installation_id": "123e4567-e89b-12d3-a456-426614174000",
                "cwd": str(cwd), "commands": [command], "resources": [],
                "command_timeout": 5, "task_timeout": 75, "idle_timeout": 5,
                "memory_limit_mb": min(128, MAX_MEMORY_LIMIT_MB), "output_policy": "summary"}

    def test_exec_and_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = self.task(pathlib.Path(tmp))
            self.assertEqual(task_digest(task), task_digest(copy.deepcopy(task)))
            result = RuntimeExecutor(Core(pathlib.Path(tmp))).process_task(task)
            self.assertEqual(result["status"], "done")
            self.assertEqual(result["commands"][0]["exit_code"], 0)
            self.assertIn("hello", result["commands"][0]["output"])

    def test_wrong_schema_fails_before_effects(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp)
            task = self.task(path)
            task["commands"] = ["touch " + str(path / "marker")]
            task["resources"] = ["machine", "usb"]
            with self.assertRaises(ValueError):
                RuntimeExecutor(Core(path)).process_task(task)
            self.assertFalse((path / "marker").exists())

    def test_timeout_process_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = self.task(pathlib.Path(tmp), "sleep 3")
            task["command_timeout"] = 1
            task["task_timeout"] = 65
            result = RuntimeExecutor(Core(pathlib.Path(tmp))).process_task(task)
            self.assertEqual(result["status"], "failed")
            self.assertTrue(result["commands"][0]["timed_out"])

    def test_argv_detached_stdout_is_bounded_and_reader_stops(self):
        # The fixture descendant self-exits even if the regression fails.
        code = (
            "import subprocess,sys;"
            "subprocess.Popen([sys.executable,'-c','import time;time.sleep(8)'],"
            "start_new_session=True);print('parent-finished',flush=True)"
        )
        with tempfile.TemporaryDirectory() as tmp:
            started = time.monotonic()
            result = run_argv_bounded(
                [sys.executable, "-c", code], cwd=pathlib.Path(tmp),
                env=os.environ, timeout=5, output_limit=4096, log=lambda _: None,
            )
            self.assertLess(time.monotonic() - started, 6)
            self.assertEqual(result["exit_code"], 126)
            self.assertEqual(result["direct_exit_code"], 0)
            self.assertTrue(result["post_exit_output_incomplete"])
            self.assertIn("parent-finished", result["output"])
            self.assertFalse(any(t.name == "local-agent-output" for t in threading.enumerate()))

    def test_executor_detached_stdout_stops_next_stage(self):
        code = (
            "import subprocess,sys;"
            "subprocess.Popen([sys.executable,'-c','import time;time.sleep(8)'],"
            "start_new_session=True);print('parent-finished',flush=True)"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp)
            task = self.task(path, shlex.join([sys.executable, "-c", code]))
            task["commands"].append("touch forbidden-next-stage")
            started = time.monotonic()
            result = RuntimeExecutor(Core(path)).process_task(task)
            self.assertLess(time.monotonic() - started, 6)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["failure_reason"], "command_background_process_leak")
            command = result["commands"][0]
            self.assertEqual(command["exit_code"], 126)
            self.assertTrue(command["post_exit_output_incomplete"])
            self.assertIn("parent-finished", command["output"])
            self.assertFalse((path / "forbidden-next-stage").exists())
            self.assertFalse(any(t.name == "local-agent-output" for t in threading.enumerate()))

    def test_argv_normal_output_drains_completely(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_argv_bounded(
                [sys.executable, "-c", "print('x'*20000)"], cwd=pathlib.Path(tmp),
                env=os.environ, timeout=5, output_limit=25000, log=lambda _: None,
            )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["output"], "x" * 20000 + "\n")
        self.assertNotIn("post_exit_output_incomplete", result)

    def test_linux_telemetry(self):
        self.assertIsNone(sample_process_group_rss_mb(-123456789))


if __name__ == "__main__":
    unittest.main()
