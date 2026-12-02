"""Compatibility command runner isolated from the oversized legacy core.

Production-facing behavior remains owned by Core; dependencies are passed
explicitly so existing shutdown, logging and test fakes stay effective.
"""
from __future__ import annotations

import queue
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from local_agent.foundation.buffers import BoundedTextBuffer


def run_legacy_command(
    command: str,
    timeout: int,
    *,
    descriptor: str,
    cwd: Path,
    env: Mapping[str, str],
    log: Callable[[str], None],
    spawn: Callable[..., Any],
    start_pump: Callable[..., Any],
    terminate_leftovers: Callable[..., bool],
    kill_group: Callable[..., None],
    unregister: Callable[..., None],
    output_limit: int,
    post_exit_deadline: Callable[..., float],
) -> dict[str, Any]:
    log(f"exec: {descriptor}")
    started = time.monotonic()
    proc = spawn(command, cwd=cwd, env=env)
    pump = start_pump(proc)
    output = BoundedTextBuffer(output_limit)
    reader_done = False
    timed_out = False
    background_process_leak = False
    direct_process_finished = False
    output_drain_incomplete = False
    output_drain_deadline: float | None = None

    try:
        while True:
            elapsed = time.monotonic() - started
            remaining = timeout - elapsed
            if remaining <= 0 and proc.poll() is None and not timed_out:
                timed_out = True
                log(f"TIMEOUT after {timeout}s: {descriptor}")
                kill_group(proc)

            if proc.poll() is not None and not direct_process_finished:
                direct_process_finished = True
                background_process_leak = terminate_leftovers(proc, log)
                output_drain_deadline = post_exit_deadline(
                    exited_at=time.monotonic(),
                )

            try:
                item = pump.queue.get(timeout=0.25 if remaining > 0 else 0.05)
                if item is None:
                    reader_done = True
                else:
                    print(f"[CMD] {item}", end="", flush=True)
                    output.append(item)
            except queue.Empty:
                pass

            if direct_process_finished and reader_done:
                break
            if (
                direct_process_finished
                and not reader_done
                and output_drain_deadline is not None
                and time.monotonic() >= output_drain_deadline
            ):
                background_process_leak = True
                output_drain_incomplete = True
                log("stdout EOF not observed within post-exit drain grace")
                break
    finally:
        if proc.poll() is None:
            kill_group(proc)
        pump.stop()
        unregister(proc)

    exit_code = proc.returncode if proc.returncode is not None else 124
    if timed_out:
        exit_code = 124
    elif background_process_leak:
        exit_code = 126

    elapsed = time.monotonic() - started
    log(f"exec finished exit={exit_code} elapsed={elapsed:.1f}s: {descriptor}")

    result: dict[str, Any] = {
        "command": command,
        "exit_code": exit_code,
        "output": output.text(),
        "elapsed_seconds": round(elapsed, 3),
        "timed_out": timed_out,
        "background_process_leak": background_process_leak,
    }
    if output_drain_incomplete:
        result["post_exit_output_incomplete"] = True
    if background_process_leak:
        result["direct_exit_code"] = proc.returncode
    if timed_out:
        result["failure_reason"] = "command_timeout"
    elif background_process_leak:
        result["failure_reason"] = "background_process_leak"
    return result
