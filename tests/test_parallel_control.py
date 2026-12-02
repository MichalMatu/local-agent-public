from __future__ import annotations

import contextlib
from dataclasses import replace
import fcntl
import json
import tempfile
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest import mock

import local_agent.supervisor.orchestrator as parallel
import local_agent.daemon.service as agentd
from local_agent.foundation.process import ExecutionLeaseBusy
from local_agent.repository.context import RepositoryContext
from local_agent.supervisor import macos_release_admission as gate


def repository(root: Path) -> RepositoryContext:
    return RepositoryContext(
        repository_id="control-repo",
        repository="owner/control-repo",
        control=root / "control",
        work=root / "work",
        checkpoints=root / "checkpoints",
    )


class ParallelControlProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        # Avoid binding an installed host inbox during isolated unit tests.
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.state_patch = mock.patch.object(agentd, "STATE_DIR", self.state_dir)
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.status_path = self.root / "status.json"
        # Mailbox paths are mutable process globals. Other integration cases
        # bind host-scoped repositories, so each probe test must start from
        # the legacy namespace and restore its caller's selection afterward.
        names = (
            "REMOTE_TASKS_DIR", "REMOTE_RESULTS_DIR", "REMOTE_RUNS_DIR",
            "REMOTE_DAEMON_STATUS", "REMOTE_CONTROL_REQUEST", "REMOTE_CONTROL_ACK_DIR",
        )
        original = {name: getattr(agentd, name) for name in names}
        def restore_mailbox_paths() -> None:
            for name, value in original.items():
                setattr(agentd, name, value)

        self.addCleanup(restore_mailbox_paths)
        agentd.configure_task_mailbox()
        self.status_patch = mock.patch.object(agentd, "LOCAL_STATUS_PATH", self.status_path)
        self.status_patch.start()
        self.original_control = agentd.core.CONTROL
        agentd.core.CONTROL = self.root / "control"
        (agentd.core.CONTROL / ".agent" / "daemon" / "acks").mkdir(
            parents=True,
            exist_ok=True,
        )

    def tearDown(self) -> None:
        self.status_patch.stop()
        agentd.core.CONTROL = self.original_control
        self.tmp.cleanup()

    def request_path(self) -> Path:
        return agentd.core.CONTROL / agentd.REMOTE_CONTROL_REQUEST

    def test_missing_request_does_not_trigger_drain(self) -> None:
        self.assertIs(
            parallel.pending_control_request_from_bound_checkout(),
            parallel.ControlProbeResult.CLEAR,
        )

    def test_unacknowledged_request_triggers_drain(self) -> None:
        path = self.request_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"id": "restart-1", "action": "restart"}),
            encoding="utf-8",
        )
        with mock.patch.object(agentd, "control_ack_published", return_value=False):
            self.assertIs(
                parallel.pending_control_request_from_bound_checkout(),
                parallel.ControlProbeResult.PENDING,
            )

    def test_acknowledged_request_does_not_trigger_repeat_drain(self) -> None:
        path = self.request_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"id": "status-1", "action": "status"}),
            encoding="utf-8",
        )
        ack = (
            agentd.core.CONTROL
            / agentd.REMOTE_CONTROL_ACK_DIR
            / "status-1.json"
        )
        ack.parent.mkdir(parents=True, exist_ok=True)
        ack.write_text("{}\n", encoding="utf-8")
        with mock.patch.object(agentd, "control_ack_published", return_value=True):
            self.assertIs(
                parallel.pending_control_request_from_bound_checkout(),
                parallel.ControlProbeResult.CLEAR,
            )

    def test_malformed_request_is_not_allowed_to_force_drain(self) -> None:
        path = self.request_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")
        with mock.patch.object(parallel, "log") as log:
            self.assertIs(
                parallel.pending_control_request_from_bound_checkout(),
                parallel.ControlProbeResult.CLEAR,
            )
        self.assertIn("invalid daemon control request", log.call_args.args[0])

    def test_ack_probe_failure_is_deferred_for_prompt_retry(self) -> None:
        path = self.request_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"id": "status-retry", "action": "status"}),
            encoding="utf-8",
        )
        with mock.patch.object(
            agentd, "control_ack_published", side_effect=RuntimeError("network down")
        ), mock.patch.object(parallel, "log"):
            self.assertIs(
                parallel.pending_control_request_from_bound_checkout(),
                parallel.ControlProbeResult.DEFERRED,
            )

    def test_probe_uses_only_control_repository_lease(self) -> None:
        repo = repository(self.root)
        with mock.patch.object(
            parallel.serial_worker,
            "repository_execution_lease",
            return_value=contextlib.nullcontext(),
        ) as lease, mock.patch.object(
            parallel.supervisor_control,
            "bind_supervisor_control",
        ), mock.patch.object(
            parallel.supervisor_control,
            "sync_control_quietly",
        ), mock.patch.object(
            parallel,
            "pending_control_request_from_bound_checkout",
            return_value=parallel.ControlProbeResult.PENDING,
        ):
            self.assertIs(
                parallel.probe_control_request(repo),
                parallel.ControlProbeResult.PENDING,
            )
        lease.assert_called_once_with(repo)

    def test_service_control_passes_parallel_status_metadata(self) -> None:
        repo = repository(self.root)
        with mock.patch.object(
            parallel, "supervisor_control_leases", return_value=contextlib.nullcontext()
        ), mock.patch.object(
            parallel.supervisor_control, "bind_supervisor_control"
        ), mock.patch.object(
            parallel.supervisor_control, "sync_control_quietly"
        ), mock.patch.object(
            agentd, "publish_daemon_status"
        ), mock.patch.object(
            agentd, "handle_control_request"
        ) as handle_control, mock.patch.object(
            agentd, "maybe_self_update"
        ):
            self.assertTrue(
                parallel.service_control(
                    [repo],
                    registry_path=None,
                    max_workers=2,
                    once=False,
                )
            )
        status_extra = handle_control.call_args.kwargs["status_extra"]
        self.assertEqual(status_extra["execution_model"], parallel.PARALLEL_EXECUTION_MODEL)
        self.assertEqual(status_extra["max_parallel_workers"], 2)
        self.assertEqual(status_extra["supervisor_control_repository"], repo.repository_id)

    def test_frozen_control_paths_do_not_sync_or_acquire_repository_leases(self) -> None:
        repo = repository(self.root)
        config = self.state_dir / gate.CONFIG
        config.touch(mode=0o600)
        config.write_text('{"version":1,"enabled":true}')
        marker = self.state_dir / gate.FROZEN
        marker.touch(mode=0o600)
        marker.write_text('{"state":"draining"}')
        with (
            mock.patch.object(gate.sys, "platform", "darwin"),
            mock.patch.object(parallel.supervisor_control, "sync_control_quietly") as sync,
            mock.patch.object(parallel, "acquire_execution_leases") as global_leases,
            mock.patch.object(parallel.serial_worker, "acquire_execution_leases") as repo_leases,
        ):
            self.assertEqual(parallel.probe_control_request(repo), parallel.ControlProbeResult.DEFERRED)
            self.assertFalse(parallel.service_control([repo], registry_path=None, max_workers=2, once=False))
            self.assertFalse(parallel.service_operator_result_publication([repo], max_workers=2))
        sync.assert_not_called()
        global_leases.assert_not_called()
        repo_leases.assert_not_called()
        self.assertEqual(json.loads(self.status_path.read_text())["state"], "idle")

    def test_admitted_control_sync_must_finish_before_exclusive_release_fence(self) -> None:
        repo = repository(self.root)
        config = self.state_dir / gate.CONFIG
        config.touch(mode=0o600)
        config.write_text('{"version":1,"enabled":true}')
        lock = self.state_dir / gate.LOCK

        def sync_control():
            with lock.open("r+") as handle:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

        with (
            mock.patch.object(gate.sys, "platform", "darwin"),
            mock.patch.object(parallel.serial_worker, "repository_execution_lease",
                              return_value=contextlib.nullcontext()),
            mock.patch.object(parallel.supervisor_control, "bind_supervisor_control"),
            mock.patch.object(parallel.supervisor_control, "sync_control_quietly", side_effect=sync_control) as sync,
            mock.patch.object(parallel, "handle_bound_disable_control", return_value=True),
        ):
            self.assertEqual(parallel.probe_control_request(repo), parallel.ControlProbeResult.CLEAR)
        sync.assert_called_once()
        with lock.open("r+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_frozen_scheduler_keeps_heartbeat_and_skips_polling(self) -> None:
        (self.state_dir / gate.FROZEN).write_text('{"state":"draining"}')
        repo = repository(self.root)
        for disabled in (False, True):
            with (
                self.subTest(disabled=disabled),
                mock.patch.object(parallel, "parse_args",
                                  return_value=SimpleNamespace(registry=None, max_workers=2, once=False)),
                mock.patch.object(agentd, "acquire_daemon_lock"),
                mock.patch.object(parallel, "_daemon_lock_handle", None),
                mock.patch.object(parallel, "install_signal_handlers"),
                mock.patch.object(parallel, "load_repository_registry", return_value=[repo]) as registry,
                mock.patch.object(parallel.agent_operator, "is_disabled", return_value=disabled),
                mock.patch.object(parallel, "service_control") as control,
                mock.patch.object(parallel.host_remote_worker, "host_intake_polling_enabled") as discover,
                mock.patch.object(parallel.time, "sleep", side_effect=SystemExit),
                self.assertRaises(SystemExit),
            ):
                parallel.main()
            registry.assert_called_once()  # Startup validation only.
            control.assert_not_called()
            discover.assert_not_called()
            status = json.loads(self.status_path.read_text())
            self.assertEqual(status["state"], "disabled" if disabled else "idle")
            self.assertEqual(status["active_worker_count"], 0)

    def test_host_control_skips_legacy_conversation_update_and_observability(self) -> None:
        host = replace(repository(self.root), host_id="worker-a", host_mailbox_enabled=True)
        with mock.patch.object(
            parallel, "supervisor_control_leases", return_value=contextlib.nullcontext()
        ), mock.patch.object(
            parallel.supervisor_control, "bind_supervisor_control"
        ), mock.patch.object(
            parallel.supervisor_control, "sync_control_quietly"
        ), mock.patch.object(
            parallel, "handle_bound_disable_control", return_value=False
        ), mock.patch.object(
            agentd, "publish_daemon_status"
        ), mock.patch.object(
            agentd, "handle_control_request"
        ) as handle, mock.patch.object(
            agentd, "maybe_self_update"
        ) as self_update, mock.patch.object(
            parallel.conversation_supervisor, "service_control_plane"
        ) as conversation, mock.patch.object(
            parallel.operator_observability, "publish_operator_status"
        ) as observation:
            self.assertTrue(parallel.service_control(
                [host], registry_path=None, max_workers=1, once=True,
            ))
        handle.assert_called_once()
        self_update.assert_not_called()
        conversation.assert_not_called()
        observation.assert_not_called()

    def test_busy_control_repository_reports_lease_busy_without_immediate_global_drain(self) -> None:
        repo = repository(self.root)

        @contextlib.contextmanager
        def busy_lease(_repository):
            raise ExecutionLeaseBusy("repo:control-repo")
            yield

        with mock.patch.object(
            parallel.serial_worker,
            "repository_execution_lease",
            side_effect=busy_lease,
        ):
            self.assertIs(
                parallel.probe_control_request(repo),
                parallel.ControlProbeResult.LEASE_BUSY,
            )

    def test_control_activity_precedes_leases_and_clears_after_failure(self) -> None:
        repo = repository(self.root)
        for error in (ExecutionLeaseBusy("control-busy"), RuntimeError("sync failed")):
            with self.subTest(error=type(error).__name__):
                @contextlib.contextmanager
                def lease(_repositories):
                    status = json.loads(self.status_path.read_text(encoding="utf-8"))
                    self.assertEqual(status["state"], "running")
                    self.assertEqual(status["supervisor_control_repository"], repo.repository_id)
                    raise error
                    yield

                with mock.patch.object(
                    parallel, "supervisor_control_leases", side_effect=lease
                ), mock.patch.object(parallel, "log"), mock.patch.object(
                    parallel.agent_operator, "is_disabled", return_value=False
                ):
                    self.assertFalse(parallel.service_control(
                        [repo], registry_path=None, max_workers=2, once=False
                    ))
                status = json.loads(self.status_path.read_text(encoding="utf-8"))
                self.assertEqual(status["state"], "idle")
                self.assertNotIn("supervisor_control_repository", status)

    def test_control_service_preserves_disabled_status(self) -> None:
        with mock.patch.object(
            parallel, "supervisor_control_leases", side_effect=ExecutionLeaseBusy("busy")
        ), mock.patch.object(parallel.agent_operator, "is_disabled", return_value=True):
            self.assertFalse(parallel.service_control(
                [repository(self.root)], registry_path=None, max_workers=2, once=False
            ))
        status = json.loads(self.status_path.read_text(encoding="utf-8"))
        self.assertEqual(status["state"], "disabled")
        self.assertNotIn("supervisor_control_repository", status)

    def test_publication_only_service_does_not_run_global_control_or_self_update(self) -> None:
        target = repository(self.root)
        with mock.patch.object(parallel, "publish_local_supervisor_status"), mock.patch.object(
            parallel, "supervisor_control_leases", return_value=contextlib.nullcontext()
        ), mock.patch.object(
            parallel.supervisor_control, "bind_supervisor_control"
        ), mock.patch.object(
            parallel.supervisor_control, "sync_control_quietly"
        ), mock.patch.object(
            parallel.conversation_supervisor, "publish_pending_result_only", return_value=True
        ) as publish, mock.patch.object(
            parallel, "handle_bound_disable_control"
        ) as disable, mock.patch.object(
            parallel.agentd, "handle_control_request"
        ) as control, mock.patch.object(
            parallel.agentd, "maybe_self_update"
        ) as update:
            self.assertTrue(
                parallel.service_operator_result_publication([target], max_workers=2)
            )
        publish.assert_called_once_with()
        disable.assert_not_called()
        control.assert_not_called()
        update.assert_not_called()


if __name__ == "__main__":
    unittest.main()
