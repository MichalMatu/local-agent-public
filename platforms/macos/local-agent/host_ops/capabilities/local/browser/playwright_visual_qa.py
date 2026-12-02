"""Disposable Playwright Visual QA capture worker.

The worker never attaches to the user's everyday browser profile, runs user
JavaScript snippets, persists cookies, or records form values in its report.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from .visual_qa_spec import (
    DEVICE_PROFILES, VisualQaError, VisualQaPlan, load_plan, public_url, same_origin,
)

MAX_PNG_BYTES = 12 * 1024 * 1024
MAX_FULL_PAGE_HEIGHT = 12000
SCREENSHOT_TIMEOUT_MS = 15000
STEP_TIMEOUT_MS = 10000
DEFAULT_MASKS = (
    "input:not([type=checkbox]):not([type=radio])",
    "textarea",
    '[contenteditable="true"]',
    "[data-visual-qa-private]",
)
_CAPTURE_ENV = "LOCAL_AGENT_VISUAL_QA_SCENARIO"
_OUTPUT_ENV = "LOCAL_AGENT_VISUAL_QA_OUTPUT"
_REMOTE_ENV = "LOCAL_AGENT_VISUAL_QA_ALLOW_REMOTE"
_CHANNEL_ENV = "LOCAL_AGENT_VISUAL_QA_CHANNEL"
_SOURCE_ENV = "LOCAL_AGENT_VISUAL_QA_SOURCE_SHA"

_AUDIT_SCRIPT = """() => {
  const root = document.documentElement;
  const controls = [...document.querySelectorAll('button,a,input,select,textarea,[role="button"]')];
  const visible = e => {
    const b = e.getBoundingClientRect();
    const s = getComputedStyle(e);
    return b.width > 0 && b.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  return {
    scroll_width: Math.round(root.scrollWidth),
    viewport_width: window.innerWidth,
    horizontal_overflow_px: Math.max(0, Math.round(root.scrollWidth - window.innerWidth)),
    broken_images: [...document.images].filter(i => i.complete && i.naturalWidth === 0).length,
    images_missing_alt: [...document.images].filter(i => !i.hasAttribute('alt')).length,
    small_touch_targets: controls.filter(e => {
      if (!visible(e)) return false;
      const b = e.getBoundingClientRect();
      return b.width < 24 || b.height < 24;
    }).length,
    unnamed_controls: controls.filter(e => {
      if (!visible(e)) return false;
      if (!['BUTTON', 'INPUT'].includes(e.tagName) && e.getAttribute('role') !== 'button') return false;
      if (e.matches('input[type="hidden"],input[type="checkbox"],input[type="radio"]')) return false;
      return !((e.getAttribute('aria-label') || e.getAttribute('title') ||
        e.getAttribute('value') || e.getAttribute('alt') ||
        e.textContent || '').trim()) && !e.getAttribute('aria-labelledby') &&
        !(e.labels && e.labels.length);
    }).length,
    document_height: Math.round(root.scrollHeight),
  };
}"""


def _safe_error(exc: BaseException) -> str:
    """No vendor messages: they can contain form values, cookies or secret URLs."""
    return type(exc).__name__[:100]


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_manifest(directory: Path, report: dict[str, Any]) -> None:
    target = directory / "manifest.json"
    temporary = directory / "manifest.json.tmp"
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, ensure_ascii=False, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(target)


def _filespec(path: Path, directory: Path, device: str, label: str) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        raise VisualQaError("screenshot is not a regular file")
    size = path.stat().st_size
    if size < 8 or size > MAX_PNG_BYTES:
        path.unlink(missing_ok=True)
        raise VisualQaError("screenshot exceeds 12 MiB output limit")
    with path.open("rb") as handle:
        signature = handle.read(8)
        if signature != b"\x89PNG\r\n\x1a\n":
            raise VisualQaError("Playwright produced an invalid PNG header")
        handle.seek(0)
        sha256 = hashlib.file_digest(handle, "sha256").hexdigest()
    return {
        "path": path.relative_to(directory).as_posix(),
        "device": device,
        "label": label,
        "bytes": size,
        "sha256": sha256,
    }


def _capture(
    page: Any, directory: Path, device: str, label: str, number: int,
    plan: VisualQaPlan, *, full_page: bool, element_selector: str | None = None,
) -> dict[str, Any]:
    if not same_origin(page.url, plan.url):
        raise VisualQaError("page navigated outside the scenario origin")
    height = page.evaluate("document.documentElement.scrollHeight")
    use_full_page = full_page and isinstance(height, (float, int)) and height <= MAX_FULL_PAGE_HEIGHT
    filename = f"{device}-{number:03d}-{label}.png"
    path = directory / filename
    mask = [page.locator(selector) for selector in (*DEFAULT_MASKS, *plan.masks)]
    if element_selector is not None:
        page.locator(element_selector).first.screenshot(
            path=str(path), type="png", mask=mask,
            animations="disabled", caret="hide", timeout=SCREENSHOT_TIMEOUT_MS,
        )
    else:
        page.screenshot(
            path=str(path), type="png", full_page=use_full_page, mask=mask,
            animations="disabled", caret="hide", timeout=SCREENSHOT_TIMEOUT_MS,
        )
    evidence = _filespec(path, directory, device, label)
    evidence["full_page"] = bool(use_full_page and element_selector is None)
    evidence["element_capture"] = element_selector is not None
    evidence["full_page_capped"] = bool(full_page and not use_full_page and element_selector is None)
    return evidence


def _scroll_captures(
    page: Any, directory: Path, device: str, number: int, plan: VisualQaPlan,
) -> list[dict[str, Any]]:
    original = page.evaluate("window.scrollY")
    document_height = page.evaluate("document.documentElement.scrollHeight")
    viewport_height = page.evaluate("window.innerHeight")
    max_scroll = max(0, int(document_height - viewport_height))
    output: list[dict[str, Any]] = []
    try:
        for label, fraction in (("middle", 0.5), ("bottom", 1.0)):
            page.evaluate("(y) => window.scrollTo(0, y)", round(max_scroll * fraction))
            page.wait_for_timeout(150)
            output.append(_capture(
                page, directory, device, label, number + len(output), plan, full_page=False,
            ))
    finally:
        page.evaluate("(y) => window.scrollTo(0, y)", original)
    return output


def _execute_step(page: Any, step: dict[str, Any], plan: VisualQaPlan) -> None:
    action = step["action"]
    selector = step.get("selector")
    locator = page.locator(selector).first if selector else None
    if action == "click":
        locator.click()
    elif action == "double_click":
        locator.dblclick()
    elif action == "fill":
        locator.fill(step["value"])
    elif action == "press":
        locator.press(step["key"])
    elif action == "hover":
        locator.hover()
    elif action == "scroll":
        pixels = step["pixels"]
        page.mouse.wheel(pixels if step.get("horizontal", False) else 0,
                         0 if step.get("horizontal", False) else pixels)
        page.wait_for_timeout(150)
    elif action == "drag":
        page.locator(step["source"]).first.drag_to(page.locator(step["target"]).first)
    elif action == "select":
        locator.select_option(value=step["value"])
    elif action == "check":
        locator.check()
    elif action == "uncheck":
        locator.uncheck()
    elif action in {"wait_for", "assert_visible"}:
        locator.wait_for(state="visible")
    elif action == "assert_hidden":
        locator.wait_for(state="hidden")
    elif action == "scroll_into_view":
        locator.scroll_into_view_if_needed()
    elif action == "assert_text":
        locator.wait_for(state="visible")
        if step["text"] not in (locator.text_content() or ""):
            raise AssertionError("expected text missing")
    elif action == "wait":
        page.wait_for_timeout(step["milliseconds"])
    elif action == "navigate":
        target = urljoin(plan.url, step["path"])
        if not same_origin(target, plan.url):
            raise VisualQaError("navigate action changed origin")
        page.goto(target, wait_until="domcontentloaded")
    elif action == "back":
        page.go_back(wait_until="domcontentloaded")
    elif action == "reload":
        page.reload(wait_until="domcontentloaded")
    elif action == "screenshot":
        pass  # caller always captures this action
    else:
        raise VisualQaError("unsupported action")
    if not same_origin(page.url, plan.url):
        raise VisualQaError("action changed page origin")


def _device_run(browser: Any, directory: Path, plan: VisualQaPlan, device: str) -> dict[str, Any]:
    settings = DEVICE_PROFILES[device]
    context = browser.new_context(
        viewport={"width": settings["width"], "height": settings["height"]},
        device_scale_factor=settings["device_scale_factor"],
        is_mobile=settings.get("is_mobile", False),
        has_touch=settings.get("has_touch", False),
        accept_downloads=False,
        color_scheme=plan.color_scheme,
        reduced_motion="reduce",
    )
    evidence: dict[str, Any] = {
        "device": device,
        "viewport": {"width": settings["width"], "height": settings["height"]},
        "color_scheme": plan.color_scheme,
        "status": "passed", "steps": [], "captures": [], "events": {
            "console": 0, "pageerror": 0, "request": 0, "http": 0,
        },
    }
    try:
        context.set_default_timeout(STEP_TIMEOUT_MS)
        context.set_default_navigation_timeout(STEP_TIMEOUT_MS)
        page = context.new_page()
        events = evidence["events"]
        page.on("console", lambda msg: events.__setitem__(
            "console", events["console"] + (1 if msg.type == "error" else 0),
        ))
        page.on("pageerror", lambda _error: events.__setitem__(
            "pageerror", events["pageerror"] + 1,
        ))
        page.on("requestfailed", lambda _request: events.__setitem__(
            "request", events["request"] + 1,
        ))
        page.on("response", lambda response: events.__setitem__(
            "http", events["http"] + (1 if response.status >= 400 else 0),
        ))
        response = page.goto(plan.url, wait_until="domcontentloaded")
        if not same_origin(page.url, plan.url):
            raise VisualQaError("initial navigation changed origin")
        evidence["initial_http_status"] = response.status if response else None
        evidence["title"] = str(page.title())[:200]
        evidence["final_url"] = public_url(page.url)
        captures = evidence["captures"]
        captures.append(_capture(page, directory, device, "initial", len(captures), plan,
                                 full_page=plan.full_page))
        for index, step in enumerate(plan.steps):
            if "only" in step and device not in step["only"]:
                continue
            try:
                _execute_step(page, step, plan)
                outcome = "passed"
            except Exception as exc:
                outcome = "failed"
                evidence["status"] = "failed"
                evidence["error"] = f"step {index + 1} ({step['action']}): {_safe_error(exc)}"
            evidence["steps"].append({"number": index + 1, "action": step["action"],
                                      "outcome": outcome})
            if outcome == "failed":
                break
            if "capture" in step or step["action"] == "screenshot":
                label = step.get("capture", f"step-{index + 1}")
                captures.append(_capture(
                    page, directory, device, label, len(captures), plan,
                    full_page=plan.full_page, element_selector=step.get("selector")
                    if step["action"] == "screenshot" else None,
                ))
        if same_origin(page.url, plan.url):
            evidence["audit"] = page.evaluate(_AUDIT_SCRIPT)
            evidence["final_url"] = public_url(page.url)
            captures.append(_capture(page, directory, device, "final", len(captures), plan,
                                     full_page=plan.full_page))
            if plan.scroll_checkpoints:
                captures.extend(_scroll_captures(page, directory, device, len(captures), plan))
            if evidence["audit"]["horizontal_overflow_px"] > 1 and "overflow" in plan.fail_on:
                evidence["status"] = "failed"
                evidence["issues"] = ["horizontal_overflow"]
        else:
            evidence["status"] = "failed"
            evidence["error"] = "page changed origin"
        for event in ("console", "pageerror", "request", "http"):
            if events[event] > 0 and event in plan.fail_on:
                evidence["status"] = "failed"
                evidence.setdefault("issues", []).append(event)
        if evidence["status"] == "failed" and "step" not in plan.fail_on:
            if "error" in evidence:
                evidence["status"] = "warning"
    except Exception as exc:
        evidence["status"] = "failed"
        evidence["error"] = f"browser: {_safe_error(exc)}"
    finally:
        context.close()
    return evidence


def _write_index(directory: Path, report: dict[str, Any]) -> None:
    rows = [
        "<!doctype html><html lang='en'><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        "<title>Visual QA</title>",
        "<style>body{font:15px system-ui;background:#111827;color:#e5e7eb;margin:24px}"
        "article{margin:24px 0;border-top:1px solid #374151;padding-top:16px}"
        "img{max-width:100%;height:auto;border:1px solid #374151}"
        "figure{display:inline-block;vertical-align:top;width:min(100%,420px);margin:8px}"
        "pre{white-space:pre-wrap;overflow-wrap:anywhere}</style>",
        "<h1>Visual QA</h1>",
        "<p>Status: " + html.escape(report["status"]) + "</p>",
    ]
    for device in report["devices"]:
        rows.append("<article><h2>" + html.escape(device["device"]) + " — " +
                    html.escape(device["status"]) + "</h2>")
        rows.append("<pre>" + html.escape(json.dumps(
            {"audit": device.get("audit"), "events": device.get("events"),
             "error": device.get("error"), "issues": device.get("issues")},
            indent=2, ensure_ascii=False,
        )) + "</pre>")
        for item in device.get("captures", []):
            path = html.escape(item["path"], quote=True)
            rows.append(f"<figure><figcaption>{html.escape(item['label'])}</figcaption>"
                        f"<img src='{path}' loading='lazy' alt='Capture'></figure>")
        rows.append("</article>")
    rows.append("</html>")
    (directory / "index.html").write_text("\n".join(rows), encoding="utf-8")


def run_capture(plan: VisualQaPlan, output_dir: Path, *, channel: str = "bundled") -> dict[str, Any]:
    if channel not in {"bundled", "chrome"}:
        raise VisualQaError("browser channel must be bundled or chrome")
    output_dir = output_dir.expanduser()
    if output_dir.exists() or not output_dir.parent.is_dir():
        raise VisualQaError("output directory must be new and its parent must exist")
    output_dir.mkdir(mode=0o700)
    started = time.monotonic()
    report: dict[str, Any] = {
        "schema": 1, "created_at": _timestamp(), "requested_url": public_url(plan.url),
        "engine": "chromium", "channel": channel, "devices": [], "status": "failed",
        "source_sha": os.environ.get(_SOURCE_ENV, "") if re.fullmatch(
            r"[0-9a-f]{40}|[0-9a-f]{64}", os.environ.get(_SOURCE_ENV, ""),
        ) else "",
    }
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            kwargs = {"headless": True}
            if channel == "chrome":
                kwargs["channel"] = "chrome"
            browser = playwright.chromium.launch(**kwargs)
            try:
                for device in plan.devices:
                    report["devices"].append(_device_run(browser, output_dir, plan, device))
            finally:
                browser.close()
        report["status"] = (
            "passed" if all(d["status"] == "passed" for d in report["devices"]) else "failed"
        )
    except Exception as exc:
        report["error"] = _safe_error(exc)
    finally:
        report["duration_seconds"] = round(time.monotonic() - started, 2)
        _write_manifest(output_dir, report)
        _write_index(output_dir, report)
    return report


def main() -> int:
    scenario = os.environ.get(_CAPTURE_ENV)
    output = os.environ.get(_OUTPUT_ENV)
    if not scenario or not output:
        print(json.dumps({"error": "scenario and output environment are required"}))
        return 2
    try:
        plan = load_plan(Path(scenario), allow_remote=os.environ.get(_REMOTE_ENV) == "1")
        report = run_capture(plan, Path(output), channel=os.environ.get(_CHANNEL_ENV, "bundled"))
    except (VisualQaError, OSError) as exc:
        print(json.dumps({"error": _safe_error(exc)}, sort_keys=True))
        return 1
    print(json.dumps({
        "status": report["status"], "output_dir": str(Path(output).resolve()),
        "device_count": len(report["devices"]),
        "screenshot_count": sum(len(d.get("captures", [])) for d in report["devices"]),
    }, sort_keys=True))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
