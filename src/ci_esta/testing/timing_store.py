"""Validated, atomic timing history for CLI and immutable artifact consumers.

Local read/merge/write is locked. Distributed writers publish separate snapshots;
readers merge *all* available snapshots, never just the last finisher's snapshot.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Self

from filelock import FileLock
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from ci_esta.git import tracked_files
from ci_esta.testing.junit import LearnedTimings, learn_junit_timings, write_learned_timings
from ci_esta.testing.persistence import write_atomic_text
from ci_esta.testing.report_dialects import DIALECTS, ReportDialect, get_dialect
from ci_esta.testing.timing_history import Observation, load_observations, merge_observations, owner


def observation_stamp(observed_at: datetime, run_id: int = 0, attempt: int = 0) -> str:
    """Use source observation time, never artifact download or merge time."""
    if observed_at.tzinfo is None or run_id < 0 or attempt < 0:
        raise ValueError("observation time must include a timezone and identifiers must be nonnegative")
    return f"{observed_at.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%S.%fZ}/{run_id:020d}/{attempt:010d}"


class ImportedTimingSource(BaseModel):
    """Audit attribution; never a validation receipt."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    pull_request: int
    head_sha: str
    merge_commit_sha: str
    run_id: int
    attempt: int
    workflow: str
    artifact_ids: set[int]


class TimingHistory(BaseModel):
    """One environment's checkpoint. Inventory ordering is independent of download order."""

    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    key: str = Field(min_length=1)
    dialect: str = Field(default="pytest", min_length=1)
    observations: dict[str, Observation] = Field(default_factory=dict)
    inventory_stamp: str = ""
    inventory_at: AwareDatetime = datetime(1970, 1, 1, tzinfo=timezone.utc)
    tracked_files: set[str] = Field(default_factory=set)
    # Keep deletion tombstones after expiry: a delayed concurrent snapshot must
    # not resurrect a file whose retention period has already elapsed.
    removed_files: dict[str, AwareDatetime] = Field(default_factory=dict)
    covered_artifact_ids: set[int] = Field(default_factory=set)
    producer_run_id: int = 0
    producer_attempt: int = 0
    imports: dict[str, ImportedTimingSource] = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid_measurements(self) -> Self:
        get_dialect(self.dialect)
        for name, value in self.observations.items():
            if not name or not math.isfinite(value.seconds) or value.seconds < 0 or not value.stamp:
                raise ValueError("history requires named, finite nonnegative, stamped observations")
        return self

    def expire(self, now: datetime) -> None:
        # Git restoration resets the deletion grace even when a partial run
        # does not measure the file and its previous observations have expired.
        for file in self.tracked_files:
            self.removed_files.pop(file, None)
        for file in {owner(node) for node in self.observations}:
            if file not in self.tracked_files:
                self.removed_files.setdefault(file, self.inventory_at)
        self.observations, _ = load_observations(
            {"observations": {node: asdict(value) for node, value in self.observations.items()},
             "removed_files": {file: since.isoformat() for file, since in self.removed_files.items()}},
            self.tracked_files, now,
        )

    def export(self, output: Path) -> None:
        durations: dict[str, float] = {}
        for node, value in self.observations.items():
            file = owner(node)
            durations[file] = durations.get(file, 0) + value.seconds
        write_learned_timings(LearnedTimings(durations=durations, unmapped_cases=0, skipped_cases=0), output)


def combine_histories(states: list[TimingHistory], key: str, now: datetime) -> TimingHistory:
    """Reconcile independent writers using the shared complete-file merge contract."""
    if any(state.key != key for state in states):
        raise ValueError("history key mismatch; use a separate history path for each environment")
    if len({state.dialect for state in states}) > 1:
        raise ValueError("history dialect mismatch; keep separate history keys for different runners")
    if not states:
        return TimingHistory(key=key)
    latest = max(states, key=lambda state: state.inventory_stamp)
    result = latest.model_copy(deep=True)
    result.observations = {}
    result.removed_files = _reconcile_removals(states)
    result.covered_artifact_ids = set().union(*(state.covered_artifact_ids for state in states))
    result.imports = {}
    for state in states:
        for identity, source in state.imports.items():
            if identity in result.imports and result.imports[identity] != source:
                raise ValueError("conflicting provenance for one immutable timing import")
            result.imports[identity] = source
        by_stamp: dict[str, dict[str, float]] = {}
        for node, value in state.observations.items():
            by_stamp.setdefault(value.stamp, {})[node] = value.seconds
        for stamp, values in sorted(by_stamp.items()):
            merge_observations(result.observations, values, stamp)
    result.expire(now)
    return result


def _reconcile_removals(states: list[TimingHistory]) -> dict[str, datetime]:
    """Keep earliest removal after the last observed presence, across all writers."""
    ordered = sorted(states, key=lambda state: state.inventory_stamp)
    last_present = {file: state for state in ordered for file in state.tracked_files}
    known = set().union(*(state.removed_files.keys() for state in states))
    known.update(owner(node) for state in states for node in state.observations)
    removed: dict[str, datetime] = {}
    for state in ordered:
        for file in known - state.tracked_files:
            present = last_present.get(file)
            if present is not None and state.inventory_stamp <= present.inventory_stamp:
                continue
            since = state.removed_files.get(file, state.inventory_at)
            if present is not None and since < present.inventory_at:
                since = state.inventory_at
            # A newer independent inventory cannot reset an existing deletion's
            # grace. A later presence, above, invalidates earlier deletion clocks.
            removed[file] = min(removed.get(file, since), since)
    return removed


def tracked_test_files(
    working_directory: Path,
    dialect: ReportDialect,
    inventory: Path | None = None,
) -> set[str]:
    """Inventory the entire checkout for a runner dialect, independently of the selected subset."""
    if inventory is not None:
        return {line.strip() for line in inventory.read_text().splitlines() if line.strip()}
    return set(tracked_files(working_directory, *dialect.pathspecs))


def tracked_python_files(working_directory: Path, inventory: Path | None = None) -> set[str]:
    """Inventory the entire checkout, independently of the selected test subset."""
    return tracked_test_files(working_directory, DIALECTS["pytest"], inventory)


def write_history(state: TimingHistory, path: Path) -> None:
    write_atomic_text(state.model_dump_json(indent=2) + "\n", path)


def learn_complete_files(
    reports: list[Path],
    complete_files: bool,
    working_directory: Path = Path("."),
    *,
    dialect: ReportDialect = DIALECTS["pytest"],
) -> LearnedTimings:
    if not complete_files:
        raise ValueError("retention requires --complete-files; partial cases within a file cannot replace its cost")
    return learn_junit_timings(reports, working_directory, dialect=dialect)


def learn_with_history(
    reports: list[Path], *, history: Path, key: str, output: Path,
    complete_files: bool, observed_at: datetime, working_directory: Path = Path("."),
    inventory: Path | None = None, snapshots: Sequence[TimingHistory] = (),
    run_id: int = 0, attempt: int = 0, dialect: ReportDialect = DIALECTS["pytest"],
) -> LearnedTimings:
    """Validate before mutation; retain untouched files and reject stale observations.

``complete_files`` is the caller's declaration that it ran every case belonging
to each observed file in this lane. JUnit alone cannot prove absence of -k/-m
or node-level selection. Different fixed marker lanes require different keys.
    """
    learned = learn_complete_files(reports, complete_files, working_directory, dialect=dialect)
    tracked = tracked_test_files(working_directory, dialect, inventory)
    stamp = observation_stamp(observed_at, run_id, attempt)
    history.parent.mkdir(parents=True, exist_ok=True)
    if history.resolve() == output.resolve():
        raise ValueError("history and duration output must be different files")
    # Hold the lock across loading, merging and both atomic writes. Two local
    # producers must not independently read and then overwrite the same state.
    with FileLock(str(history) + ".lock", timeout=60):
        states = list(snapshots)
        if history.exists():
            states.append(TimingHistory.model_validate_json(history.read_bytes()))
        now = datetime.now(timezone.utc)
        state = combine_histories(states, key, now)
        if states and state.dialect != dialect.name:
            raise ValueError("history dialect mismatch; keep separate history keys for different runners")
        state.dialect = dialect.name
        if stamp > state.inventory_stamp:
            state.inventory_stamp = stamp
            state.inventory_at = observed_at
            state.tracked_files = tracked
        merge_observations(state.observations, learned.durations, stamp)
        state.producer_run_id = run_id
        state.producer_attempt = attempt
        state.expire(now)
        write_history(state, history)
        state.export(output)
    return learned
