"""CLI output for isolated Visual QA execution and evidence operations."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from local_agent.host_ops.capabilities.local.browser.visual_qa import capture
from local_agent.host_ops.capabilities.local.browser.visual_qa_evidence import compare, publish
from local_agent.host_ops.capabilities.local.browser.visual_qa_android import (
    capture_android,
    inspect_android,
    preview_android_plan,
)
from local_agent.host_ops.capabilities.local.browser.visual_qa_spec import VisualQaError


def run_visual_qa_command(args: argparse.Namespace) -> int:
    try:
        if args.visual_qa_command == "capture":
            result = capture(
                Path(args.scenario), Path(args.output_dir),
                timeout_seconds=args.timeout_seconds,
                allow_remote=args.allow_remote, channel=args.channel, source_sha=args.source_sha,
            )
        elif args.visual_qa_command == "android":
            report = capture_android(Path(args.scenario), Path(args.output_dir))
            result = {
                "status": report["status"],
                "output_dir": str(Path(args.output_dir).resolve()),
                "screenshot_count": sum(len(item["captures"]) for item in report["devices"]),
            }
        elif args.visual_qa_command == "android-inspect":
            result = inspect_android(args.serial)
        elif args.visual_qa_command == "android-plan":
            result = preview_android_plan(
                Path(args.scenario), width=args.width, height=args.height,
            )
        elif args.visual_qa_command == "compare":
            result = compare(
                Path(args.current), Path(args.baseline), Path(args.diff_dir),
                threshold=args.threshold, max_changed_percent=args.max_changed_percent,
            )
        elif args.visual_qa_command == "publish":
            result = publish(
                Path(args.evidence_dir), Path(args.repo_dir), expected_repository=args.repo,
            )
        else:
            raise AssertionError("unhandled Visual QA command")
    except (VisualQaError, OSError, ValueError) as exc:
        message = str(exc)[:300]
        if args.as_json:
            print(json.dumps({"error": message}, sort_keys=True), file=sys.stderr)
        else:
            print(f"visual-qa {args.visual_qa_command} failed: {message}", file=sys.stderr)
        return 1
    if args.as_json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("status") != "failed" else 1
