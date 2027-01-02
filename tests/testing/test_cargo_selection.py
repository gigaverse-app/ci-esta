"""Unit and real cargo/cargo-nextest integration tests for Rust test selection, sharding, and lanes."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from pytest_selective.ci import Lane, LaneConfig
from pytest_selective.impact_models import ImpactConfig

from ci_esta.testing.cargo.cli import main as cargo_cli_main
from ci_esta.testing.cargo.execution import _scope_args, cargo_work_selection_report, run_cargo_tests
from ci_esta.testing.cargo.graph import (
    CargoGraph,
    CargoRunner,
    close_cargo_graph,
    load_graph,
    package_graph,
)
from ci_esta.testing.cargo.models import CargoRunRequest
from ci_esta.testing.cargo.nextest import (
    NextestCase,
    build_filterset,
    nextest_failed_tests,
    parse_test_list,
    plan_nextest_shards,
    resolve_junit_path,
    write_tool_config,
)
from ci_esta.testing.cargo.workspace import load_workspace
from ci_esta.testing.junit import plan_failure_canary
from ci_esta.testing.native.models import ReportContext
from ci_esta.testing.native.selection import select_affected
from ci_esta.testing.report_dialects import DIALECTS
from ci_esta.testing.timing_history import owner
from ci_esta.testing.timing_store import TimingHistory
from ci_esta.testing.work_plan import plan_work
from tests.testing.git_repo import commit, write

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "cargo_selective_graph_v1.json"

HAS_CARGO_NEXTEST = shutil.which("cargo") is not None and (
    subprocess.run(["cargo", "nextest", "--version"], capture_output=True).returncode == 0
)
_REQUIRE_NEXTEST_IN_CI = os.environ.get("CI_REQUIRE_CARGO_NEXTEST") == "1"


def requires_cargo_nextest(fn):
    """Skip locally when cargo-nextest is absent, but fail in CI jobs that must install it."""
    if HAS_CARGO_NEXTEST:
        return fn
    if _REQUIRE_NEXTEST_IN_CI:
        def _fail(*_args, **_kwargs):
            pytest.fail("cargo and cargo-nextest are required when CI_REQUIRE_CARGO_NEXTEST=1")

        _fail.__name__ = fn.__name__
        return _fail
    return pytest.mark.skip(reason="cargo and cargo-nextest are required")(fn)


def _init_rust_workspace(tmp_path: Path) -> tuple[Path, str]:
    """Create a real multi-crate Cargo workspace with lib, integ test, testless bin, dev-dep, and external path dep."""
    repo = tmp_path / "ws"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    write(
        repo,
        "Cargo.toml",
        '[workspace]\nmembers = ["crates/core", "crates/app", "crates/devutil", "crates/cli-notests"]\n'
        'exclude = ["vendor/ext"]\nresolver = "2"\n',
    )
    # In-repo path dependency OUTSIDE [workspace].members
    write(repo, "vendor/ext/Cargo.toml", '[package]\nname = "ext-helper"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "vendor/ext/src/lib.rs", "pub fn magic() -> i32 { 40 }\n")

    write(repo, "crates/devutil/Cargo.toml", '[package]\nname = "devutil"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/devutil/src/lib.rs", "pub fn expected() -> i32 { 42 }\n")

    write(
        repo,
        "crates/core/Cargo.toml",
        '[package]\nname = "core-lib"\nversion = "0.1.0"\nedition = "2021"\n'
        '[dependencies]\next-helper = { path = "../../vendor/ext" }\n'
        '[dev-dependencies]\ndevutil = { path = "../devutil" }\n',
    )
    write(
        repo,
        "crates/core/src/lib.rs",
        '/// ```\n/// assert_eq!(core_lib::compute(), 42);\n/// ```\n'
        "pub fn compute() -> i32 { ext_helper::magic() + 2 }\n"
        "#[cfg(test)]\nmod tests {\n"
        "  #[test] fn unit_compute() { assert_eq!(super::compute(), devutil::expected()); }\n"
        "  #[test] fn unit_fast() { assert_eq!(1 + 1, 2); }\n"
        "  #[test] #[ignore] fn unit_ignored() { panic!(\"ignored\"); }\n"
        "}\n",
    )
    write(
        repo,
        "crates/core/tests/integ.rs",
        "#[test] fn integ_compute() { assert_eq!(core_lib::compute(), devutil::expected()); }\n",
    )
    write(repo, "crates/core/README.md", "# core docs\n")

    write(
        repo,
        "crates/app/Cargo.toml",
        '[package]\nname = "app-crate"\nversion = "0.1.0"\nedition = "2021"\n'
        '[dependencies]\ncore-lib = { path = "../core" }\n',
    )
    write(
        repo,
        "crates/app/src/lib.rs",
        "pub fn run() -> i32 { core_lib::compute() }\n"
        "#[cfg(test)]\nmod tests {\n"
        "  #[test] fn app_ok() { assert_eq!(super::run(), 42); }\n"
        "}\n",
    )

    write(repo, "crates/cli-notests/Cargo.toml", '[package]\nname = "cli-notests"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/cli-notests/src/main.rs", 'fn main() { println!("hi"); }\n')

    write(repo, ".gitignore", "target/\n.test-impact/\n")
    write(repo, "docs/guide.md", "# Guide\n")
    write(repo, "README.md", "# Root readme\n")
    if HAS_CARGO_NEXTEST:
        subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True, capture_output=True)
    base = commit(repo)
    return repo, base


def test_cargo_selective_graph_v1_fixture_contract_and_closure():
    graph = CargoGraph.model_validate_json(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert graph.schema_version == "cargo-selective/graph/v1"
    assert graph.precision == "module"
    assert graph.targets[0].binary_id == "git-cliff-core"
    assert [u.scope.kind for u in graph.unresolved] == ["dir", "file", "package"]
    assert graph.unresolved[0].scope.path == "config"
    assert graph.unresolved[1].scope.path == "templates/default.toml"
    assert graph.unresolved[2].scope.package == "git-cliff-shared"

    files = {
        "git-cliff-core/Cargo.toml",
        "git-cliff-core/src/lib.rs",
        "git-cliff-core/src/embed.rs",
        "config/cliff.toml",
        "templates/default.toml",
        "shared/Cargo.toml",
        "shared/src/lib.rs",
        "data/a.txt",
        "README.md",
    }
    # Declaring data/a.txt for embed.rs must NEVER discard its typed dir/file/package scopes!
    closed = close_cargo_graph(
        graph,
        ["git-cliff-core/src/lib.rs"],
        files,
        {"git-cliff-core/src/embed.rs": {"data/a.txt"}},
    )
    assert closed.inputs["git-cliff-core/src/lib.rs"] == {
        "git-cliff-core/Cargo.toml",
        "git-cliff-core/src/lib.rs",
        "git-cliff-core/src/embed.rs",
        "config/cliff.toml",
        "templates/default.toml",
        "shared/Cargo.toml",
        "shared/src/lib.rs",
        "data/a.txt",
    }
    assert "README.md" not in closed.inputs["git-cliff-core/src/lib.rs"]


def test_unresolved_any_scope_falls_back_unless_declared():
    raw = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    raw["unresolved"] = [
        {
            "file": "git-cliff-core/src/embed.rs",
            "line": 42,
            "kind": "fs_read",
            "scope": {"kind": "any"},
            "reason": "dynamic path",
        }
    ]
    graph = CargoGraph.model_validate(raw)
    files = {"git-cliff-core/Cargo.toml", "git-cliff-core/src/lib.rs", "git-cliff-core/src/embed.rs", "data/a.txt"}

    with pytest.raises(ValueError, match="Undeclared non-import dependencies in git-cliff-core/src/embed.rs"):
        close_cargo_graph(graph, ["git-cliff-core/src/lib.rs"], files, {})

    # Declaring the reader (even with empty inputs as a reviewed reader) satisfies unresolved.
    closed = close_cargo_graph(
        graph,
        ["git-cliff-core/src/lib.rs"],
        files,
        {"git-cliff-core/src/embed.rs": {"data/a.txt"}},
    )
    assert "data/a.txt" in closed.inputs["git-cliff-core/src/lib.rs"]


def test_build_filterset_chunks_large_lists_and_escapes_slashes():
    special = [
        NextestCase(binary_id="crate-a::integ", test_name="case_1/path::foo[bar]+(baz)"),
        NextestCase(binary_id="crate-a::integ", test_name="case_2"),
        *(NextestCase(binary_id="crate-b", test_name=f"test_{i:03d}") for i in range(160)),
    ]
    expr = build_filterset(special, full_binaries=["crate-c::bin/cli"])
    assert "binary_id(=crate-c::bin/cli)" in expr
    assert r"case_1\/path::foo\[bar\]\+\(baz\)" in expr
    # 160 tests chunked into 150 + 10 -> two test(/^(?:...)$/) clauses joined with |
    assert expr.count("test(/^(?:") == 3
    assert build_filterset([]) == "none()"


def test_write_tool_config_validates_profile_and_emits_09x_junit_keys(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(ValueError, match="not defined in .config/nextest.toml"):
        write_tool_config(tmp_path / "cfg.toml", profile_name="ci-esta-run", inherits="ci", repo=repo)

    (repo / ".config").mkdir()
    (repo / ".config/nextest.toml").write_text('[store]\ndir = "custom-store"\n[profile.ci]\nretries = 2\n')
    cfg = write_tool_config(
        tmp_path / "cfg.toml",
        profile_name="ci-esta-run",
        inherits="ci",
        filterset="binary_id(=crate-a)",
        junit_relpath="junit.xml",
        repo=repo,
    )
    text = cfg.read_text(encoding="utf-8")
    assert 'inherits = "ci"' in text
    assert 'default-filter = "binary_id(=crate-a)"' in text
    assert "store-success-output = false" in text
    assert "store-failure-output = true" in text
    assert "flaky-fail-status" not in text

    resolved = resolve_junit_path(repo, repo / "target", "ci-esta-run", "junit.xml")
    assert resolved == repo / "custom-store" / "ci-esta-run" / "junit.xml"


def test_archive_scope_args_omit_cargo_build_flags(tmp_path: Path):
    req = CargoRunRequest(
        cwd=tmp_path,
        manifest_path="sub/Cargo.toml",
        output_directory=tmp_path / "out",
        archive_file=str(tmp_path / "archive.tar.zst"),
        cargo_args=["--features", "extra"],
    )
    args = _scope_args(req, ["core-lib"], full=False)
    assert args == [
        "--archive-file",
        str((tmp_path / "archive.tar.zst").resolve()),
        "--workspace-remap",
        str(tmp_path.resolve()),
        "--extract-to",
        str((tmp_path / "out" / "nextest-extracted").resolve()),
        "--extract-overwrite",
    ]
    assert "-p" not in args and "--workspace" not in args and "--features" not in args and "--manifest-path" not in args

    # Explicit extract_to (e.g. github.workspace for CARGO_BIN_EXE_* / insta CARGO_MANIFEST_DIR repos) is honored.
    ws_req = req.model_copy(update={"extract_to": tmp_path})
    ws_args = _scope_args(ws_req, ["core-lib"], full=False)
    assert ws_args[ws_args.index("--extract-to") + 1] == str(tmp_path.resolve())
    assert "--extract-overwrite" in ws_args

    # Listing from an archive omits --extract-to / --extract-overwrite to avoid double extraction.
    list_args = _scope_args(ws_req, ["core-lib"], full=False, for_list=True)
    assert "--archive-file" in list_args and "--workspace-remap" in list_args
    assert "--extract-to" not in list_args and "--extract-overwrite" not in list_args


def test_nextest_flaky_honesty_in_nextest_helper_and_canary(tmp_path: Path):
    junit_xml = tmp_path / "junit.xml"
    junit_xml.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<testsuites name="nextest-run">
  <testsuite name="core-lib">
    <testcase name="tests::flaky_pass" classname="core-lib" time="0.1">
      <flakyFailure message="attempt 1 failed"/>
    </testcase>
    <testcase name="tests::flaky_err" classname="core-lib" time="0.1">
      <flakyError message="attempt 1 errored"/>
    </testcase>
    <testcase name="tests::flaky_configured_fail" classname="core-lib" time="0.1">
      <failure message="configured to fail when flaky" type="flaky failure"/>
      <flakyFailure message="attempt 1 failed"/>
    </testcase>
    <testcase name="tests::terminal_rerun_fail" classname="core-lib" time="0.2">
      <failure message="attempt 2 failed"/>
      <rerunFailure message="attempt 1 failed"/>
    </testcase>
  </testsuite>
</testsuites>
""",
        encoding="utf-8",
    )
    assert nextest_failed_tests([junit_xml]) == [
        ("core-lib", "tests::flaky_configured_fail"),
        ("core-lib", "tests::terminal_rerun_fail"),
    ]


@requires_cargo_nextest
def test_workspace_multi_target_collision_raises(tmp_path: Path):
    write(
        tmp_path,
        "Cargo.toml",
        '[package]\nname = "dup"\nversion = "0.1.0"\nedition = "2021"\n'
        '[lib]\npath = "src/lib.rs"\n'
        '[[test]]\nname = "dup_test"\npath = "src/lib.rs"\n',
    )
    write(tmp_path, "src/lib.rs", "#[test] fn ok() {}\n")
    with pytest.raises(ValueError, match="Multiple Cargo test targets share the same source file: src/lib.rs"):
        load_workspace(tmp_path)


@requires_cargo_nextest
def test_package_graph_non_transitive_dev_deps_and_external_path_dep(tmp_path: Path):
    repo, base = _init_rust_workspace(tmp_path)
    workspace = load_workspace(repo)
    assert "ext-helper" in workspace.packages
    assert workspace.packages["core-lib"].normal_deps == ("ext-helper",)
    assert workspace.packages["core-lib"].dev_deps == ("devutil",)
    assert workspace.packages["app-crate"].normal_deps == ("core-lib",)

    # Editing devutil selects core-lib's lib & integ tests (and devutil), NOT app-crate (non-transitive dev-deps I6!).
    write(repo, "crates/devutil/src/lib.rs", "pub fn expected() -> i32 { 42 } // edited\n")
    base2 = commit(repo)
    plan = select_affected(
        CargoRunRequest(cwd=repo, base=base, output_directory=tmp_path / "out", selector="package"),
        CargoRunner(selector="package", workspace=workspace),
    )
    assert plan.mode == "scoped"
    assert set(plan.selected_files or []) == {"crates/core/src/lib.rs", "crates/core/tests/integ.rs", "crates/devutil/src/lib.rs"}
    assert "crates/app/src/lib.rs" not in (plan.selected_files or [])

    # Editing external in-repo path dep outside workspace members selects core-lib AND app-crate transitively!
    write(repo, "vendor/ext/src/lib.rs", "pub fn magic() -> i32 { 40 } // edited\n")
    commit(repo)
    plan2 = select_affected(
        CargoRunRequest(cwd=repo, base=base2, output_directory=tmp_path / "out2", selector="package"),
        CargoRunner(selector="package", workspace=workspace),
    )
    assert plan2.mode == "scoped"
    assert "crates/core/src/lib.rs" in (plan2.selected_files or [])
    assert "crates/app/src/lib.rs" in (plan2.selected_files or [])


@requires_cargo_nextest
def test_load_graph_fallback_and_strict_module_mode(tmp_path: Path):
    repo, _ = _init_rust_workspace(tmp_path)
    workspace = load_workspace(repo)
    files = set(subprocess.check_output(["git", "ls-files"], cwd=repo, text=True).splitlines())

    # Missing tool in auto mode falls back cleanly with note; module mode raises.
    graph, warnings = load_graph(repo, workspace, files, selector="auto", cargo_selective="no-such-cargo-selective")
    assert graph.precision == "package"
    assert warnings and "not found" in warnings[0]
    with pytest.raises(ValueError, match="is not installed"):
        load_graph(repo, workspace, files, selector="module", cargo_selective="no-such-cargo-selective")

    # Failing tool in auto mode falls back with warning; valid fake tool loads module graph.
    bad_tool = tmp_path / "bad-selective"
    bad_tool.write_text("#!/bin/sh\necho 'error: parse failed' >&2\nexit 1\n", encoding="utf-8")
    bad_tool.chmod(bad_tool.stat().st_mode | stat.S_IXUSR)
    graph2, warnings2 = load_graph(repo, workspace, files, selector="auto", cargo_selective=str(bad_tool))
    assert graph2.precision == "package"
    assert warnings2 and "parse failed" in warnings2[0]

    # Valid fake cargo-selective tool returns module precision graph.
    pkg_g = package_graph(workspace, files).model_copy(update={"precision": "module"})
    good_tool = tmp_path / "good-selective"
    good_tool.write_text(f"#!/bin/sh\ncat <<'EOF'\n{pkg_g.model_dump_json()}\nEOF\n", encoding="utf-8")
    good_tool.chmod(good_tool.stat().st_mode | stat.S_IXUSR)
    graph3, warnings3 = load_graph(repo, workspace, files, selector="module", cargo_selective=str(good_tool))
    assert graph3.precision == "module"
    assert warnings3 == []


@requires_cargo_nextest
def test_no_blanket_md_exemption_in_package_precision(tmp_path: Path):
    repo, base = _init_rust_workspace(tmp_path)
    workspace = load_workspace(repo)
    runner = CargoRunner(selector="package", workspace=workspace)

    # In-package README.md selects its crate (I6).
    write(repo, "crates/core/README.md", "# updated core docs\n")
    head1 = commit(repo)
    plan_pkg = select_affected(
        CargoRunRequest(cwd=repo, base=base, output_directory=tmp_path / "o1", selector="package"),
        runner,
    )
    assert plan_pkg.mode == "scoped"
    assert "crates/core/src/lib.rs" in (plan_pkg.selected_files or [])

    # Root README.md in package precision is NOT auto-ignored (conservative full fallback!).
    write(repo, "README.md", "# updated root\n")
    head2 = commit(repo)
    plan_root = select_affected(
        CargoRunRequest(cwd=repo, base=head1, output_directory=tmp_path / "o2", selector="package"),
        runner,
    )
    assert plan_root.mode == "full"
    assert "undeclared non-import input: README.md" in plan_root.reason

    # Without module-precision proof, docs/guide.md ALSO conservatively falls back (e.g. include_str!("../docs/guide.md")).
    write(repo, "docs/guide.md", "# updated guide\n")
    commit(repo)
    plan_docs = select_affected(
        CargoRunRequest(cwd=repo, base=head2, output_directory=tmp_path / "o3", selector="package"),
        runner,
    )
    assert plan_docs.mode == "full"
    assert "undeclared non-import input: docs/guide.md" in plan_docs.reason

    # With module-precision proof (cargo-selective), unmodeled docs/guide.md selects 0 tests!
    files = set(subprocess.check_output(["git", "ls-files"], cwd=repo, text=True).splitlines())
    mod_graph = package_graph(workspace, files).model_copy(update={"precision": "module"})
    plan_docs_mod = select_affected(
        CargoRunRequest(cwd=repo, base=head2, output_directory=tmp_path / "o4", selector="module"),
        CargoRunner(selector="module", workspace=workspace, cargo_graph=mod_graph),
    )
    assert plan_docs_mod.mode == "none"
    assert plan_docs_mod.selected_files == []


@requires_cargo_nextest
def test_real_nextest_scoped_full_doctests_timings_and_testless_bin(tmp_path: Path):
    repo, base = _init_rust_workspace(tmp_path)
    history = tmp_path / "timings.json"

    # 1. Scoped edit to app-crate runs only app-crate (skips core-lib, devutil, cli-notests) and updates TimingHistory.
    write(
        repo,
        "crates/app/src/lib.rs",
        "pub fn run() -> i32 { core_lib::compute() } // scoped\n"
        "#[cfg(test)]\nmod tests {\n  #[test] fn app_ok() { assert_eq!(super::run(), 42); }\n}\n",
    )
    commit(repo)
    out_scoped = tmp_path / "out-scoped"
    res = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            base=base,
            output_directory=out_scoped,
            selector="package",
            timing_history=str(history),
        )
    )
    assert res.exit_code == 0
    assert res.mode == "scoped"
    assert res.complete is True
    assert res.selected_packages == ["app-crate"]
    assert res.executed_files == ["crates/app/src/lib.rs"]
    assert (out_scoped / "cargo-execution.json").is_file()
    loaded_history = TimingHistory.model_validate_json(history.read_text(encoding="utf-8"))
    assert loaded_history.dialect == "nextest"
    assert "crates/app/src/lib.rs::tests::app_ok" in loaded_history.observations
    assert owner("crates/app/src/lib.rs::tests::app_ok") == "crates/app/src/lib.rs"

    # 2. Scoped edit to testless [[bin]] (cli-notests) must NOT crash with nextest exit 4 (I4).
    head1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    write(repo, "crates/cli-notests/src/main.rs", 'fn main() { println!("updated"); }\n')
    commit(repo)
    res_bin = run_cargo_tests(
        CargoRunRequest(cwd=repo, base=head1, output_directory=tmp_path / "out-bin", selector="package")
    )
    assert res_bin.exit_code == 0
    assert res_bin.mode == "scoped"
    assert res_bin.complete is True
    assert res_bin.executed_files == ["crates/cli-notests/src/main.rs"]

    # 3. Full checkpoint with doctests runs all crates + cargo test --doc and emits two WorkDecisionV1 entries (I5).
    res_full = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            base=base,
            full=True,
            output_directory=tmp_path / "out-full",
            selector="package",
            run_doctests=True,
        )
    )
    assert res_full.exit_code == 0
    assert res_full.mode == "full"
    assert res_full.complete is True
    assert "core-lib" in res_full.doctest_packages
    assert res_full.doctest_exit_code == 0
    report = cargo_work_selection_report(res_full, ReportContext(run_id=9, attempt=1, head_sha=res_full.tested_sha))
    assert [d.name for d in report.decisions] == ["Cargo tests", "Rust doctests"]
    assert report.decisions[1].execution is not None and report.decisions[1].execution.status == "passed"


@requires_cargo_nextest
def test_real_nextest_failure_canary_stops_early_and_resolves_dialect(tmp_path: Path):
    repo, base = _init_rust_workspace(tmp_path)
    # Break a test in core-lib.
    write(
        repo,
        "crates/core/tests/integ.rs",
        "#[test] fn integ_compute() { assert_eq!(core_lib::compute(), 999); }\n",
    )
    commit(repo)
    out_fail = tmp_path / "out-fail"
    res_fail = run_cargo_tests(
        CargoRunRequest(cwd=repo, base=base, output_directory=out_fail, selector="package")
    )
    assert res_fail.exit_code != 0
    assert res_fail.failed_files == ["crates/core/tests/integ.rs"]

    # Verify DIALECTS["nextest"] resolves the failing target root file from JUnit XML.
    junit_files = list(out_fail.glob("junit-*.xml"))
    assert junit_files
    canary = plan_failure_canary(junit_files, working_directory=repo, dialect=DIALECTS["nextest"])
    assert canary.selected_files == ["crates/core/tests/integ.rs"]

    # Next commit edits unrelated app-crate; previous_failures runs first and stops early with complete=False!
    head_fail = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    write(repo, "crates/app/src/lib.rs", "pub fn run() -> i32 { core_lib::compute() } // unrelated\n")
    commit(repo)
    res_canary = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            base=head_fail,
            output_directory=tmp_path / "out-canary",
            selector="package",
            previous_failures=canary.selected_files,
            stop_on_previous_failure=True,
        )
    )
    assert res_canary.exit_code != 0
    assert res_canary.previous_failures == ["crates/core/tests/integ.rs"]
    assert res_canary.previous_failures_outcome == "stopped"
    assert res_canary.complete is False
    assert len(res_canary.executions) == 1
    assert res_canary.executions[0].kind == "previous-failures"


@requires_cargo_nextest
def test_plan_cargo_shards_balances_on_canonical_keys_and_runs_cleanly(tmp_path: Path):
    repo, _ = _init_rust_workspace(tmp_path)
    workspace = load_workspace(repo)
    listed_out = subprocess.check_output(
        ["cargo", "nextest", "list", "--workspace", "--message-format", "json"],
        cwd=repo,
        text=True,
    )
    listed = parse_test_list(listed_out)
    # 4 non-ignored matching tests: core unit_compute, unit_fast, integ_compute, app app_ok
    assert len(listed.cases) == 4

    costs = {
        "crates/core/src/lib.rs::tests::unit_compute": 10.0,
        "crates/core/src/lib.rs::tests::unit_fast": 2.0,
        "crates/core/tests/integ.rs::integ_compute": 4.0,
        "crates/app/src/lib.rs::tests::app_ok": 4.0,
    }
    shard_dir = tmp_path / "shards"
    specs = plan_nextest_shards(
        listed.cases, workspace.binary_to_file, 2, costs, output_dir=shard_dir, repo=repo
    )
    assert len(specs) == 2
    assert sum(spec.case_count for spec in specs) == 4
    # LPT puts 10.0 in shard 1 and 4+4+2 = 10.0 in shard 2!
    assert sorted(spec.estimated_seconds for spec in specs) == [10.0, 10.0]

    # Run each generated shard TOML directly with real cargo-nextest (portable relative config_path)!
    for spec in specs:
        assert spec.config_path == f"shard-{spec.shard_index}.toml"
        assert spec.cases and spec.target_files
        proc = subprocess.run(
            [
                "cargo",
                "nextest",
                "run",
                "--workspace",
                "--config-file",
                str((shard_dir / spec.config_path).resolve()),
                "--profile",
                spec.profile_name,
            ],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr

    # Also test CLI `plan-shards` subcommand + archive mode execution!
    list_file = tmp_path / "list.json"
    list_file.write_text(listed_out, encoding="utf-8")
    cli_shards_dir = tmp_path / "cli-shards"
    assert (
        cargo_cli_main(
            [
                "plan-shards",
                "--repo",
                str(repo),
                "--shards",
                "2",
                "--output-dir",
                str(cli_shards_dir),
                "--list-json",
                str(list_file),
            ]
        )
        == 0
    )
    assert (cli_shards_dir / "shard-1.toml").is_file()
    assert (cli_shards_dir / "shard-2.toml").is_file()
    assert (cli_shards_dir / "shard-plan.json").is_file()

    # Archive mode run (I3) with default nextest-extracted and explicit extract_to=repo
    archive = tmp_path / "tests.tar.zst"
    subprocess.run(
        ["cargo", "nextest", "archive", "--workspace", "--archive-file", str(archive)],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    res_archive = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            full=True,
            output_directory=tmp_path / "out-archive",
            archive_file=str(archive),
            shards=2,
        )
    )
    assert res_archive.exit_code == 0
    assert res_archive.complete is True
    assert len(res_archive.executions) == 2

    res_archive_ws = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            full=True,
            output_directory=tmp_path / "out-archive-ws",
            archive_file=str(archive),
            extract_to=repo,
            shards=2,
        )
    )
    assert res_archive_ws.exit_code == 0
    assert res_archive_ws.complete is True


@requires_cargo_nextest
def test_work_plan_cargo_lanes_positive_and_negative_controls(tmp_path: Path, monkeypatch):
    repo, base = _init_rust_workspace(tmp_path)
    config = LaneConfig(
        graph=ImpactConfig(module_roots=["."], test_roots=["crates"]),
        lanes={
            "core": Lane(roots=["crates/core"]),
            "app": Lane(roots=["crates/app"]),
            "devutil": Lane(roots=["crates/devutil"]),
            "cli": Lane(roots=["crates/cli-notests"]),
        },
        global_inputs=["uv.lock"],
    )

    # Positive control: editing crates/core selects core AND downstream app, skips unrelated cli & devutil!
    write(repo, "crates/core/src/lib.rs", "pub fn compute() -> i32 { ext_helper::magic() + 2 } // edit\n")
    plan_core = plan_work(repo, config, base, commit(repo))
    assert plan_core.lanes == {"core": True, "app": True, "devutil": False, "cli": False}, plan_core.lane_reasons

    # Negative control: editing unrelated crate (crates/app) selects ONLY app!
    head1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    write(repo, "crates/app/src/lib.rs", "pub fn run() -> i32 { core_lib::compute() } // edit\n")
    plan_app = plan_work(repo, config, head1, commit(repo))
    assert plan_app.lanes == {"core": False, "app": True, "devutil": False, "cli": False}, plan_app.lane_reasons

    # Conservative control: without module-precision proof, docs/guide.md falls back to all Cargo lanes!
    head2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    write(repo, "docs/guide.md", "# Updated guide\n")
    with monkeypatch.context() as missing_binary:
        which = shutil.which
        missing_binary.setattr(
            shutil, "which", lambda cmd, *a, **kw: None if cmd == "cargo-selective" else which(cmd, *a, **kw)
        )
        plan_docs = plan_work(repo, config, head2, commit(repo))
    assert plan_docs.lanes == {"core": True, "app": True, "devutil": True, "cli": True}, plan_docs.lane_reasons
    assert any("undeclared non-import input: docs/guide.md" in r for r in plan_docs.lane_reasons["core"])

    # Positive control: Cargo.lock edit fires built-in cargo-environment rule across all Cargo lanes!
    head3 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    write(repo, "Cargo.lock", "# lockfile\n")
    plan_env = plan_work(repo, config, head3, commit(repo))
    assert all(plan_env.lanes.values())
    assert any("rule cargo-environment: Cargo.lock" in r for r in plan_env.lane_reasons["core"])

    # Positive control: deleting an integration test triggers its lane!
    head4 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    (repo / "crates/core/tests/integ.rs").unlink()
    plan_del = plan_work(repo, config, head4, commit(repo))
    assert plan_del.lanes["core"] is True
    assert any("deleted test: crates/core/tests/integ.rs" in r for r in plan_del.lane_reasons["core"])


def test_canary_action_imports_standalone_without_pytest_selective(tmp_path: Path):
    """Verify canary_action.py accepts test_files='nextest' using only pydantic + defusedxml."""
    root = Path(__file__).resolve().parents[2]
    script = (
        "import importlib.abc, sys\n"
        "from pathlib import Path\n"
        "class _Block(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'pytest_selective' or fullname.startswith('pytest_selective.'):\n"
        "            raise ModuleNotFoundError(fullname)\n"
        "        return None\n"
        "sys.meta_path.insert(0, _Block())\n"
        "from ci_esta.testing.canary_action import CanaryConfig, build_canary\n"
        f"work = Path({str(tmp_path)!r})\n"
        "(work / 'src').mkdir(parents=True, exist_ok=True)\n"
        "(work / 'src/lib.rs').write_text('#[test] fn f() {}')\n"
        "junit = work / 'junit-group-1.xml'\n"
        "junit.write_text('<testsuite><testcase file=\"src/lib.rs\" name=\"f\"><failure/></testcase></testsuite>')\n"
        "cfg = CanaryConfig(artifact_directory=work, junit_pattern='junit-*.xml', shard_count=1,\n"
        "                   output=work / 'out.txt', working_directory=work, test_files='nextest')\n"
        "res = build_canary(cfg)\n"
        "assert res.selected_files == ['src/lib.rs'], res\n"
        "assert 'pytest_selective' not in sys.modules\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root / "src")},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
