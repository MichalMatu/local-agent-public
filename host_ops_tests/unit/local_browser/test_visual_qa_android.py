"""Physical Android Visual QA input/PNG contract tests without a real device."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from local_agent.host_ops.capabilities.local.browser import visual_qa_android as android
from local_agent.host_ops.capabilities.local.browser.visual_qa_spec import VisualQaError


def _plan(**kwargs):
    output = {"version": 1, "serial": "192.0.2.100:38871"}
    output.update(kwargs)
    return output


def test_android_actions_and_limits() -> None:
    plan = android.validate_android_plan(_plan(steps=[
        {"action": "tap", "x": 100, "y": 200, "capture": "open"},
        {"action": "swipe", "from_x": 200, "from_y": 900,
         "to_x": 200, "to_y": 250, "duration_ms": 400, "capture": "scrolled"},
        {"action": "key", "key": "BACK"},
        {"action": "wait", "milliseconds": 150},
        {"action": "screenshot", "capture": "final-checkpoint"},
    ]))
    assert len(plan["steps"]) == 5


@pytest.mark.parametrize("raw", [
    _plan(serial="; rm -rf /"),
    _plan(steps=[{"action": "shell", "command": "echo danger"}]),
    _plan(steps=[{"action": "tap", "x": -1, "y": 5}]),
    _plan(steps=[{"action": "key", "key": "CUSTOM_SHELL"}]),
    _plan(steps=[{"action": "wait", "milliseconds": 60_000}]),
    _plan(steps=[{"action": "screenshot", "capture": "../outside"}]),
    _plan(steps=[{"action": "swipe", "from_x": 1, "from_y": 2,
                  "to_x": 2, "to_y": 3, "duration_ms": 50}]),
])
def test_invalid_android_actions_are_rejected(raw) -> None:
    with pytest.raises(VisualQaError):
        android.validate_android_plan(raw)


def test_android_capture_produces_manifest_and_png_without_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan_file = tmp_path / "android.json"
    plan_file.write_text(json.dumps(_plan(steps=[
        {"action": "swipe", "from_x": 30, "from_y": 300,
         "to_x": 30, "to_y": 100, "duration_ms": 400, "capture": "scrolled"},
        {"action": "key", "key": "BACK"},
    ])), encoding="utf-8")
    calls = []
    # Valid PNG header + IHDR dimensions sufficient to validate ADB envelope.
    png = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + (
        390).to_bytes(4, "big") + (844).to_bytes(4, "big") + b"\x08\x06\x00\x00\x00" + b"\x00" * 16

    def fake_adb(serial, *args, **kwargs):
        calls.append(args)
        if args == ("get-state",):
            return b"device\n"
        if args[:2] == ("exec-out", "screencap"):
            return png
        return b""

    monkeypatch.setattr(android, "_adb", fake_adb)
    report = android.capture_android(plan_file, tmp_path / "result")
    assert report["status"] == "passed"
    assert len(report["devices"][0]["captures"]) == 3
    assert report["devices"][0]["captures"][0]["sha256"] == hashlib.sha256(png).hexdigest()
    assert report["devices"][0]["viewport"] == {"width": 390, "height": 844}
    assert any(args[:3] == ("shell", "input", "swipe") for args in calls)
    assert (tmp_path / "result" / "manifest.json").exists()
    assert (tmp_path / "result" / "index.html").exists()
