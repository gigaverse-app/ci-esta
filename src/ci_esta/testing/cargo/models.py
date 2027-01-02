"""Typed contracts for Cargo and cargo-nextest selection, sharding, and execution."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from ci_esta.testing.cargo_targets import CARGO_ENVIRONMENT_NAMES as CARGO_ENVIRONMENT_NAMES
from ci_esta.testing.native.models import (
    BatchExecution,
    JsonContract,
    ReportContext,
    SelectionPlan,
    SelectionScope,
    TestExecution,
)
from ci_esta.testing.native.runner import environment_patterns

__all__ = [
    "CARGO_ENVIRONMENT_FILES",
    "CARGO_ENVIRONMENT_NAMES",
    "BatchExecution",
    "CargoExecution",
    "CargoRunRequest",
    "JsonContract",
    "ReportContext",
    "SelectionPlan",
    "SelectionScope",
]

CARGO_ENVIRONMENT_FILES: list[str] = environment_patterns(CARGO_ENVIRONMENT_NAMES)


class CargoRunRequest(SelectionScope):
    """Inputs for executing Cargo / cargo-nextest tests with conservative selection."""

    manifest_path: str = "Cargo.toml"
    output_directory: Path
    profile: str = "default"
    selector: Literal["auto", "package", "module"] = "auto"
    compile_scope: Literal["affected", "workspace"] = "affected"
    cargo_selective: str = "cargo-selective"
    nextest_args: list[str] = Field(default_factory=list)
    cargo_args: list[str] = Field(default_factory=list)
    shards: int = Field(default=1, strict=True, ge=1)
    shard_index: int | None = Field(default=None, strict=True, ge=1)
    shard_plan: Path | None = None
    archive_file: str | None = None
    extract_to: Path | None = None
    timing_history: str | None = None
    previous_failures: list[str] = Field(default_factory=list)
    stop_on_previous_failure: bool = True
    run_doctests: bool = False
    always_run_targets: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_shards(self) -> CargoRunRequest:
        if self.shard_plan is None and self.shard_index is not None and self.shard_index > self.shards:
            raise ValueError(f"shard_index ({self.shard_index}) must be <= shards ({self.shards})")
        return self


class CargoExecution(TestExecution):
    """Observed Cargo / cargo-nextest execution evidence."""

    schema_version: Literal["ci-esta/cargo-execution/v1"] = Field(
        default="ci-esta/cargo-execution/v1", alias="schema_version"
    )
    cargo_version: str
    nextest_version: str
    selector_precision: Literal["module", "package", "full"] = "full"
    selected_packages: list[str] = Field(default_factory=list)
    run_doctests: bool = False
    nextest_exit_code: int = 0
    doctest_packages: list[str] = Field(default_factory=list)
    doctest_exit_code: int | None = None
    doctest_duration_ms: float | None = None

    @property
    def report_provider(self) -> str:
        return "Cargo"

    @property
    def report_work_name(self) -> str:
        return "Cargo tests"

    @property
    def report_runtime(self) -> str:
        return f"Cargo {self.cargo_version} / nextest {self.nextest_version}"
