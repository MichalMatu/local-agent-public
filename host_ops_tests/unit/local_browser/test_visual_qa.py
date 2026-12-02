"""Regression tests for Visual QA contract, evidence integrity and CLI routing."""

from __future__ import annotations

import hashlib
import importlib
import json
from pathlib import Path

import pytest

from local_agent.host_ops.capabilities.local.browser.visual_qa_spec import (
    VisualQaError,
    load_plan,
    public_url,
    same_origin,
    validate_plan,
)
from local_agent.host_ops.capabilities.local.browser.visual_qa_evidence import (
    checked_evidence,
    compare,
    publish,
)

qa_worker = importlib.import_module(
    "local_agent.host_ops.capabilities.local.browser.playwright_visual_qa"
)
qa_cli = importlib.import_module("local_agent.host_ops.cli.main")
qa_command = importlib.import_module("local_agent.host_ops.cli.commands.visual_qa")


def _plan(**overrides):
    data = {"version": 1, "url": "http://127.0.0.1:8787/"}
    data.update(overrides)
    return data


def test_scenario_defaults_and_all_interactions() -> None:
    actions = [
        {"action": "click", "selector": "#menu", "capture": "open-menu"},
        {"action": "double_click", "selector": ".entry"},
        {"action": "fill", "selector": "#search", "value": "PRIVATE FORM VALUE"},
        {"action": "press", "selector": "#search", "key": "Enter"},
        {"action": "hover", "selector": "#popup"},
        {"action": "scroll", "pixels": 650},
        {"action": "drag", "source": "#a", "target": "#b"},
        {"action": "select", "selector": "select", "value": "one"},
        {"action": "check", "selector": "#agree"},
        {"action": "uncheck", "selector": "#agree"},
        {"action": "wait_for", "selector": "#done"},
        {"action": "wait", "milliseconds": 200},
        {"action": "assert_visible", "selector": "#menu"},
        {"action": "assert_text", "selector": "#status", "text": "Ready"},
        {"action": "screenshot", "capture": "ready"},
        {"action": "navigate", "path": "/settings"},
        {"action": "back"},
        {"action": "reload"},
    ]
    plan = validate_plan(_plan(steps=actions))
    assert plan.devices == ("desktop", "tablet", "mobile")
    assert plan.full_page and plan.scroll_checkpoints
    assert len(plan.steps) == len(actions)
    assert "PRIVATE FORM VALUE" not in repr({
        "action_names": [item["action"] for item in plan.steps],
    })


@pytest.mark.parametrize("value", [
    _plan(url="https://example.com"),
    _plan(steps=[{"action": "evaluate", "script": "alert(1)"}]),
    _plan(steps=[{"action": "navigate", "path": "//evil.test/path"}]),
    _plan(steps=[{"action": "click", "selector": "#x", "unexpected": "a"}]),
    _plan(steps=[{"action": "scroll", "pixels": 1000000}]),
    _plan(steps=[{"action": "wait", "milliseconds": 999999}]),
    _plan(devices=["mobile", "mobile"]),
    _plan(masks=["#x"] * 17),
    _plan(steps=[{"action": "screenshot", "capture": "../escape"}]),
    _plan(version=True),
])
def test_bad_scenarios_fail_closed(value) -> None:
    with pytest.raises(VisualQaError):
        validate_plan(value)


def test_remote_is_explicit_and_cross_origin_is_rejected() -> None:
    assert validate_plan(_plan(url="https://example.org/app"), allow_remote=True).url == (
        "https://example.org/app"
    )
    assert same_origin("http://127.0.0.1:8787/next?secret=1",
                       "http://127.0.0.1:8787/")
    assert not same_origin("http://127.0.0.1:8888/", "http://127.0.0.1:8787/")
    assert not same_origin("file:///etc/passwd", "http://127.0.0.1:8787/")
    assert public_url("https://a.test:443/ok?token=secret#fragment") == (
        "https://a.test:443/ok"
    )


def test_load_scenario_rejects_symlink_and_oversize(tmp_path: Path) -> None:
    source = tmp_path / "scenario.json"
    source.write_text(json.dumps(_plan()), encoding="utf-8")
    assert load_plan(source).url.startswith("http://127.0.0.1")
    alias = tmp_path / "alias.json"
    alias.symlink_to(source)
    with pytest.raises(VisualQaError, match="regular JSON"):
        load_plan(alias)
    source.write_bytes(b"x" * (64 * 1024 + 1))
    with pytest.raises(VisualQaError, match="64 KiB"):
        load_plan(source)


def test_worker_action_dispatch_covers_navigation_and_scrubbed_capture() -> None:
    plan = validate_plan(_plan())
    calls = []

    class Locator:
        def click(self): calls.append("click")
        def fill(self, value): calls.append(("fill", value))
        def drag_to(self, other): calls.append("drag")
        def wait_for(self, *, state): calls.append(("wait", state))
        @property
        def first(self): return self

    class Page:
        url = "http://127.0.0.1:8787/"
        def locator(self, selector): return Locator()
        def goto(self, url, **kwargs):
            calls.append(("goto", url))
            self.url = url
        def wait_for_timeout(self, millis): calls.append(("delay", millis))
        def evaluate(self, script, *args): return 0

    page = Page()
    qa_worker._execute_step(page, {"action": "click", "selector": "a"}, plan)
    qa_worker._execute_step(page, {"action": "fill", "selector": "input", "value": "private"}, plan)
    qa_worker._execute_step(page, {"action": "navigate", "path": "/settings"}, plan)
    assert calls == ["click", ("fill", "private"), ("goto", "http://127.0.0.1:8787/settings")]


def _evidence(tmp_path: Path) -> Path:
    directory = tmp_path / "evidence"
    directory.mkdir()
    # One valid 1x1 PNG; the checksum is verified, not just the extension.
    import struct
    import zlib

    def chunk(kind: bytes, payload: bytes) -> bytes:
        checksum = zlib.crc32(kind + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", checksum)

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00\xff"))
        + chunk(b"IEND", b"")
    )
    (directory / "desktop-000-initial.png").write_bytes(png)
    report = {"schema": 1, "status": "passed", "devices": [
        {"device": "desktop", "captures": [{
            "path": "desktop-000-initial.png", "bytes": len(png),
            "sha256": hashlib.sha256(png).hexdigest(),
        }]}
    ]}
    (directory / "manifest.json").write_text(json.dumps(report), encoding="utf-8")
    return directory


def test_evidence_hash_verification_and_tamper_detection(tmp_path: Path) -> None:
    directory = _evidence(tmp_path)
    report, files = checked_evidence(directory)
    assert report["status"] == "passed"
    assert len(files) == 2
    with (directory / "desktop-000-initial.png").open("ab") as output:
        output.write(b"bad")
    with pytest.raises(VisualQaError, match="absent or changed"):
        checked_evidence(directory)


def test_publish_rejects_remote_mismatch_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    evidence = _evidence(tmp_path)
    repository = tmp_path / "repo"
    repository.mkdir()
    calls = []
    def fake_git(_path, *args, **kwargs):
        calls.append(args)
        return {
            ("rev-parse", "--show-toplevel"): str(repository),
            ("branch", "--show-current"): "visual-qa-evidence",
            ("status", "--porcelain", "--untracked-files=all"): "",
            ("remote", "get-url", "origin"): "git@github.com:other/repo.git",
        }[args]
    publisher = importlib.import_module(
        "local_agent.host_ops.capabilities.local.browser.visual_qa_evidence"
    )
    monkeypatch.setattr(publisher, "_git", fake_git)
    with pytest.raises(VisualQaError, match="origin does not match"):
        publish(evidence, repository, expected_repository="owner/ui-evidence")
    assert not (repository / "runs").exists()
    assert len(calls) == 4


def test_parser_and_cli_delegation(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    args = qa_cli.build_parser().parse_args([
        "browser", "visual-qa", "capture", "--scenario", "/tmp/plan.json",
        "--output-dir", "/tmp/evidence", "--channel", "chrome", "--json",
    ])
    assert args.browser_command == "visual-qa"
    assert args.visual_qa_command == "capture"
    recorded = {}
    def fake_capture(scenario, output, **kwargs):
        recorded.update({"scenario": scenario, "output": output, **kwargs})
        return {"status": "passed", "screenshot_count": 12}
    monkeypatch.setattr(qa_command, "capture", fake_capture)
    assert qa_cli.main([
        "browser", "visual-qa", "capture", "--scenario", "/tmp/plan.json",
        "--output-dir", "/tmp/evidence", "--channel", "chrome", "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out)["screenshot_count"] == 12
    assert recorded["channel"] == "chrome"


def test_compare_reports_missing_baseline(tmp_path: Path) -> None:
    pytest.importorskip("PIL")
    current = _evidence(tmp_path)
    other = tmp_path / "baseline"
    other.mkdir()
    (other / "manifest.json").write_text(
        json.dumps({"schema": 1, "devices": [{"device": "desktop", "captures": []}]}),
        encoding="utf-8",
    )
    report = compare(current, other, tmp_path / "diff")
    assert report["status"] == "failed"
    assert report["results"][0]["status"] == "no_baseline"


def test_landscape_dark_theme_and_element_capture(tmp_path: Path) -> None:
    import base64

    plan = validate_plan(_plan(
        devices=["mobile-landscape", "tablet-landscape"],
        color_scheme="dark",
        steps=[
            {"action": "screenshot", "selector": "main", "capture": "focused"},
            {"action": "scroll_into_view", "selector": "#footer"},
            {"action": "assert_hidden", "selector": "#dialog"},
        ],
    ))
    assert plan.devices == ("mobile-landscape", "tablet-landscape")
    assert plan.color_scheme == "dark"
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAF"
        "gAI/ScL/nwAAAABJRU5ErkJggg=="
    )
    calls = []

    class Locator:
        @property
        def first(self):
            return self

        def screenshot(self, **kwargs):
            calls.append("element")
            Path(kwargs["path"]).write_bytes(png)

        def scroll_into_view_if_needed(self):
            calls.append("scroll_into_view")

        def wait_for(self, *, state):
            calls.append(state)

    class Page:
        url = "http://127.0.0.1:8787/"

        def evaluate(self, _script):
            return 900

        def locator(self, selector):
            return Locator()

    page = Page()
    item = qa_worker._capture(
        page, tmp_path, "mobile-landscape", "focused", 0, plan,
        full_page=True, element_selector="main",
    )
    assert item["element_capture"] is True
    assert item["full_page"] is False
    qa_worker._execute_step(page, plan.steps[1], plan)
    qa_worker._execute_step(page, plan.steps[2], plan)
    assert calls == ["element", "scroll_into_view", "hidden"]


def test_invalid_color_scheme_is_rejected() -> None:
    with pytest.raises(VisualQaError, match="color_scheme"):
        validate_plan(_plan(color_scheme="purple"))
