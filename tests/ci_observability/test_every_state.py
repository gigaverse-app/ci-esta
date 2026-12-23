"""Every combination of a small run, checked against rules and not wording: the page never says more than it was told."""

import html
import re
from collections import Counter
from datetime import timedelta
from itertools import product

import pytest

from ci_esta.ci_observability.board import Board
from ci_esta.ci_observability.brand import GREEN, RED
from ci_esta.ci_observability.lane_decisions import LANES_EXTENSION
from ci_esta.ci_observability.models import (
    ActionsJobGateSelectorV1,
    CommitStatusGateSelectorV1,
    GitHubCommitStatusV1,
    GitHubRunV1,
)
from ci_esta.ci_observability.report import build_report
from tests.ci_observability.board_pages import HEAD, START, job, lane

SAYS = {"success": "passed", "failure": "failed", "cancelled": "was cancelled", "skipped": "was skipped"}
#: (conclusion, start known, end known); no conclusion is a job GitHub still lists as open.
JOBS = [*product(("success", "failure", "cancelled"), (True, False), (True, False)), ("skipped", False, False),
        (None, True, False), (None, False, False)]
JOBS = [state for state in JOBS if state[:2] != ("success", True) or state[2]]
CLOCKS = {"Alpha": (10, 73), "Beta": (20, 127), "Status": (None, 151)}
GATES = [(), ("Alpha",), ("Alpha", "Beta"), ("Alpha", "Missing"), ("Missing",), ("Alpha", "runner"), ("Status",), ("Alpha", "Status")]
TIME = r"(?:\d+m \d+s|\d+m|\d+s)"
OWNER = r"First job|A job|Required check|All required checks|The last of \d required checks that did not pass|CI|Alpha|Beta|Missing|Status|runner"
CLAIM = re.compile(rf"({OWNER})(?: and \d other jobs?)? (failed|passed|was cancelled|were cancelled|was skipped)(?: at ({TIME})| ({TIME}) later)?")
NO_CLAIM = re.compile(r"no required check proves a pass|did not pass|CI ended \(\w+\)|No listed job failed\.")


def seconds(text):
    return sum(int(number) * {"m": 60, "s": 1}[unit] for number, unit in re.findall(r"(\d+)([ms])", text))


def a_job(name, state):
    conclusion, started, ended = state
    start, end = CLOCKS[name]
    made = job(name, 0, start if started else None, end if conclusion else None, conclusion or "success")
    return made if ended or conclusion is None else made.model_copy(update={"completed_at": None})


def a_page(run, states, gates, decision, status="failure"):
    selectors = [CommitStatusGateSelectorV1(kind="commit_status", context=name) if name == "Status" else
                 ActionsJobGateSelectorV1(kind="actions_job", **{"runner_name" if name == "runner" else "job_name": name}) for name in gates]
    jobs = [a_job(name, state) for name, state in states.items()]
    extensions = {LANES_EXTENSION: {"schema": "ci-esta/lanes/v1", "repository": "org/repo", "run_id": 431, "run_attempt": 1,
                                    "head_sha": HEAD, "planner_job": "Plan", "lanes": [lane("beta", "Beta", decision)]}}
    if run is None:
        jobs.append(job("Report", 0, 130, job_id=77))
        extensions["ci-esta.publisher-job-id"] = 77
    else:
        extensions["ci-esta.run-conclusion"] = run
    report = build_report(
        repository="org/repo", pull_request_number=1, latest_jobs=jobs, billing_jobs=[], gate_selectors=selectors,
        run=GitHubRunV1(id=431, run_attempt=1, head_sha=HEAD, name="CI", status="completed" if run else "in_progress", created_at=START,
                        run_started_at=START),
        commit_statuses=[GitHubCommitStatusV1(id=1, context="Status", state=status, created_at=START,
                                              updated_at=START + timedelta(seconds=CLOCKS["Status"][1]))],
        observed_at=START + timedelta(seconds=600), extensions=extensions)
    return "\n".join(Board(report).render())


def broken_rules(sticky, run, states, gates, status="failure"):
    """The rules this page breaks, worked out from what the page was told and never from the code that wrote it."""
    ended = {name: state[0] for name, state in states.items()}
    clock = {name: CLOCKS[name][1] for name, state in states.items() if state[0] not in (None, "skipped") and state[2]}
    required = {name: status if name == "Status" else ended.get(name) for name in gates}
    clock |= {"Status": CLOCKS["Status"][1]} if "Status" in gates else {}
    failed, passed = [name for name in ended if ended[name] == "failure"], bool(gates) and set(required.values()) == {"success"}
    top = html.unescape(re.sub(r"<[^>]*>", " ", sticky.split("<table>")[0].replace("</h3>", ". ")))
    top = re.sub(r"\s+", " ", top).replace(" .", ".")
    title = re.sub(r"<[^>]*>", "", next(line for line in sticky.splitlines() if line.startswith("<h3>"))).strip()

    # 1. Green says that everything known passed, that nothing required is unknown, and that the run did not end badly.
    green = passed and run in (None, "success") and set(ended.values()) <= {"success", "skipped"}
    if green != ("-pass.svg" in sticky) or green != title.startswith("Passed"):
        yield "1 green"
    badges = dict(re.findall(r'alt="([^"]*)" src="https://img.shields.io/badge/[^"]*-([0-9A-F]{6})[?]', sticky))
    if green != (GREEN in badges.values()) or green != any(alt.startswith("CI gates passed: ") or alt == "CI gates: passed" for alt in badges):
        yield "1 green badge"
    if ("-fail.svg" in sticky) != (RED in badges.values()):
        yield "1 red badge"
    if green and "Status" not in gates and all(name in clock for name in gates) and seconds(next(iter(badges)).partition(": ")[2]) != max(clock[name] for name in gates):
        yield "3 badge time"
    if run == "failure" and not failed and "failure" not in required.values() and not re.search(r"CI failed|CI ended \(failure\)", top):
        yield "1 the run's failure is not mentioned"
    if ("-fail.svg" in sticky) != (not passed and (bool(failed) or "failure" in required.values() or run == "failure")):
        yield "1 red"
    if failed and not any(name in top for name in failed):
        yield "1 the failed job is not named"

    # 2. An outcome belongs to something that ended that way. 3. A time belongs to the thing beside it.
    rest = top
    for claim in CLAIM.finditer(top):
        owner, says, at, later = claim.groups()
        if owner in ("First job", "A job"):
            who = {name: ended[name] for name in failed}
        elif owner.startswith("The last of"):
            bad = [name for name in gates if required[name] not in (None, "success")]
            who = {name: required[name] for name in bad if clock.get(name) == max(clock.get(each, 999) for each in bad)}
        elif owner == "CI":
            who = {"CI": run}
        else:
            who = required if "required" in owner.lower() else {owner: ended.get(owner) or required.get(owner)}
        fits = [name for name, outcome in who.items() if SAYS.get(outcome or "") == says.replace("were", "was")]
        if not fits or owner.startswith("All") and not passed:
            yield f"2 '{owner} {says}'"
        if owner == "First job" and (failed != [name for name in failed if name in clock] or run and None in ended.values() or seconds(at or "") != min(clock[name] for name in failed)):
            yield "3 first"
        if at and seconds(at) not in [clock.get(name) for name in fits]:
            yield f"3 '{owner} at'"
        if later and seconds(later) not in [clock.get(name, 0) - clock.get(first, 0) for name in fits for first in failed]:
            yield "3 later"
        rest = rest.replace(claim[0], "", 1)
    if whole := re.search(rf"Passed in ({TIME})", rest):
        rest = rest.replace(whole[0], "")
        if seconds(whole[1]) != max(clock.get(name, 999) for name in gates):
            yield "3 passed in"
    rest = NO_CLAIM.sub("", rest).replace("Passed.", "")
    if left := re.search(rf"failed|cancelled|passed|\b{TIME}\b", rest):
        yield f"2 or 3 '{left[0]}' without an owner"

    # 4. An incomplete list does not prove that nothing failed.
    if re.search(r"No (listed )?job (had )?failed", top) and (failed or None in ended.values() or "No job" in top):
        yield "4 no job had failed"
    # 5. Nothing is said of a required check when none is configured.
    if not gates and re.search(r"[Rr]equired checks? (failed|passed|was|were|that did not)", top):
        yield "5 a required check that is not configured"

    # 2 and 3 again, in the rows: each job's icon, words and time are its own.
    for row in sticky.split("<tr>"):
        if found := re.search(r'alt="([^"]*)"> <b>(Alpha|Beta)</b> · (.*?)(?:<br>|</td>)', row):
            alt, name, words = found.groups()
            outcome, begun, over = states.get(name, (None, False, False))
            if name in ended and alt not in {None: ("not finished", "rested")}.get(outcome, (SAYS.get(outcome or ""), "not run" if outcome == "skipped" else "", "rested" if outcome == "skipped" else "")):
                yield f"2 row icon {alt!r} for {outcome}"
            if "rested" in words and outcome not in (None, "skipped"):
                yield f"2 row rested for {outcome}"
            if "not run" in words and outcome != "skipped":
                yield f"2 row not run for {outcome}"
            took = re.match(rf"<b>({TIME})</b>", words)
            if took and (not (begun and over) or seconds(took[1]) != CLOCKS[name][1] - CLOCKS[name][0]):
                yield "3 row time"
            if begun and over and outcome and not took:
                yield "3 row time missing"


@pytest.mark.parametrize("run", [None, "success", "failure", "cancelled"])
def test_no_combination_of_known_missing_and_conflicting_facts_makes_the_page_say_more_than_it_was_told(run) -> None:
    broken, example, pages = Counter(), {}, 0
    for alpha, beta, gates in product(JOBS, [*JOBS, "not listed"], GATES):
        states = {"Alpha": alpha} | ({} if beta == "not listed" else {"Beta": beta})
        for decision, status in product((None, "no_pr_runs"), ("success", "failure") if "Status" in gates else ("failure",)):
            sticky = a_page(run, states, gates, decision, status)
            pages += 1
            for rule in broken_rules(sticky, run, states, gates, status):
                broken[rule] += 1
                example.setdefault(rule, (states, gates, decision, status, re.sub(r"<[^>]*>", " ", sticky)[:300]))
    assert pages > 2_000
    assert not broken, "\n".join(f"{times} pages: {rule}, such as {example[rule]}" for rule, times in broken.most_common())
