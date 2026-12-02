from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from local_agent.repository import cache_policy


class CachePolicyTests(unittest.TestCase):
    def test_failed_sync_recovery_requires_positive_evidence_and_no_pending_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repository = SimpleNamespace(control=root / "control")
            core = SimpleNamespace(log=mock.Mock())
            failure = RuntimeError("original sync failure")
            sync = mock.Mock(side_effect=failure)
            write_json = mock.Mock()
            severe = {"markers": (), "over_limit": True, "promisor_packs": 9000,
                      "large": True, "packs": 9000}
            for evidence, pending, expected in (
                (severe, False, True),
                (severe, True, False),
                (dict(severe, markers=("index.lock",)), False, False),
                (dict(severe, over_limit=False), False, False),
            ):
                with self.subTest(evidence=evidence, pending=pending):
                    with mock.patch.object(cache_policy, "require_recovery_journal_clear"), mock.patch.object(
                        cache_policy, "diagnose_control_sync_failure",
                    ), mock.patch.object(cache_policy, "inspect_packs", return_value=evidence), mock.patch.object(
                        cache_policy, "maintain_idle_cache",
                    ) as recover:
                        with self.assertRaises(RuntimeError) as raised:
                            cache_policy.sync_with_cache_diagnosis(
                                core, repository, root, sync, write_json,
                                has_pending_publications=lambda: pending,
                                has_pending_tasks=lambda: False,
                            )
                        self.assertIs(raised.exception, failure)
                        self.assertEqual(recover.call_count, int(expected))

    def test_recovery_failure_preserves_original_sync_exception(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repository = SimpleNamespace(control=root / "control")
            core = SimpleNamespace(log=mock.Mock())
            failure = RuntimeError("original sync failure")
            evidence = {"markers": (), "over_limit": True, "promisor_packs": 9000,
                        "large": True, "packs": 9000}
            with mock.patch.object(cache_policy, "require_recovery_journal_clear"), mock.patch.object(
                cache_policy, "diagnose_control_sync_failure",
            ), mock.patch.object(cache_policy, "inspect_packs", return_value=evidence), mock.patch.object(
                cache_policy, "maintain_idle_cache", side_effect=RuntimeError("repair uncertain"),
            ):
                with self.assertRaises(RuntimeError) as raised:
                    cache_policy.sync_with_cache_diagnosis(
                        core, repository, root, mock.Mock(side_effect=failure), mock.Mock(),
                        has_pending_publications=lambda: False, has_pending_tasks=lambda: False,
                    )
                self.assertIs(raised.exception, failure)
                core.log.assert_called_once()

    def test_ambiguous_journal_blocks_sync_entirely(self):
        core = SimpleNamespace(log=mock.Mock())
        sync = mock.Mock()
        with mock.patch.object(cache_policy, "require_recovery_journal_clear",
                               side_effect=RuntimeError("ambiguous recovery")):
            with self.assertRaisesRegex(RuntimeError, "ambiguous recovery"):
                cache_policy.sync_with_cache_diagnosis(
                    core, SimpleNamespace(), Path("/tmp/fixture"), sync, mock.Mock(),
                    has_pending_publications=lambda: False, has_pending_tasks=lambda: False,
                )
        sync.assert_not_called()


if __name__ == "__main__":
    unittest.main()
