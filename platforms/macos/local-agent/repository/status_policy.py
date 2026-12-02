"""Repository heartbeat refresh policy."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

_REMOTE_STATUS_MATCH_FIELDS = (
    "state",
    "daemon_version",
    "self_revision",
    "repository_id",
    "repository",
    "agent_binding",
    "control_branch",
    "default_branch",
    "execution_model",
    "supervisor_pid",
    "execution_variant",
)


def repository_remote_status_due(
    current: dict[str, Any],
    remote: dict[str, Any],
    *,
    heartbeat_seconds: float,
    now: datetime | None = None,
) -> bool:
    """Return whether repository status must be refreshed on the remote branch."""
    if not remote:
        return True
    if any(remote.get(field) != current.get(field) for field in _REMOTE_STATUS_MATCH_FIELDS):
        return True

    raw_updated_at = remote.get("updated_at")
    if not isinstance(raw_updated_at, str) or not raw_updated_at:
        return True
    try:
        updated_at = datetime.fromisoformat(raw_updated_at)
    except ValueError:
        return True
    if updated_at.tzinfo is None:
        return True

    reference = now or datetime.now(timezone.utc)
    age = max(
        0.0,
        (reference.astimezone(timezone.utc) - updated_at.astimezone(timezone.utc)).total_seconds(),
    )
    return age >= heartbeat_seconds
