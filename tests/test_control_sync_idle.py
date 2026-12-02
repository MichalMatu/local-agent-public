import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from local_agent.foundation import storage


class ControlIdleTests(unittest.TestCase):
    def test_head_comparison(self):
        tip = "a" * 40
        other = "b" * 40
        ref = "refs/heads/agent-control"
        for local, tracking, remote, expected, network in (
            (tip, tip, tip + "\t" + ref, True, True),
            (tip, tip, other + "\t" + ref, False, True),
            (tip, other, "", False, False),
            ("invalid", "invalid", "", False, False),
            (tip, tip, tip + "\trefs/heads/other", False, True),
            (tip, tip, "", False, True),
        ):
            with self.subTest(local=local, tracking=tracking, remote=remote):
                core = SimpleNamespace(
                    CONTROL=Path("/tmp/control"), CONTROL_BRANCH="agent-control",
                    process=mock.Mock(side_effect=[
                        {"exit_code": 0, "output": local},
                        {"exit_code": 0, "output": tracking},
                    ]),
                )
                with mock.patch.object(storage, "run_git_with_network_retry",
                                       return_value={"exit_code": 0, "output": remote}) as run:
                    self.assertEqual(storage.control_heads_match(core), expected)
                    self.assertEqual(run.call_count, int(network))

    def test_missing_tracking_ref(self):
        core = SimpleNamespace(
            CONTROL=Path("/tmp/control"), CONTROL_BRANCH="agent-control",
            process=mock.Mock(side_effect=[
                {"exit_code": 0, "output": "a" * 40},
                {"exit_code": 128, "output": ""},
            ]),
        )
        with mock.patch.object(storage, "run_git_with_network_retry") as run:
            self.assertFalse(storage.control_heads_match(core))
            run.assert_not_called()

    def test_sync_skips_pull_only_on_match(self):
        for match in (True, False):
            with self.subTest(match=match):
                core = SimpleNamespace(
                    CONTROL=Path("/tmp/control"), CONTROL_BRANCH="agent-control",
                    CONTROL_GIT_LOCK=nullcontext(),
                    process=mock.Mock(side_effect=[
                        {"exit_code": 0, "output": ""},
                        {"exit_code": 0, "output": "agent-control"},
                    ]),
                )
                with mock.patch.object(storage, "control_heads_match", return_value=match), mock.patch.object(
                    storage, "run_git_with_network_retry", return_value={"exit_code": 0, "output": ""}
                ) as run:
                    storage.sync_control(core, tasks_dir=".agent/hosts/worker-a/tasks")
                    self.assertEqual(run.call_count, int(not match))

    def test_remote_failure_is_not_a_match(self):
        core = SimpleNamespace(
            CONTROL=Path("/tmp/control"), CONTROL_BRANCH="agent-control",
            process=mock.Mock(return_value={"exit_code": 0, "output": "a" * 40}),
        )
        with mock.patch.object(storage, "run_git_with_network_retry",
                               return_value={"exit_code": 128, "output": "fatal: network unavailable"}):
            with self.assertRaises(RuntimeError):
                storage.control_heads_match(core)
