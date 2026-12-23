"""
Escaping for text the sticky did not write: job names, gate names, repository paths.

Everything here targets GitHub-flavored Markdown as GitHub renders PR comments. Repository paths
are chosen by whoever opens the PR, so none of them may end a code span, split a table cell,
or add markup.
"""

from __future__ import annotations

import re
from html import escape
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ci_esta.ci_observability.brand import Badge

LONGEST_BACKTICK_RUN = re.compile(r"`+")


def _is_code_span(value: str) -> bool:
    """True when `value` is a single backtick-fenced code span such as `code(...)` returns."""
    if not value.startswith("`") or not value.endswith("`"):
        return False
    fence_len = len(value) - len(value.lstrip("`"))
    if fence_len != len(value) - len(value.rstrip("`")) or len(value) < 2 * fence_len:
        return False
    inner = value[fence_len:-fence_len]
    return all(len(run) != fence_len for run in LONGEST_BACKTICK_RUN.findall(inner))


def _summary_text(value: str) -> str:
    """Single-line HTML-escaped text safe inside <summary> without ending the HTML block."""
    return escape(value.replace("\r", " ").replace("\n", " "))


def cell(value: str) -> str:
    """Text inside a GFM table cell: preserve code spans, block cell splits and raw HTML tags."""
    single_line = value.replace("\r", " ").replace("\n", " ")
    if _is_code_span(single_line):
        # cmark-gfm unescapes `\|` inside table-cell code spans, while `\\` stays literal.
        return single_line.replace("|", "\\|")
    return (
        single_line.replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def inline(value: str) -> str:
    """Plain text with every Markdown and HTML metacharacter taken literally."""
    escaped = value.replace("\\", "\\\\").replace("\n", " ").replace("\r", " ")
    for character in ("`", "*", "_", "~", "[", "]", "<", ">"):
        escaped = escaped.replace(character, f"\\{character}")
    return escaped


def literal(value: str) -> str:
    """
    Text anywhere on the board, inside HTML or Markdown: every mark becomes a character reference.

    A reference still mentions people and links bare URLs, so a zero-width space breaks those too.
    """
    value = re.sub(r"(?<=:)(?=//)|(?<=@)|(?<=#)(?=\d)|(?<=www)(?=\.)", "\u200b", " ".join(value.split()))
    return re.sub(r"[^\w\s.,\u0080-\uffff-]|_", lambda match: f"&#{ord(match[0])};", value)


def plain_cell(value: str) -> str:
    """Literal text in tables where Markdown formatting is never intended."""
    return inline(escape(value, quote=False)).replace("|", r"\|")


def code(value: str) -> str:
    """
    A code span that shows `value` verbatim, whatever backticks it contains.

    The fence is one backtick longer than the longest run inside, padded with spaces so a leading
    or trailing backtick cannot merge into it. Code spans take no other escaping; a table cell
    still needs `cell` around the result, because GFM splits cells before it parses code.
    """
    value = value.replace("\n", " ").replace("\r", " ")
    fence = "`" * (max((len(run) for run in LONGEST_BACKTICK_RUN.findall(value)), default=0) + 1)
    padding = " " if value.startswith("`") or value.endswith("`") else ""
    return f"{fence}{padding}{value}{padding}{fence}"


def code_list(values: list[str], limit: int) -> str:
    """Bound a list of escaped code spans and count the omitted entries."""
    listed = ", ".join(code(value) for value in values[:limit])
    remaining = len(values) - limit
    return f"{listed} and {remaining:,} more" if remaining > 0 else listed


def html_code(value: str) -> str:
    """Inline code inside an HTML block such as <summary>, where GitHub renders no Markdown."""
    return f"<code>{_summary_text(value)}</code>"


def report_section(title: str, facts: list[str], body: list[str], *, note: str = "",
                   metrics: list[Badge] | None = None) -> str:
    """Keep titles and key figures visible while diagnostics stay closed.

    GitHub strips custom CSS and does not parse Markdown inside summary. Explicit
    HTML line breaks and emphasis preserve the approved hierarchy in real comments.
    Facts are escaped plain text; only the diagnostic body accepts Markdown.
    """
    summary = [f"<summary><strong>{_summary_text(title)}</strong><br>"]
    if metrics is not None:
        # Inline HTML survives GitHub's sanitizer and wraps naturally on narrow
        # screens. Keep labels on the values' baseline; subscript lowers them.
        summary.append("&emsp;" + " · ".join(
            f"<strong>{_summary_text(item.value)}</strong> {_summary_text(item.label)}" for item in metrics))
    else:
        summary += ["<br>\n".join(f"&emsp;<strong>{_summary_text(fact)}</strong>" for fact in facts)]
    if note:
        summary.append(f"<br>\n&emsp;<sub>{_summary_text(note)}</sub>")
    return "\n".join(["<details>", *summary, "</summary>", "", *body, "", "</details>", ""])
