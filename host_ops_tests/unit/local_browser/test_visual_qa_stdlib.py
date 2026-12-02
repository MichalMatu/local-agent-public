"""Dependency-free focused Visual QA tests for isolated host execution."""

from __future__ import annotations

import hashlib
import importlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from local_agent.host_ops.capabilities.local.browser import visual_qa_android as android
from local_agent.host_ops.capabilities.local.browser.visual_qa_evidence import checked_evidence
from local_agent.host_ops.capabilities.local.browser.visual_qa_spec import (
    VisualQaError, same_origin, validate_plan,
)

worker = importlib.import_module(
    "local_agent.host_ops.capabilities.local.browser.playwright_visual_qa"
)
cli = importlib.import_module("local_agent.host_ops.cli.main")

PNG = (
    b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" +
    (390).to_bytes(4, "big") + (844).to_bytes(4, "big") +
    b"\x08\x06\x00\x00\x00" + b"\x00" * 16
)


class FakeLocator:
    def __init__(self, calls, selector):
        self.calls, self.selector = calls, selector

    @property
    def first(self):
        return self

    def click(self):
        self.calls.append(("click", self.selector))

    def fill(self, value):
        self.calls.append(("fill", self.selector, value))

    def wait_for(self, *, state):
        self.calls.append(("wait_for", self.selector, state))

    def text_content(self):
        return "Ready"


class FakePage:
    def __init__(self, calls, url):
        self.calls, self.url = calls, url
        self.mouse = types.SimpleNamespace(wheel=lambda x, y: calls.append(("wheel", x, y)))

    def on(self, kind, handler):
        self.calls.append(("on", kind))

    def goto(self, url, **_kwargs):
        self.url = url
        return types.SimpleNamespace(status=200)

    def title(self):
        return "Test page"

    def locator(self, selector):
        return FakeLocator(self.calls, selector)

    def screenshot(self, *, path, **_kwargs):
        Path(path).write_bytes(PNG)

    def evaluate(self, script, *args):
        if script == worker._AUDIT_SCRIPT:
            return {
                "horizontal_overflow_px": 0,
                "scroll_width": 390,
                "viewport_width": 390,
                "broken_images": 0,
                "images_missing_alt": 0,
                "small_touch_targets": 0,
                "unnamed_controls": 0,
                "document_height": 900,
            }
        if "scrollHeight" in script:
            return 900
        if "window.innerHeight" in script:
            return 900
        if "window.scrollY" in script:
            return 0
        return 0

    def wait_for_timeout(self, millis):
        pass


class FakeContext:
    def __init__(self, page):
        self.page = page
        self.closed = False

    def set_default_timeout(self, value):
        pass

    def set_default_navigation_timeout(self, value):
        pass

    def new_page(self):
        return self.page

    def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self, calls):
        self.calls = calls
        self.contexts = []

    def new_context(self, **kwargs):
        self.calls.append(("context", kwargs["viewport"]["width"]))
        context = FakeContext(FakePage(self.calls, "about:blank"))
        self.contexts.append(context)
        return context

    def close(self):
        self.calls.append(("browser_closed",))


class FakePWManager:
    def __init__(self, calls):
        self.browser = FakeBrowser(calls)

    def __enter__(self):
        return types.SimpleNamespace(chromium=types.SimpleNamespace(
            launch=lambda **_kwargs: self.browser
        ))

    def __exit__(self, *_args):
        pass


class VisualQaStdlibTest(unittest.TestCase):
    def test_scenario_validation_and_origin(self):
        plan = validate_plan({
            "version": 1, "url": "http://127.0.0.1:8787",
            "steps": [
                {"action": "click", "selector": "#open", "capture": "opened"},
                {"action": "fill", "selector": "input", "value": "not-to-report"},
                {"action": "scroll", "pixels": 500},
            ],
        })
        self.assertEqual(len(plan.devices), 3)
        self.assertEqual(len(plan.steps), 3)
        self.assertFalse(same_origin("https://example.test", plan.url))
        with self.assertRaises(VisualQaError):
            validate_plan({"version": 1, "url": "https://example.test"})
        with self.assertRaises(VisualQaError):
            validate_plan({"version": 1, "url": plan.url,
                           "steps": [{"action": "eval", "script": "alert(1)"}]})

    def test_end_to_end_capture_using_fake_playwright(self):
        calls = []
        package = types.ModuleType("playwright")
        api = types.ModuleType("playwright.sync_api")
        api.sync_playwright = lambda: FakePWManager(calls)
        package.sync_api = api
        plan = validate_plan({
            "version": 1, "url": "http://127.0.0.1:8787",
            "steps": [
                {"action": "click", "selector": "#open", "capture": "opened"},
                {"action": "fill", "selector": "input", "value": "not-to-report"},
            ],
        })
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "captured"
            with patch.dict(sys.modules, {"playwright": package, "playwright.sync_api": api}):
                result = worker.run_capture(plan, directory)
            self.assertEqual(result["status"], "passed", result.get("error"))
            self.assertEqual(len(result["devices"]), 3)
            self.assertEqual(sum(len(d["captures"]) for d in result["devices"]), 15)
            checked, files = checked_evidence(directory)
            self.assertEqual(checked["status"], "passed")
            self.assertEqual(len(files), 17)  # 15 PNG + manifest + index
            self.assertTrue(all(d["status"] == "passed" for d in result["devices"]))
            self.assertTrue(any(c[0] == "click" for c in calls))
            self.assertIn(("context", 390), calls)
            self.assertIn(("browser_closed",), calls)
            self.assertNotIn("not-to-report", (directory / "manifest.json").read_text())

    def test_android_plan_and_mock_capture(self):
        valid = android.validate_android_plan({
            "version": 1, "serial": "192.0.2.100:38871",
            "steps": [{"action": "swipe", "from_x": 30, "from_y": 700,
                       "to_x": 30, "to_y": 100, "duration_ms": 450,
                       "capture": "scrolled"}],
        })
        with tempfile.TemporaryDirectory() as root:
            file = Path(root) / "scenario.json"
            file.write_text(json.dumps(valid), encoding="utf-8")
            def fake_adb(serial, *argv, **_kwargs):
                if argv == ("get-state",):
                    return b"device\n"
                if argv[:2] == ("exec-out", "screencap"):
                    return PNG
                return b""
            with patch.object(android, "_adb", fake_adb):
                result = android.capture_android(file, Path(root) / "evidence")
            self.assertEqual(result["status"], "passed")
            self.assertEqual(len(result["devices"][0]["captures"]), 3)
            checked, files = checked_evidence(Path(root) / "evidence")
            self.assertEqual(len(files), 5)
            self.assertEqual(
                checked["devices"][0]["captures"][0]["sha256"],
                hashlib.sha256(PNG).hexdigest(),
            )
        with self.assertRaises(VisualQaError):
            android.validate_android_plan({
                "version": 1, "serial": "bad;serial", "steps": [],
            })

    def test_cli_parser(self):
        parsed = cli.build_parser().parse_args([
            "browser", "visual-qa", "android",
            "--scenario", "/tmp/a.json", "--output-dir", "/tmp/b", "--json",
        ])
        self.assertEqual(parsed.browser_command, "visual-qa")
        self.assertEqual(parsed.visual_qa_command, "android")


if __name__ == "__main__":
    unittest.main()
