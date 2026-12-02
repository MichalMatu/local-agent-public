"""Explicit physical Android Visual QA capture using fixed ADB input/screencap operations."""

from __future__ import annotations

import hashlib
import json
import math
import re
import struct
import subprocess
import time
from pathlib import Path
from typing import Any

from .playwright_visual_qa import _write_index, _write_manifest, _timestamp
from .visual_qa_spec import CAPTURE_NAME, VisualQaError

SERIAL_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
KEYCODES = {"BACK": "4", "HOME": "3", "ENTER": "66", "APP_SWITCH": "187"}
MAX_CAPTURE = 12 * 1024 * 1024
MAX_STEPS = 30
COORDINATE_SPACES = frozenset({"pixels", "percent"})


def _integer(value: object, name: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise VisualQaError(f"{name} must be an integer in {minimum}..{maximum}")
    return value


def _coordinate(value: object, name: str, coordinate_space: str) -> None:
    if coordinate_space == "pixels":
        _integer(value, name, 0, 10000)
    elif (
        isinstance(value, bool) or not isinstance(value, (int, float))
        or not math.isfinite(value) or not 0 <= value <= 100
    ):
        raise VisualQaError(f"{name} must be a finite percentage from 0 to 100")


def _screen_pixel(value: int | float, extent: int, coordinate_space: str) -> int:
    if coordinate_space == "percent":
        return round((extent - 1) * float(value) / 100.0)
    if value >= extent:
        raise VisualQaError("Android input position exceeds the last captured screen geometry")
    return int(value)


def resolve_android_input(
    step: dict[str, Any], coordinate_space: str, *, width: int, height: int,
) -> dict[str, int]:
    """Resolve a validated tap or swipe to actual screen pixels, or fail before input."""
    if not 1 <= width <= 10000 or not 1 <= height <= 20000:
        raise VisualQaError("Android screen geometry is unknown")
    action = step["action"]
    if action == "tap":
        return {
            "x": _screen_pixel(step["x"], width, coordinate_space),
            "y": _screen_pixel(step["y"], height, coordinate_space),
        }
    if action == "swipe":
        return {
            "from_x": _screen_pixel(step["from_x"], width, coordinate_space),
            "from_y": _screen_pixel(step["from_y"], height, coordinate_space),
            "to_x": _screen_pixel(step["to_x"], width, coordinate_space),
            "to_y": _screen_pixel(step["to_y"], height, coordinate_space),
            "duration_ms": step["duration_ms"],
        }
    return {}


def validate_android_plan(raw: object) -> dict[str, Any]:
    if not isinstance(raw, dict) or raw.get("version") != 1 or type(raw.get("version")) is not int:
        raise VisualQaError("Android scenario must be an object with version 1")
    if set(raw) - {"version", "serial", "steps", "coordinate_space"}:
        raise VisualQaError("unsupported Android scenario field")
    serial = raw.get("serial")
    if not isinstance(serial, str) or not SERIAL_RE.fullmatch(serial):
        raise VisualQaError("Android scenario requires an explicit ADB serial")
    coordinate_space = raw.get("coordinate_space", "pixels")
    if not isinstance(coordinate_space, str) or coordinate_space not in COORDINATE_SPACES:
        raise VisualQaError("coordinate_space must be pixels or percent")
    steps = raw.get("steps", [])
    if not isinstance(steps, list) or len(steps) > MAX_STEPS:
        raise VisualQaError("Android steps must be a list of at most 30 operations")
    validated = []
    for raw_step in steps:
        if not isinstance(raw_step, dict):
            raise VisualQaError("Android step must be an object")
        action = raw_step.get("action")
        if action not in ("tap", "swipe", "key", "wait", "screenshot"):
            raise VisualQaError("unsupported Android input action")
        allowed = {"action", "capture"}
        if action == "tap":
            allowed.update(("x", "y"))
            _coordinate(raw_step.get("x"), "x", coordinate_space)
            _coordinate(raw_step.get("y"), "y", coordinate_space)
        if action == "swipe":
            allowed.update(("from_x", "from_y", "to_x", "to_y", "duration_ms"))
            for field in ("from_x", "from_y", "to_x", "to_y"):
                _coordinate(raw_step.get(field), field, coordinate_space)
            _integer(raw_step.get("duration_ms"), "duration_ms", 100, 3000)
        if action == "key":
            allowed.add("key")
            if not isinstance(raw_step.get("key"), str) or raw_step["key"] not in KEYCODES:
                raise VisualQaError("Android key must be BACK, HOME, ENTER or APP_SWITCH")
        if action == "wait":
            allowed.add("milliseconds")
            _integer(raw_step.get("milliseconds"), "milliseconds", 0, 3000)
        if set(raw_step) - allowed:
            raise VisualQaError("unsupported Android action field")
        if "capture" in raw_step and (
            not isinstance(raw_step["capture"], str)
            or not CAPTURE_NAME.fullmatch(raw_step["capture"])
        ):
            raise VisualQaError("capture must be a filename-safe short label")
        validated.append(dict(raw_step))
    return {
        "version": 1, "serial": serial, "coordinate_space": coordinate_space,
        "steps": validated,
    }


def preview_android_plan(
    scenario: Path, *, width: int, height: int,
) -> dict[str, Any]:
    """Validate and resolve every gesture without contacting a device."""
    _integer(width, "width", 1, 10000)
    _integer(height, "height", 1, 20000)
    plan = load_android_plan(scenario)
    steps = []
    for index, step in enumerate(plan["steps"], start=1):
        steps.append({
            "number": index,
            "action": step["action"],
            "resolved_input": resolve_android_input(
                step, plan["coordinate_space"], width=width, height=height,
            ),
            "checkpoint": step.get("capture") if "capture" in step
                          else ("automatic" if step["action"] == "screenshot" else None),
        })
    return {
        "status": "planned", "serial": plan["serial"],
        "coordinate_space": plan["coordinate_space"],
        "assumed_viewport": {"width": width, "height": height},
        "step_count": len(steps), "steps": steps,
        "no_device_access": True,
    }


def load_android_plan(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 64 * 1024:
        raise VisualQaError("Android scenario must be a regular JSON file below 64 KiB")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, OSError, json.JSONDecodeError) as exc:
        raise VisualQaError("invalid Android scenario JSON") from exc
    return validate_android_plan(raw)


def _adb(serial: str, *argv: str, timeout: int = 15) -> bytes:
    try:
        result = subprocess.run(
            ["adb", "-s", serial, *argv], capture_output=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VisualQaError(f"ADB unavailable: {type(exc).__name__}") from exc
    if result.returncode != 0:
        raise VisualQaError("ADB operation failed; confirm the exact selected device")
    return result.stdout


def inspect_android(serial: str) -> dict[str, Any]:
    """Read-only ADB capability check, without screenshots or input events."""
    if not SERIAL_RE.fullmatch(serial):
        raise VisualQaError("Android inspection requires an exact ADB serial")
    if _adb(serial, "get-state").strip() != b"device":
        raise VisualQaError("selected Android device is not ready")
    model = _adb(serial, "shell", "getprop", "ro.product.model").decode(
        "utf-8", errors="replace",
    ).strip()[:80]
    size_text = _adb(serial, "shell", "wm", "size").decode(
        "utf-8", errors="replace",
    )[:1024]
    geometries: dict[str, dict[str, int]] = {}
    for key, width, height in re.findall(
        r"(Physical|Override) size: *([0-9]+)x([0-9]+)", size_text,
    ):
        w = int(width)
        h = int(height)
        if not 1 <= w <= 10000 or not 1 <= h <= 20000:
            raise VisualQaError("ADB returned invalid screen size")
        geometries[key.lower()] = {"width": w, "height": h}
    if "physical" not in geometries:
        raise VisualQaError("ADB did not report physical screen dimensions")
    return {
        "status": "ready", "serial": serial, "model": model or "unknown",
        "physical_size": geometries["physical"],
        "override_size": geometries.get("override"),
        "read_only": True,
    }


def _capture(serial: str, directory: Path, name: str, device: str) -> dict[str, Any]:
    raw = _adb(serial, "exec-out", "screencap", "-p", timeout=20)
    if not 24 <= len(raw) <= MAX_CAPTURE or raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise VisualQaError("ADB returned an invalid or oversized PNG")
    width, height = struct.unpack(">II", raw[16:24])
    if not 1 <= width <= 10000 or not 1 <= height <= 20000:
        raise VisualQaError("ADB returned invalid dimensions")
    filename = f"{device}-{name}.png"
    path = directory / filename
    with path.open("xb") as handle:
        handle.write(raw)
    return {
        "path": filename, "device": device, "label": name, "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "width": width, "height": height,
    }


def capture_android(scenario: Path, output_dir: Path) -> dict[str, Any]:
    plan = load_android_plan(scenario)
    output_dir = output_dir.expanduser()
    if output_dir.exists() or not output_dir.parent.is_dir():
        raise VisualQaError("output directory must be new with an existing parent")
    output_dir.mkdir(mode=0o700)
    started = time.monotonic()
    serial = plan["serial"]
    device: dict[str, Any] = {
        "device": "android", "status": "passed", "steps": [], "captures": [],
        "events": {}, "viewport": {},
    }
    report: dict[str, Any] = {
        "schema": 1, "platform": "android", "created_at": _timestamp(),
        "status": "failed", "devices": [device], "engine": "adb",
        "coordinate_space": plan["coordinate_space"],
    }
    try:
        if _adb(serial, "get-state").strip() != b"device":
            raise VisualQaError("selected Android device is not ready")
        captures = device["captures"]
        captures.append(_capture(serial, output_dir, "000-initial", "android"))
        device["viewport"] = {
            "width": captures[0]["width"], "height": captures[0]["height"],
        }
        for number, step in enumerate(plan["steps"], start=1):
            action = step["action"]
            try:
                resolved = resolve_android_input(
                    step, plan["coordinate_space"],
                    width=device["viewport"]["width"],
                    height=device["viewport"]["height"],
                )
                if action == "tap":
                    _adb(serial, "shell", "input", "tap", str(resolved["x"]), str(resolved["y"]))
                elif action == "swipe":
                    _adb(serial, "shell", "input", "swipe", *[
                        str(resolved[key]) for key in (
                            "from_x", "from_y", "to_x", "to_y", "duration_ms",
                        )
                    ])
                elif action == "key":
                    _adb(serial, "shell", "input", "keyevent", KEYCODES[step["key"]])
                elif action == "wait":
                    time.sleep(step["milliseconds"] / 1000.0)
                elif action != "screenshot":
                    raise VisualQaError("unsupported Android action")
                step_result: dict[str, Any] = {
                    "number": number, "action": action, "outcome": "passed",
                }
                if resolved:
                    step_result["resolved_input"] = resolved
                device["steps"].append(step_result)
                if action == "screenshot" or "capture" in step:
                    label = step.get("capture", f"step-{number}")
                    image = _capture(
                        serial, output_dir, f"{number:03d}-{label}", "android",
                    )
                    captures.append(image)
                    device["viewport"] = {
                        "width": image["width"], "height": image["height"],
                    }
            except (VisualQaError, OSError) as exc:
                device["steps"].append({"number": number, "action": action, "outcome": "failed"})
                device["status"] = "failed"
                device["error"] = type(exc).__name__
                break
        captures.append(_capture(serial, output_dir, "999-final", "android"))
        report["status"] = device["status"]
    except (VisualQaError, OSError, subprocess.SubprocessError) as exc:
        device["status"] = "failed"
        device["error"] = type(exc).__name__
    finally:
        report["duration_seconds"] = round(time.monotonic() - started, 2)
        _write_manifest(output_dir, report)
        _write_index(output_dir, report)
    return report
