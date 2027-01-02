"""Draw the SVG charts in docs/assets/charts/ from the Markdown tables that publish their numbers.

A chart's bars, labels and alt text are all read from a table, so none of them can disagree with it. Pages embed a chart
between `<!-- chart:NAME -->` and `<!-- /chart -->`; everything between the markers is generated here too.

    python documentation/charts.py          # rewrite the charts and every embedded copy
    python documentation/charts.py --check  # fail when one is out of date, as the site build and check_site.py do
"""

import posixpath
import re
import sys
from hashlib import sha256
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHARTS = "docs/assets/charts"
RAW = "https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/"
#: Markdown that may embed a chart.
PAGES = ("README.md", "docs/**/*.md", "documentation/*.md")

WIDTH = 720
PAD = 24
LEFT = 216  # Where every bar starts.
SPAN = 318  # The longest bar.
THEMES = {
    "light": {"surface": "#ffffff", "border": "#d1d9e0", "ink": "#1f2328", "muted": "#59636e", "context": "#7d8590",
              "accent": "#00796b"},
    "dark": {"surface": "#0d1117", "border": "#30363d", "ink": "#f0f6fc", "muted": "#9198a1", "context": "#6e7681",
             "accent": "#2bb8a3"},
}
#: WCAG asks 4.5:1 for text and 3:1 for the marks of a chart; the marks are held to 3.5:1.
MINIMUM_CONTRAST = {"ink": 4.5, "muted": 4.5, "context": 3.5, "accent": 3.5}

LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
DURATION = re.compile(r"(?:(\d+)m ?)?(\d+)s\b")
ARROW = "\N{RIGHTWARDS ARROW}"
BLOCK = re.compile(r"<!-- chart:([\w-]+) -->\n.*?<!-- /chart -->", re.S)


def contrast(first: str, second: str) -> float:
    def luminance(color: str) -> float:
        channels = [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    light, dark = sorted((luminance(first), luminance(second)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


def tables(page: str) -> list[list[list[str]]]:
    """Return the plain-text rows of every Markdown table in `page`, without the separator rows."""
    found, previous = [], ""
    for line in (ROOT / page).read_text(encoding="utf-8").splitlines():
        if line.startswith("|"):
            if not previous.startswith("|"):
                found.append([])
            plain = re.sub("[`*]", "", LINK.sub(r"\1", line))
            cells = [cell.strip() for cell in plain.strip("|").split("|")]
            if not all(re.fullmatch(r":?-+:?", cell) for cell in cells):
                found[-1].append(cells)
        previous = line
    return found


def table(page: str, header: str) -> list[list[str]]:
    """Return the body of the one table whose first column is headed `header`."""
    found = [body for head, *body in tables(page) if head[0] == header]
    if len(found) != 1:
        raise ValueError(f"{page}: expected one table headed {header!r}, found {len(found)}")
    return found[0]


def row(page: str, start: str) -> list[str]:
    """Return the one table row whose first cell starts with `start`."""
    found = [cells for body in tables(page) for cells in body if cells[0].startswith(start)]
    if len(found) != 1:
        raise ValueError(f"{page}: expected one table row starting {start!r}, found {len(found)}")
    return found[0]


def number(cell: str) -> float:
    match = NUMBER.search(cell)
    if match is None:
        raise ValueError(f"expected a number in {cell!r}")
    return float(match[0].replace(",", ""))


def durations(cell: str) -> list[int]:
    """Return every duration written in `cell`, such as "15m 10s" or "38s", in seconds."""
    found = [int(minutes or 0) * 60 + int(seconds) for minutes, seconds in DURATION.findall(cell)]
    if not found:
        raise ValueError(f"expected a duration in {cell!r}")
    return found


def clock(seconds: float) -> str:
    minutes, rest = divmod(round(seconds), 60)
    return f"{minutes}m {rest:02d}s" if minutes else f"{rest}s"


def seconds(value: float) -> str:
    return f"{value:,g} s"


def percent(value: float) -> str:
    return f"{value:.0f}%"


def bars(theme: str, title: str, subtitle: str, groups, show, saved: bool = True, notes=()) -> tuple[str, str]:
    """
    Draw one group of labelled bars per entry and return the SVG and its alt text.

    `groups` holds (name, detail, bars) and each bar is (label, value). A group's first bar is the comparison, drawn
    in gray; the others are the result. `saved` adds each result's reduction from the first bar. `notes` are the lines
    under the chart that a reader needs before comparing the bars.
    """
    colors = THEMES[theme]
    for name, minimum in MINIMUM_CONTRAST.items():
        if contrast(colors[name], colors["surface"]) < minimum:
            raise ValueError(f"{theme} {name} has less than {minimum}:1 contrast")
    parts = []

    def text(x, y, value, size=14, weight=400, color="ink", anchor="start"):
        # Fonts differ between readers, so allow for a wide one: about 0.6 em a character, a little more in bold.
        if len(value) * size * (0.6 if weight > 400 else 0.55) > WIDTH - 2 * PAD:
            raise ValueError(f"too long to fit the chart: {value!r}")
        parts.append(f'<text x="{x:g}" y="{y:g}" font-size="{size}" font-weight="{weight}" fill="{colors[color]}" '
                     f'text-anchor="{anchor}">{escape(value)}</text>')

    text(PAD, 38, title, size=19, weight=600)
    text(PAD, 61, subtitle, color="muted")
    if saved:
        text(WIDTH - PAD, 61, "Saved", color="muted", anchor="end")
    scale = SPAN / max(value for _, _, entries in groups for _, value in entries)
    y = 84
    data = []
    for name, detail, entries in groups:
        if name:
            y += 14
            text(PAD, y, name, weight=600)
            text(WIDTH - PAD, y, detail, size=13, color="muted", anchor="end")
            y += 12
        spoken = []
        for index, (label, value) in enumerate(entries):
            length = value * scale
            radius = min(4, length)
            text(PAD, y + 13, label, color="muted")
            # Square at the baseline, rounded at the value.
            parts.append(f'<path d="M{LEFT} {y:g}h{length - radius:.1f}a{radius:.1f} {radius:.1f} 0 0 1 {radius:.1f} '
                         f'{radius:.1f}v{16 - 2 * radius:.1f}a{radius:.1f} {radius:.1f} 0 0 1 -{radius:.1f} '
                         f'{radius:.1f}h-{length - radius:.1f}z" fill="{colors["accent" if index else "context"]}"/>')
            text(LEFT + length + 8, y + 13, show(value), weight=600)
            if saved and index:
                reduction = 100 * (1 - value / entries[0][1])
                text(WIDTH - PAD, y + 13, f"\N{MINUS SIGN}{reduction:.0f}%", weight=600, anchor="end")
            spoken.append(f"{label} {show(value)}")
            y += 24
        y += 16
        described = f"{name} ({detail})" if name and detail else name
        data.append(f"{described}: {', '.join(spoken)}" if name else ", ".join(spoken))
    for note in notes:
        text(PAD, y + 6, note, size=13, color="muted")
        y += 19
    height = y + 8
    alt = ". ".join(part.rstrip(".") for part in (title, subtitle, "; ".join(data), *notes)) + "."
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{height:g}" viewBox="0 0 {WIDTH} {height:g}" '
        f'role="img" aria-label="{escape(alt, quote=True)}" '
        'font-family="system-ui, -apple-system, &quot;Segoe UI&quot;, Helvetica, Arial, sans-serif">\n'
        f'<rect x="0.5" y="0.5" width="{WIDTH - 1}" height="{height - 1:g}" rx="10" fill="{colors["surface"]}" '
        f'stroke="{colors["border"]}"/>\n' + "\n".join(parts) + "\n</svg>\n"
    ), alt


def unchanged_nights(theme):
    groups, full, unchanged = [], [], []
    page = "documentation/adoption-case-studies.md"
    for dates, green, _, cost in table(page, "Full checkpoint / unchanged night"):
        before, after = durations(green)
        full.append(before)
        unchanged.append(after)
        groups.append((dates.replace(" / ", " and "), f"estimated cost {cost.replace(ARROW, 'to')}",
                       [("Full checkpoint", before), ("Unchanged night", after)]))
    return bars(
        theme,
        f"Nothing changed: green in {min(unchanged)}\N{EN DASH}{max(unchanged)} s, "
        f"not {min(full) // 60}\N{EN DASH}{max(full) // 60} min",
        "Time to the required check, two runs of the same commit in each pair",
        groups,
        clock,
    )


def rust_ci(theme):
    groups = []
    for fork, size, full, cache, docs, source in table("docs/rust-test-selection.md", "Fork"):
        entries = [("Every job and test", number(full)), ("Documentation edit", number(docs))]
        if NUMBER.search(source):
            entries.insert(1, ("One source file", number(source)))
        groups.append((f"{fork}, {size}", f"full run: {cache[0].lower()}{cache[1:]}", entries))
    return bars(
        theme,
        "Rust: CI time follows the size of the change",
        "Runner-seconds per run, same workflow in each fork",
        groups,
        seconds,
        notes=("Source-file runs restored a warm Rust cache, so caching explains part of their saving.",),
    )


def python_selection(theme):
    return bars(
        theme,
        "Python: run the tests the change can reach",
        "Runner-seconds for two runs of the same commit",
        [(change, repository, [("Every test", number(full)), ("Affected tests", number(selected))])
         for repository, change, full, selected, *_ in table("docs/benchmarks/2026-10-22.md", "Repository")],
        seconds,
    )


def lane_reuse(theme):
    page = "docs/case-studies.md"
    pairs = (
        ("dry-lint, push to main", "before and after adoption",
         ("PR #258 post-merge push", "Checks run again"), ("PR #259 post-merge push", "Passing PR reused")),
        ("CI-esta PR #423, next push", "same pull request",
         ("PR #423 full run", "First run"), ("PR #423 reused push", "Passing lanes reused")),
        ("CI-esta PR #432, after the merge", "pull request, then main",
         ("PR #432 full run", "Pull request"), ("PR #432 post-merge", "Passing PR reused")),
    )
    return bars(
        theme,
        "A check that already passed does not run again",
        "Time to the validation gate",
        [(name, detail, [(label, durations(row(page, start)[2])[0]) for start, label in entries])
         for name, detail, *entries in pairs],
        clock,
    )


def bun_selection(theme):
    page = "documentation/adoption-case-studies.md"
    _, before, after = row(page, "Unit and CI-script files executed per run")
    all_files, selected = (sum(map(int, re.findall(r"\d+", cell))) for cell in (before, after))
    entries = [(f"Before, {all_files} files", 100), (f"Files run, {selected}", 100 * selected / all_files)]
    for start, label, read in (
        ("Sum of job durations", "Runner time", number),
        ("Estimated cost", "Estimated cost", number),
        ("Time to the required check", "Time to green", lambda cell: durations(cell)[0]),
    ):
        _, before, after = row(page, start)
        entries.append((label, 100 * read(after) / read(before)))
    return bars(
        theme,
        f"Bun: {100 - entries[1][1]:.0f}% fewer test files, {100 - entries[-1][1]:.0f}% less waiting",
        f"Percent of the run with all {all_files} files, mean of two runs each on one commit",
        [("", "", entries)],
        percent,
        saved=False,
    )


def run_clocks(theme):
    page = "docs/benchmarks/2026-10-22.md"
    return bars(
        theme,
        "One CI run has several durations",
        "Seconds, one pytest-selective validation run",
        [("", "", [(label, number(row(page, start)[1])) for start, label in (
            ("All executed validation jobs", "All jobs, added up"),
            ("Required jobs complete", "Time to green"),
            ("Longest job", "Longest job"),
            ("Separate observer job", "CI-esta's report job"),
        )])],
        seconds,
        saved=False,
    )


DRAWINGS = {
    "unchanged-nights": unchanged_nights,
    "python-selection": python_selection,
    "rust-ci": rust_ci,
    "bun-selection": bun_selection,
    "lane-reuse": lane_reuse,
    "run-clocks": run_clocks,
}


def embed(name: str, page: str, drawn: dict) -> str:
    """Return the generated block for chart `name` in `page`. README.md needs absolute URLs, for PyPI."""
    def source(theme):
        path = f"{CHARTS}/{name}-{theme}.svg"
        if page == "README.md":
            return f"{RAW}{path}?v={sha256(drawn[name, theme][0].encode()).hexdigest()[:12]}"
        return posixpath.relpath(path, posixpath.dirname(page) or ".")

    return (f"<!-- chart:{name} -->\n"
            f'<picture><source media="(prefers-color-scheme: dark)" srcset="{source("dark")}">'
            f'<img alt="{escape(drawn[name, "light"][1], quote=True)}" src="{source("light")}" width="{WIDTH}"></picture>\n'
            "<!-- /chart -->")


def generated_files() -> dict[str, str]:
    """Return the expected text of every chart and of every page that embeds one."""
    drawn = {(name, theme): draw(theme) for name, draw in DRAWINGS.items() for theme in THEMES}
    expected = {f"{CHARTS}/{name}-{theme}.svg": svg for (name, theme), (svg, _) in drawn.items()}
    embedded = set()
    for pattern in PAGES:
        for path in sorted(ROOT.glob(pattern)):
            page = path.relative_to(ROOT).as_posix()
            text = path.read_text(encoding="utf-8")
            if "assets/charts/" not in text and "<!-- chart:" not in text:
                continue
            if "assets/charts/" in BLOCK.sub("", text):
                raise ValueError(f"{page}: embed charts between <!-- chart:NAME --> and <!-- /chart -->")
            unknown = set(BLOCK.findall(text)) - DRAWINGS.keys()
            if unknown:
                raise ValueError(f"{page}: unknown chart {', '.join(sorted(unknown))}")
            embedded.update(BLOCK.findall(text))
            expected[page] = BLOCK.sub(lambda m: embed(m[1], page, drawn), text)
    if unused := DRAWINGS.keys() - embedded:
        raise ValueError(f"No page shows {', '.join(sorted(unused))}")
    return expected


def stale() -> list[str]:
    """Return the generated files that do not match the tables, including charts that no longer exist."""
    expected = generated_files()
    outdated = [name for name, content in expected.items()
                if not (ROOT / name).is_file() or (ROOT / name).read_text(encoding="utf-8") != content]
    left_over = [path.relative_to(ROOT).as_posix() for path in (ROOT / CHARTS).glob("*")]
    return outdated + [name for name in sorted(left_over) if name not in expected]


def main():
    outdated = stale()
    if "--check" in sys.argv[1:]:
        if outdated:
            sys.exit("Run python documentation/charts.py to update: " + ", ".join(outdated))
        print("Charts match their tables")
        return
    expected = generated_files()
    for name in outdated:
        if name in expected:
            (ROOT / name).parent.mkdir(parents=True, exist_ok=True)
            (ROOT / name).write_text(expected[name], encoding="utf-8", newline="\n")
            print(f"wrote {name}")
        else:
            print(f"delete {name}: nothing draws it")


if __name__ == "__main__":
    main()
