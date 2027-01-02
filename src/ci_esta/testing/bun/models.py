"""Typed Python contracts preserving the public Bun adapter's JSON field names."""

import re
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, Field
from pydantic.alias_generators import to_camel

from ci_esta.testing.native.models import (
    BatchExecution as BatchExecution,
)
from ci_esta.testing.native.models import (
    DeclarationAudit as DeclarationAudit,
)
from ci_esta.testing.native.models import (
    JsonContract as JsonContract,
)
from ci_esta.testing.native.models import (
    ReportContext as ReportContext,
)
from ci_esta.testing.native.models import (
    SelectionPlan as SelectionPlan,
)
from ci_esta.testing.native.models import (
    SelectionScope as SelectionScope,
)
from ci_esta.testing.native.models import (
    TestExecution as TestExecution,
)
from ci_esta.testing.native.runner import environment_patterns

#: A Bun test file name: what the inventory, the planner's module graph and plan-work's runtime check accept.
TEST_FILE = re.compile(r"[._](?:test|spec)\.[cm]?[jt]sx?$")

BUN_ENVIRONMENT_NAMES = ("package.json", "bun.lock", "bun.lockb", "bunfig*.toml", "tsconfig*.json", ".bun-version")
BUN_ENVIRONMENT_FILES = environment_patterns(BUN_ENVIRONMENT_NAMES)


class SelectionRequest(SelectionScope):
    policy_file: str = ""
    bun: str = "bun"
    preloads: list[str] = Field(default_factory=list)


class Reader(JsonContract):
    model_config = ConfigDict(strict=True)
    blob: str = Field(pattern=r"^[0-9a-f]{40}$")
    inputs: list[str]


class BunPolicy(JsonContract):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, strict=True)
    schema_version: Literal["ci-esta/bun-policy/v1"] = Field(alias="schema_version")
    scoped_roots: list[str]
    unaffected_paths: list[str]
    unaffected_roots: list[str]
    source_extensions: list[str]
    runtime_roots: list[str]
    reviewed_readers: dict[str, Reader]


class Inventory(JsonContract):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, strict=True)
    schema_version: Literal["ci-esta/bun-inventory/v1"] = Field(alias="schema_version", exclude=True)
    files: list[str] = Field(min_length=1)
    always_run_files: list[str]


class RunRequest(SelectionRequest):
    inventory_file: str
    plan_file: str | None = None
    output_directory: Path
    args: list[str] = Field(default_factory=lambda: ["--isolate", "--parallel"])
    shards: int = Field(default=1, strict=True, ge=1)
    timing_history: str | None = None
    #: Repository-relative test files that failed in the previous run: re-run first, even when unaffected.
    previous_failures: list[str] = Field(default_factory=list)
    #: Stop after the first batch when those files still fail: a fast answer, recorded as incomplete.
    stop_on_previous_failure: bool = True


class BunExecution(TestExecution):
    schema_version: Literal["ci-esta/bun-execution/v1"] = Field(default="ci-esta/bun-execution/v1", alias="schema_version")
    bun_version: str

    @property
    def report_provider(self) -> str:
        return "Bun"

    @property
    def report_work_name(self) -> str:
        return "Bun tests"

    @property
    def report_runtime(self) -> str:
        return f"Bun {self.bun_version}"
