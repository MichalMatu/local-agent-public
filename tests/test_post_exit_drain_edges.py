"""Post-exit stdout-drain regressions across all macOS command entry points.

All process, pipe, telemetry, and lease mocks are disposable. Never run these
against an installed service or with a real repository/resource lease.
"""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import local_agent.foundation.core as core
import local_agent.foundation.process as process
import local_agent.foundation.lease_recovery as recovery
import local_agent.runtime.executor as runtime_module


def finished_child(exit_code: int = 0) -> mock.Mock:
    child = mock.Mock(spec=subprocess.Popen)
    child.pid = 987654
    child.poll.return_value = exit_code
    child.returncode = exit_code
    return child


def output_pump(*, eof: bool = False) -> mock.Mock:
    pump = mock.Mock()
    if eof:
        pump.queue.get.side_effect = ["final output\n", None]
    else:
        # Simulates a detached child holding stdout open, without any real
        # background process or a leak outside the isolated test.
        pump.queue.get.side_effect = queue.Empty
    pump.activity_at.return_value = time.monotonic()
    return pump


class PostExitCommandPathTests(unittest.TestCase):
    def test_legacy_core_bounded_when_parent_exits_but_pipe_never_closes(self) -> None:
        child, pump = finished_child(), output_pump()
        with (
            mock.patch.object(core, "spawn_shell", return_value=child),
            mock.patch.object(core, "start_output_pump", return_value=pump),
            mock.patch.object(core, "terminate_remaining_process_group", return_value=False) as cleanup,
            mock.patch.object(core, "log") as log,
            mock.patch.object(process, "POST_EXIT_OUTPUT_DRAIN_SECONDS", 0.02),
        ):
            started = time.monotonic()
            result = core.run_command("fixture", 5)

        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(result["exit_code"], 126)
        self.assertEqual(result["direct_exit_code"], 0)
        self.assertEqual(result["failure_reason"], "background_process_leak")
        self.assertTrue(result["background_process_leak"])
        self.assertTrue(result["post_exit_output_incomplete"])
        cleanup.assert_called_once()
        pump.stop.assert_called_once()
        self.assertTrue(any("stdout EOF not observed" in str(call) for call in log.call_args_list))

    def test_legacy_core_valid_tail_and_eof_preserve_normal_exit(self) -> None:
        child, pump = finished_child(7), output_pump(eof=True)
        with (
            mock.patch.object(core, "spawn_shell", return_value=child),
            mock.patch.object(core, "start_output_pump", return_value=pump),
            mock.patch.object(core, "terminate_remaining_process_group", return_value=False),
            mock.patch.object(core, "log"),
        ):
            result = core.run_command("fixture", 5)

        self.assertEqual(result["exit_code"], 7)
        self.assertEqual(result["output"], "final output\n")
        self.assertFalse(result["background_process_leak"])
        self.assertNotIn("direct_exit_code", result)

    def test_argv_bounded_reports_both_original_failure_and_pipe_leak(self) -> None:
        child, pump = finished_child(7), output_pump()
        with (
            mock.patch.object(process, "spawn_argv", return_value=child),
            mock.patch.object(process, "start_input_writer", return_value=None),
            mock.patch.object(process, "start_output_pump", return_value=pump),
            mock.patch.object(process, "terminate_remaining_process_group", return_value=False),
            mock.patch.object(process, "POST_EXIT_OUTPUT_DRAIN_SECONDS", 0.02),
        ):
            result = process.run_argv_bounded(
                ["fixture"], cwd=Path.cwd(), env={}, timeout=5.0,
                output_limit=256, log=lambda _message: None,
            )

        self.assertEqual(result["exit_code"], 126)
        self.assertEqual(result["direct_exit_code"], 7)
        self.assertEqual(result["failure_reason"], "background_process_leak")
        pump.stop.assert_called_once()

    def test_runtime_command_and_verification_emit_consistent_leak_results(self) -> None:
        for verification in (False, True):
            with self.subTest(verification=verification):
                child, pump = finished_child(7), output_pump()
                runner = runtime_module.RuntimeExecutor(core)
                runner._idle_timeout = 0
                runner._memory_limit_mb = 0
                runner._primary_count = 1
                runner._command_count = 2 if verification else 1
                runner._command_index = 1 if verification else 0
                events: list[dict] = []
                runner._progress = events.append
                stage = {
                    "stage_name": "final" if verification else "task",
                    "stage_index": 2 if verification else 1,
                    "stage_total": runner._command_count,
                    "stage_phase": "verification" if verification else "commands",
                    "output_policy": "summary",
                }
                with (
                    mock.patch.object(runtime_module, "spawn_shell", return_value=child),
                    mock.patch.object(runtime_module, "start_output_pump", return_value=pump),
                    mock.patch.object(
                        runtime_module, "terminate_remaining_process_group",
                        return_value=False,
                    ) as cleanup,
                    mock.patch.object(runtime_module, "TelemetrySampler"),
                    mock.patch.object(runtime_module, "RssSampler"),
                    mock.patch.object(core, "log") as log,
                    mock.patch.object(process, "POST_EXIT_OUTPUT_DRAIN_SECONDS", 0.02),
                ):
                    started = time.monotonic()
                    result = runner.run_command("fixture", 5, stage=stage)

                self.assertLess(time.monotonic() - started, 1.0)
                expected = (
                    "verification_background_process_leak"
                    if verification else "command_background_process_leak"
                )
                self.assertEqual(result["exit_code"], 126)
                self.assertEqual(result["direct_exit_code"], 7)
                self.assertEqual(result["failure_reason"], expected)
                self.assertTrue(result["post_exit_output_incomplete"])
                self.assertEqual(runner._last_failure_reason, expected)
                final = next(e for e in events if e["event"] == "command_finished")
                self.assertEqual(final["direct_exit_code"], 7)
                self.assertTrue(final["post_exit_output_incomplete"])
                self.assertEqual(final["failure_reason"], expected)
                cleanup.assert_called_once()
                pump.stop.assert_called_once()
                self.assertTrue(any(
                    "stdout EOF not observed" in str(call)
                    for call in log.call_args_list
                ))

    def test_runtime_normal_eof_does_not_fail_even_with_short_timeout(self) -> None:
        child, pump = finished_child(0), output_pump(eof=True)
        runner = runtime_module.RuntimeExecutor(core)
        runner._idle_timeout = 0
        runner._memory_limit_mb = 0
        runner._command_count = 1
        runner._primary_count = 1
        with (
            mock.patch.object(runtime_module, "spawn_shell", return_value=child),
            mock.patch.object(runtime_module, "start_output_pump", return_value=pump),
            mock.patch.object(runtime_module, "terminate_remaining_process_group", return_value=False),
            mock.patch.object(runtime_module, "TelemetrySampler"),
            mock.patch.object(runtime_module, "RssSampler"),
            mock.patch.object(core, "log"),
        ):
            result = runner.run_command("fixture", 1)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["output"], "final output\n")
        self.assertFalse(result["background_process_leak"])

    def test_argv_command_timeout_remains_primary_after_missing_eof(self) -> None:
        child, pump = finished_child(-15), output_pump()
        alive = {"value": True}
        child.poll.side_effect = lambda: None if alive["value"] else -15

        def terminate(_child: object, _log: object) -> None:
            alive["value"] = False

        with (
            mock.patch.object(process, "spawn_argv", return_value=child),
            mock.patch.object(process, "start_input_writer", return_value=None),
            mock.patch.object(process, "start_output_pump", return_value=pump),
            mock.patch.object(process, "terminate_process_group", side_effect=terminate),
            mock.patch.object(process, "terminate_remaining_process_group", return_value=False),
            mock.patch.object(process, "POST_EXIT_OUTPUT_DRAIN_SECONDS", 0.02),
        ):
            result = process.run_argv_bounded(
                ["fixture"], cwd=Path.cwd(), env={}, timeout=0.01,
                output_limit=256, log=lambda _message: None,
            )
        self.assertEqual(result["exit_code"], 124)
        self.assertEqual(result["failure_reason"], "command_timeout")
        self.assertEqual(result["direct_exit_code"], -15)
        self.assertTrue(result["post_exit_output_incomplete"])

    def test_legacy_command_timeout_remains_primary_after_missing_eof(self) -> None:
        child, pump = finished_child(-15), output_pump()
        alive = {"value": True}
        child.poll.side_effect = lambda: None if alive["value"] else -15

        def terminate(_child: object) -> None:
            alive["value"] = False

        with (
            mock.patch.object(core, "spawn_shell", return_value=child),
            mock.patch.object(core, "start_output_pump", return_value=pump),
            mock.patch.object(core, "kill_process_group", side_effect=terminate),
            mock.patch.object(core, "terminate_remaining_process_group", return_value=False),
            mock.patch.object(core, "log"),
            mock.patch.object(process, "POST_EXIT_OUTPUT_DRAIN_SECONDS", 0.02),
        ):
            result = core.run_command("fixture", 0.01)
        self.assertEqual(result["exit_code"], 124)
        self.assertEqual(result["failure_reason"], "command_timeout")
        self.assertEqual(result["direct_exit_code"], -15)
        self.assertTrue(result["post_exit_output_incomplete"])

    def test_runtime_timeout_precedence_and_final_event(self) -> None:
        child, pump = finished_child(-15), output_pump()
        alive = {"value": True}
        child.poll.side_effect = lambda: None if alive["value"] else -15

        def terminate(_child: object) -> None:
            alive["value"] = False

        runner = runtime_module.RuntimeExecutor(core)
        runner._idle_timeout = 0
        runner._memory_limit_mb = 0
        runner._command_count = 1
        runner._primary_count = 1
        events: list[dict] = []
        runner._progress = events.append
        with (
            mock.patch.object(runtime_module, "spawn_shell", return_value=child),
            mock.patch.object(runtime_module, "start_output_pump", return_value=pump),
            mock.patch.object(runtime_module, "terminate_remaining_process_group", return_value=False),
            mock.patch.object(runtime_module, "TelemetrySampler"),
            mock.patch.object(runtime_module, "RssSampler"),
            mock.patch.object(core, "kill_process_group", side_effect=terminate),
            mock.patch.object(core, "log"),
            mock.patch.object(process, "POST_EXIT_OUTPUT_DRAIN_SECONDS", 0.02),
        ):
            result = runner.run_command("fixture", 0.01)
        self.assertEqual(result["exit_code"], 124)
        self.assertEqual(result["failure_reason"], "command_timeout")
        self.assertEqual(result["direct_exit_code"], -15)
        self.assertTrue(result["post_exit_output_incomplete"])
        self.assertEqual(runner._last_failure_reason, "command_timeout")
        finished = next(event for event in events if event["event"] == "command_finished")
        self.assertEqual(finished["failure_reason"], "command_timeout")
        self.assertTrue(finished["post_exit_output_incomplete"])

    def test_detached_pipe_deadline_is_independent_of_expired_command_budget(self) -> None:
        self.assertEqual(process.post_exit_output_drain_deadline(exited_at=0.999), 2.999)
        self.assertEqual(process.post_exit_output_drain_deadline(exited_at=300.0), 302.0)

    def test_large_valid_output_truncates_tail_without_false_pipe_leak(self) -> None:
        # A fast-exiting producer may leave a full buffered pipe after exit.
        # The finite grace should drain ordinary output, not just empty pipes.
        env = dict(os.environ)
        for name in (
            process.LEASE_FDS_ENV,
            process.LEASE_KEYS_DIGEST_ENV,
            process.RESOURCE_LEASE_FDS_ENV,
            process.LEASE_OWNER_PROOF_ENV,
        ):
            env.pop(name, None)
        result = process.run_argv_bounded(
            [sys.executable, "-c", "import sys; sys.stdout.write('X'*1000000)"],
            cwd=Path.cwd(), env=env, timeout=10.0, output_limit=1024,
            log=lambda _message: None,
        )
        self.assertEqual(result["exit_code"], 0)
        self.assertTrue(result["output_truncated"])
        self.assertEqual(len(result["output"]), 1024)
        self.assertNotIn("background_process_leak", result)

    def test_empty_repository_lease_list_does_not_guess_or_kill_resource_holder(self) -> None:
        # This is a safety boundary, NOT a fix for resource-only orphan locks.
        # A machine-only orphan needs verified ownership and separate watchdog logic.
        with mock.patch.object(recovery, "_signal_process") as signal_process:
            result = recovery.recover_orphaned_repository_leases(
                (), log=lambda _message: None,
            )
        self.assertEqual(result, ())
        signal_process.assert_not_called()


if __name__ == "__main__":
    unittest.main()
