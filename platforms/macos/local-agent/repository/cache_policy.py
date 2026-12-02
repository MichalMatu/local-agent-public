"""Leased control cache maintenance policy for a repository worker turn."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from local_agent.repository.binding import validate_repository_control_binding
from local_agent.repository.context import RepositoryContext
from local_agent.repository.control_cache_recovery import (
    rebuild_published_cache, require_recovery_journal_clear,
)
from local_agent.repository.pack_maintenance import (
    AUTOMATIC_PACK_LIMIT, diagnose_control_sync_failure, inspect_packs,
    maintain_idle_control_packs,
)


def sync_with_cache_diagnosis(core: Any, repository: RepositoryContext,
                              state_dir: Path, sync: Callable[[], None],
                              write_json: Callable[..., None],
                              *, has_pending_publications: Callable[[], bool],
                              has_pending_tasks: Callable[[], bool]) -> None:
    require_recovery_journal_clear(repository)
    try:
        sync()
    except Exception:
        diagnose_control_sync_failure(
            core, repository, state_dir / "control-sync-diagnosis.json", write_json,
        )
        # Only a positively identified severe object store may trigger recovery.
        # Never try to repair DNS failures or metadata locks by replacing a cache.
        try:
            evidence = inspect_packs(repository.control)
            if (not evidence["markers"] and evidence["over_limit"]
                    and (evidence["promisor_packs"] or evidence["large"]
                         or evidence["packs"] > AUTOMATIC_PACK_LIMIT)
                    and not has_pending_publications() and not has_pending_tasks()):
                maintain_idle_cache(
                    core, repository, state_dir,
                    has_pending_publications=has_pending_publications,
                    has_pending_tasks=has_pending_tasks, write_json=write_json,
                )
        except Exception as exc:
            core.log(f"failed-sync cache recovery deferred: {type(exc).__name__}: {exc}")
        # Even a successful replacement requires a fresh sync in the next turn.
        # Preserve the original failure; never dispatch using the failed sync.
        raise


def maintain_idle_cache(core: Any, repository: RepositoryContext, state_dir: Path,
                        *, has_pending_publications: Callable[[], bool],
                        has_pending_tasks: Callable[[], bool],
                        write_json: Callable[..., None]) -> None:
    def verify_binding(path: Path) -> None:
        if repository.agent_binding is None:
            raise RuntimeError("control cache recovery requires binding")
        validate_repository_control_binding(
            repository_id=repository.repository_id,
            repository=repository.repository,
            expected_agent_binding=repository.agent_binding,
            control_dir=path,
        )

    def recover() -> dict[str, Any]:
        return rebuild_published_cache(
            core, repository, has_pending_publications=has_pending_publications,
            has_pending_tasks=has_pending_tasks, verify_binding=verify_binding,
            write_json=write_json,
        )

    maintain_idle_control_packs(core, repository, state_dir / "pack-maintenance.json",
                                write_json, recover_cache=recover)
