"""The sticky's visible page: what a reader is told while CI runs, when it passes and when it fails."""

import html
import re
from datetime import timedelta
from pathlib import Path

import pytest
from pytest_selective.ci import LanePlan

from ci_esta.ci_observability.critical_path import analyze
from ci_esta.ci_observability.github import SNAPSHOT_PATTERN
from ci_esta.ci_observability.lane_decisions import LANES_EXTENSION
from ci_esta.ci_observability.models import (
    ActionsJobGateSelectorV1,
    CiObservabilityReportV1,
    GitHubRunV1,
    LaneSelectionSectionV1,
    ObservedGateV1,
    StickySnapshotV1,
)
from ci_esta.ci_observability.prediction import PREDICTION_EXTENSION, Prediction
from ci_esta.ci_observability.report import COMMENT_CHARACTERS, STICKY_MARKER, build_report, render_markdown
from ci_esta.ci_observability.work_selection import WorkDecisionV1, WorkSelectionV1
from ci_esta.measurements import ReusedLane, ReuseMeasurement, ShardPoolMeasurement
from tests.ci_observability.board_pages import HEAD, SOURCE, START, job, lane

GATE = "Required gate"


def page(jobs, *, gates=(GATE,), needs=None, lanes=None, prediction=None, now=600, measurements=(), attempt=1, publisher=None,
         phase=None, concluded=None, errors=(), lane_selection=None, work_selection=None):
    run = GitHubRunV1(id=431, run_attempt=attempt, head_sha=HEAD, name="CI", status="completed", created_at=START,
                      run_started_at=START)
    extensions = {} if publisher is None else {"ci-esta.publisher-job-id": publisher}
    if concluded is not None:
        extensions["ci-esta.run-conclusion"] = concluded
    if lanes is not None:
        extensions[LANES_EXTENSION] = {
            "schema": "ci-esta/lanes/v1", "repository": "org/repo", "run_id": 431, "run_attempt": attempt,
            "head_sha": HEAD, "planner_job": "Plan", "lanes": lanes}
    if prediction is not None:
        extensions[PREDICTION_EXTENSION] = prediction
    report = build_report(
        repository="org/repo", pull_request_number=1, run=run, latest_jobs=jobs, billing_jobs=jobs, commit_statuses=[],
        gate_selectors=[ActionsJobGateSelectorV1(kind="actions_job", job_name=name) for name in gates],
        observed_at=START + timedelta(seconds=now), extensions=extensions)
    path = analyze(START, jobs, needs, list(gates)) if needs else None
    updates = {"critical_path": path, "measurements": list(measurements), "measurement_errors": list(errors)}
    if lane_selection is not None:
        updates["lane_selection"] = lane_selection
    if work_selection is not None:
        updates["work_selection"] = work_selection
    return render_markdown(report.model_copy(update=updates), phase=phase)


def visible(sticky):
    """What a reader sees before opening anything, without the drawings."""
    return re.sub(r"<img [^>]*>|&nbsp;", "", sticky.split("<details>")[0].split("<!--")[0])


def headline(sticky):
    return re.sub(r"<[^>]*>", "", next(line for line in sticky.splitlines() if line.startswith("<h3>"))).strip()


PLAN = job("Plan", 0, 20, 60)
TESTS = job("Tests", 60, 70, 170)
GATE_JOB = job(GATE, 170, 180, 194)
NEEDS = {"Plan": [], "Tests": ["Plan"], GATE: ["Tests"]}
PASSED = [PLAN, TESTS, GATE_JOB]
PREDICTED = {"low_seconds": 60, "high_seconds": 180, "sample": 14}


def shards(*seconds, failed=()):
    return ShardPoolMeasurement(
        run_id=431, run_attempt=1, head_sha=HEAD, pool="tests:1", configured_shards=len(seconds), cpu_count=8,
        shards=[{"index": index, "start_seconds": 0, "end_seconds": value, "exit_code": int(index in failed)}
                for index, value in enumerate(seconds, 1)])


# ---- while CI runs


def test_a_passed_required_check_is_not_a_pass_while_tests_still_run() -> None:
    """The comment once said "Required checks passed" when type checking had finished and pytest had not."""
    sticky = page([job("Type checking", 5, 10, 121), job("Run pytest pool 1", 60, 90)], gates=("Type checking",))
    assert headline(sticky) == "Required check passed at 2m 1s"
    assert "Run pytest pool 1 had not finished when this was written." in visible(sticky)
    assert "Passed" not in visible(sticky) and "-pass.svg" not in sticky.split("<details>")[0] and "running" not in visible(sticky)


def test_a_pool_that_started_after_the_required_check_is_named_as_unfinished_and_the_publisher_is_not() -> None:
    """The required check may be one the tests wait for. This page may be the last one anybody writes."""
    late = [job("Run pytest pool 1", 194, 200), job("Lint", 194), job("Docs", 194), job("Report", 194, 200, job_id=77)]
    text = visible(page([*PASSED, *late], publisher=77))
    assert "Required check passed at 3m 14s" in text
    assert "Run pytest pool 1 and 2 other jobs had not finished when this was written." in text


def test_the_folds_of_an_unfinished_run_say_that_their_totals_are_partial() -> None:
    open_, whole = page([*PASSED, job("Tail", 194, 200)]), page(PASSED)
    assert "Checks: 3 jobs ran, 1 had not finished" in open_ and "of runner time when this was written," in open_
    assert "not finished" not in whole and "when this was written" not in whole


def test_a_stale_job_list_after_the_end_is_said_to_be_stale_and_nothing_turns_green() -> None:
    sticky = page([*PASSED, job("Tail", 194, 200)], concluded="success")
    assert headline(sticky) == "Required check passed at 3m 14s"
    assert ("CI ended (success), but GitHub had not reported how Tail ended when this was written.") in visible(sticky)
    assert "-pass.svg" not in sticky.split("<details>")[0]
    unknown = page([PLAN, job(GATE, 170, 180)], concluded="success")
    assert headline(unknown) == "CI finished, but no required check proves a pass"
    assert f"had not reported how {GATE} ended" in visible(unknown) and "was not told" not in visible(unknown)


@pytest.mark.parametrize(("jobs", "publisher"), [
    ([job("Plan", 0, 20, 60), job(GATE, 170, 180)], None), ([job("Plan", 0, 20, 60), job("Report", 60, 70, job_id=77)], 77), ([], None)])
def test_a_report_written_before_the_required_check_ended_never_says_running(jobs, publisher) -> None:
    sticky = page(jobs, publisher=publisher, prediction=PREDICTED)
    assert headline(sticky) == "CI had not finished"
    assert "running" not in visible(sticky) and "usually" not in visible(sticky)


@pytest.mark.parametrize(("ending", "says"), [("success", "Passed in 3m 14s"), ("failure", "First job failed at 3m 14s")])
def test_a_report_posted_from_inside_the_run_is_a_finished_page(ending, says) -> None:
    """The job that posts the comment is always unfinished: the action records which one it is."""
    sticky = page([PLAN, TESTS, job(GATE, 170, 180, 194, conclusion=ending), job("Report", 194, 200, job_id=77)], now=230,
                  publisher=77)
    assert headline(sticky) == says
    assert "<summary>Checks: 3 jobs ran" in sticky


def test_the_start_page_holds_the_usual_time_and_nothing_that_goes_stale() -> None:
    sticky = page([job("Plan", 0, 20)], prediction=PREDICTED, now=47, phase="start")
    assert headline(sticky) == "CI is running. It usually takes 1 to 3 minutes."
    assert "Based on the last 14 passing PR runs, up to the required check." in sticky
    assert "still being decided" in sticky
    assert "<details>" not in sticky and "<table>" not in sticky
    assert not re.search(r"\b(47|27)s\b", sticky), "neither the time passed nor a job's time so far"


def test_a_running_page_does_not_change_as_time_passes() -> None:
    lanes = [lane("python", "Types", "receipt_mismatch")]
    pages = [visible(page([PLAN, job("Types", 60, started)], lanes=lanes, prediction=PREDICTED, now=now, phase="plan"))
             for started, now in ((None, 65), (70, 100), (70, 179))]
    assert len(set(pages)) == 1


def test_a_run_past_its_usual_time_says_so_without_a_duration() -> None:
    sticky = page([job("Plan", 0, 20)], prediction=PREDICTED, now=181, phase="plan")
    assert headline(sticky) == "CI is taking longer than usual"
    assert "3 minutes" not in sticky
    assert "Based on the last 14 passing PR runs, up to the required check." in sticky


def test_no_prediction_gives_its_reason() -> None:
    sticky = page([job("Plan", 0, 20)], prediction={"sample": 3, "reason": "only 3 finished runs"}, phase="start")
    assert headline(sticky) == "CI is running"
    assert "No prediction yet (only 3 finished runs)." in html.unescape(sticky)


@pytest.mark.parametrize(("low", "high", "says"), [
    (60, 180, "Slower than usual."), (60, 210, "The usual time."), (210, 240, "Faster than usual.")])
def test_a_pass_is_compared_with_the_usual_range(low, high, says) -> None:
    sticky = page(PASSED, needs=NEEDS, prediction={"low_seconds": low, "high_seconds": high, "sample": 20})
    usual = Prediction(low_seconds=low, high_seconds=high, sample=20).range_text()
    assert f"<b>{says}</b> At least 8 in 10 of the last 20 passing PR runs took {usual} to the required check." in sticky
    assert "/usual.svg" in sticky


def test_the_plan_says_of_each_lane_what_was_decided_and_why() -> None:
    sticky = visible(page([
        PLAN, job("Migrations", 60, conclusion="skipped"), job("Types", 60, 70), job("ci-code", 60, conclusion="skipped"),
    ], lanes=[lane("migrations", "Migrations"), lane("python", "Types", "receipt_mismatch"),
              lane("ci", "ci-code / validate / Check", "no_pr_runs"), lane("late", "Not listed yet", "no_pr_runs")],
        phase="plan"))
    assert "<b>Lanes: 1 can rest, 1 skipped of 4.</b>" in sticky
    assert ("<b>Migrations</b> · rests: matching inputs "
            '<a href="https://github.com/org/repo/actions/runs/7/job/8">passed earlier</a>, and took 1m 50s') in sticky
    assert "<b>Types</b> · not reused: its inputs or check scope differed from the last pass" in sticky
    # GitHub lists a skipped reusable workflow by its caller only.
    assert "<b>ci-code &#47; validate &#47; Check</b> · not run (skipped)" in sticky
    assert "It could not rest either" not in sticky
    # A job GitHub does not list yet is not promised to run.
    assert "<b>Not listed yet</b> · cannot rest:" in sticky


# ---- when CI passed


def test_a_pass_shows_its_time_the_usual_time_and_the_jobs_that_set_it() -> None:
    sticky = page([*PASSED, job("Lint", 60, 65, 80)], needs={**NEEDS, "Lint": []}, prediction=PREDICTED)
    assert headline(sticky) == "Passed in 3m 14s"
    text = visible(sticky)
    assert "<b>What set the finish time.</b> Each job waited for the one above. 1 other job ran alongside." in text
    assert "<b>Tests</b> · <b>1m 40s</b>, waited 10s" in text
    assert "Lint" not in text


def test_waiting_is_stated_as_time_spent_and_never_as_a_saving() -> None:
    text = visible(page([job("Plan", 0, 40, 60), TESTS, GATE_JOB], needs=NEEDS))
    assert "<b>1m</b> of the 3m 14s was spent in the runner queue" in text
    assert not re.search(r"sav(e|ing)|faster", text)


def test_a_long_shard_is_reported_as_shard_headroom_only_when_every_shard_is_known() -> None:
    uneven = shards(60, 20, 20, 20)
    assert "one of 4 test shards ran 3.0× as long as the typical one (30s of shard headroom)" in page(PASSED, measurements=[uneven])
    partial = uneven.model_copy(update={"configured_shards": 5})
    assert "headroom" not in visible(page(PASSED, measurements=[partial]))


def test_a_rested_lane_states_its_earlier_pass_and_draws_no_bar_on_this_runs_clock() -> None:
    sticky = page([*PASSED, job("Migrations", 60, conclusion="skipped")], lanes=[lane("migrations", "Migrations")])
    row = next(row for row in sticky.split("</tr>") if "<b>Migrations</b>" in row)
    assert "<b>rested</b>: matching inputs" in row and "took 1m 50s of runner time then" in row
    assert row.count("<img") == 1, "only the moon"
    assert "identical" not in sticky and "code changed" not in sticky


def test_a_lane_that_ran_shows_its_time_and_the_recorded_reason() -> None:
    text = visible(page([*PASSED, job("Types", 60, 70, 124)], lanes=[lane("python", "Types", "receipt_mismatch")]))
    assert "<b>Lanes: 0 of 1 rested.</b>" in text
    assert "<b>Types</b> · <b>54s</b>, ran: its inputs or check scope differed from the last pass" in text


def test_a_skipped_lane_that_could_not_rest_gets_no_invented_cause() -> None:
    sticky = page([*PASSED, job("Types", 60, conclusion="skipped")], lanes=[lane("python", "Types", "no_pr_runs")])
    text = visible(sticky)
    assert "<b>Lanes: 0 rested, 1 skipped of 1.</b>" in text
    assert "<b>Types</b> · <b>not run</b> (skipped)" in text
    assert "not affected by this change" not in text
    assert "It could not rest either" not in text
    assert {"reused: 0 / 1 lane", "skipped: 1 / 1 lane"} <= set(badges(sticky))


def test_an_unknown_reason_code_is_shown_and_not_translated() -> None:
    assert "reuse was refused: brand new code" in page(
        [*PASSED, job("Types", 60, 70, 80)], lanes=[lane("python", "Types", "brand_new_code")])


def test_permission_denied_renders_token_permission_reason_not_rate_limit() -> None:
    denied = visible(page([*PASSED, job("Types", 60, 70, 80)], lanes=[lane("python", "Types", "permission_denied")]))
    assert "the workflow token lacked permission to search for an earlier pass" in denied
    assert "rate limit" not in denied.lower()

    throttled = visible(page([*PASSED, job("Types", 60, 70, 80)], lanes=[lane("python", "Types", "rate_limited")]))
    assert "GitHub's rate limit stopped the search for an earlier pass" in throttled


def test_the_checks_fold_does_not_call_a_rested_lane_not_run() -> None:
    sticky = page([*PASSED, job("Migrations", 60, conclusion="skipped"), job("Docs", 60, conclusion="skipped")],
                  lanes=[lane("migrations", "Migrations")])
    assert "Checks: 3 jobs ran, 1 rested, 1 not run" in sticky
    assert "**Not run:** Docs." in sticky


def test_a_finished_run_without_a_recorded_prediction_does_not_promise_one() -> None:
    assert "prediction" not in visible(page(PASSED))


def test_a_run_without_a_lane_record_claims_nothing_about_lanes() -> None:
    assert "Lanes" not in visible(page(PASSED))
    assert "no lane was checked for an earlier pass" in visible(page(PASSED, lanes=[]))


def test_an_unreadable_lane_record_never_costs_the_report() -> None:
    assert headline(page(PASSED, lanes="nonsense")) == "Passed in 3m 14s"


@pytest.mark.parametrize("address", ["javascript:alert(1)", 'https://github.com/x" onclick="y', "https://example.com/run"])
def test_only_a_github_address_becomes_a_link(address) -> None:
    source = {**SOURCE, "job_url": address}
    sticky = page([*PASSED, job("Migrations", 60, conclusion="skipped")], lanes=[lane("m", "Migrations", source=source)])
    assert address not in sticky and "matching inputs passed earlier" in sticky


# ---- when CI failed


BROKEN = [PLAN, job("Tests", 60, 70, 202, "failure", step="Run the shards"), job(GATE, 202, 212, 220, "failure", step="Require")]


def test_a_failure_leads_with_the_first_failed_job_its_step_and_when_the_required_check_failed() -> None:
    sticky = page(BROKEN, needs=NEEDS, prediction=PREDICTED)
    assert headline(sticky) == "First job failed at 3m 22s"
    lead = sticky.split("<table>")[0]
    assert re.search(r'/actions/runs/431/job/\d+">Tests</a>, at step <code>Run the shards</code>\.', lead)
    assert "Required check failed 18s later." in lead
    # A failure is not compared with runs that passed.
    assert "usual" not in sticky.split("<!--")[0]


def test_a_failed_shard_is_named_and_compared_with_the_ones_that_passed() -> None:
    text = visible(page(BROKEN, needs=NEEDS, measurements=[shards(21, 24, 22, 115, failed={4})]))
    assert "failed shard 4 ran <b>1m 55s</b>, while the ones that passed took about 22s" in text
    assert "4 shards ran, shard 4 failed" in text


def test_a_later_failure_is_not_said_to_repeat_the_first() -> None:
    text = visible(page(BROKEN, needs=NEEDS))
    assert "failed at <code>Require</code>" in text
    assert "repeat" not in text


@pytest.mark.parametrize(("conclusion", "says"), [
    ("timed_out", "First job timed out at 3m 22s"), ("cancelled", "Required check was cancelled at 3m 22s")])
def test_a_check_that_ended_another_way_is_not_called_a_test_failure(conclusion, says) -> None:
    assert headline(page([PLAN, job(GATE, 60, 70, 202, conclusion)])) == says


def test_a_failed_job_without_a_length_is_still_the_first_failure() -> None:
    """GitHub times to the second: a job can fail in the second it started, or carry no end at all."""
    instant = page([PLAN, job("Setup", 60, 65, 65, "failure"), job("Tests", 60, 70, 202, "failure"), job(GATE, 202, 212, 220, "failure")])
    assert headline(instant) == "First job failed at 1m 5s" and ">Setup</a>." in instant.split("<table>")[0]
    untimed = job("Setup", 60, 65, 65, "failure").model_copy(update={"completed_at": None})
    sticky = page([PLAN, untimed], gates=("Setup",))
    assert headline(sticky) == "A job failed" and ">Setup</a>." in sticky.split("<table>")[0]


def test_one_cancelled_shard_does_not_cancel_a_run_that_goes_on() -> None:
    assert headline(page([PLAN, job("Shard 1", 60, 70, 90, "cancelled"), job("Shard 2", 60, 70)])) == "CI had not finished"


def test_a_lane_that_helped_set_the_finish_time_is_named_not_skipped_over() -> None:
    """The gate waited for the lane, which has its own row further down, and not for the job drawn above it."""
    lanes = [lane("quint", "Contract", "job_not_successful")]
    text = visible(page([PLAN, job("Contract", 60, 70, 170), GATE_JOB], lanes=lanes,
                        needs={"Plan": [], "Contract": ["Plan"], GATE: ["Contract"]}))
    assert "Each job waited for the one above" not in text
    assert "<b>What set the finish time.</b> The lane Contract, below, was part of it." in text


def test_a_skipped_job_at_the_head_of_the_chain_does_not_break_it() -> None:
    skipped = job("Admit", 0, conclusion="skipped")
    text = visible(page([skipped, job("Plan", 1, 20, 60), TESTS, GATE_JOB],
                        needs={"Admit": [], "Plan": ["Admit"], "Tests": ["Plan"], GATE: ["Tests"]}))
    assert "Each job waited for the one above." in text


def test_a_failure_that_withdrew_a_pass_is_not_said_to_have_had_the_same_inputs() -> None:
    """The resolver lets any later failure of the job withdraw its earlier pass, whatever the inputs were."""
    text = visible(page(PASSED, lanes=[lane("tests", "Tests", "contradicted_pr_evidence")]))
    assert "ran: it failed in a recent run of this pull request" in text


# ---- the page as GitHub markup


def test_every_strip_fits_its_row_and_lines_up_with_the_clock() -> None:
    sticky = page([*PASSED, job("Types", 60, 70, 124)], needs=NEEDS, prediction=PREDICTED,
                  lanes=[lane("python", "Types", "receipt_mismatch")])
    board = sticky[:sticky.index("<details>")]
    strips = [[float(width) for width in re.findall(r'width="([\d.]+)%" height', line)]
              for row in board.split("<tr>")[1:] for line in row.replace('<td width="100%">', "").split("<br>")]
    drawn = [widths for widths in strips if widths]
    assert len(drawn) >= 6
    for widths in drawn:
        assert sum(widths) < 100, "a wider strip wraps onto a second line"
    tracks = [widths for widths in drawn if len(widths) >= 4]
    assert all(sum(widths) == pytest.approx(99.4, abs=0.3) for widths in tracks)


def test_every_drawing_the_page_uses_exists() -> None:
    drawings = {path.stem for path in (Path(__file__).parents[2] / "docs/assets/board").glob("*.svg")}
    lanes = [lane("a", "A"), lane("b", "Types", "no_pr_runs"), lane("c", "C", "no_pr_runs")]
    long = [job("Plan", 0, 20, 20_000), job(GATE, 20_000, 20_010, 20_020)]
    pages = [page(PASSED, needs=NEEDS, prediction=PREDICTED), page(BROKEN, needs=NEEDS), page(long), page([PLAN], gates=()),
             page([PLAN, job("Types", 60, 70), job("A", 60, conclusion="skipped")], lanes=lanes, phase="plan"),
             *(page([job("Plan", 0, 1, seconds), job(GATE, seconds, seconds + 1, seconds + 2)])
               for seconds in range(30, 28_000, 700))]
    used = {name for sticky in pages for name in re.findall(r"/board/([\w-]+)\.svg", sticky)}
    assert used <= drawings
    assert {"sun-run", "sun-pass", "sun-fail", "sun-unknown", "clock-unknown", "i-rested", "i-next", "i-undecided", "min-420"} <= used


HOSTILE = "</td></table><script>x</script> @team ![x](https://evil.example/x) `*_[a](b)|#12 <!-- ci-observability-v1 -->"


def test_names_from_a_run_cannot_add_markup_mentions_or_a_second_marker() -> None:
    jobs = [job(HOSTILE, 0, 20, 100, "failure", step=HOSTILE), job(GATE, 100, 110, 120, "failure"),
            job(HOSTILE + "2", 0, conclusion="skipped")]
    sticky = page(jobs, lanes=[lane("x", HOSTILE + "2", "no_pr_runs"), lane(HOSTILE, HOSTILE)])
    board = sticky.split("<details>")[0]
    for markup in ("<script", "@team", "](", "https://evil", " #12", "|#12"):
        assert markup not in board
    assert sticky.splitlines().count(STICKY_MARKER) == 1
    assert board.count("<table>") == board.count("</table>") == 1


@pytest.mark.parametrize("matrix", [0, 40, 400])
def test_a_large_matrix_fits_in_one_comment_with_its_folds_and_markers_whole(matrix) -> None:
    legs = [job(f"tests ({index}, {'x' * 60})", 60, 70, 100 + index % 50, job_id=1000 + index) for index in range(matrix)]
    sticky = page([*PASSED, *legs], needs=NEEDS)
    assert len(sticky) <= COMMENT_CHARACTERS
    assert sticky.count("<details>") == sticky.count("</details>")
    assert [sticky.count(f"<summary>{name}") for name in ("Checks", "Test plan", "Runners")] == [1, 1, 1]
    assert sticky.splitlines()[-1] == STICKY_MARKER
    assert headline(sticky) == "Passed in 3m 14s"


def test_the_same_report_always_renders_the_same_page() -> None:
    assert page(PASSED, needs=NEEDS) == page(PASSED, needs=NEEDS)


# ---- unusual endings

GATE_FAILED = job(GATE, 170, 180, 194, conclusion="failure")
TYPES = [lane("python", "Types", "receipt_mismatch")]


def lane_words(sticky, name="Types"):
    """The lane's row: the last one with its name, below the jobs."""
    return [row for row in visible(sticky).split("</tr>") if f"<b>{name}</b>" in row][-1]


@pytest.mark.parametrize(("conclusion", "says"), [("cancelled", "was cancelled"), ("success", "passed"), ("failure", "failed")])
def test_a_missing_start_time_does_not_change_how_a_lane_ended(conclusion, says) -> None:
    sticky = page([PLAN, TESTS, GATE_FAILED, job("Types", 60, None, 65, conclusion=conclusion)], lanes=TYPES)
    row = lane_words(sticky)
    assert f"</b> · {says}, run time unknown" in row and f'alt="{says}"' in sticky


def test_a_lane_still_running_when_a_check_failed_shows_no_time_so_far() -> None:
    row = lane_words(page([PLAN, TESTS, GATE_FAILED, job("Types", 60, 70)], lanes=TYPES))
    assert "had not finished" in row
    assert not re.search(r"\d+[ms]\b", row)


@pytest.mark.parametrize("jobs", [[], [job("Types", 60, 70, 80, job_id=1), job("Types", 60, 70, 90, job_id=2)]])
def test_a_lane_without_exactly_one_job_is_unknown_and_not_called_skipped(jobs) -> None:
    row = lane_words(page([*PASSED, *jobs], lanes=TYPES))
    assert "could not be matched to one job" in row
    assert "not run" not in row


def test_a_huge_lane_plan_still_fits_in_a_comment() -> None:
    sticky = page(PASSED, lanes=[lane(f"l{i}", f"Lane {i} {'<x|y>' * 40}", "receipt_mismatch") for i in range(256)])
    assert len(sticky) <= COMMENT_CHARACTERS and sticky.rstrip().endswith(STICKY_MARKER)
    assert "Lanes: 0 of 256 rested" in visible(sticky)


@pytest.mark.parametrize(("conclusion", "says"), [("failure", "failed"), ("cancelled", "was cancelled")])
def test_an_optional_job_that_did_not_pass_is_named_at_the_top_and_the_page_is_not_green(conclusion, says) -> None:
    sticky = visible(page([*PASSED, job("Docs", 60, 70, 80, conclusion=conclusion)]))
    top = sticky.split("<table>")[0]
    assert "Required check passed at 3m 14s" in top and f">Docs</a> {says}, but it is not a required check" in top


def test_the_job_writing_the_page_is_not_drawn_as_running() -> None:
    writer = job("Publish the report", 124, 130)
    sticky = page([*PASSED, writer], needs=NEEDS, publisher=writer.id)
    assert headline(sticky).startswith("Passed in")
    assert "Publish the report" not in sticky.split("<summary>Test plan")[0]


def test_a_job_that_never_ran_is_not_part_of_the_drawn_critical_path() -> None:
    skipped = job("Admit release", 0, conclusion="skipped")
    sticky = page([skipped, *PASSED], needs={**NEEDS, "Plan": ["Admit release"], "Admit release": []})
    line = next(line for line in sticky.splitlines() if "<strong>Critical path (" in line)
    assert "<code>Plan</code>" in line and "Admit release" not in line


# ---- never something false


def test_proven_reuse_is_shown_whatever_the_lane_record_says() -> None:
    """The record can lack a lane, or contradict it: the receipt was checked against the source job."""
    proof = ReuseMeasurement(run_id=431, run_attempt=1, head_sha=HEAD, receipt="Validated inputs", lanes=[ReusedLane(
        lane="types", job="Types", source_run_id=7, source_attempt=1, source_head_sha="b" * 40, source_job_id=8, source_seconds=42)])
    jobs = [*PASSED, job("Types", 60, conclusion="skipped")]
    for lanes in (None, [lane("plan", "Plan", "reuse_disabled")], [lane("plan", "Plan", "reuse_disabled"), lane("types", "Types", "no_pr_runs")]):
        sticky = page(jobs, lanes=lanes, measurements=[proof])
        assert "took 42s of runner time then" in lane_words(sticky)
        assert ("1 rested." if lanes is None else "1 of 2 rested.") in visible(sticky)
        assert "Not run:" not in sticky
        assert "1 lane</strong> reused" in sticky


def test_a_reuse_that_could_not_be_checked_is_not_counted_as_none() -> None:
    unproven = ReuseMeasurement(run_id=431, run_attempt=1, head_sha=HEAD, receipt="Validated inputs", lanes=[])
    error = "ci-esta-reuse-plan-1 / types: source unavailable"
    text = visible(page(PASSED, measurements=[unproven], errors=[error]))
    assert "<b>Lanes:</b> 1 claimed reuse could not be checked." in text and "none rested" not in text
    plan = page(PASSED, measurements=[unproven], errors=[error]).split("<summary>Test plan")[1]
    assert plan.startswith(": 1 claimed reuse could not be checked<") and "0 lanes</b> reused" not in plan
    text = visible(page(PASSED, measurements=[unproven], errors=[error], lanes=[lane("plan", "Plan", "reuse_disabled")]))
    assert "<b>Lanes: 0 of 1 rested, 1 claimed reuse could not be checked.</b>" in text


def serial(count):
    jobs = [job(f"job{index}", index * 20, index * 20 + 1, index * 20 + 20) for index in range(count)]
    return jobs, {item.name: [jobs[index - 1].name] if index else [] for index, item in enumerate(jobs)}


@pytest.mark.parametrize(("length", "says"), [(6, "Each job waited for the one above."), (7, "1 other job is not shown."),
                                              (8, "2 other jobs are not shown.")])
def test_a_long_chain_keeps_its_required_check_and_calls_nothing_in_it_alongside(length, says) -> None:
    jobs, needs = serial(length)
    text = visible(page(jobs, gates=(jobs[-1].name,), needs=needs))
    assert says in text and "alongside" not in text
    assert f"<b>job{length - 1}</b>" in text


def test_a_job_that_started_after_the_required_check_did_not_run_alongside() -> None:
    text = visible(page([*PASSED, job("Docs", 195, 200, 330)], needs={**NEEDS, "Docs": [GATE]}))
    assert "1 other job is not shown." in text and "alongside" not in text


def test_a_failed_pool_gets_no_estimate_of_what_balance_would_save() -> None:
    sticky = page([*PASSED, job("Optional", 60, 70, 155, "failure")], measurements=[shards(10, 10, 10, 80, failed=(4,))])
    assert headline(sticky) == "Required check passed at 3m 14s" and "headroom" not in visible(sticky)


def test_a_required_check_that_ended_before_the_first_failure_keeps_its_own_time() -> None:
    text = visible(page([job("Optional", 1, 10, 80, "failure"), job(GATE, 2, 3, 40, "cancelled")]))
    assert "First job failed at 1m 20s" in text and "Required check was cancelled at 40s." in text
    assert "later" not in text


@pytest.mark.parametrize("gates", [(), ("Renamed",), (GATE,)])
def test_a_failed_job_leads_whatever_is_known_about_the_required_check(gates) -> None:
    jobs = [PLAN, job("Tests", 60, 70, 202, "failure", step="Run the shards")] + ([job(GATE, 202, 205)] if gates == (GATE,) else [])
    sticky = page(jobs, gates=gates)
    assert headline(sticky) == "First job failed at 3m 22s"
    lead = visible(sticky).split("<table>")[0]
    assert ">Tests</a>, at step <code>Run the shards</code>." in lead
    assert {(): "CI-esta was not told which check is required.", ("Renamed",): "Required check not found: Renamed.",
            (GATE,): "Required gate had not finished when this was written."}[gates] in lead


def test_a_required_check_without_a_clock_still_passed_and_lends_no_time() -> None:
    untimed = GATE_JOB.model_copy(update={"completed_at": None})
    assert headline(page([PLAN, untimed])) == "Passed"
    sticky = page([TESTS, untimed], gates=("Tests", GATE), prediction=PREDICTED)
    assert headline(sticky) == "Passed" and "was not told" not in sticky and "usual." not in visible(sticky)


PICTURE = "![unexpected](https://example.org/demo.png)"


def test_a_job_name_is_text_in_every_table() -> None:
    jobs = [PLAN, job(PICTURE, 60, 70, 170, step="work"), GATE_JOB]
    sticky = page(jobs, gates=(GATE, PICTURE + "2"), needs={"Plan": [], PICTURE: ["Plan"], GATE: [PICTURE]})
    assert "](https://example.org" not in sticky.split("<!--")[0]


def test_256_long_required_checks_fit_with_a_snapshot_older_readers_accept() -> None:
    jobs = [job(f"J{index}" + "a" * 245, 0, 1, 60, job_id=index + 10) for index in range(256)]
    names = tuple(item.name for item in jobs)
    for listed in (jobs, jobs[:1], [*jobs[1:], job(names[0], 0, 1, 60, "failure")]):
        sticky = page(listed, gates=names)
        assert len(sticky) <= COMMENT_CHARACTERS and sticky.rstrip().endswith(STICKY_MARKER)
        found = SNAPSHOT_PATTERN.search(sticky)
        snapshot = StickySnapshotV1.model_validate_json(found["snapshot"])
        assert found["phase"] == "finished" and snapshot.gate_identities
    assert "actions_job:Required gate" in page(PASSED), "a short list stays readable"


def test_an_open_run_with_a_cancelled_check_is_not_called_cancelled_and_a_failed_extra_job_is_named() -> None:
    tail = job("Tail", 194, 200)
    stopped = page([PLAN, job(GATE, 60, 70, 90, "cancelled"), tail])
    assert headline(stopped) == "Required check was cancelled at 1m 30s"
    assert "Tail had not finished when this was written." in visible(stopped)
    failed = visible(page([*PASSED, job("Docs", 60, 70, 80, "failure"), tail]))
    assert "Required check passed at 3m 14s" in failed and ">Docs</a> failed, but it is not a required check." in failed


@pytest.mark.parametrize(("publisher", "says"), [(None, "CI finished, but no required check proves a pass"), (77, "CI had not finished")])
def test_a_required_status_without_a_result_is_named(publisher, says) -> None:
    pending = ObservedGateV1(kind="commit_status", identity="ci/types", display_name="ci/types", status="pending", conclusion=None,
                             matched=True, observed_job_id=None, completed_at=None, elapsed_from_creation_seconds=None,
                             elapsed_from_run_start_seconds=None, direct_prerequisites=[])
    report = CiObservabilityReportV1.model_validate({**build_report(
        repository="org/repo", pull_request_number=1, commit_statuses=[], gate_selectors=[], observed_at=START, billing_jobs=[],
        run=GitHubRunV1(id=431, run_attempt=1, head_sha=HEAD, name="CI", status="in_progress", created_at=START, run_started_at=START),
        latest_jobs=[PLAN, *([job("Report", 60, 70, job_id=77)] if publisher else [])],
        extensions={"ci-esta.publisher-job-id": publisher} if publisher else {}).model_dump(), "required_gates": [pending]})
    sticky = render_markdown(report)
    assert headline(sticky) == says
    assert "Required check without a result when this was written: ci&#47;types." in sticky


def test_a_job_that_ended_in_the_second_it_started_ran_and_took_no_time() -> None:
    sticky = page([*PASSED, job("Types", 60, 80, 80)], lanes=TYPES)
    assert "<b>0s</b>, ran:" in lane_words(sticky) and "Checks: 4 jobs ran" in sticky


def test_the_legend_says_alongside_only_when_the_blue_jobs_overlap_the_chain() -> None:
    lanes = [lane("docs", "Docs", "no_pr_runs")]
    after = page([*PASSED, job("Docs", 195, 200, 330)], needs={**NEEDS, "Docs": [GATE]}, lanes=lanes)
    # A failed job is drawn in red, so where it ran does not change what blue means.
    during = page([*PASSED, job("Docs", 60, 70, 130), job("Broken", 195, 200, 230, "failure")], needs={**NEEDS, "Docs": [], "Broken": [GATE]}, lanes=lanes)
    assert "ran alongside" not in visible(after) and visible(after).split("</table>")[1].count("ran") == 1
    assert "ran alongside" in visible(during)


@pytest.mark.parametrize("name", ["<" * 245, "&" * 245, "a" * 245, "|" * 245])
def test_names_that_grow_when_escaped_still_fit_with_every_marker(name) -> None:
    """The limit counts what is sent: one character of a name can take six in the hidden snapshot and eight in a row."""
    for many in (30, 256):
        jobs = [job(f"{index}{name}", 0, 1, 60, job_id=index + 10) for index in range(many)]
        sticky = page(jobs, gates=[item.name for item in jobs], lanes=[lane(str(index), item.name, "no_pr_runs") for index, item in enumerate(jobs)])
        assert len(sticky) <= COMMENT_CHARACTERS and sticky.rstrip().endswith(STICKY_MARKER)
        assert SNAPSHOT_PATTERN.search(sticky) and f"Lanes: 0 of {many} rested." in visible(sticky)
        assert sticky.count("<details>") == sticky.count("</details>") and sticky.count("<table>") == sticky.count("</table>")


# ---- the banner and the badges

def badges(sticky):
    return re.findall(r'<img alt="([^"]*)" src="https://img.shields.io', sticky)


@pytest.mark.parametrize("phase", ["start", "plan", None])
def test_every_page_opens_with_the_banner_then_the_badges(phase) -> None:
    lines = page(PASSED, needs=NEEDS, **({"phase": phase} if phase else {})).splitlines()
    assert "sticky-banner-dark.svg" in lines[0] and "sticky-banner-light.svg" in lines[0]
    assert "img.shields.io" in lines[2] and lines[4].startswith("<h3>")


def test_the_badges_hold_the_runs_own_figures() -> None:
    shown = badges(page(PASSED, needs=NEEDS, lanes=[lane("migrations", "Migrations"), lane("python", "Tests", "receipt_mismatch")]))
    assert shown[0] == "CI gates passed: 3m 14s"
    assert {"executed: 3 jobs", "reused: 1 / 2 lanes"} <= set(shown)


def test_a_failed_page_has_a_failed_badge_and_no_passed_one() -> None:
    shown = badges(page([PLAN, job("Tests", 60, 70, 202, conclusion="failure"), GATE_FAILED]))
    assert shown[0].startswith("First job failed at: ")
    assert not any("passed" in each for each in shown)


# ---- skipped vs reused lanes


def _lane_plan(lanes: dict[str, bool]) -> LaneSelectionSectionV1:
    return LaneSelectionSectionV1(plan=LanePlan(
        lanes=lanes, selected=[], changed=["src/app.py"], reason="path filter",
        lane_reasons={name: ["affected"] if on else ["no affected tests or changed inputs"] for name, on in lanes.items()},
    ))


def test_unselected_skipped_lanes_are_distinguished_from_reused_lanes() -> None:
    jobs = [
        *PASSED,
        job("Unit", 60, 70, 120),
        job("Lint", 60, 70, 95),
        job("Docs", 60, conclusion="skipped"),
        job("Docker", 60, conclusion="skipped"),
        job("Deploy", 60, conclusion="skipped"),
    ]
    lanes = [
        lane("unit", "Unit", "receipt_mismatch"),
        lane("lint", "Lint", "receipt_mismatch"),
        lane("docs", "Docs", "receipt_mismatch"),
        lane("docker", "Docker", "receipt_mismatch"),
        lane("deploy", "Deploy", "receipt_mismatch"),
    ]
    selection = _lane_plan({"unit": True, "lint": True, "docs": False, "docker": False, "deploy": False})
    sticky = page(jobs, lanes=lanes, lane_selection=selection)
    text = visible(sticky)

    assert {"reused: 0 / 5 lanes", "skipped: 3 / 5 lanes"} <= set(badges(sticky))
    assert "<b>Lanes: 0 rested, 3 skipped of 5.</b>" in text
    assert "<summary>Test plan: 0 rested, 3 skipped of 5 lanes</summary>" in sticky
    for name in ("Docs", "Docker", "Deploy"):
        assert f"<b>{name}</b> · <b>skipped</b> (not affected by this change)" in text
    assert "It could not rest either" not in text

    planned = page(jobs, lanes=lanes, lane_selection=selection, phase="plan")
    assert "<b>Lanes: 0 can rest, 3 skipped of 5.</b>" in visible(planned)
    assert "<b>Docs</b> · skipped (not affected by this change)" in visible(planned)
    assert not any(each.startswith("skipped:") for each in badges(planned))


def test_mixed_rested_skipped_and_ran_lanes_report_each_accurately() -> None:
    jobs = [
        *PASSED,
        job("Migrations", 60, conclusion="skipped"),
        job("Unit", 60, 70, 120),
        job("Docs", 60, conclusion="skipped"),
        job("Docker", 60, conclusion="skipped"),
        job("Extra", 60, conclusion="skipped"),
    ]
    lanes = [
        lane("migrations", "Migrations"),
        lane("unit", "Unit", "receipt_mismatch"),
        lane("docs", "Docs", "no_pr_runs"),
        lane("docker", "Docker", "no_pr_runs"),
        lane("extra", "Extra", "no_pr_runs"),
    ]
    # Extra is explicitly selected=True in lane_selection yet skipped by GitHub: must not claim unaffected.
    selection = _lane_plan({"migrations": True, "unit": True, "docs": False, "docker": False, "extra": True})
    sticky = page(jobs, lanes=lanes, lane_selection=selection)
    text = visible(sticky)

    assert {"reused: 1 / 5 lanes", "skipped: 3 / 5 lanes"} <= set(badges(sticky))
    assert "<b>Lanes: 1 rested, 3 skipped of 5.</b>" in text
    assert "<summary>Test plan: 1 rested, 3 skipped of 5 lanes</summary>" in sticky
    assert "<b>Migrations</b> · <b>rested</b>: matching inputs" in text
    assert "<b>Unit</b> · <b>50s</b>, ran: its inputs or check scope differed from the last pass" in text
    assert "<b>Docs</b> · <b>skipped</b> (not affected by this change)" in text
    assert "<b>Docker</b> · <b>skipped</b> (not affected by this change)" in text
    assert "<b>Extra</b> · <b>not run</b> (skipped)" in text
    assert "It could not rest either" not in text


def test_zero_skipped_lanes_preserve_existing_reused_badge_and_header() -> None:
    jobs = [*PASSED, job("Migrations", 60, conclusion="skipped"), job("Types", 60, 70, 124)]
    lanes = [lane("migrations", "Migrations"), lane("python", "Types", "receipt_mismatch")]
    sticky = page(jobs, lanes=lanes)

    assert "<b>Lanes: 1 of 2 rested.</b>" in visible(sticky)
    assert "<summary>Test plan: 1 of 2 lanes rested</summary>" in sticky
    shown = badges(sticky)
    assert "reused: 1 / 2 lanes" in shown
    assert not any(each.startswith("skipped:") for each in shown)


def test_work_selection_and_offline_dict_lane_selection_confirm_unaffected_lanes() -> None:
    work = WorkSelectionV1(
        provider="Bun", run_id=431, run_attempt=1, head_sha=HEAD, input_identity="tree",
        decisions=[WorkDecisionV1(name="Bun tests", decision="unaffected", reason="No JS changes")],
    )
    sticky_work = page([*PASSED, job("Bun tests", 60, conclusion="skipped")],
                       lanes=[lane("bun", "Bun tests", "no_pr_runs")], work_selection=work)
    assert "<b>Bun tests</b> · <b>skipped</b> (not affected by this change)" in visible(sticky_work)

    raw_selection = {"plan": {"lanes": {"integration": False, "core": True}}}
    sticky_dict = page(
        [*PASSED, job("integration (${{ matrix.python }})", 60, conclusion="skipped"), job("Core", 60, 70, 110)],
        lanes=[
            lane("py314", "integration (${{ matrix.python }})", "no_pr_runs"),
            lane("core", "Core", "receipt_mismatch"),
        ],
        lane_selection=raw_selection,
    )
    assert "<b>integration (…)</b> · <b>skipped</b> (not affected by this change)" in html.unescape(visible(sticky_dict))
    assert "<b>Not selected for this change:</b> integration." in visible(sticky_dict)


def test_work_rows_reflect_completed_job_outcome_icon_without_file_execution() -> None:
    work = WorkSelectionV1(
        provider="CI-esta lanes",
        run_id=431,
        run_attempt=1,
        head_sha=HEAD,
        input_identity="tree",
        decisions=[
            WorkDecisionV1(name="validation", decision="run", reason="Job passed"),
            WorkDecisionV1(name="tooling", decision="run", reason="Job failed"),
        ],
    )
    completed = page(
        [
            *PASSED,
            job("validation", 60, 70, 120, conclusion="success"),
            job("tooling", 60, 70, 110, conclusion="failure"),
        ],
        work_selection=work,
    )
    assert "i-ran.svg" in completed.split("<b>validation</b>")[0].rsplit("<tr>", 1)[-1]
    assert "i-failed.svg" in completed.split("<b>tooling</b>")[0].rsplit("<tr>", 1)[-1]
    assert "i-next.svg" not in completed

    running = page(
        [job("validation", 60, 70, conclusion=None)],
        work_selection=work,
        phase="plan",
    )
    assert "i-next.svg" in running.split("<b>validation</b>")[0].rsplit("<tr>", 1)[-1]
