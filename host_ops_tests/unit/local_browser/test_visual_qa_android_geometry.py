"""Android Visual QA relative gesture geometry, preflight and real input dispatch."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from local_agent.host_ops.capabilities.local.browser import visual_qa_android as android
from local_agent.host_ops.capabilities.local.browser.visual_qa_spec import VisualQaError


def _scenario(**kwargs):
    result = {"version": 1, "serial": "192.0.2.22:38871", "steps": []}
    result.update(kwargs)
    return result


def _png(width: int, height: int) -> bytes:
    # The ADB contract checks PNG signature + IHDR size and hashes original bytes.
    return (
        b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR"
        + width.to_bytes(4, "big") + height.to_bytes(4, "big")
        + b"\x08\x06\x00\x00\x00" + b"\x00" * 16
    )


def _write(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.mark.parametrize("space", ["percent", "pixels"])
def test_coordinate_mode_accepts_named_modes(space: str):
    plan = android.validate_android_plan(_scenario(
        coordinate_space=space,
        steps=[{"action": "tap", "x": 50, "y": 70}],
    ))
    assert plan["coordinate_space"] == space


@pytest.mark.parametrize("coordinate_space,value", [
    ("percent", -0.1), ("percent", 100.01), ("percent", float("nan")),
    ("percent", float("inf")), ("percent", True), ("percent", "10"),
    ("pixels", 1.5), ("pixels", True), ("pixels", 10001),
])
def test_invalid_coordinates_fail_validation(coordinate_space: str, value):
    with pytest.raises(VisualQaError):
        android.validate_android_plan(_scenario(
            coordinate_space=coordinate_space,
            steps=[{"action": "tap", "x": value, "y": 50}],
        ))


def test_invalid_mode_rejected():
    with pytest.raises(VisualQaError, match="coordinate_space"):
        android.validate_android_plan(_scenario(coordinate_space="viewport"))


def test_percent_maps_to_real_pixels_and_edges():
    step = {"action": "tap", "x": 50, "y": 100}
    assert android.resolve_android_input(
        step, "percent", width=390, height=844,
    ) == {"x": 194, "y": 843}
    assert android.resolve_android_input(
        {"action": "tap", "x": 0, "y": 0}, "percent", width=390, height=844,
    ) == {"x": 0, "y": 0}
    assert android.resolve_android_input(
        {"action": "swipe", "from_x": 50, "from_y": 80, "to_x": 50,
         "to_y": 20, "duration_ms": 450},
        "percent", width=390, height=844,
    ) == {
        "from_x": 194, "from_y": 674, "to_x": 194, "to_y": 169,
        "duration_ms": 450,
    }


def test_pixel_mode_refuses_outside_screen_and_zero_geometry():
    with pytest.raises(VisualQaError, match="exceeds"):
        android.resolve_android_input(
            {"action": "tap", "x": 390, "y": 100},
            "pixels", width=390, height=844,
        )
    with pytest.raises(VisualQaError, match="geometry"):
        android.resolve_android_input(
            {"action": "tap", "x": 50, "y": 100},
            "pixels", width=0, height=844,
        )


def test_android_plan_preview_has_no_adb_side_effects(tmp_path, monkeypatch):
    plan = _scenario(coordinate_space="percent", steps=[
        {"action": "tap", "x": 50, "y": 100, "capture": "open"},
        {"action": "wait", "milliseconds": 200},
        {"action": "screenshot", "capture": "done"},
    ])
    scenario = _write(tmp_path, plan)

    def forbidden_adb(*args, **kwargs):
        raise AssertionError("preview must never access ADB")

    monkeypatch.setattr(android, "_adb", forbidden_adb)
    preview = android.preview_android_plan(scenario, width=390, height=844)
    assert preview["no_device_access"]
    assert preview["step_count"] == 3
    assert preview["steps"][0]["resolved_input"] == {"x": 194, "y": 843}
    assert preview["steps"][1]["resolved_input"] == {}
    assert preview["steps"][2]["checkpoint"] == "done"


def test_android_plan_preview_rejects_out_of_bounds(tmp_path):
    scenario = _write(tmp_path, _scenario(steps=[
        {"action": "tap", "x": 400, "y": 100},
    ]))
    with pytest.raises(VisualQaError, match="exceeds"):
        android.preview_android_plan(scenario, width=390, height=844)


def test_readonly_device_inspection_uses_only_getters(monkeypatch):
    calls = []

    def fake_adb(serial, *args, **kwargs):
        calls.append(args)
        return {
            ("get-state",): b"device\n",
            ("shell", "getprop", "ro.product.model"): b"Galaxy S22\n",
            ("shell", "wm", "size"): b"Physical size: 1080x2340\nOverride size: 720x1560\n",
        }[args]

    monkeypatch.setattr(android, "_adb", fake_adb)
    result = android.inspect_android("R5ABCDE00")
    assert result == {
        "status": "ready", "serial": "R5ABCDE00", "model": "Galaxy S22",
        "physical_size": {"width": 1080, "height": 2340},
        "override_size": {"width": 720, "height": 1560},
        "read_only": True,
    }
    assert len(calls) == 3
    assert all(args[0] in {"get-state", "shell"} for args in calls)


def test_device_inspection_rejects_missing_geometry(monkeypatch):
    def fake_adb(serial, *args, **kwargs):
        if args == ("get-state",):
            return b"device"
        if args[-2:] == ("wm", "size"):
            return b"invalid size"
        return b"model"

    monkeypatch.setattr(android, "_adb", fake_adb)
    with pytest.raises(VisualQaError, match="physical screen"):
        android.inspect_android("serial123")


def test_capture_resolves_relative_gestures_and_updates_rotated_screen(
    tmp_path: Path, monkeypatch,
):
    scenario = _write(tmp_path, _scenario(coordinate_space="percent", steps=[
        {"action": "tap", "x": 50, "y": 50, "capture": "portrait"},
        {"action": "swipe", "from_x": 50, "from_y": 80,
         "to_x": 50, "to_y": 20, "duration_ms": 450},
    ]))
    calls = []
    frames = iter([
        _png(390, 844),  # initial portrait
        _png(844, 390),  # checkpoint landscape
        _png(844, 390),  # final
    ])

    def fake_adb(serial, *argv, **kwargs):
        calls.append(argv)
        if argv == ("get-state",):
            return b"device\n"
        if argv[:2] == ("exec-out", "screencap"):
            return next(frames)
        return b""

    monkeypatch.setattr(android, "_adb", fake_adb)
    report = android.capture_android(scenario, tmp_path / "captured")
    assert report["status"] == "passed"
    assert report["coordinate_space"] == "percent"
    device = report["devices"][0]
    assert device["viewport"] == {"width": 844, "height": 390}
    assert device["steps"][0]["resolved_input"] == {"x": 194, "y": 422}
    assert device["steps"][1]["resolved_input"] == {
        "from_x": 422, "from_y": 311, "to_x": 422,
        "to_y": 78, "duration_ms": 450,
    }
    assert ("shell", "input", "tap", "194", "422") in calls
    assert ("shell", "input", "swipe", "422", "311", "422", "78", "450") in calls


def test_out_of_bounds_capture_step_has_no_input_side_effect(
    tmp_path: Path, monkeypatch,
):
    scenario = _write(tmp_path, _scenario(steps=[
        {"action": "tap", "x": 800, "y": 200},
    ]))
    calls = []

    def fake_adb(serial, *argv, **kwargs):
        calls.append(argv)
        if argv == ("get-state",):
            return b"device\n"
        if argv[:2] == ("exec-out", "screencap"):
            return _png(390, 844)
        return b""

    monkeypatch.setattr(android, "_adb", fake_adb)
    report = android.capture_android(scenario, tmp_path / "captured")
    assert report["status"] == "failed"
    assert report["devices"][0]["steps"][0]["outcome"] == "failed"
    assert not any(argv[:2] == ("shell", "input") for argv in calls)
    assert len(report["devices"][0]["captures"]) == 2


def test_cli_arguments_for_inspection_and_preview():
    from local_agent.host_ops.cli.main import build_parser

    p = build_parser()
    inspect = p.parse_args([
        "browser", "visual-qa", "android-inspect", "--serial", "R5ABCDE00", "--json",
    ])
    assert inspect.visual_qa_command == "android-inspect"
    assert inspect.serial == "R5ABCDE00"
    plan = p.parse_args([
        "browser", "visual-qa", "android-plan", "--scenario", "/tmp/plan.json",
        "--width", "390", "--height", "844", "--json",
    ])
    assert plan.visual_qa_command == "android-plan"
    assert plan.width == 390
    assert plan.height == 844
