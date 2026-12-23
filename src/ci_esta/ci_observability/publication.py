"""Small interim states for the report publisher. No ticking numbers in a static comment."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ci_esta.ci_observability import brand, markdown
from ci_esta.ci_observability.lane_decisions import LaneRecord
from ci_esta.ci_observability.models import StickyPhase, StickySnapshotV1

if TYPE_CHECKING:
    from ci_esta.ci_observability.prediction import Prediction
    from ci_esta.ci_observability.python_selection_models import SelectionSectionV1

_REASONS = {
    "contradicted_pr_evidence": "Later PR evidence ruled out reuse",
    "receipt_mismatch": "Inputs or check scope differed",
    "reuse_disabled": "Reuse disabled",
    "expired_candidates": "Earlier results expired",
    "no_lanes_selected": "No lanes selected",
    "missing_receipt": "Completion receipt missing",
    "job_not_successful": "Earlier job did not pass",
    "rerun_attempt": "Reruns require fresh checks",
}


def render_update(repository: str, snapshot: StickySnapshotV1, marker: str, *,
                  record: LaneRecord | None = None, selection: SelectionSectionV1 | None = None,
                  prediction: Prediction | None = None, exceeded: bool = False,
                  cancelled: bool = False) -> str:
    url = f"https://github.com/{repository}/actions/runs/{snapshot.run_id}"
    title = "CI cancelled" if cancelled else "CI in progress"
    lines = [f"### {brand.mark()} {title}", ""]
    if not cancelled:
        if prediction is not None and prediction.available:
            if exceeded:
                lines += [f"{prediction.summary_text(exceeded=True)}.", ""]
            else:
                lines += [prediction.summary_text(), f"<sub>{prediction.basis_text()}</sub>", ""]
        else:
            lines += ["No prediction yet.", ""]
        if snapshot.phase == StickyPhase.START:
            lines.append("Waiting for the validation plan.")
        else:
            lines += ["**Validation plan**", ""]
            if selection:
                plan = selection.explanation
                lines += [f"Selected **{plan.selected:,} of {plan.total:,} test files**.", ""]
            if record and record.lanes:
                lines += ["A lane groups checks that can use an earlier pass on matching inputs.", "",
                          "| Lane | Reuse decision |", "|:--|:--|"]
                for lane in record.lanes[:50]:
                    if lane.source:
                        text = f"[Matching inputs passed earlier]({lane.source.job_url})"
                    else:
                        reason = lane.reason_code or "no_matching_proof"
                        text = "No reuse · " + _REASONS.get(reason, markdown.plain_cell(reason.replace("_", " ")))
                    lines.append(f"| {markdown.plain_cell(lane.job_name)} | {text} |")
                if len(record.lanes) > 50:
                    lines += ["", "More decisions in the run artifacts."]
            else:
                lines.append("No verified lane decisions are available yet.")
    return "\n".join([*lines, "", f"[Run {snapshot.run_id}]({url}) · attempt {snapshot.run_attempt}",
                      "", *snapshot.markers(), marker, ""])
