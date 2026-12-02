"""Portable, dependency-free HTML review gallery for Visual QA comparisons."""

from __future__ import annotations

import html
from collections import Counter
from pathlib import Path
from typing import Any

CSS = """
:root{color-scheme:dark}
*{box-sizing:border-box}
body{background:#10141e;color:#edf2fb;font:15px/1.55 system-ui,-apple-system,sans-serif;
margin:0 auto;max-width:1500px;padding:clamp(14px,3vw,38px)}
header{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:16px;
border-bottom:1px solid #343d50;padding-bottom:20px}
h1{margin:0;font-size:clamp(23px,3vw,34px);letter-spacing:-.04em}
h2{font-size:17px;margin:0;overflow-wrap:anywhere}
h3{font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:#b4c2d9;margin:0 0 7px}
p{margin:5px 0}
small{color:#a9b7cf}
.pill{border-radius:999px;border:1px solid #475368;padding:5px 11px;font-weight:700}
.fail{color:#ffb6aa}.pass{color:#a9e3c0}
.summary{display:flex;flex-wrap:wrap;gap:10px;margin:22px 0}
.stat{background:#1b2230;border:1px solid #343d50;border-radius:11px;padding:12px 16px}
.stat strong{display:block;font-size:21px}
.card{background:#1a2230;border:1px solid #364156;border-radius:14px;
padding:17px;margin:14px 0;overflow:hidden}
.card-header{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:10px}
.status{font-size:13px;letter-spacing:.02em;color:#bcc9dc}
.views{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr));gap:12px;margin-top:14px}
figure{margin:0;min-width:0}
figure a{display:block;background:#0b111c;border:1px solid #354155;border-radius:8px;overflow:hidden}
figure img{display:block;width:100%;height:auto;max-height:550px;object-fit:contain}
figcaption{font-size:13px;font-weight:600;margin:7px 0;color:#d8e5f5}
a{color:#99caff}
footer{padding:25px 0;color:#9daec7}
"""


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)


def render_comparison_gallery(directory: Path, report: dict[str, Any]) -> Path:
    """Write a self-contained local gallery referencing generated preview PNGs only."""
    items = report["results"]
    counts = Counter(item["status"] for item in items)
    status = report["status"]
    lines = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        "<title>Visual QA · image comparison</title>",
        f"<style>{CSS}</style></head><body>",
        "<header><div><h1>Visual QA comparison</h1>",
        "<p>Responsive screenshot baseline review</p></div>",
        f'<span class="pill {"pass" if status == "passed" else "fail"}">{_e(status.upper())}</span>',
        "</header>",
        '<div class="summary">',
    ]
    for key, title in (
        ("changed", "Changed"),
        ("size_changed", "Size mismatch"),
        ("missing_current", "Missing from current"),
        ("no_baseline", "No baseline"),
        ("within_tolerance", "Within tolerance"),
    ):
        lines.append(
            f'<div class="stat"><strong>{counts[key]}</strong><small>{_e(title)}</small></div>'
        )
    lines.append("</div>")
    rank = {"changed": 0, "missing_current": 1, "size_changed": 2, "no_baseline": 3, "within_tolerance": 4}
    for item in sorted(items, key=lambda row: (rank.get(row["status"], 10), row["path"])):
        state = item["status"]
        lines.append('<article class="card">')
        lines.append('<div class="card-header">')
        lines.append(f"<h2>{_e(item['path'])}</h2>")
        lines.append(f'<span class="status">{_e(state.replace("_", " "))}</span></div>')
        if "changed_percent" in item:
            lines.append(
                f'<p><strong>{_e(item["changed_percent"])}%</strong> changed pixels</p>'
            )
        if "baseline_size" in item:
            lines.append(
                f'<p>Baseline {_e(item["baseline_size"])} → '
                f'current {_e(item["actual_size"])}</p>'
            )
        previews = item.get("previews", {})
        if previews:
            lines.append('<div class="views">')
            for key, title in (
                ("baseline", "Baseline"),
                ("current", "Current"),
                ("highlight", "Changes highlighted in red"),
            ):
                path = previews.get(key)
                if path:
                    lines.append(
                        f'<figure><figcaption>{_e(title)}</figcaption>'
                        f'<a href="{_e(path)}"><img src="{_e(path)}" '
                        f'loading="lazy" alt="{_e(title)} screenshot"></a></figure>'
                    )
            lines.append("</div>")
        lines.append("</article>")
    lines.append(
        '<footer>PNG previews are downscaled for review. '
        'The original comparison data is in '
        '<a href="comparison.json">comparison.json</a>.</footer></body></html>'
    )
    target = directory / "index.html"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target
