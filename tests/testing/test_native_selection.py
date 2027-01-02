"""Verify the runner-neutral native selection core independently of Bun."""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pytest
from pydantic import Field
from pytest_selective.ci import Lane
from selective_deps import DependencyDeclarationError

from ci_esta.testing.bun import graph as bun_graph
from ci_esta.testing.bun import models as bun_models
from ci_esta.testing.bun import report as bun_report
from ci_esta.testing.bun import selection as bun_selection
from ci_esta.testing.native import lanes as native_lanes
from ci_esta.testing.native import models as native_models
from ci_esta.testing.native import report as native_report
from ci_esta.testing.native import runner as native_runner
from ci_esta.testing.native import selection as native_selection
from tests.testing.git_repo import commit, write


@dataclass(frozen=True)
class FakeCargoRunner:
    """Minimal non-Bun NativeRunner proving the core needs no Bun-specific hooks."""

    edges: Mapping[str, set[str]]
    setup_edges: Mapping[str, set[str]] = None  # type: ignore[assignment]
    graph_error: Exception | None = None
    name: str = "cargo"
    environment: tuple[str, ...] = ("Cargo.toml", "Cargo.lock", ".cargo/config.toml")

    def tests(self, repo: Path, files: set[str]) -> list[str]:
        return sorted(path for path in files if path.endswith("_test.rs"))

    def graph(self, repo: Path, tests: list[str], files: set[str]) -> native_runner.InputGraph:
        if self.graph_error is not None:
            raise self.graph_error
        return native_runner.InputGraph(
            inputs={test: set(self.edges.get(test, {test})) for test in tests},
            setup={unit: set(deps) for unit, deps in (self.setup_edges or {}).items()},
            source="Cargo dependency graph and shared dependency declarations",
        )

    def unexplained(self, changed: set[str], graph: native_runner.InputGraph, files: set[str]) -> list[str]:
        modeled = set().union(*graph.inputs.values(), *graph.setup.values()) if (graph.inputs or graph.setup) else set()
        return sorted(path for path in changed - modeled if not path.endswith((".rs", ".md")))


class FakeCargoExecution(native_models.TestExecution):
    schema_version: Literal["ci-esta/cargo-execution/v1"] = Field(
        default="ci-esta/cargo-execution/v1", alias="schema_version"
    )
    cargo_version: str

    @property
    def report_provider(self) -> str:
        return "Cargo"

    @property
    def report_work_name(self) -> str:
        return "Cargo tests"

    @property
    def report_runtime(self) -> str:
        return f"Cargo {self.cargo_version}"


@pytest.fixture
def cargo_repo(tmp_path: Path) -> tuple[Path, str, FakeCargoRunner]:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, "Cargo.toml", "[workspace]\nmembers = ['crates/a', 'crates/b']\n")
    write(tmp_path, "crates/a/src/lib.rs", "pub fn a() -> i32 { 1 }\n")
    write(tmp_path, "crates/b/src/lib.rs", "pub fn b() -> i32 { 2 }\n")
    write(tmp_path, "crates/a/tests/unit_test.rs", "fn test_a() {}\n")
    write(tmp_path, "crates/b/tests/feature_test.rs", "fn test_b() {}\n")
    write(tmp_path, "README.md", "# Rust workspace\n")
    base = commit(tmp_path)
    runner = FakeCargoRunner(
        edges={
            "crates/a/tests/unit_test.rs": {"crates/a/tests/unit_test.rs", "crates/a/src/lib.rs"},
            "crates/b/tests/feature_test.rs": {"crates/b/tests/feature_test.rs", "crates/b/src/lib.rs"},
        }
    )
    return tmp_path, base, runner


def test_proven_changes_requires_clean_tree_and_valid_base(cargo_repo):
    repo, base, _ = cargo_repo
    write(repo, "crates/a/src/lib.rs", "pub fn a() -> i32 { 2 }\n")
    head = commit(repo)
    proven = native_selection.proven_changes(repo, base)
    assert proven.base == base
    assert proven.tested_sha == head
    assert proven.paths == ["crates/a/src/lib.rs"]

    write(repo, "crates/a/src/lib.rs", "// dirty\n")
    with pytest.raises(ValueError, match="Tracked worktree differs"):
        native_selection.proven_changes(repo, base)


@pytest.mark.parametrize(
    ("path", "content", "expected_mode", "expected_selected"),
    [
        ("README.md", "# Docs\n", "none", ["crates/b/tests/feature_test.rs"]),
        ("crates/a/src/lib.rs", "pub fn a() -> i32 { 9 }\n", "scoped", ["crates/a/tests/unit_test.rs", "crates/b/tests/feature_test.rs"]),
        ("Cargo.toml", "[workspace]\n", "full", None),
        ("crates/a/Cargo.toml", "[package]\n", "full", None),
        (".cargo/config.toml", "[build]\n", "full", None),
        ("data/unmodeled.bin", "bytes", "full", None),
    ],
)
def test_select_affected_handles_scoped_none_environment_and_unexplained(
    cargo_repo, path, content, expected_mode, expected_selected
):
    repo, base, runner = cargo_repo
    write(repo, path, content)
    commit(repo)
    scope = native_models.SelectionScope(cwd=repo, base=base, always_run_files=["crates/b/tests/feature_test.rs"])
    plan = native_selection.select_affected(scope, runner)
    assert plan.mode == expected_mode, plan.reason
    assert plan.selected_files == expected_selected
    assert not plan.fallback
    if expected_mode == "scoped":
        assert "Cargo dependency graph" in plan.reason


def test_select_affected_handles_downstream_workflow_and_setup_and_errors(cargo_repo):
    repo, _, runner = cargo_repo
    workflow = ".github/workflows/report.yml"
    doc = (
        "on:\n  workflow_run:\n    workflows: [CI]\n    types: [completed]\n"
        "jobs:\n  report:\n    runs-on: ubuntu-latest\n    steps: [{run: echo old}]\n"
    )
    write(repo, workflow, doc)
    base = commit(repo)
    write(repo, workflow, doc.replace("echo old", "echo new"))
    commit(repo)

    # Downstream workflow edit alone selects nothing.
    plan = native_selection.select_affected(native_models.SelectionScope(cwd=repo, base=base), runner)
    assert plan.mode == "none" and not plan.fallback

    # Setup/preload dependency change forces the full suite.
    setup_runner = FakeCargoRunner(edges=runner.edges, setup_edges={"setup.rs": {workflow}})
    setup_plan = native_selection.select_affected(native_models.SelectionScope(cwd=repo, base=base), setup_runner)
    assert setup_plan.mode == "full" and "preload" in setup_plan.reason

    # Graph construction error falls back conservatively while retaining tested_sha.
    failing_runner = FakeCargoRunner(
        edges=runner.edges,
        graph_error=subprocess.CalledProcessError(1, "cargo-selective", stderr="warning: old\nerror: metadata failed\n"),
    )
    fallback_plan = native_selection.select_affected(native_models.SelectionScope(cwd=repo, base=base), failing_runner)
    assert fallback_plan.mode == "full" and fallback_plan.fallback and len(fallback_plan.tested_sha) == 40

    # Invalid selective-deps declaration raises instead of silently falling back.
    write(repo, "crates/a/src/lib.rs.gv-dependency.yaml", 'dependencies:\n  - inputs: ["//missing.txt"]\n')
    commit(repo)
    with pytest.raises(DependencyDeclarationError, match="matches no tracked files"):
        native_selection.select_affected(native_models.SelectionScope(cwd=repo, base=base), runner)


def test_admit_previous_failures_promotes_none_and_preserves_full():
    none_plan = native_models.SelectionPlan(mode="none", reason="No test reaches a changed file", selected_files=[])
    updated, admitted = native_selection.admit_previous_failures(
        none_plan,
        ["crates/a/tests/unit_test.rs", "crates/b/tests/feature_test.rs"],
        ["crates/a/tests/unit_test.rs", "crates/deleted_test.rs", "crates/a/tests/unit_test.rs"],
    )
    assert admitted == ["crates/a/tests/unit_test.rs"]
    assert updated.mode == "scoped"
    assert updated.selected_files == ["crates/a/tests/unit_test.rs"]
    assert "1 previously failing files run first" in updated.reason
    # Original plan is not mutated.
    assert none_plan.mode == "none"

    full_plan = native_models.SelectionPlan(mode="full", reason="Full checkpoint requested")
    kept, full_admitted = native_selection.admit_previous_failures(
        full_plan, ["crates/a/tests/unit_test.rs"], ["crates/a/tests/unit_test.rs"]
    )
    assert kept == full_plan
    assert full_admitted == ["crates/a/tests/unit_test.rs"]


def test_native_lane_reasons_works_for_non_bun_runner(cargo_repo):
    repo, _, runner = cargo_repo
    lanes = {
        "unit": Lane(roots=["crates/a/tests"]),
        "feature": Lane(roots=["crates/b/tests"]),
    }

    selected: set[str] = set()
    reasons = native_lanes.native_lane_reasons(runner, repo, lanes, {"crates/a/src/lib.rs"}, selected_files=selected)
    assert reasons == {
        "unit": ["affected Cargo test: crates/a/tests/unit_test.rs (bundles crates/a/src/lib.rs)"],
        "feature": [],
    }
    assert selected == {"crates/a/tests/unit_test.rs"}

    # Environment rule fires for Cargo.toml and can be disabled with environment=None.
    env_reasons = native_lanes.native_lane_reasons(runner, repo, lanes, {"Cargo.toml"})
    assert env_reasons == {
        "unit": ["rule cargo-environment: Cargo.toml"],
        "feature": ["rule cargo-environment: Cargo.toml"],
    }
    disabled = native_lanes.native_lane_reasons(runner, repo, lanes, {"Cargo.toml"}, environment=None)
    assert all("undeclared non-import input: Cargo.toml" in values[0] for values in disabled.values())

    # Graph error uses stderr error line, skipping earlier warnings.
    broken = FakeCargoRunner(
        edges=runner.edges,
        graph_error=subprocess.CalledProcessError(1, "cargo", stderr="warning: note\nerror: missing crate\n"),
    )
    err_reasons = native_lanes.native_lane_reasons(broken, repo, lanes, {"crates/a/src/lib.rs"})
    assert err_reasons == {
        "unit": ["full-suite fallback: Cargo module graph unavailable: error: missing crate"],
        "feature": ["full-suite fallback: Cargo module graph unavailable: error: missing crate"],
    }

    # Unclaimed test in a lane root triggers full-suite fallback instead of silent drop.
    filtered = {
        "unit": Lane(roots=["crates/a/tests"], exclude_patterns=["*unit_test.rs"]),
        "feature": Lane(roots=["crates/b/tests"]),
    }
    unmapped = native_lanes.native_lane_reasons(runner, repo, filtered, {"crates/a/src/lib.rs"})
    assert all("unmapped affected Cargo test: crates/a/tests/unit_test.rs" in v[0] for v in unmapped.values())


def test_work_selection_report_supports_subclasses_and_explicit_overrides():
    context = native_models.ReportContext(run_id=42, attempt=3, head_sha="a" * 40)
    cargo = FakeCargoExecution(
        mode="scoped",
        reason="Cargo dependency graph",
        tested_sha="b" * 40,
        base="c" * 40,
        cargo_version="1.85.0",
        total_files=12,
        executed_files=["crates/a/tests/unit_test.rs"],
        duration_ms=1500.0,
        exit_code=0,
    )
    report = native_report.work_selection_report(cargo, context)
    assert report.provider == "Cargo"
    assert report.decisions[0].name == "Cargo tests"
    assert report.decisions[0].execution is not None
    assert report.decisions[0].execution.runtime == "Cargo 1.85.0"
    assert report.decisions[0].execution.status == "passed"
    assert report.decisions[0].execution.duration_seconds == 1.5

    # Base TestExecution works when metadata is passed via keyword arguments.
    base_exec = native_models.TestExecution(
        mode="none",
        reason="No affected tests",
        tested_sha="b" * 40,
        total_files=5,
        executed_files=[],
        exit_code=0,
    )
    explicit = native_report.work_selection_report(
        base_exec, context, provider="Custom", work_name="Custom tests", runtime="Custom 2.0"
    )
    assert explicit.provider == "Custom"
    assert explicit.decisions[0].name == "Custom tests"
    assert explicit.decisions[0].decision == "unaffected"
    assert explicit.decisions[0].execution is not None
    assert explicit.decisions[0].execution.runtime == "Custom 2.0"


def test_bun_aliases_preserve_identity_and_camel_case_wire_contract():
    assert bun_models.JsonContract is native_models.JsonContract
    assert bun_models.SelectionPlan is native_models.SelectionPlan
    assert bun_models.BatchExecution is native_models.BatchExecution
    assert bun_models.ReportContext is native_models.ReportContext
    assert bun_models.DeclarationAudit is native_models.DeclarationAudit
    assert issubclass(bun_models.SelectionRequest, native_models.SelectionScope)
    assert issubclass(bun_models.BunExecution, native_models.TestExecution)
    assert bun_report.work_selection_report is native_report.work_selection_report
    assert bun_selection.safe_path is native_selection.safe_path
    assert bun_graph.failure is native_runner.failure

    execution = bun_models.BunExecution(
        mode="scoped",
        reason="Affected",
        tested_sha="b" * 40,
        base="c" * 40,
        bun_version="1.4.2",
        total_files=2,
        executed_files=["src/a.test.ts"],
        exit_code=0,
    )
    dumped = execution.model_dump(by_alias=True)
    assert dumped["schema_version"] == "ci-esta/bun-execution/v1"
    assert dumped["bunVersion"] == "1.4.2"
    assert dumped["testedSha"] == "b" * 40
    assert dumped["executedFiles"] == ["src/a.test.ts"]
    assert dumped["failedFiles"] == []
    assert dumped["complete"] is True
    assert not any(key.startswith("report") for key in dumped)
