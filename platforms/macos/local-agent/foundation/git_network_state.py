"""Process-local network cooldown and Git failure classification."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

CONTROL_GIT_CIRCUIT_OPEN_SECONDS = 30.0
TRANSIENT_GIT_NETWORK_MARKERS = (
    "connection closed by",
    "connection reset by peer",
    "connection timed out",
    "operation timed out",
    "network is unreachable",
    "could not resolve host",
    "could not resolve hostname",
    "remote end hung up unexpectedly",
    "ssh_exchange_identification: connection closed",
    "kex_exchange_identification: read: connection reset",
    "rpc failed; curl 56",
    "gnutls recv error",
    "tls connection was non-properly terminated",
    "the requested url returned error: 502",
    "the requested url returned error: 503",
    "the requested url returned error: 504",
    "curl 28",
    "curl 52",
    "curl 55",
)


@dataclass
class GitNetworkCircuitBreaker:
    """Process-local guard that suppresses repeated control-plane network stalls."""

    open_seconds: float = CONTROL_GIT_CIRCUIT_OPEN_SECONDS
    open_until: float = 0.0

    def retry_after(self, now: float) -> float:
        return max(0.0, self.open_until - now)

    def open(self, now: float) -> None:
        self.open_until = now + self.open_seconds

    def reset(self) -> None:
        self.open_until = 0.0


@lru_cache(maxsize=128)
def _control_network_circuit(checkout: Path) -> GitNetworkCircuitBreaker:
    return GitNetworkCircuitBreaker()


def control_network_circuit(checkout: Path) -> GitNetworkCircuitBreaker:
    """Share cooldown across control operations, never across independent checkouts."""
    return _control_network_circuit(Path(checkout).resolve())


def is_transient_git_network_failure(result: dict[str, Any]) -> bool:
    """Return True only for failures that look like temporary network transport errors."""
    if int(result.get("exit_code", 0)) == 0:
        return False
    if bool(result.get("network_circuit_open")):
        return True
    if bool(result.get("timed_out")):
        return True
    output = str(result.get("output", "")).lower()
    return any(marker in output for marker in TRANSIENT_GIT_NETWORK_MARKERS)


def git_failure_diagnostic(result: dict[str, Any]) -> str:
    """Return non-empty bounded diagnostics even when Git emitted no text."""
    output = str(result.get("output", "")).strip()
    if output:
        return output

    details = [f"exit_code={int(result.get('exit_code', 1))}"]
    if bool(result.get("timed_out")):
        details.append("timed_out=true")
    if bool(result.get("background_process_leak")):
        details.append("background_process_leak=true")
    failure_reason = str(result.get("failure_reason", "")).strip()
    if failure_reason:
        details.append(f"failure_reason={failure_reason}")
    elapsed = result.get("elapsed_seconds")
    if isinstance(elapsed, (int, float)):
        details.append(f"elapsed_seconds={float(elapsed):.3f}")
    return "git failed without output (" + ", ".join(details) + ")"
