"""Work that is worth a look, but where only a person can say whether it was wasted."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Collection, Hashable, Iterable, Sequence

from ci_esta.ci_observability.job_names import job_family
from ci_esta.ci_observability.pricing import rounded_minutes
from ci_esta.ci_observability.waste.amounts import price, total
from ci_esta.ci_observability.waste.causes import commit_job
from ci_esta.ci_observability.waste.history import Work, was_read
from ci_esta.ci_observability.waste.models import GroupV1

#: Such a job is billed at least twice its length.
SHORT_JOB_SECONDS = 30
MATRIX_COPY = re.compile(r".+? \(.+\)")


def worth_a_look(every: Sequence[Work], counted: Collection[Work], set_aside: Iterable[Work],
                 private: bool | None) -> list[GroupV1]:
    """The groups leave out the `counted` jobs, which a fix covers."""
    def group(key: str, title: str, reason: str, jobs: Sequence[Work], possible_minutes: int | None = None) -> GroupV1:
        return GroupV1(key=key, title=title, runs=len({work.run.id for work in jobs}), jobs=len(jobs),
                       amount=total(price(work, private) for work in jobs), possible_minutes=possible_minutes,
                       reason=reason)

    works = [work for work in every if work not in counted]
    merged = _side_by_side(works)
    fewer = sum(sum(rounded_minutes(work.seconds) for work in jobs) - rounded_minutes(sum(work.seconds for work in jobs))
                for jobs in merged)
    groups = (
        group("short_jobs", "Short jobs side by side",
              "Each is under 30 seconds and rounds up to a minute. As one job per run they would take "
              f"{fewer:,} fewer minutes, but they may be separate on purpose.",
              [work for jobs in merged for work in jobs], fewer),
        group("matrix_copies", "Copies of a matrix", "Which versions and systems you need is your decision.",
              _matrix_copies(works)),
        group("reruns", "Reruns", "Somebody asked for these. Many of them point to flaky tests.",
              [work for work in works if (work.attempt or 1) > 1]),
        group("failed", "Failed or timed out", "A failing job did its work.",
              [work for work in works if work.job.conclusion in ("failure", "timed_out")]),
        group("cancelled", "Cancelled",
              "What a newer push made useless is counted above. Why the rest was stopped is not in the data.",
              [work for work in works if work.job.conclusion == "cancelled"]),
        group("same_commit", "Same pull request commit again",
              "A changed title, label or base often starts these, and the job may read it.",
              # A counted job can still be the original that another one repeats.
              [work for work in _repeated_on_pull_requests(every) if work not in counted]),
        group("by_name", "Set aside because of a name",
              "These matched a cause above, but a name suggests that they publish something or read the "
              "documentation.", [work for work in dict.fromkeys(set_aside) if work not in counted]),
    )
    return [found for found in groups if found.jobs]


def _side_by_side(works: Iterable[Work]) -> list[list[Work]]:
    """Short jobs of one run and runner that started before the first of them ended: none waited for another."""
    short = [work for work in works if work.seconds < SHORT_JOB_SECONDS and was_read(work.job, "labels")]
    merged = []
    for jobs in _grouped(short, lambda work: (work.run.id, work.attempt, tuple(work.job.labels))).values():
        first_end = min(work.ended_at for work in jobs)
        together = [work for work in jobs if work.started_at < first_end]
        if len(together) > 1:
            merged.append(together)
    return merged


def _matrix_copies(works: Iterable[Work]) -> list[Work]:
    copies = [work for work in works if MATRIX_COPY.fullmatch(work.job.name)]
    matrices = _grouped(copies, lambda work: (work.run.id, job_family(work.job.name))).values()
    return [work for jobs in matrices if len({work.job.name for work in jobs}) > 1 for work in jobs]


def _repeated_on_pull_requests(works: Iterable[Work]) -> list[Work]:
    """`works` come oldest run first, so the first run that has a key is the original."""
    originals: dict[Hashable, int] = {}
    repeats = []
    for work in works:
        if work.run.event == "pull_request" and (key := commit_job(work)):
            if originals.setdefault(key, work.run.id) != work.run.id and work.claimable:
                repeats.append(work)
    return repeats


def _grouped(works: Iterable[Work], key: Callable[[Work], Hashable]) -> dict[Hashable, list[Work]]:
    groups: dict[Hashable, list[Work]] = defaultdict(list)
    for work in works:
        groups[key(work)].append(work)
    return groups
