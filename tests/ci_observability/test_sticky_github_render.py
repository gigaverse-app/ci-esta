"""GFM escaping regressions observed in the live GitHub PR comment."""
import re

from ci_esta.ci_observability import brand, markdown


def test_markdown_cell_preserves_code_span_backslashes_and_escapes_raw_html() -> None:
    # Code spans inside GFM tables only escape `|`; `\\` would render doubled inside <code>.
    code_span = markdown.code(r"pool|pipe\`tick\end")
    rendered_code_cell = markdown.cell(code_span)
    assert rendered_code_cell == r"``pool\|pipe\`tick\end``"

    # Multi-span hostile input is not a single code span; raw HTML must be escaped.
    hostile_multi = "`a` <details open><summary>x</summary></details> `b`"
    rendered_multi = markdown.cell(hostile_multi)
    assert "<details open>" not in rendered_multi
    assert "&lt;details open&gt;" in rendered_multi

    # Plain text table cells escape HTML tags, entities, pipes, and newlines.
    plain = "bad|name\n</summary></details><details open><img src=x onerror=alert(1)> &lt;raw&gt;"
    rendered_plain = markdown.cell(plain)
    assert "\n" not in rendered_plain
    assert r"bad\|name" in rendered_plain
    assert "<details open>" not in rendered_plain
    assert "<img" not in rendered_plain
    assert "&lt;details open&gt;" in rendered_plain
    assert "&amp;lt;raw&amp;gt;" in rendered_plain


def test_markdown_report_section_and_html_code_collapse_newlines_in_summary() -> None:
    section = markdown.report_section(
        "Title\n\nSplit",
        ["Fact line 1\n\nFact line 2"],
        ["Body paragraph"],
        note="Note\r\n\r\nBreak",
    )
    summary = re.findall(r"<summary>(.*?)</summary>", section, re.DOTALL)[0]
    assert "Title  Split" in summary
    assert "Fact line 1  Fact line 2" in summary
    assert "Note    Break" in summary

    metrics_section = markdown.report_section(
        "Metrics\nTitle",
        [],
        ["Body"],
        metrics=[brand.Badge("label\n\nx", "val\n\ny", brand.BLUE)],
    )
    assert "Metrics Title" in metrics_section and "val  y" in metrics_section
    assert "\n" not in markdown.html_code("a\n\nb<c>&d")
    assert markdown.html_code("a\n\nb<c>&d") == "<code>a  b&lt;c&gt;&amp;d</code>"


def test_markdown_inline_escapes_gfm_strikethrough() -> None:
    assert markdown.inline("~~deleted~~ *em* <tag>") == r"\~\~deleted\~\~ \*em\* \<tag\>"


def test_literal_cell_cannot_become_a_code_span_or_emphasis() -> None:
    assert markdown.plain_cell("*release* | [tag]") == r"\*release\* \| \[tag\]"
    assert "&lt;img&gt;" in markdown.plain_cell(chr(96) + "<img>" + chr(96))
