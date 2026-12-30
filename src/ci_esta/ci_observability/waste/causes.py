"""The four causes of avoidable work. Where the runs cannot tell, a job is left out of the claim."""

from __future__ import annotations

import re
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Hashable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import groupby
from operator import attrgetter
from pathlib import PurePosixPath

from ci_esta.ci_observability.models import GitHubJobV1, RunWithoutAttemptV1
from ci_esta.ci_observability.waste.code_history import CodeHistory
from ci_esta.ci_observability.waste.history import RunLineV1, Work, was_read
from ci_esta.ci_observability.waste.models import Cause
from ci_esta.timing import elapsed_seconds

#: GitHub force-stops the jobs of a cancelled run after this long.
CANCEL_LAG = timedelta(minutes=5)
#: These results mean the job did its work; a cancelled one may have tested nothing.
GAVE_RESULT = frozenset({"success", "failure", "timed_out"})

# "Build and push" often pushes only on a push, so an equal name does not prove equal work.
PUBLISHES = re.compile(r"(?<![a-z])(?:deploy|publish|push)(?![a-z])")
# Such a job may exist to check the documentation, or the title and commits of a pull request.
READS_DOCUMENTATION = re.compile(
    r"spell|typos|mkdocs|readthedocs|docusaurus|sphinx|lychee"
    r"|(?<![a-z])(?:docs?(?![a-z])|documentation|markdown|links?(?![a-z])|prose|vale(?![a-z])|prettier"
    r"|site(?![a-z])|website|pages?(?![a-z])|title|labels?(?![a-z])|labeler|commit|conventional|semantic"
    r"|changelog|licen[cs]e)")
DOUBTFUL_NAMES = {Cause.DUPLICATE_TRIGGER: PUBLISHES, Cause.SAME_CODE: PUBLISHES,
                  Cause.DOCUMENTATION_ONLY: READS_DOCUMENTATION}

TITLES = {
    Cause.SUPERSEDED: "Replaced by a newer push",
    Cause.DUPLICATE_TRIGGER: "Run for both push and pull request",
    Cause.SAME_CODE: "Same code again",
    Cause.DOCUMENTATION_ONLY: "Only documentation changed",
}
ADVICE = {
    Cause.SUPERSEDED: "Add a `concurrency` group with `cancel-in-progress: true`, so that a newer push stops the "
                      "older run.",
    Cause.DUPLICATE_TRIGGER: "Limit the `push` trigger to the default branch: the pull request runs cover the other "
                             "branches.",
    Cause.SAME_CODE: "Let the job reuse the earlier pass when the files are the same: "
                     "https://ci-esta.readthedocs.io/en/latest/docs/evidence-reuse/#reuse-after-a-merge",
    Cause.DOCUMENTATION_ONLY: "Skip the workflow for these changes with `paths-ignore`. If its checks are required, "
                              "skip its jobs instead: GitHub keeps waiting for a check whose workflow never started.",
}


@dataclass(frozen=True, slots=True)
class Claim:
    """A fix for `cause` would have left `seconds_left` of the job."""

    cause: Cause
    work: Work
    seconds_left: float = 0.0
    related_run_id: int | None = None

    @property
    def is_doubtful(self) -> bool:
        """A name suggests that the job does something the runs do not show."""
        if (pattern := DOUBTFUL_NAMES.get(self.cause)) is None:
            return False
        names = (PurePosixPath(self.work.run.path or "").name, self.work.job.name, *(self.work.ran_steps or ()))
        return any(pattern.search(name.lower()) for name in names)


def find_claims(lines: Sequence[RunLineV1], works: Sequence[Work], default_branch: str | None,
                history: CodeHistory | None) -> list[Claim]:
    """`lines` holds every billed run, oldest first, also unfinished ones; `works` the jobs of the finished ones."""
    claimable = [work for work in works if work.claimable and work.run.path]
    claims = [*_superseded(lines, claimable, default_branch), *_same_code(works, claimable, history)]
    if default_branch is not None:
        claims += _duplicate_trigger(works, claimable, default_branch)
    if history is not None:
        claims += _documentation_only(lines, claimable, history)
    return claims


def branch_line(run: RunWithoutAttemptV1) -> tuple[Hashable, ...] | None:
    """Runs with an equal key are one workflow on one branch. Two deleted forks can share a branch name."""
    deleted_fork = run.head_repository is None and was_read(run, "head_repository")
    if not run.path or not run.head_branch or deleted_fork:
        return None
    return run.path, run.head_branch, run.head_repository and run.head_repository.id


def _superseded(lines: Sequence[RunLineV1], claimable: Iterable[Work], default_branch: str | None) -> Iterator[Claim]:
    groups: dict[Hashable, list[RunLineV1]] = defaultdict(list)
    for line in lines:
        run = line.run
        on_side_branch = default_branch is not None and run.head_branch != default_branch
        if (key := branch_line(run)) and (run.event == "pull_request" or run.event == "push" and on_side_branch):
            groups[key, run.event].append(line)
    newer = {run_id: run for group in groups.values() for run_id, run in _replacements(group).items()}
    for work in claimable:
        if (by := newer.get(work.run.id)) is None:
            continue
        ran_before = elapsed_seconds(work.started_at, by.created_at) or 0.0
        if ran_before < work.seconds:
            yield Claim(Cause.SUPERSEDED, work, ran_before, by.id)


def _replacements(group: Sequence[RunLineV1]) -> dict[int, RunWithoutAttemptV1]:
    """For each run that went on, the first later run with another commit. Runs of one moment do not replace each other.

    From the newest moment backwards, so that a run whose successor has the same commit can take over the
    successor's answer. Many runs of one commit then stay linear.
    """
    newer: dict[int, RunWithoutAttemptV1 | None] = {}
    later: tuple[RunWithoutAttemptV1, RunWithoutAttemptV1 | None] | None = None
    for _, moment in groupby(reversed(group), key=attrgetter("run.created_at")):
        runs = [line.run for line in moment][::-1]
        for run in runs:
            if later is None:
                newer[run.id] = None
            elif later[0].head_sha != run.head_sha:
                newer[run.id] = later[0]
            else:
                newer[run.id] = later[1] or newer[later[0].id]
        later = runs[0], next((run for run in runs if run.head_sha != runs[0].head_sha), None)
    return {line.run.id: by for line in group if (by := newer[line.run.id]) and not _was_stopped(line, by)}


def _was_stopped(line: RunLineV1, newer: RunWithoutAttemptV1) -> bool:
    """Whether a cancel rule already ended the run, which a job that never got a runner shows too."""
    return any(job.conclusion == "cancelled" and job.completed_at is not None
               and timedelta(0) <= job.completed_at - newer.created_at <= CANCEL_LAG for job in line.jobs or [])


def _duplicate_trigger(works: Iterable[Work], claimable: Iterable[Work], default_branch: str) -> Iterator[Claim]:
    covered: dict[Hashable, tuple[set[str], int]] = {}
    for work in works:
        if work.run.event == "pull_request" and work.job.conclusion in GAVE_RESULT and (key := commit_job(work)):
            steps, run_id = covered.get(key, (set(), work.run.id))
            covered[key] = steps | (work.ran_steps or set()), min(run_id, work.run.id)
    for work in claimable:
        if work.run.event != "push" or work.run.head_branch == default_branch or not work.ran_steps:
            continue
        repeated = covered.get(commit_job(work))
        if repeated and work.ran_steps <= repeated[0]:
            yield Claim(Cause.DUPLICATE_TRIGGER, work, related_run_id=repeated[1])


def commit_job(work: Work) -> tuple[Hashable, ...] | None:
    """One job of one workflow, on one commit of one branch."""
    line = branch_line(work.run)
    return line and (*line, work.run.head_sha, work.job.name)


@dataclass(frozen=True, slots=True)
class _Pass:
    ended_at: datetime
    run_id: int
    longest_step: str


PASS_ORDER = attrgetter("ended_at", "run_id")


def _same_code(works: Iterable[Work], claimable: Iterable[Work], history: CodeHistory | None) -> Iterator[Claim]:
    """Only a push repeats a pass: a pull request run can also start for a new title or base, which its jobs may read."""
    # Indexed by the steps too, with one pass for each set, so that a job is not compared with every earlier one.
    passes: dict[Hashable, dict[frozenset[str], _Pass]] = defaultdict(dict)
    for work in works:
        if work.job.conclusion != "success" or not work.ran_steps or not (longest := _longest_step(work.job)):
            continue
        if code := _code(work.run, history):
            known = passes[work.run.path, work.job.name, code]
            found = _Pass(work.ended_at, work.run.id, longest)
            known[work.ran_steps] = min(known.get(work.ran_steps, found), found, key=PASS_ORDER)
    for work in claimable:
        steps = work.ran_steps
        if work.run.event != "push" or work.job.conclusion != "success" or not steps:
            continue
        earlier = passes.get((work.run.path, work.job.name, _code(work.run, history)), {})
        # Without the first copy's longest step, the later one rested on reused work.
        first = min((copy for copied_steps, copy in earlier.items()
                     if copy.run_id != work.run.id and copy.ended_at <= work.started_at
                     and steps <= copied_steps and copy.longest_step in steps), key=PASS_ORDER, default=None)
        if first is not None:
            yield Claim(Cause.SAME_CODE, work, related_run_id=first.run_id)


def _code(run: RunWithoutAttemptV1, history: CodeHistory | None) -> str | None:
    """An identity of the files the run worked on. GitHub tests a merge for a pull request, so its commit is none."""
    if run.event not in ("push", "pull_request", "merge_group"):
        return None
    tree = history.tested_tree(run) if history else None
    return tree or (None if run.event == "pull_request" else run.head_sha)


def _longest_step(job: GitHubJobV1) -> str | None:
    """The step that shows the job did its work. Every job has GitHub's own first step, so that one shows nothing."""
    timed = [(seconds, -step.number, step.name) for step in job.steps if step.name != "Set up job"
             and (seconds := elapsed_seconds(step.started_at, step.completed_at)) is not None]
    return max(timed)[2] if timed else None


def _documentation_only(lines: Sequence[RunLineV1], claimable: Iterable[Work], history: CodeHistory) -> Iterator[Claim]:
    bases = _tested_pushes(lines)
    changes: dict[int, tuple[tuple[str, str], int | None]] = {}
    for run in {work.run.id: work.run for work in claimable}.values():
        if run.event == "pull_request" and (base := history.main_base(run.head_sha)):
            changes[run.id] = (base, run.head_sha), None
        elif run.event == "push" and (before := _latest_before(run, bases)):
            if before.head_sha != run.head_sha and history.contains(run.head_sha, before.head_sha):
                changes[run.id] = (before.head_sha, run.head_sha), before.id
    only_documentation = history.documentation_only({pair for pair, _ in changes.values()})
    for work in claimable:
        pair, related = changes.get(work.run.id, (None, None))
        if pair in only_documentation:
            yield Claim(Cause.DOCUMENTATION_ONLY, work, related_run_id=related)


def _tested_pushes(lines: Iterable[RunLineV1]) -> dict[Hashable, list[RunWithoutAttemptV1]]:
    """The push runs with a result, oldest first. What a cancelled run held was never tested."""
    pushes: dict[Hashable, list[RunWithoutAttemptV1]] = defaultdict(list)
    for run in (line.run for line in lines):
        if run.event == "push" and run.status == "completed" and run.conclusion in GAVE_RESULT:
            pushes[branch_line(run)].append(run)
    return pushes


def _latest_before(run: RunWithoutAttemptV1,
                   pushes: dict[Hashable, list[RunWithoutAttemptV1]]) -> RunWithoutAttemptV1 | None:
    if (key := branch_line(run)) is None:
        return None
    earlier = pushes.get(key, [])
    place = bisect_left(earlier, run.created_at, key=attrgetter("created_at"))
    return earlier[place - 1] if place else None
