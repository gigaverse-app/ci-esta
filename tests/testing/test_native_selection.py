"""Verify the runner-neutral native selection core independently of Bun."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pytest
from pydantic import Field, ValidationError
from pytest_selective.ci import Lane
from selective_deps import DependencyDeclarationError

from ci_esta.ci_observability.work_selection import render_work_selection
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
    omit_tests: tuple[str, ...] = ()
    name: str = "cargo"
    display_name: str = "Cargo"
    environment: tuple[str, ...] = ("Cargo.toml", "Cargo.lock", ".cargo/config.toml")
    graph_kind: str = "dependency graph"
    setup_label: str = "setup"
    dependency_verb: str = "depends on"

    def tests(self, repo: Path, files: set[str]) -> list[str]:
        return sorted(path for path in files if path.endswith("_test.rs"))

    def graph(
        self,
        repo: Path,
        tests: list[str],
        files: set[str],
        declarations: Mapping[str, set[str]],
    ) -> native_runner.InputGraph:
        if self.graph_error is not None:
            raise self.graph_error
        return native_runner.InputGraph(
            inputs={
                test: set(self.edges.get(test, {test}))
                for test in tests
                if test not in self.omit_tests
            },
            setup={unit: set(deps) for unit, deps in (self.setup_edges or {}).items()},
            source="Cargo dependency graph and shared dependency declarations",
        )

    def can_ignore(self, path: str, files: set[str]) -> bool:
        return path.endswith((".rs", ".md"))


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

    # Setup dependency change forces the full suite using runner's setup_label.
    setup_runner = FakeCargoRunner(edges=runner.edges, setup_edges={"setup.rs": {workflow}})
    setup_plan = native_selection.select_affected(native_models.SelectionScope(cwd=repo, base=base), setup_runner)
    assert setup_plan.mode == "full" and "setup" in setup_plan.reason

    # Graph construction error with bytes stderr and empty ValueError both fall back cleanly without crashing.
    bytes_error_runner = FakeCargoRunner(
        edges=runner.edges,
        graph_error=subprocess.CalledProcessError(
            1, "cargo-selective", stderr=b"warning: old\nerror: metadata failed\n"
        ),
    )
    fallback_plan = native_selection.select_affected(native_models.SelectionScope(cwd=repo, base=base), bytes_error_runner)
    assert fallback_plan.mode == "full" and fallback_plan.fallback and "error: metadata failed" in fallback_plan.reason
    assert fallback_plan.selected_files is None and len(fallback_plan.tested_sha) == 40

    empty_error_runner = FakeCargoRunner(edges=runner.edges, graph_error=ValueError())
    empty_plan = native_selection.select_affected(native_models.SelectionScope(cwd=repo, base=base), empty_error_runner)
    assert empty_plan.mode == "full" and empty_plan.fallback and "ValueError" in empty_plan.reason

    # Invalid selective-deps declaration raises instead of silently falling back.
    write(repo, "crates/a/src/lib.rs.gv-dependency.yaml", 'dependencies:\n  - inputs: ["//missing.txt"]\n')
    commit(repo)
    with pytest.raises(DependencyDeclarationError, match="matches no tracked files"):
        native_selection.select_affected(native_models.SelectionScope(cwd=repo, base=base), runner)


def test_missing_graph_entry_forces_fallback_in_selection_and_lanes(cargo_repo):
    repo, base, runner = cargo_repo
    write(repo, "crates/a/src/lib.rs", "pub fn a() -> i32 { 42 }\n")
    commit(repo)

    incomplete = FakeCargoRunner(edges=runner.edges, omit_tests=("crates/a/tests/unit_test.rs",))
    plan = native_selection.select_affected(native_models.SelectionScope(cwd=repo, base=base), incomplete)
    assert plan.mode == "full"
    assert plan.fallback is True
    assert plan.selected_files is None
    assert "crates/a/tests/unit_test.rs" in plan.reason

    lanes = {
        "unit": Lane(roots=["crates/a/tests"]),
        "feature": Lane(roots=["crates/b/tests"]),
    }
    reasons = native_lanes.native_lane_reasons(incomplete, repo, lanes, {"crates/a/src/lib.rs"})
    assert all("full-suite fallback: Cargo dependency graph unavailable" in r[0] for r in reasons.values())


def test_shared_declarations_apply_to_non_bun_runners_in_selection_and_lanes(cargo_repo):
    repo, _, runner = cargo_repo
    write(repo, "fixtures/input.md", "v1\n")
    write(
        repo,
        "crates/a/src/lib.rs.gv-dependency.yaml",
        'dependencies:\n  - inputs: ["//fixtures/input.md"]\n    kind: content\n',
    )
    base = commit(repo)
    write(repo, "fixtures/input.md", "v2\n")
    commit(repo)

    plan = native_selection.select_affected(native_models.SelectionScope(cwd=repo, base=base), runner)
    assert plan.mode == "scoped"
    assert plan.selected_files == ["crates/a/tests/unit_test.rs"]

    lanes = {
        "unit": Lane(roots=["crates/a/tests"]),
        "feature": Lane(roots=["crates/b/tests"]),
    }
    reasons = native_lanes.native_lane_reasons(runner, repo, lanes, {"fixtures/input.md"})
    assert reasons["unit"] == ["affected Cargo test: crates/a/tests/unit_test.rs (depends on fixtures/input.md)"]
    assert reasons["feature"] == []


def test_evaluate_selection_resets_scoped_mutations_on_error(cargo_repo):
    repo, base, _ = cargo_repo
    write(repo, "crates/a/src/lib.rs", "pub fn a() -> i32 { 3 }\n")
    commit(repo)

    def mutating_fail(scope, plan, changes):
        plan.mode = "scoped"
        plan.selected_files = ["crates/a/tests/unit_test.rs"]
        raise ValueError("late error")

    plan = native_selection.evaluate_selection(native_models.SelectionScope(cwd=repo, base=base), mutating_fail)
    assert plan.mode == "full"
    assert plan.selected_files is None
    assert plan.fallback is True
    assert "late error" in plan.reason


@pytest.mark.parametrize(
    ("pattern", "changed_path"),
    [
        ("a/**/Cargo.toml", "a/Cargo.toml"),
        ("fixtures/**/*.md", "fixtures/input.md"),
        ("crates/*/Cargo.toml", "x/crates/a/Cargo.toml"),
    ],
)
def test_environment_matcher_agrees_between_selection_and_lanes(cargo_repo, pattern, changed_path):
    repo, _, runner = cargo_repo
    write(repo, changed_path, "v1\n")
    base = commit(repo)
    write(repo, changed_path, "v2\n")
    commit(repo)

    env_runner = FakeCargoRunner(edges=runner.edges, environment=(pattern,))
    plan = native_selection.select_affected(native_models.SelectionScope(cwd=repo, base=base), env_runner)
    assert plan.mode == "full"
    assert f"environment or removed input: {changed_path}" in plan.reason

    lanes = {"unit": Lane(roots=["crates/a/tests"]), "feature": Lane(roots=["crates/b/tests"])}
    reasons = native_lanes.native_lane_reasons(env_runner, repo, lanes, {changed_path})
    assert reasons == {
        "unit": [f"rule cargo-environment: {changed_path}"],
        "feature": [f"rule cargo-environment: {changed_path}"],
    }


def test_bun_runner_resolves_repo_relative_executable_from_another_cwd(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    other = tmp_path / "other"
    other.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    write(repo, "src/a.ts", "export const a = 1;\n")
    write(repo, "src/a.test.ts", "import { a } from './a'; export const x = a;\n")
    write(repo, "src/b.test.ts", "export const y = 2;\n")
    real_bun = shutil.which("bun")
    fake_bun = repo / "bin/bun"
    fake_bun.parent.mkdir(parents=True, exist_ok=True)
    fake_bun.write_text(
        f'#!/bin/sh\nexec "{real_bun}" "$@"\n' if real_bun else "#!/bin/sh\nexit 0\n",
        encoding="utf-8",
    )
    fake_bun.chmod(fake_bun.stat().st_mode | stat.S_IXUSR)
    base = commit(repo)
    write(repo, "src/a.ts", "export const a = 2;\n")
    commit(repo)

    monkeypatch.chdir(other)
    resolved_abs = bun_graph._resolve_bun_executable(repo, "./bin/bun")
    assert Path(resolved_abs) == fake_bun.absolute()
    assert os.access(resolved_abs, os.X_OK)

    # Symlinked bun shims keep their shim path (argv[0] preserved) instead of dereferencing.
    target_bin = tmp_path / "real-runtime"
    target_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    target_bin.chmod(target_bin.stat().st_mode | stat.S_IXUSR)
    shim = repo / "bin/bun-shim"
    shim.symlink_to(target_bin)
    resolved_shim = bun_graph._resolve_bun_executable(repo, "./bin/bun-shim")
    assert Path(resolved_shim) == shim.absolute()
    assert Path(resolved_shim).name == "bun-shim"
    shim.unlink()

    # Also prove relative cwd=Path("repo") resolves to an absolute executable and succeeds end-to-end.
    monkeypatch.chdir(tmp_path)
    resolved_rel = bun_graph._resolve_bun_executable(Path("repo"), "./bin/bun")
    assert Path(resolved_rel).is_absolute() and Path(resolved_rel) == fake_bun.absolute()
    if real_bun:
        for checkout in (Path("repo"), repo):
            plan = bun_selection.plan_affected_tests(
                bun_models.SelectionRequest(cwd=checkout, base=base, bun="./bin/bun")
            )
            assert plan.mode == "scoped", plan.reason
            assert plan.selected_files == ["src/a.test.ts"]


def test_run_bun_tests_writes_incomplete_evidence_when_previous_failure_timings_missing(tmp_path: Path):
    from ci_esta.testing.bun.execution import run_bun_tests

    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    write(repo, "src/a.test.ts", "export const a = 1;\n")
    write(repo, "src/b.test.ts", "export const b = 2;\n")
    base = commit(repo)
    write(repo, "src/a.test.ts", "export const a = 2;\n")
    commit(repo)

    inventory = tmp_path / "inventory.json"
    inventory.write_text(
        '{"schema_version":"ci-esta/bun-inventory/v1","files":["src/a.test.ts","src/b.test.ts"],"alwaysRunFiles":[]}',
        encoding="utf-8",
    )
    # Fake bun prints version 1.4.2 and exits 0 without populating timings (simulating silent incomplete run).
    fake_bun = tmp_path / "fake-bun"
    fake_bun.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "1.4.2"; exit 0; fi\nexit 0\n',
        encoding="utf-8",
    )
    fake_bun.chmod(fake_bun.stat().st_mode | stat.S_IXUSR)
    out = tmp_path / "out"
    result = run_bun_tests(
        bun_models.RunRequest(
            cwd=repo,
            base=base,
            full=True,
            bun=str(fake_bun),
            inventory_file=str(inventory),
            output_directory=out,
            previous_failures=["src/b.test.ts"],
        )
    )
    assert result.exit_code == 1
    assert result.complete is False
    assert result.previous_failures_outcome == "failed"
    assert (out / "execution-selection.json").is_file()


def test_admit_failed_tests_promotes_none_and_preserves_full():
    none_plan = native_models.SelectionPlan(mode="none", reason="No test reaches a changed file", selected_files=[])
    updated, admitted = native_selection.admit_failed_tests(
        none_plan,
        ["crates/a/tests/unit_test.rs", "crates/b/tests/feature_test.rs"],
        ["crates/a/tests/unit_test.rs", "crates/deleted_test.rs", "crates/a/tests/unit_test.rs"],
    )
    assert admitted == ["crates/a/tests/unit_test.rs"]
    assert updated.mode == "scoped"
    assert updated.selected_files == ["crates/a/tests/unit_test.rs"]
    assert "1 previously failing files run first" in updated.reason
    assert none_plan.mode == "none"

    full_plan = native_models.SelectionPlan(mode="full", reason="Full checkpoint requested")
    kept, full_admitted = native_selection.admit_failed_tests(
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
        "unit": ["affected Cargo test: crates/a/tests/unit_test.rs (depends on crates/a/src/lib.rs)"],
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

    # Graph error uses bytes stderr error line, skipping earlier warnings.
    broken = FakeCargoRunner(
        edges=runner.edges,
        graph_error=subprocess.CalledProcessError(1, "cargo", stderr=b"warning: note\nerror: missing crate\n"),
    )
    err_reasons = native_lanes.native_lane_reasons(broken, repo, lanes, {"crates/a/src/lib.rs"})
    assert err_reasons == {
        "unit": ["full-suite fallback: Cargo dependency graph unavailable: error: missing crate"],
        "feature": ["full-suite fallback: Cargo dependency graph unavailable: error: missing crate"],
    }

    # Unclaimed test in a lane root triggers full-suite fallback instead of silent drop.
    filtered = {
        "unit": Lane(roots=["crates/a/tests"], exclude_patterns=["*unit_test.rs"]),
        "feature": Lane(roots=["crates/b/tests"]),
    }
    unmapped = native_lanes.native_lane_reasons(runner, repo, filtered, {"crates/a/src/lib.rs"})
    assert all("unmapped affected Cargo test: crates/a/tests/unit_test.rs" in v[0] for v in unmapped.values())


def test_execution_metadata_and_previous_failures_invariants():
    # Subclasses omitting report metadata fail immediately at class definition time.
    with pytest.raises(TypeError, match="must define report metadata properties"):
        class _IncompleteExecution(native_models.TestExecution):
            pass

    # Recording previous_failures with outcome='none' or on a reused execution is rejected.
    with pytest.raises(ValidationError, match="previous_failures_outcome cannot be 'none'"):
        FakeCargoExecution(
            mode="scoped",
            reason="Scoped",
            tested_sha="b" * 40,
            cargo_version="1.85.0",
            total_files=2,
            executed_files=["crates/a/tests/unit_test.rs"],
            exit_code=0,
            previous_failures=["crates/b/tests/feature_test.rs"],
        )

    with pytest.raises(ValidationError, match="reused executions cannot record previous_failures"):
        FakeCargoExecution(
            mode="reused",
            reason="Reused",
            tested_sha="b" * 40,
            cargo_version="1.85.0",
            total_files=2,
            executed_files=None,
            exit_code=0,
            receipt="receipt-123",
            previous_failures=["crates/b/tests/feature_test.rs"],
        )

    # Previous failure not covered in executed_files cannot claim outcome='passed'.
    with pytest.raises(ValidationError, match="unless every previous failure was executed"):
        FakeCargoExecution(
            mode="scoped",
            reason="Scoped",
            tested_sha="b" * 40,
            cargo_version="1.85.0",
            total_files=2,
            executed_files=["crates/a/tests/unit_test.rs"],
            exit_code=0,
            previous_failures=["crates/b/tests/feature_test.rs"],
            previous_failures_outcome="passed",
        )

    context = native_models.ReportContext(run_id=42, attempt=3, head_sha="a" * 40)
    covered = FakeCargoExecution(
        mode="scoped",
        reason="Cargo dependency graph",
        tested_sha="b" * 40,
        base="c" * 40,
        cargo_version="1.85.0",
        total_files=12,
        executed_files=["crates/a/tests/unit_test.rs"],
        duration_ms=1500.0,
        exit_code=0,
        previous_failures=["crates/a/tests/unit_test.rs"],
        previous_failures_outcome="passed",
    )
    assert covered.complete is True
    ok_report = native_report.work_selection_report(covered, context)
    assert ok_report.provider == "Cargo"
    assert ok_report.decisions[0].name == "Cargo tests"
    assert ok_report.decisions[0].execution is not None
    assert ok_report.decisions[0].execution.runtime == "Cargo 1.85.0"
    assert ok_report.decisions[0].execution.status == "passed"
    assert ok_report.decisions[0].execution.duration_seconds == 1.5
    rendered = render_work_selection(ok_report)
    assert "now pass" in rendered and "crates/a/tests/unit_test.rs" in rendered

    reused_clean = FakeCargoExecution(
        mode="reused",
        reason="Reused",
        tested_sha="b" * 40,
        cargo_version="1.85.0",
        total_files=12,
        executed_files=None,
        exit_code=0,
        receipt="receipt-123",
    )
    reused_md = render_work_selection(native_report.work_selection_report(reused_clean, context))
    assert "Reused" in reused_md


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
