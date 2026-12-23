from datetime import datetime, timezone

import pytest

from ci_esta.ci_observability.report import build_unavailable_report, render_markdown
from ci_esta.ci_observability.work_selection import WorkDecisionV1, WorkExecutionV1, WorkSelectionV1


def report_with_work(*decisions):
    report = build_unavailable_report(repository="example/bun", run_id=123, run_attempt=1,
        head_sha="a" * 40, pull_request_number=5, observed_at=datetime.now(timezone.utc), error="API unavailable")
    plan = WorkSelectionV1(provider="Bun", run_id=123, run_attempt=1, head_sha="a" * 40,
                          input_identity="tree abc", decisions=list(decisions))
    return report.model_copy(update={"work_selection": plan})


def work(name="Bun tests", *, files=None, status="incomplete", mode="scoped"):
    return WorkDecisionV1(name=name, decision="run", reason="Affected source",
        execution=WorkExecutionV1(mode=mode, status=status, total_files=10,
                                 executed_files=files, tested_sha="a" * 40, runtime="Bun 1.4.2"))


def board(*decisions):
    return render_markdown(report_with_work(*decisions)).split("<details>", 1)[0]


@pytest.mark.parametrize("status", ["passed", "failed", "incomplete"])
def test_native_work_states_what_ran_without_claiming_a_passing_run(status):
    page = board(work(files=["a.test.ts", "b.test.ts"], status=status))
    assert "<b>Bun tests</b> · <b>selected</b>, 2 of 10 files ran: Affected source" in page
    assert "Passed" not in page


def test_unknown_execution_does_not_invent_file_counts():
    assert "files" not in board(work()).split("<table>")[1]


def test_multiple_work_inventories_are_not_summed():
    page = board(work("first", files=["shared.test.ts"]), work("second", files=["shared.test.ts"]))
    assert page.count("1 of 10 files ran") == 2
    assert "2 of" not in page


def test_reused_work_rests_on_its_receipt_and_claims_no_new_execution():
    item = WorkDecisionV1(name="Bun tests", decision="reused", reason="Matching receipt", receipt="proof")
    sticky = render_markdown(report_with_work(item))
    assert "<b>rested</b> on a matching receipt: Matching receipt" in sticky
    assert "files ran" not in sticky
    assert "1 / 1 work units</strong> reused" in sticky.split("What else avoided work?")[1]
    assert "receipt `proof`" in sticky


def test_work_that_no_change_needs_is_told_apart_from_reused_work():
    item = WorkDecisionV1(name="Bun tests", decision="unaffected", reason="Evidence",
        execution=WorkExecutionV1(mode="none", status="not_run", total_files=10, executed_files=[],
                                 tested_sha="a" * 40, runtime="Bun 1.4.2"))
    page = board(item)
    assert "<b>not needed</b>, 0 of 10 files ran" in page
    assert "rested" not in page


@pytest.mark.parametrize(("outcome", "status", "says"), [
    ("passed", "passed", "the 2 previously failing files now pass"),
    ("stopped", "incomplete", "remaining tests were skipped for a fast answer. This run is not a pass"),
    ("failed", "failed", "2 previously failing files ran first and still fail"),
])
def test_failed_first_outcome_leads_the_lane_section(outcome, status, says):
    from ci_esta.ci_observability.work_selection import render_work_selection

    execution = WorkExecutionV1(
        mode="scoped", status=status, total_files=10, executed_files=["a.test.ts", "b.test.ts"],
        tested_sha="a" * 40, runtime="Bun 1.4.2", previous_failures=["a.test.ts", "b.test.ts"],
        previous_failures_outcome=outcome)
    text = render_work_selection(WorkSelectionV1(
        provider="Bun", run_id=1, run_attempt=1, head_sha="a" * 40, input_identity="a" * 40, fallback=False,
        decisions=[WorkDecisionV1(name="Bun tests", decision="run", reason="selected", execution=execution)]))
    assert says in text and "`a.test.ts`" in text
    # Lanes without previous failures say nothing about them.
    plain = execution.model_copy(update={"previous_failures": [], "previous_failures_outcome": "none"})
    assert "Failed first" not in render_work_selection(WorkSelectionV1(
        provider="Bun", run_id=1, run_attempt=1, head_sha="a" * 40, input_identity="a" * 40, fallback=False,
        decisions=[WorkDecisionV1(name="Bun tests", decision="run", reason="selected", execution=plain)]))
