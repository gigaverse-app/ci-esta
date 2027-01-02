"""Typed runner-neutral contracts shared by native test selection adapters."""

from pathlib import Path
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator
from pydantic.alias_generators import to_camel

from ci_esta.ci_observability.work_selection import execution_is_complete
from ci_esta.measurements import MeasurementIdentity


class JsonContract(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class SelectionScope(JsonContract):
    """Common Git and inventory inputs for native runner selection."""

    cwd: Path = Field(default_factory=Path.cwd)
    base: str = ""
    validated_head: str = ""
    full: bool = False
    checkpoint_reason: str | None = ""
    always_run_files: list[str] = Field(default_factory=list)
    test_files: list[str] | None = None


class _SelectionOutcome(JsonContract):
    """Shared Git-proven selection fields carried by both plans and executions."""

    base: str = ""
    tested_sha: str = ""
    changed_files: list[str] = Field(default_factory=list)
    fallback: bool = False
    reason: str = "Full checkpoint requested"
    validated_head: str | None = None
    selected_files: list[str] | None = None


class SelectionPlan(_SelectionOutcome):
    mode: Literal["full", "scoped", "none"] = "full"


class BatchExecution(JsonContract):
    shard: int
    affected: bool
    exit_code: int
    duration_ms: float
    executed_files: list[str] | None
    error: str | None = None
    #: `previous-failures` runs the files that failed last time before every other batch.
    kind: Literal["batch", "previous-failures"] = "batch"
    #: Files with a failed or errored test in this batch's JUnit report; None when the report is missing.
    failed_files: list[str] | None = None

    @property
    def report_name(self) -> str:
        return (
            "previous-failures"
            if self.kind == "previous-failures"
            else f"{self.shard - 1}-{'affected' if self.affected else 'full'}"
        )


class TestExecution(_SelectionOutcome):
    """Observed native test-runner execution shared across Bun, Cargo, and future adapters."""

    __test__: ClassVar[bool] = False
    _REPORT_METADATA: ClassVar[tuple[str, ...]] = ("report_provider", "report_work_name", "report_runtime")

    mode: Literal["full", "scoped", "none", "reused"]
    tested_sha: str
    reason: str
    cpu_count: int | None = None
    workers: int | None = None
    runner_label: str | None = None
    total_files: int
    always_run_files: list[str] = Field(default_factory=list)
    executed_files: list[str] | None
    executions: list[BatchExecution] = Field(default_factory=list)
    duration_ms: float | None = None
    exit_code: int
    receipt: str | None = None
    #: Inventory files that failed in the previous run and ran first in this one.
    previous_failures: list[str] = Field(default_factory=list)
    #: `stopped`: they failed again, so the remaining batches did not run (fast answer, never a pass).
    previous_failures_outcome: Literal["none", "passed", "failed", "stopped"] = "none"

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        missing = [
            name
            for name in cls._REPORT_METADATA
            if getattr(cls, name, None) is getattr(TestExecution, name)
        ]
        if missing:
            raise TypeError(f"{cls.__name__} must define report metadata properties: {', '.join(missing)}")

    @property
    def report_provider(self) -> str:
        raise NotImplementedError

    @property
    def report_work_name(self) -> str:
        raise NotImplementedError

    @property
    def report_runtime(self) -> str:
        raise NotImplementedError

    @model_validator(mode="after")
    def _validate_previous_failures(self) -> "TestExecution":
        # Invariant: contradictory previous-failure evidence is rejected before it can reach Markdown rendering.
        if not self.previous_failures:
            return self
        if self.mode == "reused":
            raise ValueError("reused executions cannot record previous_failures")
        if self.previous_failures_outcome == "none":
            raise ValueError("previous_failures_outcome cannot be 'none' when previous_failures are recorded")
        if self.previous_failures_outcome == "passed":
            prev_set = set(self.previous_failures)
            covered_aggregate = self.executed_files is not None and prev_set.issubset(self.executed_files)
            covered_batch = any(
                batch.kind == "previous-failures"
                and batch.executed_files is not None
                and prev_set.issubset(batch.executed_files)
                for batch in self.executions
            )
            if not (covered_aggregate or covered_batch):
                raise ValueError(
                    "previous_failures_outcome cannot be 'passed' unless every previous failure was executed"
                )
        return self

    @computed_field
    @property
    def failed_files(self) -> list[str] | None:
        if any(batch.failed_files is None for batch in self.executions):
            return None
        return sorted({file for batch in self.executions for file in batch.failed_files or []})

    @computed_field
    @property
    def complete(self) -> bool:
        if not execution_is_complete(self.mode, self.executed_files, self.total_files, self.always_run_files):
            return False
        if self.selected_files is not None and (
            self.executed_files is None or not set(self.selected_files).issubset(self.executed_files)
        ):
            return False
        if self.previous_failures and self.mode != "reused":
            if self.previous_failures_outcome == "stopped":
                return False
            if self.executed_files is None or not set(self.previous_failures).issubset(self.executed_files):
                return False
        return True


class ReportContext(MeasurementIdentity):
    """Published attempt field aliased to the shared measurement identity."""

    model_config = ConfigDict(populate_by_name=True)
    run_attempt: int = Field(alias="attempt", ge=1)

    @property
    def attempt(self) -> int:
        return self.run_attempt


class DeclarationAudit(JsonContract):
    """Declarations to add, delete and merge, from one traversal of every test."""

    #: Reachable modules that name untracked inputs without a declaration; selection falls back to full.
    undeclared: list[str]
    #: Declared readers no test reaches; their declarations change no selection.
    unreached: list[str]
    #: Directories holding more than one file sidecar, which one `.gv-dependencies.yaml` can replace.
    crowded: dict[str, list[str]]
