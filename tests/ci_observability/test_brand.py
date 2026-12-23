"""The figures in a fold's title."""

from __future__ import annotations

from ci_esta.ci_observability.brand import GREEN, Badge
from ci_esta.ci_observability.markdown import report_section


def test_summary_metrics_keep_labels_on_the_value_baseline() -> None:
    summary = report_section("Selection", [], [], metrics=[Badge("selected", "2 / 998 files", GREEN)])
    assert "<strong>2 / 998 files</strong> selected" in summary
    assert "<sub>" not in summary
