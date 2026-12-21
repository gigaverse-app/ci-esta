"""
Read the jobs and steps of many workflow runs in a few GraphQL queries.

REST needs one request per run. A GraphQL query returns the jobs of 100 runs, or the steps of 50
jobs, for one point, from an hourly allowance separate from REST. Asking for steps nested inside
the runs query costs about one point per run instead, so steps are read by job ID afterwards.

Steps are slow for GitHub to read: 100 jobs with 14 steps each took 8 seconds, and GitHub stops a
query after 10. It also allows an account about 60 seconds of GraphQL work per minute, so step
queries run one at a time. Eight at once were refused for five minutes.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from threading import Lock
from typing import Any, Literal, TypeVar

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ci_esta.ci_observability.github import GitHubActionsClient, GitHubGraphQLError
from ci_esta.ci_observability.models import GitHubJobV1, GitHubPullRequestV1, GitHubRunV1
from ci_esta.testing.persistence import write_atomic_text

T = TypeVar("T")
RUN_BATCH = 100
STEP_BATCH = 50
PAGE = "pageInfo{hasNextPage endCursor}"
REPOSITORY_QUERY = "query($owner:String!,$name:String!){rateLimit{cost} repository(owner:$owner,name:$name){databaseId}}"
RUNS_QUERY = """query($ids:[ID!]!){rateLimit{cost} nodes(ids:$ids){... on WorkflowRun{id databaseId event createdAt
updatedAt workflow{name} file{path} checkSuite{status conclusion branch{name} commit{oid}}}}}"""
JOBS_QUERY = """query($ids:[ID!]!,$after:String){rateLimit{cost} nodes(ids:$ids){... on WorkflowRun{checkSuite{
checkRuns(first:100,after:$after,filterBy:{checkType:ALL}){%s nodes{
id databaseId name status conclusion startedAt completedAt detailsUrl}}}}}}""" % PAGE
STEPS_QUERY = """query($ids:[ID!]!,$after:String){rateLimit{cost} nodes(ids:$ids){... on CheckRun{
steps(first:100,after:$after){%s nodes{number name status conclusion startedAt completedAt}}}}}""" % PAGE


class JobDetail(StrEnum):
    """How much was read about each job. Every level includes the ones before it."""

    JOBS = "jobs"
    STEPS = "steps"
    RUNNERS = "runners"

    def includes(self, other: JobDetail) -> bool:
        levels = list(JobDetail)
        return levels.index(self) >= levels.index(other)


class RunHistoryV1(BaseModel):
    """
    One run in the output of `ci-esta runs`.

    The REST listing and GraphQL know different facts about a run, and each job detail level reads
    different facts about a job. A field that was not read is left unset and out of the output, so
    a reader can tell "not collected" from a value GitHub reports as null.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    repository: str
    id: int
    node_id: str = Field(exclude=True)
    name: str
    path: str | None = None
    display_title: str | None = None
    event: str | None = None
    status: str
    conclusion: str | None = None
    head_branch: str | None = None
    head_sha: str
    pull_requests: list[GitHubPullRequestV1] = Field(default_factory=list)
    run_attempt: int | None = None
    created_at: datetime
    run_started_at: datetime | None = None
    updated_at: datetime
    jobs: list[GitHubJobV1] | None = None

    @classmethod
    def from_listing(cls, repository: str, run: GitHubRunV1) -> RunHistoryV1:
        return cls.model_validate({**run.model_dump(exclude_unset=True), "repository": repository})


class CachedJobsV1(BaseModel):
    """`updated_at` is the run's own: a rerun changes it, so an older entry stops matching."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: Literal[1] = 1
    updated_at: datetime
    detail: JobDetail
    jobs: list[GitHubJobV1]


class JobCache:
    """One file per finished run. An unreadable or outdated file is a miss, never an error."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder

    def load(self, run: RunHistoryV1, detail: JobDetail) -> list[GitHubJobV1] | None:
        try:
            entry = CachedJobsV1.model_validate_json(self._path(run).read_bytes())
        except (OSError, ValidationError):
            return None
        return entry.jobs if entry.updated_at == run.updated_at and entry.detail.includes(detail) else None

    def store(self, run: RunHistoryV1, detail: JobDetail, jobs: list[GitHubJobV1]) -> None:
        # A rerun can start between reading the run and reading its jobs.
        if run.status != "completed" or any(job.status != "completed" for job in jobs):
            return
        entry = CachedJobsV1(version=1, updated_at=run.updated_at, detail=detail, jobs=jobs)
        write_atomic_text(entry.model_dump_json(exclude_unset=True), self._path(run))

    def _path(self, run: RunHistoryV1) -> Path:
        return self._folder / run.repository.lower() / f"{run.id}.json"


class RunHistoryCollector:
    """`points` counts the GraphQL points spent so far; `reused` the runs served from the cache."""

    def __init__(self, client: GitHubActionsClient, cache: JobCache, *, concurrency: int = 8,
                 notify: Callable[[str], None] = lambda _: None) -> None:
        self._client = client
        self._cache = cache
        self._concurrency = concurrency
        self._notify = notify
        self._lock = Lock()
        self.points = 0
        self.reused = 0

    def runs_by_id(self, run_ids: Sequence[int]) -> list[RunHistoryV1]:
        """Read runs known only by ID, leaving out any that do not exist."""
        owner, name = self._client.repository.split("/")
        repository_id = self._query(REPOSITORY_QUERY, {"owner": owner, "name": name})["repository"]["databaseId"]
        run_ids = list(dict.fromkeys(run_ids))
        nodes = self._nodes(RUNS_QUERY, [run_node_id(repository_id, run_id) for run_id in run_ids], RUN_BATCH,
                            self._concurrency)
        found = {node["databaseId"]: node for node in nodes if node}
        if found or not run_ids:
            return [self._run(found[run_id]) for run_id in run_ids if run_id in found]
        # Not one computed ID exists: either these runs are gone or GitHub changed its ID format.
        self._notify(f"no run matched its computed GraphQL ID; asking REST instead, {len(run_ids)} requests")
        return [run for run in self._parallel(self._run_from_rest, run_ids, self._concurrency) if run is not None]

    def with_jobs(self, runs: Sequence[RunHistoryV1], detail: JobDetail) -> list[RunHistoryV1]:
        jobs: dict[int, list[GitHubJobV1]] = {}
        todo: list[RunHistoryV1] = []
        for run in runs:
            if (cached := self._cache.load(run, detail)) is None:
                todo.append(run)
            else:
                jobs[run.id] = cached
        self.reused += len(jobs)
        fetched = self._from_rest(todo) if detail is JobDetail.RUNNERS else self._from_graphql(todo, detail)
        # Finished runs are saved as they arrive, so an interrupted investigation resumes.
        for run, found in fetched:
            self._cache.store(run, detail, found)
            jobs[run.id] = found
        return [run.model_copy(update={"jobs": jobs[run.id]}) for run in runs]

    def uncached(self, runs: Sequence[RunHistoryV1], detail: JobDetail) -> int:
        return sum(self._cache.load(run, detail) is None for run in runs)

    def _from_rest(self, runs: Sequence[RunHistoryV1]) -> Iterator[tuple[RunHistoryV1, list[GitHubJobV1]]]:
        def read(run: RunHistoryV1) -> tuple[RunHistoryV1, list[GitHubJobV1]]:
            return run, self._client.list_jobs(run.id, include_all_attempts=True)

        return self._parallel(read, runs, self._concurrency)

    def _from_graphql(self, runs: Sequence[RunHistoryV1],
                      detail: JobDetail) -> Iterator[tuple[RunHistoryV1, list[GitHubJobV1]]]:
        """Yield each run once everything asked about its jobs has arrived."""
        listed = self._connections(JOBS_QUERY, [run.node_id for run in runs], RUN_BATCH,
                                   lambda node: node["checkSuite"]["checkRuns"], self._concurrency)
        waiting: list[tuple[RunHistoryV1, list[dict[str, Any]]]] = []
        for run, checks in zip(runs, listed, strict=True):
            # An action can add its own check runs, such as a test report, to the same check suite.
            waiting.append((run, [c for c in checks if f"/actions/runs/{run.id}/job/" in (c["detailsUrl"] or "")]))
        if detail is JobDetail.JOBS:
            yield from ((run, [_job(run, check, None) for check in checks]) for run, checks in waiting)
            return
        # A skipped job never has steps, and skipped jobs are often a third of the total.
        ran = [check["id"] for _, checks in waiting for check in checks if check["conclusion"] != "SKIPPED"]
        steps = self._connections(STEPS_QUERY, ran, STEP_BATCH, lambda node: node["steps"], 1)
        for run, checks in waiting:
            yield run, [_job(run, check, [] if check["conclusion"] == "SKIPPED" else next(steps)) for check in checks]

    def _connections(self, query: str, ids: Sequence[str], batch: int,
                     select: Callable[[dict[str, Any]], dict[str, Any]],
                     concurrency: int) -> Iterator[list[dict[str, Any]]]:
        """Yield the complete list each node holds, reading further pages only where one is longer than 100."""
        for identifier, node in zip(ids, self._nodes(query, ids, batch, concurrency), strict=True):
            items: list[dict[str, Any]] = []
            while node is not None:
                connection = select(node)
                items += connection["nodes"]
                if not connection["pageInfo"]["hasNextPage"]:
                    break
                (node,) = self._read_nodes(query, [identifier], connection["pageInfo"]["endCursor"])
            yield items

    def _nodes(self, query: str, ids: Sequence[str], batch: int, concurrency: int) -> Iterator[dict[str, Any] | None]:
        batches = [ids[start:start + batch] for start in range(0, len(ids), batch)]
        for nodes in self._parallel(lambda part: self._read_nodes(query, part), batches, concurrency):
            yield from nodes

    def _read_nodes(self, query: str, ids: Sequence[str], after: str | None = None) -> list[dict[str, Any] | None]:
        """Results keep the order of `ids`, with None for a node that does not exist."""
        try:
            return self._query(query, {"ids": list(ids), "after": after} if "$after" in query else {"ids": list(ids)})["nodes"]
        except (httpx.HTTPStatusError, httpx.TransportError, GitHubGraphQLError) as error:
            # GitHub stops a query that runs too long. Half as many nodes take half the time.
            refused = isinstance(error, httpx.HTTPStatusError) and error.response.status_code < 500
            if refused or len(ids) == 1:
                raise
        middle = len(ids) // 2
        return self._read_nodes(query, ids[:middle], after) + self._read_nodes(query, ids[middle:], after)

    def _query(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        data = self._client.graphql(query, variables)
        with self._lock:
            self.points += data["rateLimit"]["cost"]
        return data

    @staticmethod
    def _parallel(action: Callable[[Any], T], items: Sequence[Any], concurrency: int) -> Iterator[T]:
        """Yield results in order as they arrive. After a failure, start nothing more."""
        pool = ThreadPoolExecutor(max_workers=concurrency)
        try:
            yield from pool.map(action, items)
        finally:
            pool.shutdown(cancel_futures=True)

    def _run(self, node: dict[str, Any]) -> RunHistoryV1:
        suite, workflow, file = node["checkSuite"], node["workflow"], node["file"]
        return RunHistoryV1(
            repository=self._client.repository, id=node["databaseId"], node_id=node["id"], name=workflow["name"],
            path=file["path"] if file else None, event=node["event"], status=suite["status"].lower(),
            conclusion=_lower(suite["conclusion"]), head_branch=suite["branch"]["name"] if suite["branch"] else None,
            head_sha=suite["commit"]["oid"], created_at=node["createdAt"], updated_at=node["updatedAt"],
        )

    def _run_from_rest(self, run_id: int) -> RunHistoryV1 | None:
        try:
            return RunHistoryV1.from_listing(self._client.repository, self._client.get_run(run_id))
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 404:
                return None
            raise


def run_node_id(repository_id: int, run_id: int) -> str:
    """
    A workflow run's GraphQL ID: `WFR_` and the msgpack of [2, repository ID, run ID].

    GitHub does not document this format. A run from the listing brings its own ID and needs no guess.
    """
    packed = b"\x93\x02" + _msgpack_integer(repository_id) + _msgpack_integer(run_id)
    return "WFR_" + base64.urlsafe_b64encode(packed).decode().rstrip("=")


def _msgpack_integer(value: int) -> bytes:
    """Msgpack stores a positive integer in the smallest size that holds it."""
    if value < 0x80:
        return bytes([value])
    marker, size = next((marker, size) for marker, size in ((0xCC, 1), (0xCD, 2), (0xCE, 4), (0xCF, 8))
                        if value < 1 << 8 * size)
    return bytes([marker]) + value.to_bytes(size, "big")


def _job(run: RunHistoryV1, check: dict[str, Any], steps: list[dict[str, Any]] | None) -> GitHubJobV1:
    """A GraphQL check run in REST's vocabulary, setting only the fields GraphQL has."""
    job = {"id": check["databaseId"], **_timing(check)}
    if run.run_attempt == 1:
        job["run_attempt"] = 1
    if steps is not None:
        job["steps"] = [{"number": step["number"], **_timing(step)} for step in steps]
    return GitHubJobV1.model_validate(job)


def _timing(node: dict[str, Any]) -> dict[str, Any]:
    return {"name": node["name"], "status": node["status"].lower(), "conclusion": _lower(node["conclusion"]),
            "started_at": node["startedAt"], "completed_at": node["completedAt"]}


def _lower(value: str | None) -> str | None:
    return value.lower() if value else None
