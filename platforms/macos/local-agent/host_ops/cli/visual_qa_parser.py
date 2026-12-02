"""Visual QA capture, compare and private-evidence publish CLI arguments."""

from __future__ import annotations

import argparse
from collections.abc import Callable


def add_visual_qa_arguments(parser: argparse.ArgumentParser, add_json: Callable) -> None:
    commands = parser.add_subparsers(dest="visual_qa_command", required=True)

    capture = commands.add_parser("capture", help="capture a responsive Playwright UI scenario")
    capture.add_argument("--scenario", required=True, help="validated JSON scenario file")
    capture.add_argument("--output-dir", required=True, help="new artifact directory")
    capture.add_argument("--channel", choices=("bundled", "chrome"), default="bundled")
    capture.add_argument("--timeout", dest="timeout_seconds", type=float, default=180.0)
    capture.add_argument("--source-sha", default="", help="optional complete Git source SHA")
    capture.add_argument("--allow-remote", action="store_true",
                         help="explicitly permit a non-loopback web origin")
    add_json(capture)

    android = commands.add_parser("android", help="capture a physical Android display via exact ADB serial")
    android.add_argument("--scenario", required=True, help="bounded Android input scenario JSON")
    android.add_argument("--output-dir", required=True, help="new artifact directory")
    add_json(android)

    android_inspect = commands.add_parser(
        "android-inspect", help="read-only ADB device model and display dimensions",
    )
    android_inspect.add_argument("--serial", required=True, help="explicit ADB serial")
    add_json(android_inspect)

    android_plan = commands.add_parser(
        "android-plan", help="preview gesture pixel positions without device access",
    )
    android_plan.add_argument("--scenario", required=True, help="Android scenario JSON file")
    android_plan.add_argument("--width", type=int, required=True, help="assumed display width")
    android_plan.add_argument("--height", type=int, required=True, help="assumed display height")
    add_json(android_plan)

    compare = commands.add_parser("compare", help="compare current captures against a baseline")
    compare.add_argument("--current", required=True, help="current evidence directory")
    compare.add_argument("--baseline", required=True, help="baseline evidence directory")
    compare.add_argument("--diff-dir", required=True, help="new difference-output directory")
    compare.add_argument("--threshold", type=int, default=20, help="per-pixel grayscale tolerance")
    compare.add_argument("--max-changed-percent", type=float, default=0.5)
    add_json(compare)

    publish = commands.add_parser("publish", help="one explicit batch into a dedicated private Git repo")
    publish.add_argument("--evidence-dir", required=True, help="verified capture directory")
    publish.add_argument("--repo-dir", required=True, help="clean evidence-only Git checkout")
    publish.add_argument("--repo", required=True, help="expected GitHub owner/repository")
    add_json(publish)
