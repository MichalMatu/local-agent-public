"""Bounded Host Ops orchestration for disposable Visual QA capture."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from local_agent.host_ops.core.execution import ExecutionLimits, ProcessRunner, ProcessState

from .visual_qa_spec import VisualQaError, load_plan

WORKER_MODULE = "local_agent.host_ops.capabilities.local.browser.playwright_visual_qa"


def capture(
    scenario: Path, output_dir: Path, *, timeout_seconds: float = 180.0,
    allow_remote: bool = False, channel: str = "bundled", source_sha: str = "",
) -> dict[str, Any]:
    if not 15 <= timeout_seconds <= 900:
        raise VisualQaError("whole Visual QA timeout must be from 15 to 900 seconds")
    if channel not in {"bundled", "chrome"}:
        raise VisualQaError("channel must be bundled or chrome")
    if source_sha and not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", source_sha):
        raise VisualQaError("source SHA must be a full lowercase Git revision")
    scenario = scenario.expanduser().resolve(strict=True)
    output_dir = output_dir.expanduser()
    load_plan(scenario, allow_remote=allow_remote)
    if output_dir.exists() or not output_dir.parent.is_dir():
        raise VisualQaError("output directory must be new with an existing parent")
    runner = ProcessRunner()
    result = runner.run(
        [sys.executable, "-m", WORKER_MODULE],
        env_overrides={
            "LOCAL_AGENT_VISUAL_QA_SCENARIO": str(scenario),
            "LOCAL_AGENT_VISUAL_QA_OUTPUT": str(output_dir.resolve()),
            "LOCAL_AGENT_VISUAL_QA_ALLOW_REMOTE": "1" if allow_remote else "0",
            "LOCAL_AGENT_VISUAL_QA_CHANNEL": channel,
            "LOCAL_AGENT_VISUAL_QA_SOURCE_SHA": source_sha,
        },
        limits=ExecutionLimits(
            timeout_seconds=timeout_seconds,
            max_stdout_bytes=32 * 1024,
            max_stderr_bytes=8 * 1024,
        ),
    )
    if result.state is ProcessState.TIMED_OUT:
        raise VisualQaError("capture timed out; inspect partial artifacts before retry")
    if result.stdout_truncated or result.stderr_truncated:
        raise VisualQaError("capture output was truncated")
    try:
        payload = json.loads(result.stdout)
    except (TypeError, json.JSONDecodeError) as exc:
        raise VisualQaError("capture helper returned malformed JSON") from exc
    if not isinstance(payload, dict):
        raise VisualQaError("capture helper returned a non-object result")
    if "error" in payload:
        raise VisualQaError("capture helper failed: " + str(payload["error"])[:100])
    if not (output_dir / "manifest.json").is_file():
        raise VisualQaError("capture helper did not produce a manifest")
    if payload.get("status") not in {"passed", "failed"}:
        raise VisualQaError("capture helper returned invalid status")
    if payload.get("status") == "passed" and not result.ok:
        raise VisualQaError("capture helper exit code contradicts reported PASS")
    return payload
