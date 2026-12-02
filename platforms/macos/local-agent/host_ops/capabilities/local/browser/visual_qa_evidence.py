"""Immutable Visual QA evidence checks, optional pixel diffs and explicit Git publication."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .visual_qa_spec import VisualQaError
from .visual_qa_gallery import render_comparison_gallery

MAX_TOTAL_BYTES = 48 * 1024 * 1024
EXPECTED_BRANCH = "visual-qa-evidence"
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BASENAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}$")
_SHA = re.compile(r"^[a-f0-9]{64}$")


def checked_evidence(directory: Path) -> tuple[dict[str, Any], list[Path]]:
    directory = directory.expanduser().resolve(strict=True)
    manifest = directory / "manifest.json"
    if not manifest.is_file() or manifest.is_symlink() or manifest.stat().st_size > 256 * 1024:
        raise VisualQaError("missing or oversized Visual QA manifest")
    try:
        report = json.loads(manifest.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise VisualQaError("Visual QA manifest is invalid") from exc
    if not isinstance(report, dict) or report.get("schema") != 1:
        raise VisualQaError("unsupported Visual QA manifest schema")
    devices = report.get("devices")
    if not isinstance(devices, list) or not 1 <= len(devices) <= 5:
        raise VisualQaError("invalid device evidence list")
    files: list[Path] = []
    seen: set[str] = set()
    total = 0
    for device in devices:
        if not isinstance(device, dict) or not isinstance(device.get("captures"), list):
            raise VisualQaError("invalid capture group")
        for item in device["captures"]:
            if not isinstance(item, dict):
                raise VisualQaError("invalid capture record")
            name = item.get("path")
            digest = item.get("sha256")
            size = item.get("bytes")
            if (
                not isinstance(name, str) or not _BASENAME.fullmatch(name)
                or not name.endswith(".png") or name in seen
                or not isinstance(digest, str) or not _SHA.fullmatch(digest)
                or type(size) is not int or not 8 <= size <= 12 * 1024 * 1024
            ):
                raise VisualQaError("invalid capture file metadata")
            seen.add(name)
            path = directory / name
            if not path.is_file() or path.is_symlink() or path.stat().st_size != size:
                raise VisualQaError("capture file absent or changed")
            with path.open("rb") as stream:
                if stream.read(8) != b"\x89PNG\r\n\x1a\n":
                    raise VisualQaError("capture is not PNG")
                stream.seek(0)
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise VisualQaError("capture SHA-256 mismatch")
            files.append(path)
            total += size
            if total > MAX_TOTAL_BYTES or len(files) > 96:
                raise VisualQaError("capture batch exceeds size or count limit")
    index = directory / "index.html"
    if index.is_file() and not index.is_symlink() and index.stat().st_size <= 256 * 1024:
        files.append(index)
    return report, [manifest, *files]


def _git(repo_dir: Path, *args: str, timeout: int = 90) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            check=True, timeout=timeout, capture_output=True, text=True,
        )
    except (subprocess.CalledProcessError, OSError, subprocess.TimeoutExpired) as exc:
        raise VisualQaError(f"Git evidence operation failed ({args[0]}): {type(exc).__name__}") from exc
    return result.stdout.strip()


def _remote_matches(remote: str, expected_repository: str) -> bool:
    return remote in {
        f"git@github.com:{expected_repository}.git",
        f"git@github.com:{expected_repository}",
        f"https://github.com/{expected_repository}.git",
        f"https://github.com/{expected_repository}",
        f"ssh://git@github.com/{expected_repository}.git",
    }


def publish(
    evidence_dir: Path, repository_dir: Path, *, expected_repository: str,
    branch: str = EXPECTED_BRANCH,
) -> dict[str, str]:
    if not _REPO.fullmatch(expected_repository):
        raise VisualQaError("expected_repository must be owner/repository")
    if branch != EXPECTED_BRANCH:
        raise VisualQaError("publication is restricted to visual-qa-evidence")
    report, files = checked_evidence(evidence_dir)
    repository_dir = repository_dir.expanduser().resolve(strict=True)
    evidence_dir = evidence_dir.expanduser().resolve(strict=True)
    if evidence_dir.is_relative_to(repository_dir):
        raise VisualQaError("evidence must be outside the publishing Git checkout")
    if Path(_git(repository_dir, "rev-parse", "--show-toplevel")).resolve() != repository_dir:
        raise VisualQaError("publishing directory must be the Git repository root")
    if _git(repository_dir, "branch", "--show-current") != branch:
        raise VisualQaError("dedicated evidence branch is not checked out")
    if _git(repository_dir, "status", "--porcelain", "--untracked-files=all"):
        raise VisualQaError("evidence Git checkout must be clean before publication")
    if not _remote_matches(_git(repository_dir, "remote", "get-url", "origin"), expected_repository):
        raise VisualQaError("evidence origin does not match expected repository")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    digest = hashlib.sha256((evidence_dir / "manifest.json").read_bytes()).hexdigest()[:10]
    run_id = f"{stamp}-{digest}"
    destination = repository_dir / "runs" / run_id
    if destination.exists():
        raise VisualQaError("evidence run already exists")
    destination.mkdir(parents=True, mode=0o700)
    for source in files:
        shutil.copyfile(source, destination / source.name)
    relative = destination.relative_to(repository_dir).as_posix()
    _git(repository_dir, "add", "--", relative)
    _git(repository_dir, "commit", "-m", f"visual-qa: capture {run_id}")
    _git(repository_dir, "push", "origin", f"HEAD:refs/heads/{branch}")
    sha = _git(repository_dir, "rev-parse", "HEAD")
    return {
        "repository": expected_repository, "branch": branch,
        "run_id": run_id, "commit_sha": sha,
        "manifest_url": f"https://github.com/{expected_repository}/blob/{branch}/{relative}/manifest.json",
        "status": report.get("status", "unknown"),
    }


def compare(
    current_dir: Path, baseline_dir: Path, diff_dir: Path, *, threshold: int = 20,
    max_changed_percent: float = 0.5,
) -> dict[str, Any]:
    """Compare exact filenames and write a browsable, bounded preview gallery."""
    if not 0 <= threshold <= 255 or not 0 <= max_changed_percent <= 100:
        raise VisualQaError("invalid comparison thresholds")
    try:
        from PIL import Image, ImageChops
        Image.MAX_IMAGE_PIXELS = 30_000_000
    except ImportError as exc:
        raise VisualQaError("Pillow required for comparison: pip install Pillow") from exc
    current, _ = checked_evidence(current_dir)
    baseline, _ = checked_evidence(baseline_dir)
    baseline_images = {
        item["path"]: item
        for device in baseline["devices"] for item in device["captures"]
    }
    diff_dir = diff_dir.expanduser()
    if diff_dir.exists() or not diff_dir.parent.is_dir():
        raise VisualQaError("diff directory must be new with an existing parent")
    diff_dir.mkdir(mode=0o700)
    preview_dir = diff_dir / "previews"
    preview_dir.mkdir(mode=0o700)
    results: list[dict[str, Any]] = []
    current_names: set[str] = set()

    def thumbnail(image: Any, name: str) -> str:
        """Keep a small portable preview; original captures stay in their source folders."""
        copy = image.copy()
        copy.thumbnail((500, 750), Image.Resampling.LANCZOS)
        target = preview_dir / name
        copy.save(target, format="PNG", optimize=True)
        return target.relative_to(diff_dir).as_posix()

    for device in current["devices"]:
        for item in device["captures"]:
            name = item["path"]
            current_names.add(name)
            stem = name[:-4]
            before = baseline_images.get(name)
            actual_path = Path(current_dir) / name
            if before is None:
                with Image.open(actual_path) as actual_raw:
                    preview = thumbnail(actual_raw.convert("RGB"), f"{stem}-current.png")
                results.append({
                    "path": name, "status": "no_baseline",
                    "previews": {"current": preview},
                })
                continue

            with Image.open(actual_path) as actual_raw, Image.open(
                Path(baseline_dir) / name
            ) as expected_raw:
                actual = actual_raw.convert("RGB")
                expected = expected_raw.convert("RGB")
                if actual.size != expected.size:
                    previews = {
                        "baseline": thumbnail(expected, f"{stem}-baseline.png"),
                        "current": thumbnail(actual, f"{stem}-current.png"),
                    }
                    results.append({
                        "path": name, "status": "size_changed",
                        "actual_size": list(actual.size),
                        "baseline_size": list(expected.size),
                        "previews": previews,
                    })
                    continue

                difference = ImageChops.difference(actual, expected)
                # RGB-to-grayscale can miss changes in a dark channel; take the
                # maximum absolute difference across all three channels.
                peak = ImageChops.lighter(
                    ImageChops.lighter(difference.getchannel("R"),
                                        difference.getchannel("G")),
                    difference.getchannel("B"),
                )
                mask = peak.point(lambda value: 255 if value > threshold else 0)
                changed = mask.histogram()[255]
                percent = round(100.0 * changed / max(1, actual.width * actual.height), 3)
                result: dict[str, Any] = {
                    "path": name,
                    "status": "changed" if percent > max_changed_percent
                              else "within_tolerance",
                    "changed_percent": percent,
                    "diff_path": name if changed else None,
                }
                if changed:
                    mask.save(diff_dir / name, format="PNG")
                    red = Image.new("RGB", actual.size, "#f23c58")
                    colored = Image.blend(actual, red, 0.65)
                    highlight = Image.composite(colored, actual, mask)
                    result["previews"] = {
                        "baseline": thumbnail(expected, f"{stem}-baseline.png"),
                        "current": thumbnail(actual, f"{stem}-current.png"),
                        "highlight": thumbnail(highlight, f"{stem}-highlight.png"),
                    }
                results.append(result)

    # A screenshot removed from the new run is a regression too: do not
    # silently claim PASS when a device or capture checkpoint disappears.
    for name in sorted(set(baseline_images) - current_names):
        with Image.open(Path(baseline_dir) / name) as missing_raw:
            preview = thumbnail(missing_raw.convert("RGB"), f"{name[:-4]}-baseline.png")
        results.append({
            "path": name, "status": "missing_current",
            "previews": {"baseline": preview},
        })

    passed = all(item["status"] == "within_tolerance" for item in results)
    report = {
        "schema": 1, "status": "passed" if passed else "failed", "results": results,
        "threshold": threshold, "max_changed_percent": max_changed_percent,
    }
    (diff_dir / "comparison.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )
    render_comparison_gallery(diff_dir, report)
    return report
