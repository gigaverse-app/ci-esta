"""Critical-path method over an explicit, expanded workflow dependency DAG.

Observed delays are time after all declared prerequisites completed, not a claim
about runner queue causes. Execution CPM holds measured job durations constant.
"""
from __future__ import annotations

import re
from datetime import datetime
from fnmatch import fnmatchcase
from graphlib import CycleError, TopologicalSorter
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from ci_esta.ci_observability.models import GitHubJobV1


class PathNode(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str
    needs: list[str]
    conclusion: str | None
    execution_seconds: float
    delay_seconds: float
    slack_seconds: float
    observed_slack_seconds: float | None = None
    ready_offset_seconds: float | None = None
    start_offset_seconds: float | None = None
    finish_offset_seconds: float | None = None
    blocking_prerequisite: str | None = None
    handoff_delay_seconds: float | None = None
    queue_seconds: float | None = None


class CriticalPathResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    status: Literal["complete", "unavailable"]
    reason: str = ""
    elapsed_seconds: float | None = None
    execution_seconds: float | None = None
    observed_path: list[str] = Field(default_factory=list)
    execution_path: list[str] = Field(default_factory=list)
    nodes: list[PathNode] = Field(default_factory=list)


def _split_delay(
    ready: float, start: float, queued: float | None
) -> tuple[float | None, float | None]:
    """Split post-prerequisite delay into handoff (ready->queued) and runner queue (queued->start).

    INVARIANT: Returns (None, None) whenever queued is missing or contradicts [ready, start],
    so handoff_delay_seconds + queue_seconds never disagrees with delay_seconds.
    """
    if queued is None or queued < ready or queued > start:
        return None, None
    return round(queued - ready, 3), round(start - queued, 3)


def compute_observed_slack(
    order: list[str],
    expanded: dict[str, list[str]],
    durations: dict[str, float],
    waits: dict[str, float],
    finishes: dict[str, float],
    elapsed_seconds: float,
) -> dict[str, float]:
    """Compute observed slack via backward pass holding downstream delays and durations constant.

    INVARIANT: Every node on observed_path has observed_slack == 0.0 and observed_slack >= 0.0.
    """
    observed_latest_finish = dict.fromkeys(order, elapsed_seconds)
    for name in reversed(order):
        parent_limit = observed_latest_finish[name] - durations[name] - waits[name]
        for parent in expanded[name]:
            observed_latest_finish[parent] = min(observed_latest_finish[parent], parent_limit)
    return {
        name: round(max(0.0, observed_latest_finish[name] - finishes[name]), 3)
        for name in order
    }


def hydrate_observed_nodes(
    result: CriticalPathResult,
    queued_offsets: dict[str, float | None],
) -> list[PathNode]:
    """Populate observed timing/slack fields on nodes loaded from older v1 reports.

    Reuses compute_observed_slack and _split_delay so live analysis and offline replay stay identical.
    """
    if result.status != "complete" or result.elapsed_seconds is None or not result.nodes:
        return list(result.nodes)
    if all(node.observed_slack_seconds is not None and node.ready_offset_seconds is not None for node in result.nodes):
        return list(result.nodes)
    by_name = {node.name: node for node in result.nodes}
    if any(parent not in by_name for node in result.nodes for parent in node.needs):
        return list(result.nodes)
    expanded = {node.name: list(node.needs) for node in result.nodes}
    try:
        order = list(TopologicalSorter(expanded).static_order())
    except CycleError:
        return list(result.nodes)
    durations: dict[str, float] = {}
    waits: dict[str, float] = {}
    ready_offsets: dict[str, float] = {}
    start_offsets: dict[str, float | None] = {}
    finishes: dict[str, float] = {}
    blocking: dict[str, str | None] = {}
    handoffs: dict[str, float | None] = {}
    queues: dict[str, float | None] = {}
    for name in order:
        node = by_name[name]
        parents = expanded[name]
        blocking[name] = max(parents, key=lambda p: (finishes[p], p), default=None)
        ready = max((finishes[p] for p in parents), default=0.0)
        ready_offsets[name] = ready
        durations[name] = node.execution_seconds
        waits[name] = node.delay_seconds
        if node.conclusion == "skipped":
            start_offsets[name] = None
            finishes[name] = ready
            handoffs[name], queues[name] = None, None
        else:
            start = ready + node.delay_seconds
            start_offsets[name] = start
            finishes[name] = start + node.execution_seconds
            handoffs[name], queues[name] = _split_delay(ready, start, queued_offsets.get(name))
    observed_slack = compute_observed_slack(order, expanded, durations, waits, finishes, result.elapsed_seconds)
    return [
        node.model_copy(
            update={
                "observed_slack_seconds": (
                    node.observed_slack_seconds if node.observed_slack_seconds is not None else observed_slack[node.name]
                ),
                "ready_offset_seconds": (
                    node.ready_offset_seconds if node.ready_offset_seconds is not None else round(ready_offsets[node.name], 3)
                ),
                "start_offset_seconds": (
                    node.start_offset_seconds
                    if node.start_offset_seconds is not None
                    else (round(start_offsets[node.name], 3) if start_offsets[node.name] is not None else None)
                ),
                "finish_offset_seconds": (
                    node.finish_offset_seconds if node.finish_offset_seconds is not None else round(finishes[node.name], 3)
                ),
                "blocking_prerequisite": (
                    node.blocking_prerequisite if node.blocking_prerequisite is not None else blocking[node.name]
                ),
                "handoff_delay_seconds": (
                    node.handoff_delay_seconds if node.handoff_delay_seconds is not None else handoffs[node.name]
                ),
                "queue_seconds": (
                    node.queue_seconds if node.queue_seconds is not None else queues[node.name]
                ),
            }
        )
        for node in result.nodes
    ]


def _literal_length(pattern: str) -> int:
    """Characters a pattern matches literally; `[*]` is one escaped character."""
    return sum(token not in ("*", "?") for token in re.findall(r"\[[^]]*\]|.", pattern))


def analyze(created_at: datetime | None, jobs: list[GitHubJobV1],
            dependencies: dict[str, list[str]], gates: list[str]) -> CriticalPathResult:
    """Reject ambiguous/incomplete evidence while leaving the ordinary report useful."""
    try:
        if created_at is None:
            raise ValueError("Run attempt start timestamp is unavailable")
        return _analyze(created_at, jobs, dependencies, gates)
    except (ValueError, CycleError) as error:
        return CriticalPathResult(status="unavailable", reason=str(error))


def _analyze(created_at, jobs, dependencies, gates):
    if not gates or not dependencies:
        raise ValueError("Explicit job dependencies and Actions gates are required")
    by_name = {job.name: job for job in jobs}
    if len(by_name) != len(jobs) or len({job.run_attempt for job in jobs}) != 1:
        raise ValueError("Duplicate job names or mixed run attempts")
    # Each observed job belongs to the most specific pattern it matches: a literal
    # name beats an expression wildcard such as `${{ matrix.name }}`.
    owners, ambiguous = {}, {}
    for name in by_name:
        candidates = [pattern for pattern in dependencies if fnmatchcase(name, pattern)]
        best = max(map(_literal_length, candidates), default=0)
        top = [pattern for pattern in candidates if _literal_length(pattern) == best]
        if len(top) == 1:
            owners[name] = top[0]
        elif top:
            ambiguous[name] = top
    # A report can run immediately after the gate, before GitHub has created
    # downstream publishing jobs. Only the gate's complete ancestry is needed.
    required_patterns = set()
    pending = [pattern for pattern in dependencies
               if any(fnmatchcase(gate, pattern) for gate in gates)]
    while pending:
        pattern = pending.pop()
        if pattern in required_patterns:
            continue
        if pattern not in dependencies:
            raise ValueError(f"Undeclared prerequisite {pattern}")
        required_patterns.add(pattern)
        pending.extend(dependencies[pattern])
    dependencies = {pattern: parents for pattern, parents in dependencies.items()
                    if pattern in required_patterns}
    for name, patterns in ambiguous.items():
        if required_patterns.intersection(patterns):
            raise ValueError(f"Overlapping job patterns for {name}")
    matches = {pattern: sorted(name for name, owner in owners.items() if owner == pattern)
               for pattern in dependencies}
    if any(not names for names in matches.values()):
        raise ValueError("A declared job pattern did not match observed jobs")
    expanded = {}
    for pattern, names in matches.items():
        for name in names:
            parents = dependencies[pattern]
            if any(parent not in matches for parent in parents):
                raise ValueError(f"Undeclared prerequisite for {name}")
            expanded[name] = sorted({item for parent in parents for item in matches[parent]})
    if any(gate not in expanded for gate in gates):
        raise ValueError("A required gate is missing from the declared graph")
    order = list(TopologicalSorter(expanded).static_order())
    relevant = set(gates)
    for name in reversed(order):
        if name in relevant:
            relevant.update(expanded[name])
    order = [name for name in order if name in relevant]
    durations, waits, finishes, earliest, observed_parent, execution_parent = {}, {}, {}, {}, {}, {}
    ready_offsets, start_offsets, handoffs, queues = {}, {}, {}, {}
    for name in order:
        item, parents = by_name[name], expanded[name]
        observed_parent[name] = max(parents, key=lambda p: (finishes[p], p), default=None)
        execution_parent[name] = max(parents, key=lambda p: (earliest[p], p), default=None)
        ready = max((finishes[p] for p in parents), default=0.0)
        ready_offsets[name] = ready
        if item.conclusion == "skipped":
            duration, delay, finish = 0.0, 0.0, ready
            start_offsets[name] = None
            handoffs[name], queues[name] = None, None
        else:
            if item.status != "completed" or item.started_at is None or item.completed_at is None:
                raise ValueError(f"Incomplete timestamps for {name}")
            start = (item.started_at - created_at).total_seconds()
            finish = (item.completed_at - created_at).total_seconds()
            if start < ready or finish < start:
                raise ValueError(f"Timestamps contradict declared dependencies for {name}")
            duration, delay = finish - start, start - ready
            start_offsets[name] = start
            queued = (item.created_at - created_at).total_seconds() if item.created_at is not None else None
            handoffs[name], queues[name] = _split_delay(ready, start, queued)
        durations[name], waits[name], finishes[name] = duration, delay, finish
        earliest[name] = max((earliest[p] for p in parents), default=0.0) + duration
    observed_gate = max(gates, key=lambda n: (finishes[n], n))
    execution_gate = max(gates, key=lambda n: (earliest[n], n))
    elapsed = finishes[observed_gate]
    makespan = earliest[execution_gate]
    latest_finish = dict.fromkeys(order, makespan)
    for name in reversed(order):
        for parent in expanded[name]:
            latest_finish[parent] = min(latest_finish[parent], latest_finish[name] - durations[name])
    observed_slack = compute_observed_slack(order, expanded, durations, waits, finishes, elapsed)

    def chain(last, predecessors):
        result = []
        while last is not None:
            result.append(last)
            last = predecessors[last]
        return list(reversed(result))

    return CriticalPathResult(
        status="complete", elapsed_seconds=elapsed, execution_seconds=makespan,
        observed_path=chain(observed_gate, observed_parent), execution_path=chain(execution_gate, execution_parent),
        nodes=[PathNode(name=name, needs=expanded[name], conclusion=by_name[name].conclusion,
                        execution_seconds=durations[name], delay_seconds=waits[name],
                        slack_seconds=max(0, latest_finish[name] - earliest[name]),
                        observed_slack_seconds=observed_slack[name],
                        ready_offset_seconds=round(ready_offsets[name], 3),
                        start_offset_seconds=(round(start_offsets[name], 3) if start_offsets[name] is not None else None),
                        finish_offset_seconds=round(finishes[name], 3),
                        blocking_prerequisite=observed_parent[name],
                        handoff_delay_seconds=handoffs[name],
                        queue_seconds=queues[name]) for name in order],
    )
