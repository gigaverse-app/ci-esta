"""Saved runs and a checkout for the tests of `ci-esta waste`, with example runs whose waste is known by hand."""

import json
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from ci_esta.ci_observability.waste.code_history import Commit
from ci_esta.ci_observability.waste.history import RunLineV1
from ci_esta.ci_observability.waste.models import AmountV1, Cause, MissingFactV1, Plan, WasteReportV1
from ci_esta.ci_observability.waste.report import analyze

Json = dict[str, Any]
#: The value of a field that `ci-esta runs` did not read, so its line has no such key.
UNREAD = object()
CI = ".github/workflows/ci.yml"
ZERO, SEVEN, EIGHT, NINE, A, B, C, D, E, F = (character * 40 for character in "0789abcdef")


def at(clock: str, day: int = 1) -> datetime:
    """A moment in December 2026, UTC."""
    return datetime.fromisoformat(f"2026-12-{day:02}T{clock}+00:00")


def step(name: str, seconds: float = 60, conclusion: str | None = "success", **fields: Any) -> Json:
    """A step for `job`, which gives it a number and, unless `fields` has them, times."""
    return {"name": name, "seconds": seconds, "conclusion": conclusion, **fields}


def job(start: datetime, end: datetime, name: str = "tests", *, steps: Any = None, **fields: Any) -> Json:
    """A job that passed on `ubuntu-latest`; its steps follow each other from its start."""
    if steps is None:
        steps = [step(f"Run {name}", (end - start).total_seconds())]
    if steps is not UNREAD:
        steps = _timed(start, steps)
    return _read({"name": name, "status": "completed", "conclusion": "success", "run_attempt": 1,
                  "started_at": start, "completed_at": end, "labels": ["ubuntu-latest"], "steps": steps, **fields})


def work(seconds: float, name: str = "tests", *, start: datetime = at("10:06"), **fields: Any) -> Json:
    """A job by its length, for tests where its time of day does not matter."""
    return job(start, start + timedelta(seconds=seconds), name, **fields)


def run(run_id: int, event: str, branch: str, sha: str, created: datetime, *jobs: Json, **fields: Any) -> Json:
    """One line of `ci-esta runs`."""
    home = {"id": 1, "private": True}
    line = {"repository": "acme/shop", "jobs": [], "run": {
        "id": run_id, "name": "CI", "path": CI, "run_attempt": 1, "event": event, "status": "completed",
        "conclusion": "success", "created_at": created, "head_branch": branch, "head_sha": sha,
        "repository": home, "head_repository": home}}
    return changed(line, *jobs, **fields)


def one_run(*jobs: Json, **fields: Any) -> Json:
    """A pull request run, for tests where nothing but its jobs matters."""
    return run(1, "pull_request", "cart", A, at("10:00"), *jobs, **fields)


def changed(line: Json, *jobs: Json, **fields: Any) -> Json:
    """The same line with other run fields and, when any are given, other jobs."""
    run_id = line["run"]["id"]
    numbered = [{"id": run_id * 10 + index, **item} for index, item in enumerate(jobs)]
    return {**line, "run": _read({**line["run"], **fields}), "jobs": numbered or line["jobs"]}


def replaced(run_id: int, *jobs: Json, newer: Json | None = None, **both: Any) -> list[Json]:
    """A pull request run of 10:00 and the run of the next commit, 100 ids and five minutes later."""
    older = run(run_id, "pull_request", "cart", A, at("10:00"), *jobs)
    later = run(run_id + 100, "pull_request", "cart", B, at("10:05"))
    return [changed(older, **both), changed(later, **{**both, **(newer or {})})]


def save(path: Path, lines: Iterable[Json]) -> str:
    """Write the file `ci-esta runs` would and return its name."""
    path.write_text("".join(f"{json.dumps(line, default=datetime.isoformat)}\n" for line in lines), encoding="utf-8")
    return str(path)


def _read(fields: Json) -> Json:
    return {key: value for key, value in fields.items() if value is not UNREAD}


def _timed(start: datetime, steps: list[Json]) -> list[Json]:
    timed = []
    for number, item in enumerate(steps, start=1):
        fields = dict(item)
        end = start + timedelta(seconds=fields.pop("seconds"))
        timed.append({"number": number, "status": "completed", "started_at": start, "completed_at": end, **fields})
        start = end
    return timed


#: Seven runs with one example of every cause, by run id.
EXAMPLE_RUNS = {line["run"]["id"]: line for line in (
    run(101, "pull_request", "cart", A, at("10:00"), job(at("10:01"), at("10:11"))),
    run(102, "pull_request", "cart", B, at("10:05"), job(at("10:06"), at("10:16"))),
    run(103, "push", "main", C, at("10:30"), job(at("10:31"), at("10:41"))),
    run(104, "pull_request", "guide", D, at("09:00", 2), job(at("09:01", 2), at("09:10", 2))),
    run(105, "push", "search", E, at("09:00:00", 3), job(at("09:01", 3), at("09:06", 3))),
    run(106, "pull_request", "search", E, at("09:00:30", 3), job(at("09:01", 3), at("09:06", 3))),
    run(107, "push", "main", F, at("10:00", 11), job(at("10:01", 11), at("10:11", 11)),
        job(at("10:01:00", 11), at("10:01:20", 11), "lint"), job(at("10:01:00", 11), at("10:01:25", 11), "format")),
)}
EXAMPLE = list(EXAMPLE_RUNS.values())

#: The commits of `EXAMPLE`, children before parents. `c` is the squash merge of `b`, so they share a tree.
HISTORY = {
    F: Commit(at("09:59", 11), "tf", (C,)),
    E: Commit(at("08:59", 3), "te", (C,)),
    D: Commit(at("08:59", 2), "td", (C,)),
    C: Commit(at("10:29"), "tb", (ZERO,)),
    B: Commit(at("10:04"), "tb", (A,)),
    A: Commit(at("09:59"), "ta", (ZERO,)),
    ZERO: Commit(at("08:00"), "t0", ()),
}
DOCUMENTATION = ["docs/guide.md"]
CODE = ["src/a.py"]


@dataclass
class FakeReader:
    """A checkout that holds `HISTORY`. `changes` lists what differs between two trees; other pairs get `otherwise`."""

    root: Path = Path("/repo")
    tips: dict[str, str] = field(default_factory=lambda: {"main": F})
    history: dict[str, Commit] = field(default_factory=lambda: dict(HISTORY))
    changes: dict[tuple[str, str], list[str]] = field(default_factory=lambda: {("tb", "td"): DOCUMENTATION})
    otherwise: list[str] = field(default_factory=lambda: CODE)
    unreadable: Collection[tuple[str, str]] = ()
    #: What each `changed_paths` call asked.
    asked: list[Collection[tuple[str, str]]] = field(default_factory=list)

    def default_branch(self) -> str | None:
        return "main"

    def tip(self, branch: str) -> str | None:
        return self.tips.get(branch)

    def is_shallow(self) -> bool:
        return False

    def commits(self, shas: Collection[str]) -> dict[str, Commit]:
        return self.history

    def changed_paths(self, trees: Collection[tuple[str, str]]) -> dict[tuple[str, str], list[str]]:
        self.asked.append(trees)
        return {pair: self.changes.get(pair, self.otherwise) for pair in trees if pair not in self.unreadable}


def report_of(*lines: Json, reader: Any = None, default_branch: str | None = None,
              repository_private: bool | None = None, plan: Plan | None = None) -> WasteReportV1:
    return analyze([RunLineV1.model_validate(line) for line in lines], reader=reader, default_branch=default_branch,
                   repository_private=repository_private, plan=plan)


def amount(seconds: float, minutes: int, cost: str | Decimal | None, *, complete: bool = True) -> AmountV1:
    return AmountV1(runner_seconds=seconds, billed_minutes=minutes, cost_complete=complete,
                    estimated_cost_usd=None if cost is None else Decimal(cost))


def claims(report: WasteReportV1) -> list[tuple[Cause, float, list[tuple[int, int | None]]]]:
    """Each fix as its cause, the seconds it saves and its examples, each with the related run."""
    return [(fix.cause, fix.saves.runner_seconds, [(item.run_id, item.related_run_id) for item in fix.examples])
            for fix in report.fixes]


def groups(report: WasteReportV1) -> dict[str, tuple[int, float]]:
    """The jobs and seconds of each "worth a look" group."""
    return {group.key: (group.jobs, group.amount.runner_seconds) for group in report.worth_a_look}


def missing(report: WasteReportV1) -> dict[str, MissingFactV1]:
    return {item.fact: item for item in report.missing}
