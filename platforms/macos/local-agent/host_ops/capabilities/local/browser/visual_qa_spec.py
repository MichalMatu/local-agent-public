"""Validated, deterministic Visual QA scenario contract (no browser imports)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .managed import _sanitize_public_url, _validate_navigation_url

DEVICE_PROFILES: dict[str, dict[str, Any]] = {
    "desktop": {"width": 1440, "height": 900, "device_scale_factor": 1},
    "tablet": {"width": 768, "height": 1024, "device_scale_factor": 1, "is_mobile": True, "has_touch": True},
    "mobile": {"width": 390, "height": 844, "device_scale_factor": 1, "is_mobile": True, "has_touch": True},
    "mobile-landscape": {"width": 844, "height": 390, "device_scale_factor": 1, "is_mobile": True, "has_touch": True},
    "tablet-landscape": {"width": 1024, "height": 768, "device_scale_factor": 1, "is_mobile": True, "has_touch": True},
}
ACTIONS = frozenset({
    "click", "double_click", "fill", "press", "hover", "scroll", "drag",
    "select", "check", "uncheck", "wait_for", "wait", "assert_visible", "assert_hidden", "scroll_into_view",
    "assert_text", "screenshot", "navigate", "back", "reload",
})
REQUIRES_SELECTOR = frozenset({
    "click", "double_click", "fill", "press", "hover", "select",
    "check", "uncheck", "wait_for", "assert_visible", "assert_hidden", "assert_text", "scroll_into_view",
})
CAPTURE_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MAX_SPEC_BYTES = 64 * 1024
MAX_STEPS = 60
MAX_SCREENSHOTS = 96


class VisualQaError(ValueError):
    """A Visual QA plan or artifact violates its explicit contract."""


@dataclass(frozen=True)
class VisualQaPlan:
    url: str
    devices: tuple[str, ...]
    steps: tuple[dict[str, Any], ...]
    masks: tuple[str, ...]
    full_page: bool
    scroll_checkpoints: bool
    allow_remote: bool
    fail_on: tuple[str, ...]
    color_scheme: str


def _require_text(value: object, name: str, *, maximum: int = 512) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise VisualQaError(f"{name} must be nonempty text (max {maximum} characters)")
    return value


def _selectors(value: object, name: str, *, max_count: int = 16) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > max_count:
        raise VisualQaError(f"{name} must be a list with at most {max_count} selectors")
    return tuple(_require_text(item, f"{name} selector", maximum=256) for item in value)


def _devices(value: object, name: str = "devices") -> tuple[str, ...]:
    if not isinstance(value, list) or not value or len(value) > len(DEVICE_PROFILES):
        raise VisualQaError(f"{name} must contain 1 to {len(DEVICE_PROFILES)} device names")
    if any(not isinstance(item, str) or item not in DEVICE_PROFILES for item in value):
        raise VisualQaError(f"{name} contains an unknown device")
    if len(set(value)) != len(value):
        raise VisualQaError(f"{name} contains duplicates")
    return tuple(value)


def _validate_step(raw: object, devices: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise VisualQaError("each step must be an object")
    action = raw.get("action")
    if not isinstance(action, str) or action not in ACTIONS:
        raise VisualQaError("unknown Visual QA action")
    keys = {"action", "capture", "only"}
    if action in REQUIRES_SELECTOR or action == "screenshot":
        keys.add("selector")
    if action == "fill":
        keys.add("value")
    elif action == "press":
        keys.add("key")
    elif action == "select":
        keys.add("value")
    elif action == "scroll":
        keys.update(("pixels", "horizontal"))
    elif action == "drag":
        keys.update(("source", "target"))
    elif action in {"navigate"}:
        keys.add("path")
    elif action == "wait":
        keys.add("milliseconds")
    elif action == "assert_text":
        keys.add("text")
    if set(raw) - keys:
        raise VisualQaError(f"unsupported fields for action {action}")
    step = dict(raw)
    if action in REQUIRES_SELECTOR:
        _require_text(raw.get("selector"), "selector", maximum=256)
    if action == "screenshot" and "selector" in raw:
        _require_text(raw["selector"], "selector", maximum=256)
    if action in {"fill", "select"}:
        _require_text(raw.get("value"), "value", maximum=2048)
    if action == "press":
        _require_text(raw.get("key"), "key", maximum=80)
    if action == "assert_text":
        _require_text(raw.get("text"), "text", maximum=2048)
    if action == "drag":
        _require_text(raw.get("source"), "source", maximum=256)
        _require_text(raw.get("target"), "target", maximum=256)
    if action == "navigate":
        path = _require_text(raw.get("path"), "path", maximum=1024)
        if not path.startswith("/") or path.startswith("//") or "\\" in path:
            raise VisualQaError("navigate path must be a same-origin absolute path")
    if action == "scroll":
        pixels = raw.get("pixels")
        if type(pixels) is not int or not -5000 <= pixels <= 5000:
            raise VisualQaError("scroll pixels must be an integer between -5000 and 5000")
        if "horizontal" in raw and type(raw["horizontal"]) is not bool:
            raise VisualQaError("horizontal must be boolean")
    if action == "wait":
        milliseconds = raw.get("milliseconds")
        if type(milliseconds) is not int or not 0 <= milliseconds <= 5000:
            raise VisualQaError("wait milliseconds must be between 0 and 5000")
    if "capture" in raw:
        if not isinstance(raw["capture"], str) or not CAPTURE_NAME.fullmatch(raw["capture"]):
            raise VisualQaError("capture must be a short lowercase filename-safe label")
    if "only" in raw:
        only = _devices(raw["only"], "only")
        if not set(only).issubset(devices):
            raise VisualQaError("step.only must be a subset of selected devices")
    return step


def validate_plan(raw: object, *, allow_remote: bool = False) -> VisualQaPlan:
    if not isinstance(raw, dict):
        raise VisualQaError("scenario must be a JSON object")
    allowed = {
        "version", "url", "devices", "steps", "masks", "full_page",
        "scroll_checkpoints", "fail_on", "color_scheme",
    }
    if set(raw) - allowed:
        raise VisualQaError("scenario contains unsupported fields")
    if raw.get("version") != 1 or type(raw.get("version")) is not int:
        raise VisualQaError("scenario version must be 1")
    url = _validate_navigation_url(_require_text(raw.get("url"), "url", maximum=4096))
    parsed = urlsplit(url)
    if not allow_remote and parsed.hostname not in LOCAL_HOSTS:
        raise VisualQaError("remote URL requires an explicit --allow-remote flag")
    devices = _devices(raw.get("devices", ["desktop", "tablet", "mobile"]))
    steps_raw = raw.get("steps", [])
    if not isinstance(steps_raw, list) or len(steps_raw) > MAX_STEPS:
        raise VisualQaError(f"steps must be a list of at most {MAX_STEPS}")
    steps = tuple(_validate_step(step, devices) for step in steps_raw)
    masks = _selectors(raw.get("masks", []), "masks")
    full_page = raw.get("full_page", True)
    scroll_checkpoints = raw.get("scroll_checkpoints", True)
    if type(full_page) is not bool or type(scroll_checkpoints) is not bool:
        raise VisualQaError("full_page and scroll_checkpoints must be booleans")
    color_scheme = raw.get("color_scheme", "light")
    if color_scheme not in ("light", "dark"):
        raise VisualQaError("color_scheme must be light or dark")
    fail_on = raw.get("fail_on", ["step", "pageerror", "overflow", "http"])
    if (
        not isinstance(fail_on, list)
        or len(fail_on) != len(set(str(item) for item in fail_on))
        or any(not isinstance(item, str) or item not in {"step", "pageerror", "console", "request", "overflow", "http"} for item in fail_on)
    ):
        raise VisualQaError("fail_on contains unsupported or duplicate checks")
    captures = len(devices) * (
        2 + (2 if scroll_checkpoints else 0) +
        sum(1 for step in steps if "capture" in step or step["action"] == "screenshot")
    )
    if captures > MAX_SCREENSHOTS:
        raise VisualQaError("scenario exceeds screenshot count limit")
    return VisualQaPlan(
        url=url, devices=devices, steps=steps, masks=masks,
        full_page=full_page, scroll_checkpoints=scroll_checkpoints,
        allow_remote=allow_remote, fail_on=tuple(fail_on), color_scheme=color_scheme,
    )


def load_plan(path: Path, *, allow_remote: bool = False) -> VisualQaPlan:
    if not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_SPEC_BYTES:
        raise VisualQaError("scenario must be a regular JSON file smaller than 64 KiB")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise VisualQaError("scenario is not readable valid UTF-8 JSON") from exc
    return validate_plan(raw, allow_remote=allow_remote)


def same_origin(url: str, initial: str) -> bool:
    try:
        current = urlsplit(url)
        source = urlsplit(initial)
        return (
            current.scheme == source.scheme
            and current.hostname == source.hostname
            and current.port == source.port
            and current.username is None
            and current.password is None
        )
    except ValueError:
        return False


def public_url(url: str) -> str:
    return _sanitize_public_url(url)
