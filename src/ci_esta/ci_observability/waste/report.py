"""Puts the waste report together, with the facts that were missing for it."""

from __future__ import annotations

import shlex
from collections.abc import Iterable, Iterator, Sequence
from datetime import timedelta

from ci_esta.ci_observability.markdown import code
from ci_esta.ci_observability.waste.amounts import estimate_bill, per_30_days, price, total
from ci_esta.ci_observability.waste.causes import Claim, find_claims
from ci_esta.ci_observability.waste.code_history import CodeHistory, CodeReader
from ci_esta.ci_observability.waste.groups import worth_a_look
from ci_esta.ci_observability.waste.history import RunLineV1, Work, is_unbilled, unique_runs, was_read, worked_jobs
from ci_esta.ci_observability.waste.models import AmountV1, MissingFactV1, PeriodV1, Plan, WasteReportV1
from ci_esta.ci_observability.waste.ranking import rank_fixes

LIMITS = [
    "A saving is the most a fix can give. A cancel takes some seconds, and a job that decides to skip the rest still "
    "costs its own time.",
    "Every branch but the default one is taken as replaceable. Leave out branches where each run must finish, such as "
    "a release branch.",
    "A step can do something else on a push than on a pull request under the same name, or test only a part there. "
    "Check for that before you remove a run.",
    "A job can need documentation files, or publish them, without saying so in its name.",
    "Pull requests are taken to target the default branch.",
]


def analyze(lines: Iterable[RunLineV1], *, reader: CodeReader | None = None, default_branch: str | None = None,
            repository_private: bool | None = None, plan: Plan | None = None) -> WasteReportV1:
    every = list(lines)
    repository = _repository(every)
    unique = unique_runs(every)
    billed = [line for line in unique if not is_unbilled(line.run)]
    finished = [line for line in billed if line.run.status == "completed"]
    if not finished:
        raise ValueError("no finished runs in the input")
    works = [work for line in finished for work in worked_jobs(line)]
    private = _visibility(finished) if repository_private is None else repository_private
    prices = [price(work, private) for work in works]
    branch = default_branch or (reader.default_branch() if reader else None) or _scheduled_branch(finished)
    history = _code_history(reader, billed, branch) if reader else None
    claims: list[Claim] = []
    set_aside: list[Claim] = []
    for claim in find_claims(billed, works, branch, history):
        (set_aside if claim.is_doubtful else claims).append(claim)
    fixes = rank_fixes(claims, private)
    used, saving, period = total(prices), total(fix.saves for fix in fixes), _period(finished)
    return WasteReportV1(
        repository=repository, private=private, default_branch=branch, period=period,
        runs=len(finished), jobs=len(works), unfinished_runs=len(billed) - len(finished),
        unbilled_runs=len(unique) - len(billed), used=used, used_30_days=per_30_days(used, period),
        fixes=fixes, saving=saving, saving_30_days=per_30_days(saving, period), limits=LIMITS,
        worth_a_look=worth_a_look(works, {claim.work for claim in claims}, [claim.work for claim in set_aside], private),
        missing=[*_missing_from_runs(repository, finished, works, prices, private),
                 *_missing_from_checkout(finished, branch, reader, history)],
        bill=estimate_bill(plan, works, prices, period, private) if plan else None,
    )


def _repository(lines: Sequence[RunLineV1]) -> str:
    if not lines:
        raise ValueError("no runs in the input")
    names = {line.repository.lower(): line.repository for line in reversed(lines)}
    if len(names) > 1:
        first, second = sorted(names.values())[:2]
        raise ValueError(f"the input mixes repositories {first} and {second}; report one at a time")
    return lines[0].repository


def _code_history(reader: CodeReader, lines: Sequence[RunLineV1], branch: str | None) -> CodeHistory:
    """`lines` include the unfinished runs: their pushes moved the default branch too."""
    pushes = [line.run for line in lines if line.run.event == "push" and line.run.head_branch == branch]
    return CodeHistory(reader, {line.run.head_sha for line in lines}, branch, pushes)


def _visibility(lines: Sequence[RunLineV1]) -> bool | None:
    stated = (line.run.repository.private for line in reversed(lines) if line.run.repository)
    return next((private for private in stated if private is not None), None)


def _scheduled_branch(lines: Iterable[RunLineV1]) -> str | None:
    """GitHub starts both events on the default branch only."""
    branches = {line.run.head_branch for line in lines if line.run.event in ("schedule", "workflow_run")} - {None}
    return branches.pop() if len(branches) == 1 else None


def _period(lines: Sequence[RunLineV1]) -> PeriodV1:
    first, last = lines[0].run.created_at, lines[-1].run.created_at
    return PeriodV1(first_run_at=first, last_run_at=last, days=round((last - first) / timedelta(days=1), 1))


def _missing_from_runs(repository: str, lines: Sequence[RunLineV1], works: Sequence[Work], prices: Sequence[AmountV1],
                       private: bool | None) -> Iterator[MissingFactV1]:
    def collect(option: str) -> str:
        return f"Collect them with {code(f'ci-esta runs --repository {shlex.quote(repository)} {option}')}."

    unlisted = sum(line.jobs is None for line in lines)
    unlabelled = sum(not was_read(work.job, "labels") for work in works)
    unpriced = sum(amount.estimated_cost_usd is None for amount in prices)
    stepless = sum(work.ran_steps is None for work in works)
    unnumbered = sum(work.attempt is None for work in works)
    nameless = sum(not line.run.path for line in lines)
    of_jobs, of_runs = f"of {len(works):,} jobs", f"of {len(lines):,} runs"
    if unlisted:
        yield _fact("jobs", f"{unlisted:,} {of_runs} have no job list.", "Run `ci-esta runs` without `--no-jobs`.")
    if unlabelled:
        yield _fact("labels", f"{unlabelled:,} {of_jobs} have no runner labels, so their cost is unknown and short "
                              "jobs were not compared.", collect("--runners"))
    if unpriced > unlabelled:
        yield _fact("prices", f"{unpriced - unlabelled:,} {of_jobs} ran on runners without a known list price, so "
                              "their cost is unknown.")
    if stepless:
        yield _fact("steps", f"{stepless:,} {of_jobs} have no steps, so they were not checked for both push and pull "
                             "request, nor for the same code again.", collect("--steps"))
    if unnumbered:
        yield _fact("attempts", f"{unnumbered:,} {of_jobs} do not say which attempt they belong to, so nothing is "
                                "claimed for them.", collect("--runners"))
    if nameless:
        yield _fact("workflow", f"{nameless:,} {of_runs} name no workflow file, so nothing is claimed for them.")
    if private is None and unpriced < len(works):
        yield _fact("visibility", "The runs do not say whether the repository is private, so runners are priced as in "
                                  "a private one.", "Add `--repository-private true` or `false`.")


def _missing_from_checkout(lines: Sequence[RunLineV1], branch: str | None, reader: CodeReader | None,
                           history: CodeHistory | None) -> Iterator[MissingFactV1]:
    if branch is None:
        yield _fact("default_branch", "The default branch is unknown, so replaced pushes, runs for both push and pull "
                                      "request, and pull request code were not checked.",
                    "Add `--default-branch NAME`.")
    if reader is None or history is None:
        yield _fact("checkout", "No checkout was given, so documentation-only changes and code that passed in a pull "
                                "request were not checked.", "Add `--root PATH` with a full clone.")
        return
    shallow = reader.is_shallow()
    fetch = _fetch(reader, shallow)
    if branch is not None and history.default_tip is None:
        yield _fact("default_tip", f"The checkout has no branch {code(branch)}, so pull requests were not compared "
                                   "with it.", fetch)
    commits = {line.run.head_sha for line in lines if line.run.event in ("push", "pull_request", "merge_group")}
    if shallow:
        yield _fact("shallow", "The checkout is shallow, so older commits are unknown.", fetch)
    elif absent := len(commits - history.commits.keys()):
        yield _fact("commits", f"{absent:,} of {len(commits):,} commits are not in the checkout, so their files are "
                               "unknown. Commits that a force push replaced cannot be fetched.", fetch)
    pulls = [line.run for line in lines if line.run.event == "pull_request"]
    moved = sum(run.head_sha in history.commits and history.tested_tree(run) is None for run in pulls)
    if history.default_tip and moved:
        yield _fact("moved_base", f"{moved:,} of {len(pulls):,} pull request runs tested files that the checkout "
                                  "cannot name, mostly because the default branch had moved on. Repeats of them are "
                                  "not claimed.")
    if history.unread_changes:
        yield _fact("changes", f"{history.unread_changes:,} changes could not be read from the checkout, so they were "
                               "not checked for documentation.")


def _fetch(reader: CodeReader, shallow: bool) -> str:
    deepen = "--unshallow " if shallow else ""
    root = shlex.quote(str(reader.root))
    command = (f"git -C {root} fetch {deepen}origin '+refs/heads/*:refs/remotes/origin/*' "
               "'+refs/pull/*/head:refs/remotes/origin/pull/*'")
    return f"Run {code(command)}."


def _fact(fact: str, detail: str, remedy: str | None = None) -> MissingFactV1:
    return MissingFactV1(fact=fact, detail=detail, remedy=remedy)
