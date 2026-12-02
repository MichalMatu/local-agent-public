"""Bounded, event-driven task latency history for the private Termux Agent.

No polling, Git calls, background worker, network, raw task IDs or commands.
This is diagnostic evidence, not an execution or publication receipt.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import tempfile
from typing import Any

HISTORY_LIMIT = 40
FILE_NAME = "task-latency-v1.json"
THRESHOLD_SECONDS = 300.0
REGRESSION_FACTOR = 2.0


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str) or len(value) > 50:
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return result.astimezone(timezone.utc) if result.tzinfo is not None else None


def _duration(result: dict[str, Any]) -> float | None:
    a, b = _time(result.get("started_at")), _time(result.get("finished_at"))
    if a is None or b is None:
        return None
    seconds = (b - a).total_seconds()
    if not math.isfinite(seconds) or not 0 <= seconds <= 86400:
        return None
    return round(seconds, 3)


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    sorted_values = sorted(values)
    index = math.ceil(len(sorted_values) * fraction) - 1
    return round(sorted_values[max(0, index)], 3)


def _snapshot(samples: list[dict[str, Any]]) -> dict[str, Any]:
    duration = [x["seconds"] for x in samples
                if type(x.get("seconds")) in (int, float) and
                math.isfinite(x["seconds"]) and x["seconds"] >= 0]
    recent = samples[-5:]
    alerts: list[str] = []
    if any(x.get("status") == "unknown" for x in recent):
        alerts.append("uncertain-execution")
    if any(x.get("timeout") is True for x in recent):
        alerts.append("execution-timeout")
    if len(recent) >= 5 and sum(
        x.get("seconds") is not None and x["seconds"] > THRESHOLD_SECONDS
        for x in recent
    ) >= 3:
        alerts.append("repeated-long-execution")
    # Baseline precedes the five newest samples to prevent slow samples from
    # self-masking; never compare unlike execution classes.
    past = [x["seconds"] for x in samples[:-5] if x.get("seconds") is not None]
    if len(past) >= 5 and len(recent) >= 5:
        baseline = statistics.median(past[-20:])
        if baseline >= 1.0 and sum(
            x.get("seconds") is not None and x["seconds"] > REGRESSION_FACTOR * baseline
            for x in recent
        ) >= 3:
            alerts.append("execution-regression")
    return {
        "version": 1,
        "source": "termux-agent-local-task-spool",
        "mode": "event-driven",
        "observedAt": samples[-1]["at"] if samples else None,
        "sampleCount": len(samples),
        "medianSeconds": _percentile(duration, 0.5),
        "p95Seconds": _percentile(duration, 0.95),
        "latestSeconds": duration[-1] if duration else None,
        "alerts": alerts,
        "recent": [
            {"at": s["at"], "seconds": s["seconds"], "status": s["status"]}
            for s in samples[-10:]
        ],
        "samples": samples,
    }


def _read(path: Path) -> list[dict[str, Any]]:
    if not path.exists() and not path.is_symlink():
        return []
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 32768:
        raise ValueError("unsafe latency history")
    raw = path.read_bytes()
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise ValueError("invalid latency history")
    samples = payload.get("samples")
    if not isinstance(samples, list) or len(samples) > HISTORY_LIMIT:
        raise ValueError("invalid latency samples")
    for sample in samples:
        if (not isinstance(sample, dict) or
                not isinstance(sample.get("key"), str) or
                len(sample["key"]) != 24 or
                not all(c in "0123456789abcdef" for c in sample["key"]) or
                sample.get("status") not in ("done", "failed", "unknown") or
                _time(sample.get("at")) is None or
                (sample.get("seconds") is not None and
                 (type(sample["seconds"]) not in (int, float) or
                  not math.isfinite(sample["seconds"]) or not 0 <= sample["seconds"] <= 86400)) or
                type(sample.get("timeout")) is not bool):
            raise ValueError("corrupt latency sample")
    return samples


def record_spool(state: Path, envelope: dict[str, Any]) -> dict[str, Any]:
    """Observe once per distinct immutable result; never affect execution.

    This function must be called only after the durable result spool succeeds.
    It makes no admission, publication, result, claim or lifecycle decision.
    """
    if (not isinstance(envelope, dict) or
            envelope.get("status") not in ("done", "failed", "unknown") or
            not isinstance(envelope.get("id"), str) or
            not isinstance(envelope.get("result"), dict)):
        raise ValueError("invalid completed task envelope")
    result = envelope["result"]
    key = hashlib.sha256(envelope["id"].encode("utf-8")).hexdigest()[:24]
    observed = result.get("finished_at")
    if _time(observed) is None:
        observed = datetime.now(timezone.utc).isoformat()
    timeout = (
        "timeout" in str(result.get("failure_reason", "")).lower() or
        any(c.get("timed_out") is True or c.get("idle_timed_out") is True
            for c in result.get("commands", []) if isinstance(c, dict))
    ) if isinstance(result.get("commands", []), list) else False
    entry = {
        "key": key,
        "at": observed,
        "seconds": _duration(result),
        "status": envelope["status"],
        "timeout": timeout,
    }
    folder = state / "observability"
    if folder.is_symlink():
        raise ValueError("unsafe observability directory")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o077:
        raise ValueError("observability directory not owner-private")
    destination = folder / FILE_NAME
    samples = _read(destination)
    if any(item["key"] == key for item in samples):
        return _snapshot(samples)
    samples = (samples + [entry])[-HISTORY_LIMIT:]
    payload = _snapshot(samples)
    fd, name = tempfile.mkstemp(prefix=".latency-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(payload, file, sort_keys=True, separators=(",", ":"))
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.chmod(name, 0o600)
        if destination.is_symlink():
            raise ValueError("unsafe latency history symlink")
        os.replace(name, destination)
        dirfd = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    finally:
        if os.path.exists(name):
            os.unlink(name)
    return payload
