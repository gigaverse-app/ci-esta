"""`ci-esta waste`: which saved runs and jobs count, what they cost, and which facts stay unknown."""

import io
from datetime import timedelta
from decimal import Decimal

import pytest

from ci_esta.ci_observability.pricing import rounded_minutes
from ci_esta.ci_observability.waste.history import read_lines
from tests.ci_observability.waste_builders import (
    CI,
    EXAMPLE_RUNS,
    UNREAD,
    A,
    FakeReader,
    amount,
    at,
    changed,
    groups,
    job,
    missing,
    one_run,
    report_of,
    run,
    save,
    step,
    work,
)

MERGED = EXAMPLE_RUNS[103]


def test_blank_lines_are_skipped_and_dash_reads_standard_input(tmp_path):
    name = save(tmp_path / "runs.jsonl", [EXAMPLE_RUNS[101]])
    with open(name, "a", encoding="utf-8") as saved:
        saved.write("\n")
    with open(save(tmp_path / "piped.jsonl", [EXAMPLE_RUNS[102]]), encoding="utf-8") as piped:
        lines = read_lines([name, "-"], piped)
    assert [line.run.id for line in lines] == [101, 102]


@pytest.mark.parametrize(("bad", "reason"), [("{}", "repository: Field required"), ("not JSON", "Invalid JSON")])
def test_a_bad_line_names_its_file_and_number(tmp_path, bad, reason):
    name = save(tmp_path / "runs.jsonl", [EXAMPLE_RUNS[101]])
    with open(name, "a", encoding="utf-8") as saved:
        saved.write(bad)
    with pytest.raises(ValueError) as caught:
        read_lines([name], io.StringIO())
    assert str(caught.value).startswith(f"{name}:2: not a line of `ci-esta runs` output: {reason}")


@pytest.mark.parametrize(("run_fields", "job_fields"), [
    ({"created_at": "2026-12-01T10:00:00"}, {}),
    ({"updated_at": "2026-12-01T10:20:00"}, {}),
    ({}, {"started_at": "2026-12-01T10:06:00"}),
    ({}, {"completed_at": "2026-12-01T10:07:00"}),
    ({}, {"steps": [step("Run tests", started_at="2026-12-01T10:06:00")]}),
    ({}, {"steps": [step("Run tests", completed_at="2026-12-01T10:07:00")]}),
], ids=["run created", "run updated", "job started", "job completed", "step started", "step completed"])
def test_a_time_without_a_zone_is_a_bad_line(tmp_path, run_fields, job_fields):
    name = save(tmp_path / "runs.jsonl", [EXAMPLE_RUNS[101], one_run(work(60, **job_fields), **run_fields)])
    with pytest.raises(ValueError) as caught:
        read_lines([name], io.StringIO())
    assert str(caught.value).startswith(f"{name}:2: not a line of `ci-esta runs` output: ")


def test_mixed_repositories_are_refused():
    shop, other = one_run(work(60)), changed(MERGED)
    with pytest.raises(ValueError) as caught:
        report_of(shop, {**other, "repository": "acme/app"})
    assert str(caught.value) == "the input mixes repositories acme/app and acme/shop; report one at a time"
    assert report_of(shop, {**other, "repository": "Acme/Shop"}).runs == 2


@pytest.mark.parametrize(("lines", "message"), [
    ([], "no runs in the input"),
    ([one_run(status="in_progress", conclusion=None)], "no finished runs in the input"),
])
def test_nothing_to_report_is_an_error(lines, message):
    with pytest.raises(ValueError) as caught:
        report_of(*lines)
    assert str(caught.value) == message


@pytest.mark.parametrize("newest_first", [True, False])
@pytest.mark.parametrize(("without_labels_updated", "cost"), [("10:42", "0.060"), ("10:43", None)])
def test_a_run_in_two_files_counts_once(newest_first, without_labels_updated, cost):
    """The line with more detail counts, unless the other one is a later state of the run."""
    detailed = changed(MERGED, updated_at=at("10:42"))
    plain = changed(MERGED, job(at("10:31"), at("10:41"), labels=UNREAD), updated_at=at(without_labels_updated))
    report = report_of(*([detailed, plain] if newest_first else [plain, detailed]))
    assert report.runs == 1
    assert report.used == amount(600, 10, cost, complete=cost is not None)


def test_kept_jobs_of_a_rerun_count_once():
    """Re-running the failed jobs lists the others again, under new ids and with the same times."""
    report = report_of(one_run(
        work(60, "lint"), work(120, start=at("10:06")),
        work(60, "lint", run_attempt=2), work(180, start=at("10:20"), run_attempt=2), run_attempt=2))
    assert report.jobs == 3
    assert (report.used.runner_seconds, report.used.billed_minutes) == (360, 6)
    assert groups(report)["reruns"] == (1, 180)


@pytest.mark.parametrize("idle", [
    pytest.param(work(120, conclusion="skipped"), id="skipped"),
    pytest.param(work(120, steps=[]), id="no step ran"),
    pytest.param(job(at("10:07"), at("10:06"), steps=UNREAD), id="ends before it starts"),
    pytest.param(work(0), id="no time"),
    pytest.param(work(120, completed_at=None), id="no end"),
    pytest.param(work(120, status="in_progress", conclusion=None), id="unfinished"),
])
def test_work_that_never_ran_costs_nothing(idle):
    report = report_of(one_run(work(60, "lint"), idle))
    assert (report.jobs, report.used.runner_seconds) == (1, 60)


def test_a_job_without_steps_read_still_counts():
    report = report_of(one_run(work(60, steps=UNREAD)))
    assert (report.jobs, report.used.runner_seconds) == (1, 60)
    assert missing(report)["steps"].detail.startswith("1 of 1 jobs")


def test_unfinished_and_unbilled_runs_are_left_out():
    normal = one_run(work(60))
    unbilled = ["dynamic/dependabot/dependabot-updates", "dynamic/pages/pages-build-deployment"]
    report = report_of(
        normal, run(2, "push", "main", A, at("10:00"), work(60), status="in_progress", conclusion=None),
        *(run(index, "dynamic", "main", A, at("10:00"), work(60), path=path)
          for index, path in enumerate(unbilled, start=3)))
    assert (report.runs, report.unfinished_runs, report.unbilled_runs) == (1, 1, 2)
    assert report.used.runner_seconds == 60


@pytest.mark.parametrize(("other_jobs", "expected"), [
    pytest.param([], amount(60, 1, None, complete=False), id="no labels"),
    pytest.param([work(120, "lint")], amount(180, 3, "0.012", complete=False), id="labels on one of two"),
])
def test_missing_labels_mean_unknown_cost(other_jobs, expected):
    assert report_of(one_run(work(60, labels=UNREAD), *other_jobs)).used == expected


@pytest.mark.parametrize(("fields", "option", "private", "cost"), [
    pytest.param({"repository": {"id": 1, "private": False}}, None, False, "0", id="public in the runs"),
    pytest.param({"repository": UNREAD}, None, None, "0.006", id="not read"),
    pytest.param({}, False, False, "0", id="the option wins"),
])
def test_visibility(fields, option, private, cost):
    report = report_of(one_run(work(60), **fields), repository_private=option)
    assert report.private is private
    assert report.used.estimated_cost_usd == Decimal(cost)
    assert ("visibility" in missing(report)) is (private is None)


def test_the_newest_known_visibility_counts():
    """The repository became public after the first run, and the last line doesn't say."""
    visibility = [(2, "10:01", {"id": 1, "private": False}), (3, "10:02", UNREAD), (1, "10:00", {"id": 1, "private": True})]
    report = report_of(*(run(run_id, "push", "main", A, at(created), work(60), repository=repository)
                         for run_id, created, repository in visibility))
    assert (report.private, report.used.estimated_cost_usd) == (False, 0)


@pytest.mark.parametrize(("period", "expected"), [
    pytest.param(timedelta(days=6), amount(600, 10, "0.06"), id="6 days"),
    pytest.param(timedelta(days=6) - timedelta(seconds=1), None, id="a second less"),
])
def test_thirty_days_need_six_days(period, expected):
    later = at("10:00") + period
    report = report_of(one_run(work(60)), run(2, "push", "main", A, later, work(60, start=later)))
    assert report.used_30_days == expected


def default_branch_run(event, branch):
    return run(int(event == "schedule") + 1, event, branch, A, at("10:00"), work(60), path=f"{CI}.{event}")


@pytest.mark.parametrize(("lines", "options", "expected"), [
    pytest.param([default_branch_run("schedule", "trunk")], {}, "trunk", id="scheduled"),
    pytest.param([default_branch_run("schedule", "trunk"), default_branch_run("workflow_run", "main")], {}, None,
                 id="two answers"),
    pytest.param([default_branch_run("push", "main")], {}, None, id="a push says nothing"),
    pytest.param([default_branch_run("schedule", "trunk")], {"reader": FakeReader(), "default_branch": "develop"},
                 "develop", id="the option wins"),
    pytest.param([default_branch_run("schedule", "trunk")], {"reader": FakeReader()}, "main", id="then the checkout"),
])
def test_default_branch_is_inferred_only_from_events_that_run_on_it(lines, options, expected):
    report = report_of(*lines, **options)
    assert report.default_branch == expected
    assert ("default_branch" in missing(report)) is (expected is None)


@pytest.mark.parametrize(("seconds", "minutes"), [(0, 0), (1, 1), (60, 1), (60.5, 2)])
def test_rounded_minutes(seconds, minutes):
    assert rounded_minutes(seconds) == minutes
