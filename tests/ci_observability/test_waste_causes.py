"""`ci-esta waste`: what each cause claims, what it leaves alone, and how overlapping causes share a minute."""

from dataclasses import replace

import pytest

from ci_esta.ci_observability.waste.code_history import Commit
from ci_esta.ci_observability.waste.models import Cause
from tests.ci_observability.waste_builders import (
    CODE,
    DOCUMENTATION,
    EIGHT,
    EXAMPLE,
    EXAMPLE_RUNS,
    HISTORY,
    NINE,
    UNREAD,
    ZERO,
    A,
    B,
    C,
    D,
    E,
    F,
    FakeReader,
    amount,
    at,
    changed,
    claims,
    groups,
    job,
    missing,
    replaced,
    report_of,
    run,
    step,
    work,
)

TESTS = job(at("10:01"), at("10:11"))
TESTED, MERGED, GUIDE = EXAMPLE_RUNS[102], EXAMPLE_RUNS[103], EXAMPLE_RUNS[104]
PUSHED, PULLED = EXAMPLE_RUNS[105], EXAMPLE_RUNS[106]
FORK = {"id": 2, "private": False}


# Replaced by a newer push


def test_time_after_the_newer_run():
    """The job ran 10 minutes, 4 of them before the newer run: a cancel would have saved the other 6."""
    report = report_of(*replaced(101, TESTS, newer={"id": 102}))
    assert claims(report) == [(Cause.SUPERSEDED, 360, [(101, 102)])]
    assert report.fixes[0].saves == amount(360, 6, "0.036")


@pytest.mark.parametrize(("start", "end", "saved"), [
    pytest.param("10:01", "10:05:00", None, id="ended when the newer run began"),
    pytest.param("10:05:00", "10:08:00", (180, 3, "0.018"), id="started when it began"),
    pytest.param("10:04:59", "10:05:01", (1, 0, "0"), id="a second of a started minute"),
])
def test_superseded_boundaries(start, end, saved):
    report = report_of(*replaced(1, job(at(start), at(end))))
    assert [fix.saves for fix in report.fixes] == ([amount(*saved)] if saved else [])


@pytest.mark.parametrize(("newer", "both"), [
    pytest.param({"head_sha": A}, {}, id="same commit"),
    pytest.param({"created_at": at("10:00")}, {}, id="same moment"),
    pytest.param({"head_branch": "search"}, {}, id="other branch"),
    pytest.param({"path": ".github/workflows/docs.yml"}, {}, id="other workflow"),
    pytest.param({"event": "push"}, {}, id="other event"),
    pytest.param({"head_repository": FORK}, {}, id="same branch name in a fork"),
    pytest.param({}, {"head_repository": None}, id="deleted forks"),
])
def test_what_does_not_replace_a_run(newer, both):
    assert report_of(*replaced(1, TESTS, newer=newer, **both)).fixes == []


def test_missing_head_repository_still_compares():
    report = report_of(*replaced(1, TESTS, head_repository=UNREAD))
    assert claims(report) == [(Cause.SUPERSEDED, 360, [(1, 101)])]


def test_the_earliest_newer_run_counts():
    """A second run of the same commit doesn't replace the first, nor does it hide the run that does."""
    commits = [(1, A, "10:00", [TESTS]), (2, A, "10:02", []), (3, B, "10:05", []), (4, C, "10:07", [])]
    report = report_of(*(run(run_id, "pull_request", "cart", sha, at(created), *jobs)
                         for run_id, sha, created, jobs in commits))
    assert claims(report) == [(Cause.SUPERSEDED, 360, [(1, 3)])]


@pytest.mark.parametrize(("branch", "default_branch", "seconds"), [
    ("main", "main", []), ("cart", "main", [360]), ("cart", None, []),
])
def test_default_branch_pushes_are_not_replaced(branch, default_branch, seconds):
    report = report_of(*replaced(1, TESTS, event="push", head_branch=branch), default_branch=default_branch)
    assert [fix.saves.runner_seconds for fix in report.fixes] == seconds


@pytest.mark.parametrize(("end", "steps", "claimed"), [
    pytest.param("10:04:59", None, [(Cause.SUPERSEDED, 360, [(1, 101)])], id="cancelled before the newer run"),
    pytest.param("10:05:00", None, [], id="at once"),
    pytest.param("10:10:00", None, [], id="after 5 minutes"),
    # The stopped job itself ran 301 seconds too long, beside the 360 of the other one.
    pytest.param("10:10:01", None, [(Cause.SUPERSEDED, 661, [(1, 101)])], id="too late to be the cancel rule"),
    pytest.param("10:05:10", [], [], id="stopped before it ran"),
])
def test_a_run_already_stopped_is_not_claimed(end, steps, claimed):
    stopped = job(at("10:01"), at(end), "lint", conclusion="cancelled", steps=steps)
    assert claims(report_of(*replaced(1, TESTS, stopped))) == claimed


@pytest.mark.parametrize(("attempt", "facts"), [(2, []), (UNREAD, ["attempts"])])
def test_reruns_are_not_claimed(attempt, facts):
    """Somebody asked for the second attempt; a job that doesn't say its attempt may belong to it."""
    rerun = job(at("10:01"), at("10:11"), run_attempt=attempt)
    report = report_of(*replaced(1, rerun, run_attempt=2), default_branch="main", reader=FakeReader())
    assert report.fixes == []
    assert list(missing(report)) == facts


def test_an_unfinished_newer_run_replaces():
    report = report_of(*replaced(1, TESTS, newer={"status": "in_progress", "conclusion": None}))
    assert claims(report) == [(Cause.SUPERSEDED, 360, [(1, 101)])]


# Run for both push and pull request


def both_events(push_steps, pull_steps, **pull_fields):
    start, end = at("09:01", 3), at("09:06", 3)
    return report_of(changed(PUSHED, job(start, end, steps=push_steps)),
                     changed(PULLED, job(start, end, steps=pull_steps, **pull_fields)), default_branch="main")


@pytest.mark.parametrize(("push_at", "pull_at"), [("09:00:00", "09:00:30"), ("09:00:30", "09:00:00")])
def test_push_copy_of_a_pull_request_job(push_at, pull_at):
    report = report_of(changed(PUSHED, created_at=at(push_at, 3)), changed(PULLED, created_at=at(pull_at, 3)),
                       default_branch="main")
    assert claims(report) == [(Cause.DUPLICATE_TRIGGER, 300, [(105, 106)])]
    assert report.fixes[0].saves == amount(300, 5, "0.030")


COMMON, EXTRA = step("Run tests"), step("Upload")


@pytest.mark.parametrize(("push_steps", "pull_steps", "seconds"), [
    pytest.param([COMMON, EXTRA], [COMMON], [], id="push did more"),
    pytest.param([COMMON, step("Upload", 0, "skipped")], [COMMON], [300], id="push skipped the rest"),
    pytest.param([COMMON], [COMMON, EXTRA], [300], id="pull request did more"),
    pytest.param(UNREAD, UNREAD, [], id="steps not read"),
])
def test_duplicate_needs_every_step(push_steps, pull_steps, seconds):
    report = both_events(push_steps, pull_steps)
    assert [fix.saves.runner_seconds for fix in report.fixes] == seconds
    assert ("steps" in missing(report)) is (push_steps is UNREAD)


@pytest.mark.parametrize(("conclusion", "seconds"), [("failure", [300]), ("cancelled", [])])
def test_duplicate_result(conclusion, seconds):
    report = both_events([COMMON], [COMMON], conclusion=conclusion)
    assert [fix.saves.runner_seconds for fix in report.fixes] == seconds


def test_pull_request_runs_cover_a_push_together():
    """Each ran one of the two steps; the later one started first, and the lowest id is named."""
    start, end = at("09:01", 3), at("09:06", 3)
    halves = [changed(PULLED, job(start, end, steps=[COMMON])),
              changed(PULLED, job(start, end, steps=[EXTRA]), id=108, created_at=at("08:59", 3))]
    report = report_of(changed(PUSHED, job(start, end, steps=[COMMON, EXTRA])), *halves, default_branch="main")
    assert claims(report) == [(Cause.DUPLICATE_TRIGGER, 300, [(105, 106)])]


def test_duplicate_not_on_the_default_branch():
    lines = [changed(line, head_branch="main") for line in (PUSHED, PULLED)]
    assert report_of(*lines, default_branch="main").fixes == []


def renamed(line, name):
    """The same line with its job under another name, and the same steps."""
    return changed(line, {**line["jobs"][0], "name": name})


@pytest.mark.parametrize("lines", [
    pytest.param([renamed(PULLED, "tests (3.11)"), renamed(PUSHED, "tests (3.12)")], id="push and pull request, other job"),
    pytest.param([renamed(TESTED, "tests (3.11)"), renamed(MERGED, "tests (3.12)")], id="after a merge, other job"),
    pytest.param([TESTED, changed(MERGED, path=".github/workflows/nightly.yml")], id="after a merge, other workflow"),
])
def test_only_the_same_job_of_the_same_workflow_repeats(lines):
    """Copies of a matrix have equal steps, but test different things."""
    assert report_of(*lines, reader=FakeReader()).fixes == []


# Same code again


def test_push_after_a_squash_merge_repeats_the_pull_request():
    report = report_of(TESTED, MERGED, reader=FakeReader())
    assert claims(report) == [(Cause.SAME_CODE, 600, [(103, 102)])]


@pytest.mark.parametrize("first", ["push", "merge_group"])
def test_the_same_pushed_commit_needs_no_checkout(first):
    report = report_of(run(1, first, "search", E, at("09:00"), work(300, start=at("09:01"))),
                       run(2, "push", "v1", E, at("09:10"), work(300, start=at("09:11"))))
    assert claims(report) == [(Cause.SAME_CODE, 300, [(2, 1)])]


def test_a_pull_request_never_matches_by_commit_alone():
    """GitHub tests a merge for a pull request, so its commit doesn't say which files ran."""
    assert report_of(TESTED, changed(MERGED, head_sha=B), default_branch="main").fixes == []


def moved_base(committed_at):
    """`HISTORY` with one more commit on the default branch, between the pull request's base and its merge."""
    history = {**HISTORY, C: replace(HISTORY[C], parents=(NINE,))}
    first = history.pop(ZERO)
    return FakeReader(history={**history, NINE: Commit(committed_at, "t9", (ZERO,)), ZERO: first})


def test_a_moved_base_is_unknown():
    report = report_of(TESTED, MERGED, reader=moved_base(at("10:03")))
    assert report.fixes == []
    assert missing(report)["moved_base"].detail.startswith("1 of 1 pull request runs")


@pytest.mark.parametrize(("committed", "seconds"), [("10:05:01", [600]), ("10:05:00", [])])
def test_the_base_moved_after_the_run(committed, seconds):
    report = report_of(TESTED, MERGED, reader=moved_base(at(committed)))
    assert [fix.saves.runner_seconds for fix in report.fixes] == seconds


@pytest.mark.parametrize(("branch", "pushed", "repeats", "unknown_runs"), [
    pytest.param("main", {"10:04": NINE}, False, 1, id="before the pull request run"),
    pytest.param("main", {"10:05": NINE}, False, 1, id="at the same moment"),
    pytest.param("main", {"10:06": NINE}, True, 0, id="after it"),
    pytest.param("main", {"10:06": NINE, "10:04": NINE}, False, 1, id="before and after it"),
    pytest.param("main", {"09:00": NINE, "09:30": ZERO}, True, 0, id="followed by a commit that is present"),
    pytest.param("main", {"09:00": ZERO, "09:30": NINE}, False, 2, id="after a commit that is present"),
    pytest.param("search", {"10:04": NINE}, True, 0, id="on another branch"),
    pytest.param("main", {"10:01": EIGHT}, False, 1, id="a commit that the default branch has dropped"),
])
def test_a_checkout_older_than_the_runs(branch, pushed, repeats, unknown_runs):
    """A pull request run may have tested the latest push before it.

    The checkout lacks commit 9, and holds commit 8 only beside the default branch, as after a force push.
    """
    history = {EIGHT: Commit(at("10:00"), "t8", (ZERO,)), **HISTORY}
    pushes = [run(901 + index, "push", branch, sha, at(clock)) for index, (clock, sha) in enumerate(pushed.items())]
    report = report_of(*EXAMPLE, *pushes, reader=FakeReader(history=history))
    assert ((Cause.SAME_CODE, 600, [(103, 102)]) in claims(report)) is repeats
    assert len(report.fixes) == 3 + repeats
    facts = {name: fact.detail.split(" are ")[0].split(" tested ")[0] for name, fact in missing(report).items()}
    moved = {"moved_base": f"{unknown_runs} of 4 pull request runs"} if unknown_runs else {}
    absent = {"commits": f"1 of {6 + len(set(pushed.values()))} commits"} if NINE in pushed.values() else {}
    assert facts == {**absent, **moved}


def test_an_unfinished_push_moves_the_base():
    """Its commit was on the default branch when the pull request run began, whatever became of its own run."""
    push = run(901, "push", "main", NINE, at("10:04"), status="in_progress", conclusion=None)
    report = report_of(*EXAMPLE, push, reader=FakeReader())
    assert [fix.cause for fix in report.fixes] == [
        Cause.DOCUMENTATION_ONLY, Cause.SUPERSEDED, Cause.DUPLICATE_TRIGGER]
    assert missing(report)["moved_base"].detail.startswith("1 of 4 pull request runs")


@pytest.mark.parametrize(("start", "seconds"), [("10:16:00", [600]), ("10:15:59", [])])
def test_the_first_copy_must_have_finished(start, seconds):
    later = changed(MERGED, work(600, start=at(start)), created_at=at("10:15"))
    report = report_of(TESTED, later, reader=FakeReader())
    assert [fix.saves.runner_seconds for fix in report.fixes] == seconds


@pytest.mark.parametrize("failed", [102, 103])
def test_both_copies_must_pass(failed):
    lines = [changed(line, {**line["jobs"][0], "conclusion": "failure"}) if line["run"]["id"] == failed else line
             for line in (TESTED, MERGED)]
    assert report_of(*lines, reader=FakeReader()).fixes == []


SET_UP = step("Set up job", 5)
RUN_TESTS = step("Run tests", 500)
FULL = [SET_UP, RUN_TESTS, step("PR note", 1)]
#: GitHub's own preparation took longer than the work.
SLOW_SET_UP = step("Set up job", 20)
SHORT = [SLOW_SET_UP, step("Run tests", 15)]


@pytest.mark.parametrize(("first", "later", "claimed"), [
    pytest.param(FULL, [SET_UP, RUN_TESTS], [505], id="same work"),
    pytest.param(FULL, [SET_UP], [], id="rested on the earlier pass"),
    pytest.param(FULL, [SET_UP, RUN_TESTS, step("Tag", 1)], [], id="did more"),
    pytest.param(SHORT, SHORT, [35], id="same work after a slow start"),
    pytest.param(SHORT, [SLOW_SET_UP], [], id="rested after a slow start"),
    pytest.param([SLOW_SET_UP], [SLOW_SET_UP], [], id="neither did any work"),
])
def test_a_rested_job_is_not_waste(first, later, claimed):
    report = report_of(*(changed(line, work(sum(item["seconds"] for item in steps), start=at(start), steps=steps))
                         for line, start, steps in ((TESTED, "10:06", first), (MERGED, "10:31", later))),
                       reader=FakeReader())
    assert [fix.saves.runner_seconds for fix in report.fixes] == claimed


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch", "workflow_run", "pull_request_target",
                                   "merge_group"])
def test_events_that_repeat_nothing(event):
    assert report_of(TESTED, changed(MERGED, event=event), reader=FakeReader()).fixes == []


def test_the_same_pull_request_commit_again_is_only_worth_a_look():
    again = run(1021, "pull_request", "cart", B, at("10:20"), work(600, start=at("10:21")))
    report = report_of(TESTED, again, reader=FakeReader())
    assert report.fixes == []
    assert groups(report) == {"same_commit": (1, 600)}


def test_three_copies():
    """Each copy is related to the first pass, not to the copy before it."""
    report = report_of(*(run(run_id, "push", branch, E, at(f"{hour}:00"), work(600, start=at(f"{hour}:01")))
                         for run_id, branch, hour in ((1, "search", 10), (2, "v1", 11), (3, "v2", 12))))
    assert claims(report) == [(Cause.SAME_CODE, 1200, [(2, 1), (3, 1)])]
    assert report.fixes[0].runs == 2


# Only documentation changed


def test_pull_request_that_changes_only_documentation():
    report = report_of(GUIDE, reader=FakeReader())
    assert claims(report) == [(Cause.DOCUMENTATION_ONLY, 540, [(104, None)])]


@pytest.mark.parametrize("reader", [
    pytest.param(FakeReader(changes={("tb", "td"): DOCUMENTATION + CODE}), id="mixed"),
    pytest.param(FakeReader(changes={("tb", "td"): []}), id="empty"),
    pytest.param(FakeReader(unreadable=[("tb", "td")]), id="unreadable"),
])
def test_mixed_or_empty_changes(reader):
    report = report_of(GUIDE, reader=reader)
    assert report.fixes == []
    assert ("changes" in missing(report)) is bool(reader.unreadable)


@pytest.mark.parametrize(("conclusion", "claimed"), [
    *((conclusion, [(Cause.DOCUMENTATION_ONLY, 60, [(3, 2)])]) for conclusion in ("success", "failure", "timed_out")),
    ("cancelled", []),
])
def test_push_compares_with_the_last_run_that_gave_a_result(conclusion, claimed):
    """A cancelled run tested nothing: its code changes still wait for the next run."""
    report = report_of(
        run(1, "push", "main", ZERO, at("08:30"), work(60, start=at("08:31"))),
        run(2, "push", "main", C, at("10:30"), work(60, start=at("10:31")), conclusion=conclusion),
        run(3, "push", "main", F, at("10:00", 11), work(60, start=at("10:01", 11))),
        reader=FakeReader(changes={("tb", "tf"): DOCUMENTATION}))
    assert claims(report) == claimed


@pytest.mark.parametrize("earlier", [
    pytest.param([run(1, "push", "main", E, at("09:00", 3), work(60, start=at("09:01", 3)))], id="not an ancestor"),
    pytest.param([], id="first push"),
])
def test_push_base_must_be_an_ancestor(earlier):
    pushed = run(2, "push", "main", F, at("10:00", 11), work(60, start=at("10:01", 11)))
    assert report_of(*earlier, pushed, reader=FakeReader(otherwise=DOCUMENTATION)).fixes == []


def test_documentation_needs_a_checkout():
    report = report_of(GUIDE, default_branch="main")
    assert report.fixes == []
    assert list(missing(report)) == ["checkout"]


# Names that raise a doubt


def same_code_with(name):
    steps = [step("Run tests", 500), step(name)]
    return [changed(TESTED, work(600, steps=steps)), changed(MERGED, work(600, start=at("10:31"), steps=steps))]


def guide_with(name="tests", steps=None, **fields):
    return [changed(GUIDE, work(540, name, start=at("09:01", 2), steps=steps), **fields)]


READS_DOCUMENTATION = [
    *((name, guide_with(name, steps=[step("Run it")])) for name in ("docs", "codespell", "cspell", "readthedocs")),
    *((name, guide_with(steps=[step(name)])) for name in (
        "Check links", "Run codespell-project/actions-codespell@v2", "Run streetsidesoftware/cspell-action@v6",
        "Run mkdocs build --strict", "Run crate-ci/typos@v1", "Run lycheeverse/lychee-action@v2",
        "Run errata-ai/vale-action@v2", "Run actions/labeler@v5", "Run npx prettier --check .",
        "Run npx docusaurus build", "Run sphinx-build")),
]


@pytest.mark.parametrize(("lines", "aside"), [
    *(pytest.param(lines, True, id=name) for name, lines in READS_DOCUMENTATION),
    pytest.param(guide_with(path=".github/workflows/pr-title.yml"), True, id="workflow reads the title"),
    pytest.param(same_code_with("Build and push"), True, id="step publishes"),
    pytest.param([changed(line, work(300, steps=[step("Build and push")])) for line in (PUSHED, PULLED)], True,
                 id="step publishes on a push"),
    pytest.param(guide_with("docker"), False, id="docker is not docs"),
    pytest.param(guide_with("equivalence"), False, id="equivalence is not vale"),
    pytest.param(same_code_with("Verify deployment identity"), False, id="deployment is not deploy"),
])
def test_names_that_set_a_claim_aside(lines, aside):
    report = report_of(*lines, reader=FakeReader())
    assert len(report.fixes) == (not aside)
    assert {key: jobs for key, (jobs, _) in groups(report).items()} == ({"by_name": 1} if aside else {})


# Each minute counts once


SKIPPED = work(60, conclusion="skipped")
#: Changes only documentation, and is replaced after 4 of its 10 minutes.
TWICE_WASTED = [run(1, "pull_request", "guide", D, at("10:00"), TESTS),
                run(2, "pull_request", "guide", A, at("10:05"), SKIPPED)]
#: Started its 15 minutes after the newer run.
STARTED_LATE = [run(3, "pull_request", "cart", B, at("10:00"), work(900, start=at("10:06"))),
                run(4, "pull_request", "cart", E, at("10:05"), SKIPPED)]


def test_a_job_with_two_causes_counts_once():
    report = report_of(*TWICE_WASTED, *STARTED_LATE, reader=FakeReader())
    assert claims(report) == [(Cause.SUPERSEDED, 1260, [(3, 4), (1, 2)]), (Cause.DOCUMENTATION_ONLY, 240, [(1, None)])]
    assert [fix.saves for fix in report.fixes] == [amount(1260, 21, "0.126"), amount(240, 4, "0.024")]
    assert [fix.runs for fix in report.fixes] == [2, 1]
    assert report.saving == amount(1500, 25, "0.150")


SIDE_BY_SIDE = [work(seconds, name, start=at("09:01", 2)) for name, seconds in (
    ("lint", 20), ("format", 25), ("test (3.11)", 540), ("test (3.12)", 540))]


@pytest.mark.parametrize(("lines", "saved"), [
    pytest.param([changed(GUIDE, *SIDE_BY_SIDE)], amount(1125, 20, "0.120"), id="short jobs and a matrix"),
    pytest.param(replaced(1, {**TESTS, "conclusion": "failure"}), amount(360, 6, "0.036"), id="failed, counted in part"),
    pytest.param([renamed(TWICE_WASTED[0], "docs"), TWICE_WASTED[1]], amount(360, 6, "0.036"),
                 id="one cause counted and another set aside"),
    pytest.param([GUIDE, run(108, "pull_request", "guide", D, at("09:20", 2), work(540, start=at("09:21", 2)))],
                 amount(1080, 18, "0.108"), id="the same commit twice"),
])
def test_a_counted_job_is_in_no_group(lines, saved):
    """What a fix saves is not offered a second time as worth a look."""
    report = report_of(*lines, reader=FakeReader())
    assert [fix.saves for fix in report.fixes] == [saved]
    assert groups(report) == {}


def test_a_job_set_aside_stays_in_its_other_groups():
    lines = [changed(GUIDE, *(work(60, name, start=at("09:01", 2)) for name in ("docs (en)", "docs (he)")))]
    report = report_of(*lines, reader=FakeReader())
    assert report.fixes == []
    assert groups(report) == {"matrix_copies": (2, 120), "by_name": (2, 120)}


def test_a_fix_that_adds_nothing_is_not_listed():
    """Skipping the whole run leaves nothing for the cancel rule to save."""
    report = report_of(*TWICE_WASTED, reader=FakeReader())
    assert claims(report) == [(Cause.DOCUMENTATION_ONLY, 600, [(1, None)])]


def late_in(path, seconds, **fields):
    return replaced(ord(path[0]), work(seconds, **fields), path=path)


def doubled_in(path, seconds):
    return [run(ord(path[0]) + 200 + index, event, "search", E, at("10:00"), work(seconds), path=path)
            for index, event in enumerate(("push", "pull_request"))]


@pytest.mark.parametrize(("lines", "expected"), [
    pytest.param(late_in("a.yml", 120, labels=UNREAD) + late_in("b.yml", 121, labels=UNREAD),
                 [(Cause.SUPERSEDED, "b.yml"), (Cause.SUPERSEDED, "a.yml")], id="billed minutes without a cost"),
    pytest.param(late_in("a.yml", 90) + late_in("b.yml", 100),
                 [(Cause.SUPERSEDED, "b.yml"), (Cause.SUPERSEDED, "a.yml")], id="seconds at equal minutes"),
    pytest.param(doubled_in("a.yml", 60) + late_in("b.yml", 60),
                 [(Cause.SUPERSEDED, "b.yml"), (Cause.DUPLICATE_TRIGGER, "a.yml")], id="cause at equal amounts"),
    pytest.param(late_in("b.yml", 60) + late_in("a.yml", 60),
                 [(Cause.SUPERSEDED, "a.yml"), (Cause.SUPERSEDED, "b.yml")], id="then the workflow file"),
    pytest.param(late_in("a.yml", 300) + late_in("b.yml", 60, labels=["macos-latest"]),
                 [(Cause.SUPERSEDED, "b.yml"), (Cause.SUPERSEDED, "a.yml")], id="cost before minutes"),
])
def test_order(lines, expected):
    fixes = report_of(*lines, default_branch="main").fixes
    assert [(fix.cause, fix.workflow) for fix in fixes] == expected
    assert [fix.rank for fix in fixes] == [1, 2]


def test_examples_are_the_three_largest():
    lines = [line for run_id, seconds in enumerate((60, 240, 120, 240), start=1)
             for line in replaced(run_id, work(seconds), head_branch=f"change-{run_id}")]
    report = report_of(*lines)
    assert claims(report) == [(Cause.SUPERSEDED, 660, [(2, 102), (4, 104), (3, 103)])]
    assert report.fixes[0].runs == 4


def test_the_total_is_the_sum_of_the_list():
    report = report_of(*EXAMPLE, reader=FakeReader())
    saves = [fix.saves for fix in report.fixes]
    assert len(saves) == 4
    assert report.saving == amount(
        sum(item.runner_seconds for item in saves), sum(item.billed_minutes for item in saves),
        sum(item.estimated_cost_usd for item in saves))


def test_input_order_does_not_matter():
    assert report_of(*reversed(EXAMPLE), reader=FakeReader()) == report_of(*EXAMPLE, reader=FakeReader())
