"""Shared static SVG bar primitives and compact job-name helpers for diagnostic folds.

Every SVG is an anonymous, theme-safe static asset in `docs/assets/diagnostics`:
no run data or labels ever appear in any image URL.
"""

from __future__ import annotations

from collections.abc import Sequence
from html import escape

from ci_esta.ci_observability.enrichment.primitives import format_seconds

DEFAULT_DIAGNOSTICS_ASSETS_URL = (
    "https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets/diagnostics"
)


def format_nb_seconds(seconds: float) -> str:
    """Format seconds with non-breaking spaces so narrow table columns stay on one line."""
    return format_seconds(seconds).replace(" ", "&nbsp;")


def short_job_name(name: str) -> str:
    """Drop redundant reusable-workflow caller prefixes (`Foo / Foo · runner` -> `Foo · runner`)."""
    if " / " not in name:
        return name
    left, right = name.split(" / ", 1)
    return right if right.startswith(left) else name


def job_url(repository: str, run_id: int, job_id: int) -> str:
    return f"https://github.com/{repository}/actions/runs/{run_id}/job/{job_id}"


def _bar_img(base: str, kind: str, width: str, height: int, alt: str) -> str:
    safe_alt = escape(alt, quote=True)
    if kind == "track":
        return (
            f'<picture><source media="(prefers-color-scheme: dark)" srcset="{base}/bar-track-dark.svg">'
            f'<img src="{base}/bar-track-light.svg" width="{width}" height="{height}" alt="{safe_alt}"></picture>'
        )
    return f'<img src="{base}/bar-{kind}.svg" width="{width}" height="{height}" alt="{safe_alt}">'


def percent_bar(
    parts: Sequence[tuple[str, float]],
    *,
    total_pct: int = 96,
    height: int = 10,
    assets_base_url: str | None = None,
    alt: str = "",
) -> str:
    """Build a seamless percentage-width horizontal SVG bar safe in GitHub tables.

    Uses `total_pct=96` inside Markdown tables so subpixel rounding never wraps segments.
    The first segment carries `alt` text so the graphic degrades cleanly if images fail.
    """
    base = (assets_base_url or DEFAULT_DIAGNOSTICS_ASSETS_URL).rstrip("/")
    positive = [(kind, val) for kind, val in parts if val > 0]
    if not positive:
        return _bar_img(base, "track", f"{total_pct}%", height, alt)

    total = sum(val for _, val in positive)
    if total <= 0:
        return _bar_img(base, "track", f"{total_pct}%", height, alt)

    min_pct = 2 if total_pct >= 2 * len(positive) else 1
    raw = [(kind, val / total * total_pct) for kind, val in positive]
    alloc = [max(min_pct, int(round(pct))) for _, pct in raw]
    diff = total_pct - sum(alloc)
    if diff != 0:
        largest = max(range(len(alloc)), key=lambda idx: alloc[idx])
        alloc[largest] = max(min_pct, alloc[largest] + diff)

    return "".join(
        _bar_img(base, kind, f"{pct}%", height, alt if index == 0 else "")
        for index, ((kind, _), pct) in enumerate(zip(raw, alloc, strict=True))
    )
