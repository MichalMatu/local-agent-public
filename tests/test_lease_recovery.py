from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import local_agent.foundation.process as agent_process
import local_agent.foundation.lease_recovery as lease_recovery
from local_agent import entrypoint
from local_agent.foundation.lease_recovery import (
    recover_orphaned_repository_leases,
    repository_leases_busy,
)
from local_agent.foundation.process import (
    LEASE_FDS_ENV,
    LEASE_KEYS_DIGEST_ENV,
    RESOURCE_LEASE_FDS_ENV,
    acquire_execution_leases,
    popen_registered,
    unregister_process,
)


def _native_lsof_holders_with_transient_retry(path: Path) -> set[int]:
    """Retry test-only 3s lsof timeouts, never relax production owner proof."""
    for attempt in range(3):
        try:
            return lease_recovery._lsof_holder_pids(
                (path,), log=lambda _message: None,
            )
        except RuntimeError as exc:
            if "exit=124" not in str(exc) or attempt == 2:
                raise
            time.sleep(0.2)
    raise AssertionError("native lsof retry bound not reached")


class LeaseRecoveryTests(unittest.TestCase):
    def tearDown(self) -> None:
        agent_process.reset_process_lifecycle_for_tests()

    def test_native_lsof_timeout_retry_preserves_real_holder_proof(self) -> None:
        with (
            mock.patch.object(
                lease_recovery, "_lsof_holder_pids",
                side_effect=[RuntimeError("inspection exit=124"), {4321}],
            ) as scan,
            mock.patch("tests.test_lease_recovery.time.sleep") as delay,
        ):
            self.assertEqual(
                _native_lsof_holders_with_transient_retry(Path("/test.lock")),
                {4321},
            )
        self.assertEqual(scan.call_count, 2)
        delay.assert_called_once()

    def test_native_lsof_unrelated_failure_does_not_retry(self) -> None:
        with mock.patch.object(
            lease_recovery, "_lsof_holder_pids",
            side_effect=RuntimeError("ambiguous Darwin lease holders"),
        ) as scan:
            with self.assertRaisesRegex(RuntimeError, "ambiguous"):
                _native_lsof_holders_with_transient_retry(Path("/test.lock"))
        scan.assert_called_once()

    def test_native_lsof_timeout_retry_still_fails_closed(self) -> None:
        with (
            mock.patch.object(
                lease_recovery, "_lsof_holder_pids",
                side_effect=RuntimeError("inspection exit=124"),
            ) as scan,
            mock.patch("tests.test_lease_recovery.time.sleep"),
        ):
            with self.assertRaisesRegex(RuntimeError, "exit=124"):
                _native_lsof_holders_with_transient_retry(Path("/test.lock"))
        self.assertEqual(scan.call_count, 3)

    def test_per_turn_proof_is_durable_unique_and_inherited(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp)
            first = acquire_execution_leases(lock_dir, ("repository:one",))
            first_proof = first.environment()[agent_process.LEASE_OWNER_PROOF_ENV]
            try:
                self.assertEqual(len(first_proof), 32)
                self.assertEqual(
                    json.loads(first.paths[0].read_text())["owner_proof"],
                    first_proof,
                )
            finally:
                first.close()

            second = acquire_execution_leases(lock_dir, ("repository:one",))
            try:
                second_proof = second.environment()[agent_process.LEASE_OWNER_PROOF_ENV]
                self.assertNotEqual(first_proof, second_proof)
                self.assertEqual(
                    json.loads(second.paths[0].read_text())["owner_proof"],
                    second_proof,
                )
            finally:
                second.close()

    def test_busy_probe_does_not_require_lease_metadata_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            leases = acquire_execution_leases(lock_dir, ("repository:one",))
            try:
                self.assertTrue(repository_leases_busy(leases.paths))
            finally:
                leases.close()
            self.assertFalse(repository_leases_busy(leases.paths))

    def test_orphan_recovery_releases_inherited_resource_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock_dir = root / "repository-locks"
            leases = acquire_execution_leases(lock_dir, ("repository:one",))
            resource_path = root / "machine.lock"
            resource = resource_path.open("a+", encoding="utf-8")
            fcntl.flock(resource.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            env = os.environ.copy()
            env.update(leases.environment())
            env[RESOURCE_LEASE_FDS_ENV] = str(resource.fileno())
            holder = popen_registered(
                [
                    sys.executable,
                    "-c",
                    "import time; print('holder-ready', flush=True); time.sleep(60)",
                ],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
            probe = resource_path.open("a+", encoding="utf-8")
            try:
                assert holder.stdout is not None
                self.assertEqual(holder.stdout.readline().strip(), "holder-ready")
                paths = leases.paths
                leases.close()
                resource.close()
                self.assertTrue(repository_leases_busy(paths))
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

                recovered = recover_orphaned_repository_leases(
                    paths,
                    log=lambda _message: None,
                    grace_seconds=0.1,
                )
                self.assertEqual(recovered, (holder.pid,))
                holder.wait(timeout=5)
                self.assertNotEqual(holder.returncode, 0)
                self.assertFalse(repository_leases_busy(paths))

                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
            finally:
                if holder.poll() is None:
                    holder.kill()
                    holder.wait(timeout=5)
                if holder.stdout is not None:
                    holder.stdout.close()
                unregister_process(holder)
                probe.close()
                if not resource.closed:
                    resource.close()
                leases.close()

    def test_orphan_recovery_kills_only_actual_lock_holder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock_dir = root / "locks"
            leases = acquire_execution_leases(lock_dir, ("repository:one",))
            env = os.environ.copy()
            env.update(leases.environment())
            holder_code = (
                "import signal,time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "print('holder-ready', flush=True); "
                "time.sleep(60)"
            )
            holder = popen_registered(
                [sys.executable, "-c", holder_code],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
            observer: subprocess.Popen[str] | None = None
            try:
                assert holder.stdout is not None
                self.assertEqual(holder.stdout.readline().strip(), "holder-ready")
                paths = leases.paths
                leases.close()
                self.assertTrue(repository_leases_busy(paths))

                observer_env = os.environ.copy()
                for name in (LEASE_FDS_ENV, LEASE_KEYS_DIGEST_ENV, RESOURCE_LEASE_FDS_ENV):
                    observer_env.pop(name, None)
                observer_code = (
                    "import sys,time; "
                    "handle=open(sys.argv[1], 'r'); "
                    "print('observer-ready', flush=True); "
                    "time.sleep(60)"
                )
                observer = popen_registered(
                    [sys.executable, "-c", observer_code, str(paths[0])],
                    cwd=root,
                    env=observer_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    start_new_session=True,
                )
                assert observer.stdout is not None
                self.assertEqual(observer.stdout.readline().strip(), "observer-ready")

                recovered = recover_orphaned_repository_leases(
                    paths,
                    log=lambda _message: None,
                    grace_seconds=0.1,
                )
                self.assertEqual(recovered, (holder.pid,))
                holder.wait(timeout=5)
                self.assertNotEqual(holder.returncode, 0)
                self.assertIsNone(observer.poll())
                self.assertFalse(repository_leases_busy(paths))

                reacquired = acquire_execution_leases(lock_dir, ("repository:one",))
                reacquired.close()
            finally:
                if holder.poll() is None:
                    holder.kill()
                    holder.wait(timeout=5)
                if holder.stdout is not None:
                    holder.stdout.close()
                unregister_process(holder)
                if observer is not None:
                    if observer.poll() is None:
                        observer.kill()
                        observer.wait(timeout=5)
                    if observer.stdout is not None:
                        observer.stdout.close()
                    unregister_process(observer)



class DarwinLsofLockFieldTests(unittest.TestCase):
    """Isolated Mac ownership-fixture tests: never signal a production process."""

    PROOF = "a" * 32

    def _holders(
        self, output: str, *, owned: tuple[int, ...] = (41002,),
        metadata: bool = True, truncated: bool = False,
    ) -> set[int]:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "synthetic.lock"
            path.write_text(
                json.dumps({"owner_proof": self.PROOF}) if metadata else "{}",
                encoding="utf-8",
            )

            def process_output(args, **_kwargs):
                return {
                    "exit_code": 0,
                    "output": output,
                    "output_truncated": truncated,
                }

            with (
                mock.patch.object(
                    lease_recovery.shutil, "which", return_value="/usr/sbin/lsof",
                ),
                mock.patch.object(
                    lease_recovery, "run_argv_bounded", side_effect=process_output,
                ),
                mock.patch.object(
                    lease_recovery, "_darwin_process_has_owner_proof",
                    side_effect=lambda pid, proof: pid in owned and proof == self.PROOF,
                ),
                mock.patch.object(
                    lease_recovery, "repository_leases_busy", return_value=True,
                ),
            ):
                return lease_recovery._lsof_holder_pids(
                    (path,), log=lambda _message: None,
                )

    def test_kernel_snapshot_requires_exact_nul_delimited_owner_marker(self) -> None:
        token = ("LOCAL_AGENT_LEASE_OWNER_PROOF=" + self.PROOF).encode("ascii")
        # argc=2, then executable path, NUL padding, exactly two argv
        # entries, then the environment. Only the environment is trusted.
        header = (
            (2).to_bytes(4, byteorder=sys.byteorder, signed=True)
            + b"/usr/bin/python\x00\x00python\x00script.py\x00\x00"
        )
        valid = header + b"EXAMPLE=ok\x00" + token + b"\x00"
        self.assertTrue(
            lease_recovery._darwin_procargs_contains_owner_proof(valid, self.PROOF)
        )
        self.assertFalse(
            lease_recovery._darwin_procargs_contains_owner_proof(valid, "b" * 32)
        )
        self.assertFalse(
            lease_recovery._darwin_procargs_contains_owner_proof(
                header + b"prefix" + token + b"suffix\x00", self.PROOF,
            )
        )

    def test_kernel_snapshot_rejects_owner_marker_in_argv_only(self) -> None:
        token = ("LOCAL_AGENT_LEASE_OWNER_PROOF=" + self.PROOF).encode("ascii")
        argv_only = (
            (2).to_bytes(4, byteorder=sys.byteorder, signed=True)
            + b"/usr/bin/python\x00\x00python\x00"
            + token + b"\x00\x00OTHER=value\x00"
        )
        self.assertFalse(
            lease_recovery._darwin_procargs_contains_owner_proof(argv_only, self.PROOF)
        )
        # The executable path is also outside the trusted environment section.
        path_only = (
            (1).to_bytes(4, byteorder=sys.byteorder, signed=True)
            + token + b"\x00python\x00OTHER=value\x00"
        )
        self.assertFalse(
            lease_recovery._darwin_procargs_contains_owner_proof(path_only, self.PROOF)
        )

    def test_kernel_snapshot_fails_closed_on_malformed_argc_or_truncation(self) -> None:
        token = ("LOCAL_AGENT_LEASE_OWNER_PROOF=" + self.PROOF).encode("ascii")
        for payload in (
            b"\x00",
            (0).to_bytes(4, byteorder=sys.byteorder, signed=True)
            + b"python\x00" + token + b"\x00",
            (5000).to_bytes(4, byteorder=sys.byteorder, signed=True)
            + b"python\x00" + token + b"\x00",
            (3).to_bytes(4, byteorder=sys.byteorder, signed=True)
            + b"python\x00arg0\x00arg1\x00" + token + b"\x00",
            (1).to_bytes(4, byteorder=sys.byteorder, signed=True)
            + b"python\x00arg0\x00" + token,  # missing env terminator
        ):
            with self.subTest(payload=payload[:16]):
                self.assertFalse(
                    lease_recovery._darwin_procargs_contains_owner_proof(
                        payload, self.PROOF,
                    )
                )

    def test_blank_lsof_lock_field_needs_exact_turn_proof(self) -> None:
        # Native Mac lsof emits "l " for both locked and unlocked flock.
        output = (
            "p41001\nf5\nG0x4000;0x0\nl \n"
            "p41002\nf5\nl \nG0x4000;0x0\n"
        )
        with self.assertRaisesRegex(RuntimeError, "ambiguous Darwin lease holders"):
            self._holders(output)

    def test_historical_flag_different_turn_never_selected(self) -> None:
        output = "p41001\nf5\nG0x4000;0x0\nl \n"
        with self.assertRaisesRegex(RuntimeError, "lacks current owner proof"):
            self._holders(output)

    def test_missing_legacy_owner_proof_fails_closed(self) -> None:
        output = "p41002\nf5\nG0x4000;0x0\nlW\n"
        self.assertEqual(self._holders(output, metadata=False), set())

    def test_only_matching_fileglob_and_proven_pid(self) -> None:
        output = (
            "p41001\nf5\nG0x4000;0x0\nlW\n"
            "p41002\nf5\nG0x4000;0x0\nl \n"
            "p41003\nf5\nG0x0;0x0\nlW\n"
        )
        with self.assertRaisesRegex(RuntimeError, "ambiguous Darwin lease holders"):
            self._holders(output, owned=(41002, 41003))

    def test_truncated_holder_inventory_refuses_recovery(self) -> None:
        output = "p41002\nf5\nG0x4000;0x0\nl \n"
        with self.assertRaisesRegex(RuntimeError, "inspection failed"):
            self._holders(output, truncated=True)

    def test_fileglob_state_does_not_bleed_across_descriptors(self) -> None:
        output = (
            "p41002\nf5\nG0x4000;0x0\nl \n"
            "f6\nG0x0;0x0\nl \n"
            "p41001\nf5\nG0x4000;0x0\nl \n"
        )
        with self.assertRaisesRegex(RuntimeError, "ambiguous Darwin lease holders"):
            self._holders(output)

    def test_unique_proven_darwin_candidate_can_be_selected(self) -> None:
        self.assertEqual(
            self._holders("p41002\nf5\nG0x4000;0x0\nl \n"),
            {41002},
        )

    @unittest.skipUnless(sys.platform == "darwin", "requires native macOS")
    def test_native_stale_flag_and_new_owner_never_select_old_pid(self) -> None:
        """A released but still-open lease FD is not ownership evidence."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = acquire_execution_leases(root, ("repository:mac-stale",))
            path = first.paths[0]
            old_env = os.environ.copy()
            old_env.update(first.environment())
            old = popen_registered(
                [
                    sys.executable, "-c",
                    "import os,fcntl,time;"
                    "fd=int(os.environ['LOCAL_AGENT_LEASE_FDS']);"
                    "fcntl.flock(fd,fcntl.LOCK_UN);"
                    "print('unlocked',flush=True);time.sleep(15)",
                ],
                cwd=root, env=old_env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, start_new_session=True,
            )
            new = None
            second = None
            try:
                assert old.stdout is not None
                self.assertEqual(old.stdout.readline().strip(), "unlocked")
                first.close()
                self.assertFalse(repository_leases_busy((path,)))

                second = acquire_execution_leases(root, ("repository:mac-stale",))
                new_env = os.environ.copy()
                new_env.update(second.environment())
                new = popen_registered(
                    [
                        sys.executable, "-c",
                        "import time;print('held',flush=True);time.sleep(15)",
                    ],
                    cwd=root, env=new_env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, start_new_session=True,
                )
                assert new.stdout is not None
                self.assertEqual(new.stdout.readline().strip(), "held")
                second.close()
                self.assertTrue(repository_leases_busy((path,)))
                try:
                    selected = lease_recovery._lsof_holder_pids(
                        (path,), log=lambda _message: None,
                    )
                except RuntimeError as exc:
                    self.assertIn("ambiguous Darwin lease holders", str(exc))
                else:
                    # Darwin releases differ: if old FWASLOCKED has already
                    # cleared, only the active new owner may be selected.
                    self.assertEqual(selected, {new.pid})
                self.assertIsNone(old.poll())
                self.assertIsNone(new.poll())
            finally:
                for child in (new, old):
                    if child is None:
                        continue
                    if child.poll() is None:
                        child.terminate()
                        try:
                            child.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            child.kill()
                            child.wait(timeout=3)
                    if child.stdout is not None:
                        child.stdout.close()
                    unregister_process(child)
                if second is not None:
                    second.close()
                first.close()


    @unittest.skipUnless(sys.platform == "darwin", "requires native macOS")
    def test_native_inherited_flock_and_owner_proof(self) -> None:
        # Real Darwin lsof + kernel process-argument proof for an owned test child.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            leases = acquire_execution_leases(root, ("repository:mac-fixture",))
            path = leases.paths[0]
            env = os.environ.copy()
            env.update(leases.environment())
            child = popen_registered(
                [sys.executable, "-c", "import time; print('ready',flush=True); time.sleep(30)"],
                cwd=root, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, start_new_session=True,
            )
            try:
                assert child.stdout is not None
                self.assertEqual(child.stdout.readline().strip(), "ready")
                leases.close()
                # A busy Mac may time out a 3s lsof scan. The production
                # probe remains fail-closed; the acceptance test gets three
                # bounded opportunities to obtain *real* kernel owner proof.
                # Avoid a second redundant lsof scan used only for diagnostics.
                holders = _native_lsof_holders_with_transient_retry(path)
                self.assertIn(
                    child.pid, holders,
                    msg=(
                        f"holders={holders!r}, "
                        f"kernel_owner_proof={lease_recovery._darwin_process_has_owner_proof(child.pid, env[agent_process.LEASE_OWNER_PROOF_ENV])}"
                    ),
                )
            finally:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=4)
                if child.stdout is not None:
                    child.stdout.close()
                unregister_process(child)
                leases.close()
            self.assertFalse(repository_leases_busy((path,)))


class EntrypointLeaseWatchdogTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="entrypoint-admission-fixture-")
        self.addCleanup(temporary.cleanup)
        state = Path(temporary.name)
        config = state / "macos-release-admission.json"
        config.write_text('{"version":1,"enabled":true}\n', encoding="utf-8")
        config.chmod(0o600)
        self.enterContext(mock.patch.object(entrypoint.agentd, "STATE_DIR", state))

    def _admission_fixture(self, root: Path):
        config = root / "macos-release-admission.json"
        config.write_text('{"version":1,"enabled":true}\n')
        config.chmod(0o600)
        status = root / "status.json"
        status.write_text(json.dumps({"state": "idle", "supervisor_pid": 1234,
                                      "active_repository_ids": []}))
        self.enterContext(mock.patch.object(entrypoint.agentd, "STATE_DIR", root))
        self.enterContext(mock.patch.object(entrypoint.agentd, "LOCAL_STATUS_PATH", status))
        self.enterContext(mock.patch.object(sys, "platform", "darwin"))

    def test_owned_drain_or_exclusive_admission_never_recycles_or_kills_operator(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self._admission_fixture(root)
            leases = acquire_execution_leases(root / "leases", ("repository:operator",))
            self.addCleanup(leases.close)
            marker = root / "macos-release-admission-frozen.json"
            marker.write_text('{"state":"draining"}\n')
            marker.chmod(0o600)
            child = mock.Mock(pid=1234)
            with (
                mock.patch.object(entrypoint, "stop_supervisor") as stop,
                mock.patch.object(entrypoint, "recover_orphaned_repository_leases") as recover,
            ):
                for stage in ("draining", "exclusive"):
                    with self.subTest(stage=stage):
                        descriptor = None
                        if stage == "exclusive":
                            marker.unlink()
                            descriptor = os.open(root / "macos-release-admission.lock", os.O_RDWR)
                            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        try:
                            for action in (
                                lambda: entrypoint._quiescent_lease_observation(1234, leases.paths),
                                lambda: entrypoint._recycle_orphaned_supervisor(child, leases.paths),
                                lambda: entrypoint._recover_orphaned_leases_safely(leases.paths),
                            ):
                                with self.assertRaises(entrypoint.MacReleaseAdmissionBlocked):
                                    action()
                            self.assertTrue(repository_leases_busy(leases.paths))
                        finally:
                            if descriptor is not None:
                                os.close(descriptor)
                stop.assert_not_called()
                recover.assert_not_called()

    def test_orphan_recycle_holds_admission_until_recovery_finishes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self._admission_fixture(root)
            leases = acquire_execution_leases(root / "leases", ("repository:orphan",))
            self.addCleanup(leases.close)
            child = mock.Mock(pid=1234)

            def operator_cannot_freeze(*_args, **_kwargs):
                fd = os.open(root / "macos-release-admission.lock", os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)

            with (
                mock.patch.object(entrypoint, "stop_supervisor", side_effect=operator_cannot_freeze) as stop,
                mock.patch.object(entrypoint, "_recover_orphaned_leases_safely",
                                  side_effect=operator_cannot_freeze) as recover,
            ):
                self.assertTrue(entrypoint._recycle_orphaned_supervisor(child, leases.paths))
            stop.assert_called_once_with(child)
            recover.assert_called_once_with(leases.paths)

    def test_lease_observation_rejects_status_changes_during_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status = Path(tmp) / "status.json"
            initial = {
                "state": "idle", "supervisor_pid": 1234,
                "active_repository_ids": [], "updated_at": "first",
            }
            for state in ("running", "idle"):
                for busy in (True, False):
                    with self.subTest(state=state, busy=busy):
                        status.write_text(json.dumps(initial), encoding="utf-8")

                        def changed_probe(_paths):
                            status.write_text(json.dumps({
                                **initial, "state": state, "updated_at": "next",
                            }), encoding="utf-8")
                            return busy

                        with mock.patch.object(entrypoint.agentd, "LOCAL_STATUS_PATH", status), \
                             mock.patch.object(entrypoint, "repository_leases_busy", changed_probe):
                            self.assertIsNone(entrypoint._quiescent_lease_observation(1234, ()))

    def test_stable_idle_snapshot_accepts_busy_and_free_observations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status = Path(tmp) / "status.json"
            status.write_text(json.dumps({
                "state": "idle", "supervisor_pid": 1234, "active_repository_ids": [],
            }), encoding="utf-8")
            for busy in (True, False):
                with mock.patch.object(entrypoint.agentd, "LOCAL_STATUS_PATH", status), \
                     mock.patch.object(entrypoint, "repository_leases_busy", return_value=busy):
                    self.assertIs(entrypoint._quiescent_lease_observation(1234, ()), busy)
            with mock.patch.object(entrypoint.agentd, "LOCAL_STATUS_PATH", status), \
                 mock.patch.object(entrypoint, "repository_leases_busy") as probe:
                self.assertIsNone(entrypoint._quiescent_lease_observation(5678, ()))
                probe.assert_not_called()

    def test_quiescent_status_must_belong_to_current_supervisor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status = Path(tmp) / "status.json"
            status.write_text(
                json.dumps(
                    {
                        "state": "idle",
                        "supervisor_pid": 1234,
                        "active_repository_ids": [],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(entrypoint.agentd, "LOCAL_STATUS_PATH", status):
                self.assertTrue(entrypoint._quiescent_supervisor_status(1234))
                self.assertFalse(entrypoint._quiescent_supervisor_status(5678))

    def test_running_repository_is_not_quiescent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status = Path(tmp) / "status.json"
            status.write_text(
                json.dumps(
                    {
                        "state": "running",
                        "supervisor_pid": 1234,
                        "active_repository_ids": ["example-tracker"],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(entrypoint.agentd, "LOCAL_STATUS_PATH", status):
                self.assertFalse(entrypoint._quiescent_supervisor_status(1234))

    def test_global_control_status_is_not_quiescent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status = Path(tmp) / "status.json"
            status.write_text(
                json.dumps(
                    {
                        "state": "idle",
                        "supervisor_pid": 1234,
                        "active_repository_ids": [],
                        "supervisor_control_repository": "litegraph",
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(entrypoint.agentd, "LOCAL_STATUS_PATH", status):
                self.assertFalse(entrypoint._quiescent_supervisor_status(1234))

    def test_busy_watch_survives_transient_scheduler_activity(self) -> None:
        started = entrypoint._updated_quiescent_lease_watch(
            None,
            supervisor_quiescent=True,
            leases_busy=True,
            now=10.0,
        )
        self.assertEqual(started, 10.0)

        preserved = entrypoint._updated_quiescent_lease_watch(
            started,
            supervisor_quiescent=False,
            leases_busy=False,
            now=20.0,
        )
        self.assertEqual(preserved, 10.0)

        continued = entrypoint._updated_quiescent_lease_watch(
            preserved,
            supervisor_quiescent=True,
            leases_busy=True,
            now=41.0,
        )
        self.assertEqual(continued, 10.0)
        assert continued is not None
        self.assertGreaterEqual(
            41.0 - continued,
            entrypoint.QUIESCENT_LEASE_STALL_SECONDS,
        )

    def test_verified_quiescent_free_observation_clears_busy_watch(self) -> None:
        cleared = entrypoint._updated_quiescent_lease_watch(
            10.0,
            supervisor_quiescent=True,
            leases_busy=False,
            now=20.0,
        )
        self.assertIsNone(cleared)

    def test_orphan_recovery_guard_refuses_live_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "agentd.lock"
            handle = lock_path.open("a+", encoding="utf-8")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                with mock.patch.object(entrypoint.agentd, "DAEMON_LOCK_PATH", lock_path):
                    with self.assertRaisesRegex(RuntimeError, "refusing orphan recovery"):
                        with entrypoint._orphan_recovery_guard():
                            self.fail("guard must not enter while another daemon owns the lock")
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                handle.close()


if __name__ == "__main__":
    unittest.main()
