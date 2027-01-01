"""The saved runs, and the jobs in them that used a runner."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, TextIO

from pydantic import AfterValidator, BaseModel, ConfigDict, ValidationError
from pydantic_core import PydanticCustomError

from ci_esta.ci_observability.models import GitHubJobV1, RunWithoutAttemptV1


def _with_time_zones(record: BaseModel) -> BaseModel:
    """A time without a zone names no moment, and Python refuses to compare it with one that has a zone."""
    for part in (record, *(record.steps if isinstance(record, GitHubJobV1) else ())):
        for field, value in part:
            if isinstance(value, datetime) and value.tzinfo is None:
                raise PydanticCustomError("no_time_zone", "{field} has no time zone", {"field": field})
    return record


class RunLineV1(BaseModel):
    """One line of `ci-esta runs`. A field that was not read stays unset; null is a value GitHub does not have."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    repository: str
    run: Annotated[RunWithoutAttemptV1, AfterValidator(_with_time_zones)]
    jobs: list[Annotated[GitHubJobV1, AfterValidator(_with_time_zones)]] | None = None


@dataclass(frozen=True, slots=True, eq=False)
class Work:
    """A job that used a runner. `attempt` and `ran_steps` are None when unknown."""

    run: RunWithoutAttemptV1
    job: GitHubJobV1
    started_at: datetime
    ended_at: datetime
    seconds: float
    attempt: int | None
    ran_steps: frozenset[str] | None

    @property
    def claimable(self) -> bool:
        """A person asked for every later attempt, so only a known first one is avoidable."""
        return self.attempt == 1


def read_lines(sources: Sequence[str], stdin: TextIO) -> list[RunLineV1]:
    lines = []
    for source in sources:
        with nullcontext(stdin) if source == "-" else Path(source).open(encoding="utf-8") as stream:
            lines += [_parse(text, f"{source}:{number}") for number, text in enumerate(stream, 1) if text.strip()]
    return lines


def _parse(text: str, place: str) -> RunLineV1:
    try:
        return RunLineV1.model_validate_json(text)
    except ValidationError as error:
        first = error.errors(include_url=False)[0]
        field = ".".join(map(str, first["loc"]))
        problem = f"{field}: {first['msg']}" if field else first["msg"]
        raise ValueError(f"{place}: not a line of `ci-esta runs` output: {problem}") from None


def single_repository(lines: Sequence[RunLineV1]) -> str:
    """Return the single repository name in ``lines`` or fail when empty or mixed."""
    if not lines:
        raise ValueError("no runs in the input")
    names = {line.repository.lower(): line.repository for line in reversed(lines)}
    if len(names) > 1:
        first, second = sorted(names.values())[:2]
        raise ValueError(f"the input mixes repositories {first} and {second}; report one at a time")
    return lines[0].repository


def unique_runs(lines: Iterable[RunLineV1]) -> list[RunLineV1]:
    """One line per run, oldest run first: the newest reading of it, then the most detailed one."""
    best: dict[int, RunLineV1] = {}
    for line in lines:
        known = best.get(line.run.id)
        if known is None or _freshness(line) > _freshness(known):
            best[line.run.id] = line
    return sorted(best.values(), key=lambda line: (line.run.created_at, line.run.id))


def _freshness(line: RunLineV1) -> tuple[object, int]:
    read = {fact for job in line.jobs or [] for fact in ("steps", "labels") if was_read(job, fact)}
    return line.run.updated_at or line.run.created_at, len(read) + (line.jobs is not None)


def was_read(record: BaseModel, field: str) -> bool:
    return field in record.model_fields_set


def is_unbilled(run: RunWithoutAttemptV1) -> bool:
    """GitHub does not bill Dependabot's update runs and Pages builds."""
    return (run.path or "").startswith(("dynamic/dependabot/", "dynamic/pages/"))


def worked_jobs(line: RunLineV1) -> list[Work]:
    """The jobs that used a runner. A new attempt repeats the jobs it kept, with the same times: each counts once."""
    kept: dict[tuple[object, ...], Work] = {}
    for job in sorted(line.jobs or [], key=lambda job: (job.run_attempt, job.id)):
        if (work := _work(line.run, job)) is not None:
            kept.setdefault((job.name, work.started_at, work.ended_at), work)
    return list(kept.values())


def _work(run: RunWithoutAttemptV1, job: GitHubJobV1) -> Work | None:
    started_at, ended_at, seconds = job.started_at, job.completed_at, job.wall_seconds
    never_ran = was_read(job, "steps") and not job.steps
    if job.status != "completed" or never_ran or not (started_at and ended_at and seconds):
        return None
    if was_read(job, "run_attempt"):
        attempt: int | None = job.run_attempt
    else:
        attempt = 1 if run.run_attempt == 1 else None
    steps = frozenset(step.name for step in job.steps if step.conclusion not in (None, "skipped"))
    return Work(run, job, started_at, ended_at, seconds, attempt, steps if was_read(job, "steps") else None)
