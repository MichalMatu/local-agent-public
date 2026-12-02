"""Visual QA before/after/diff gallery with real Pillow images."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from local_agent.host_ops.capabilities.local.browser.visual_qa_evidence import compare
from local_agent.host_ops.capabilities.local.browser.visual_qa_spec import VisualQaError

Image = pytest.importorskip("PIL.Image")


def _run(directory: Path, *, rgb=(0, 0, 0), pixel=None, size=(32, 32), name="desktop-000-initial.png"):
    directory.mkdir()
    image = Image.new("RGB", size, rgb)
    if pixel is not None:
        image.putpixel((2, 2), pixel)
    image.save(directory / name, format="PNG")
    binary = (directory / name).read_bytes()
    data = {
        "schema": 1,
        "status": "passed",
        "devices": [
            {"device": "desktop", "captures": [{
                "path": name,
                "sha256": hashlib.sha256(binary).hexdigest(),
                "bytes": len(binary),
                "device": "desktop",
            }]}
        ],
    }
    (directory / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
    return directory


def test_color_sensitive_diff_has_gallery_previews_and_mask(tmp_path: Path):
    baseline = _run(tmp_path / "baseline")
    # One very low-amplitude red-only pixel. Grayscale rounding can miss this.
    current = _run(tmp_path / "current", pixel=(1, 0, 0))
    output = tmp_path / "review"
    report = compare(current, baseline, output, threshold=0, max_changed_percent=0)
    assert report["status"] == "failed"
    result = report["results"][0]
    assert result["status"] == "changed"
    assert result["changed_percent"] > 0
    assert result["diff_path"] == "desktop-000-initial.png"
    assert (output / result["diff_path"]).exists()
    assert set(result["previews"]) == {"baseline", "current", "highlight"}
    for name in result["previews"].values():
        assert (output / name).is_file()

    with Image.open(output / result["previews"]["highlight"]) as image:
        red, green, blue = image.getpixel((2, 2))
        assert red > green
        assert red > blue

    markup = (output / "index.html").read_text(encoding="utf-8")
    assert "Visual QA comparison" in markup
    assert "Changes highlighted in red" in markup
    assert 'href="comparison.json"' in markup
    assert "previews/desktop-000-initial-highlight.png" in markup
    assert json.loads((output / "comparison.json").read_text()) == report


def test_same_captures_generate_pass_and_no_preview_images(tmp_path: Path):
    baseline = _run(tmp_path / "baseline")
    current = _run(tmp_path / "current")
    output = tmp_path / "review"
    report = compare(current, baseline, output)
    assert report["status"] == "passed"
    assert report["results"][0]["diff_path"] is None
    assert not list((output / "previews").iterdir())
    assert (output / "index.html").is_file()


def test_change_within_tolerance_still_renders_small_diff(tmp_path: Path):
    baseline = _run(tmp_path / "baseline")
    current = _run(tmp_path / "current", pixel=(255, 0, 0))
    report = compare(current, baseline, tmp_path / "review", max_changed_percent=1)
    result = report["results"][0]
    assert report["status"] == "passed"
    assert result["status"] == "within_tolerance"
    assert result["diff_path"]
    assert result["previews"]["highlight"].startswith("previews/")


def test_changed_dimensions_report_before_and_after(tmp_path: Path):
    baseline = _run(tmp_path / "baseline", size=(32, 32))
    current = _run(tmp_path / "current", size=(64, 48))
    output = tmp_path / "review"
    report = compare(current, baseline, output)
    result = report["results"][0]
    assert report["status"] == "failed"
    assert result["status"] == "size_changed"
    assert result["actual_size"] == [64, 48]
    assert result["baseline_size"] == [32, 32]
    assert set(result["previews"]) == {"baseline", "current"}
    assert (output / "index.html").is_file()


def test_missing_baseline_shows_current_image(tmp_path: Path):
    baseline = _run(tmp_path / "baseline", name="desktop-000-other.png")
    current = _run(tmp_path / "current")
    output = tmp_path / "review"
    result = compare(current, baseline, output)["results"][0]
    assert result["status"] == "no_baseline"
    assert (output / result["previews"]["current"]).is_file()


@pytest.mark.parametrize("kwargs", [
    {"threshold": -1}, {"threshold": 256},
    {"max_changed_percent": -1}, {"max_changed_percent": 101},
])
def test_invalid_thresholds_fail_before_writing(tmp_path: Path, kwargs):
    baseline = _run(tmp_path / "baseline")
    current = _run(tmp_path / "current")
    with pytest.raises(VisualQaError):
        compare(current, baseline, tmp_path / "review", **kwargs)
    assert not (tmp_path / "review").exists()


def test_removed_capture_is_not_silently_accepted(tmp_path: Path):
    baseline = _run(tmp_path / "baseline")
    current = tmp_path / "current"
    current.mkdir()
    (current / "manifest.json").write_text(
        json.dumps({
            "schema": 1, "status": "passed",
            "devices": [{"device": "desktop", "captures": []}],
        }), encoding="utf-8",
    )
    output = tmp_path / "review"
    report = compare(current, baseline, output)
    assert report["status"] == "failed"
    assert len(report["results"]) == 1
    item = report["results"][0]
    assert item["status"] == "missing_current"
    assert item["path"] == "desktop-000-initial.png"
    assert (output / item["previews"]["baseline"]).is_file()
    gallery = (output / "index.html").read_text(encoding="utf-8")
    assert "Missing from current" in gallery
    assert "desktop-000-initial.png" in gallery


def test_changed_capture_name_reports_both_sides(tmp_path: Path):
    baseline = _run(tmp_path / "baseline", name="desktop-000-before.png")
    current = _run(tmp_path / "current", name="desktop-000-after.png")
    report = compare(current, baseline, tmp_path / "review")
    assert report["status"] == "failed"
    assert [item["status"] for item in report["results"]] == [
        "no_baseline", "missing_current",
    ]
    assert all(item["previews"] for item in report["results"])
