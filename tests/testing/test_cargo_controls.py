"""Real cargo and cargo-nextest Round 1 soundness, evidence, sharding, and lane controls."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from pytest_selective.ci import Lane, LaneConfig
from pytest_selective.impact_models import ImpactConfig

from ci_esta.testing.cargo.cli import main as cargo_cli_main
from ci_esta.testing.cargo.execution import cargo_work_selection_report, run_cargo_tests
from ci_esta.testing.cargo.graph import CargoRunner
from ci_esta.testing.cargo.models import CargoRunRequest
from ci_esta.testing.cargo.nextest import ShardPlan, nextest_failed_tests
from ci_esta.testing.cargo.workspace import load_workspace
from ci_esta.testing.junit import learn_junit_timings, plan_failure_canary
from ci_esta.testing.native.models import ReportContext
from ci_esta.testing.native.selection import select_affected
from ci_esta.testing.report_dialects import DIALECTS
from ci_esta.testing.work_plan import plan_work
from tests.testing.git_repo import commit, write
from tests.testing.test_cargo_selection import _init_rust_workspace, requires_cargo_nextest


@requires_cargo_nextest
def test_full_checkpoint_preserves_workspace_feature_unification_across_shards_and_canary(tmp_path: Path):
    """GV #1 / Architect #3 / Rust Advisor #1: full checkpoints always compile with --workspace."""
    repo, base = _init_rust_workspace(tmp_path)
    write(
        repo,
        "crates/core/Cargo.toml",
        '[package]\nname = "core-lib"\nversion = "0.1.0"\nedition = "2021"\n'
        "[features]\nextra = []\n"
        '[dependencies]\next-helper = { path = "../../vendor/ext" }\n'
        '[dev-dependencies]\ndevutil = { path = "../devutil" }\n',
    )
    write(
        repo,
        "crates/app/Cargo.toml",
        '[package]\nname = "app-crate"\nversion = "0.1.0"\nedition = "2021"\n'
        '[dependencies]\ncore-lib = { path = "../core", features = ["extra"] }\n',
    )
    write(
        repo,
        "crates/core/src/lib.rs",
        "pub fn compute() -> i32 { ext_helper::magic() + 2 }\n"
        "#[cfg(test)]\nmod tests {\n"
        "  #[test] fn unit_ok() { assert_eq!(super::compute(), devutil::expected()); }\n"
        '  #[cfg(feature = "extra")]\n'
        '  #[test] fn extra_feature_fails() { panic!("feature-gated failure"); }\n'
        "}\n",
    )
    commit(repo)

    res_sharded = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            base=base,
            full=True,
            shards=2,
            compile_scope="affected",
            output_directory=tmp_path / "out-sharded",
            selector="package",
        )
    )
    assert res_sharded.exit_code != 0
    assert res_sharded.failed_files == ["crates/core/src/lib.rs"]

    res_canary = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            base=base,
            full=True,
            compile_scope="affected",
            previous_failures=["crates/app/src/lib.rs"],
            output_directory=tmp_path / "out-canary",
            selector="package",
        )
    )
    assert res_canary.exit_code != 0
    assert res_canary.previous_failures_outcome == "passed"
    assert res_canary.failed_files == ["crates/core/src/lib.rs"]


@requires_cargo_nextest
def test_incomplete_archive_required_features_empty_full_plan_and_run_ignored(tmp_path: Path):
    """GV #2 / Architect #2: missing binaries never count as executed; ignored matches are preserved."""
    repo, base = _init_rust_workspace(tmp_path)
    write(
        repo,
        "crates/app/src/lib.rs",
        "pub fn run() -> i32 { core_lib::compute() }\n"
        "#[cfg(test)]\nmod tests {\n"
        '  #[test] fn app_fails() { panic!("boom"); }\n'
        "}\n",
    )
    commit(repo)

    # Archive ONLY -p core-lib while app-crate fails!
    partial_archive = tmp_path / "partial.tar.zst"
    subprocess.run(
        ["cargo", "nextest", "archive", "-p", "core-lib", "--archive-file", str(partial_archive)],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    for shards in (1, 2):
        res = run_cargo_tests(
            CargoRunRequest(
                cwd=repo,
                full=True,
                shards=shards,
                archive_file=str(partial_archive),
                output_directory=tmp_path / f"out-partial-{shards}",
            )
        )
        assert res.exit_code != 0
        assert res.complete is False

    # Naming missing app-crate in previous_failures on partial archive must NOT report passed!
    res_prev = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            full=True,
            archive_file=str(partial_archive),
            previous_failures=["crates/app/src/lib.rs"],
            output_directory=tmp_path / "out-partial-prev",
        )
    )
    assert res_prev.exit_code != 0
    assert res_prev.previous_failures_outcome != "passed"

    # Empty full plan (-E none()) must fail for BOTH shards=1 and shards=2!
    for shards in (1, 2):
        res_empty = run_cargo_tests(
            CargoRunRequest(
                cwd=repo,
                full=True,
                shards=shards,
                nextest_args=["-E", "none()"],
                output_directory=tmp_path / f"out-empty-{shards}",
            )
        )
        assert res_empty.exit_code != 0
        assert res_empty.complete is False

    # --run-ignored only must NOT drop matched ignored test `unit_ignored` (which panics)!
    res_ignored = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            full=True,
            nextest_args=["--run-ignored", "only"],
            output_directory=tmp_path / "out-ignored",
        )
    )
    assert res_ignored.exit_code != 0
    assert res_ignored.failed_files == ["crates/core/src/lib.rs"]

    # [[test]] with unsatisfied required-features must NOT be credited as executed!
    write(
        repo,
        "crates/core/Cargo.toml",
        '[package]\nname = "core-lib"\nversion = "0.1.0"\nedition = "2021"\n'
        "[features]\nspecial = []\n"
        '[[test]]\nname = "gated"\npath = "tests/gated.rs"\nrequired-features = ["special"]\n'
        '[dependencies]\next-helper = { path = "../../vendor/ext" }\n'
        '[dev-dependencies]\ndevutil = { path = "../devutil" }\n',
    )
    write(repo, "crates/core/tests/gated.rs", "#[test] fn gated_ok() {}\n")
    write(
        repo,
        "crates/app/src/lib.rs",
        "pub fn run() -> i32 { core_lib::compute() }\n"
        "#[cfg(test)]\nmod tests {\n  #[test] fn app_ok() { assert_eq!(super::run(), 42); }\n}\n",
    )
    commit(repo)
    res_gated = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            full=True,
            output_directory=tmp_path / "out-gated",
        )
    )
    assert res_gated.exit_code != 0
    assert res_gated.complete is False
    assert "crates/core/tests/gated.rs" not in (res_gated.executed_files or [])


@requires_cargo_nextest
def test_portable_shard_plan_and_sharded_previous_failures_cover_every_test(tmp_path: Path):
    """Architect #4/#15 + Rust Advisor #3 + just#2 catch: matrix shards never drift or skip tests."""
    repo, _base = _init_rust_workspace(tmp_path)
    archive = tmp_path / "ws.tar.zst"
    subprocess.run(
        ["cargo", "nextest", "archive", "--workspace", "--archive-file", str(archive)],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    plan_dir = tmp_path / "plan"
    rc = cargo_cli_main(
        [
            "plan-shards",
            "--repo",
            str(repo),
            "--shards",
            "2",
            "--archive-file",
            str(archive),
            "--output-dir",
            str(plan_dir),
        ]
    )
    assert rc == 0
    plan_file = plan_dir / "shard-plan.json"
    shard_plan = ShardPlan.model_validate_json(plan_file.read_text(encoding="utf-8"))
    assert shard_plan.total_shards == 2
    assert [s.config_path for s in shard_plan.shards] == ["shard-1.toml", "shard-2.toml"]
    planned_cases = {case for s in shard_plan.shards for case in s.cases}
    assert len(planned_cases) == 4

    # Simulate two matrix runners with DIFFERENT timing histories consuming the same portable shard-plan.json.
    hist_a = tmp_path / "hist_a.json"
    hist_b = tmp_path / "hist_b.json"
    hist_a.write_text(json.dumps({"crates/core/src/lib.rs::tests::unit_compute": 100.0}))
    hist_b.write_text(json.dumps({"crates/app/src/lib.rs::tests::app_ok": 100.0}))

    r1 = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            full=True,
            archive_file=str(archive),
            shard_plan=plan_file,
            shard_index=1,
            timing_history=str(hist_a),
            previous_failures=["crates/app/src/lib.rs"],
            output_directory=tmp_path / "out-m1",
        )
    )
    r2 = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            full=True,
            archive_file=str(archive),
            shard_plan=plan_file,
            shard_index=2,
            timing_history=str(hist_b),
            output_directory=tmp_path / "out-m2",
        )
    )
    assert r1.exit_code == 0 and r2.exit_code == 0
    assert r1.previous_failures_outcome == "passed"
    assert sorted(set(r1.executed_files or []) | set(r2.executed_files or [])) == sorted(
        t.file for t in load_workspace(repo).test_targets
    )

    # Also test matrix shards WITHOUT shard_plan when shard 1 gets previous_failures and shard 2 does not (just#2 bug!).
    j1 = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            full=True,
            shards=2,
            shard_index=1,
            previous_failures=["crates/app/src/lib.rs"],
            output_directory=tmp_path / "out-j1",
        )
    )
    j2 = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            full=True,
            shards=2,
            shard_index=2,
            output_directory=tmp_path / "out-j2",
        )
    )
    assert j1.exit_code == 0 and j2.exit_code == 0
    # Verify exact union of JUnit cases across shard 1 batch + shard 2 batch equals all 4 workspace tests!
    from ci_esta.testing.cargo.nextest import parse_nextest_junit

    observed_j1 = parse_nextest_junit(tmp_path / "out-j1/junit-0-full.xml")
    observed_j2 = parse_nextest_junit(tmp_path / "out-j2/junit-1-full.xml")
    assert observed_j1 is not None and observed_j2 is not None
    assert (observed_j1[0] | observed_j2[0]) == planned_cases


@requires_cargo_nextest
def test_nested_workspace_profile_ci_and_default_filter_preserved(tmp_path: Path):
    """Architect #12/#13 + git-cliff#2 live catch: nested workspace + [profile.ci] + default-filter."""
    repo = tmp_path / "polyglot"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    write(repo, ".gitignore", "rust/target/\nrust/custom-store/\n")
    write(
        repo,
        "rust/Cargo.toml",
        '[workspace]\nmembers = ["crates/a", "crates/b"]\nresolver = "2"\n',
    )
    write(
        repo,
        "rust/.config/nextest.toml",
        '[store]\ndir = "custom-store"\n'
        '[test-groups.serial]\nmax-threads = 1\n'
        '[profile.ci]\nretries = 1\ndefault-filter = "not test(=excluded_fail)"\n'
        '[profile.ci.junit]\npath = "repo-junit.xml"\n'
        '[[profile.ci.overrides]]\nfilter = "test(=ok_a)"\ntest-group = "serial"\n',
    )
    write(repo, "rust/crates/a/Cargo.toml", '[package]\nname = "crate-a"\nversion = "0.1.0"\nedition = "2021"\n')
    write(
        repo,
        "rust/crates/a/src/lib.rs",
        "#[test] fn ok_a() {}\n"
        '#[test] fn excluded_fail() { panic!("must remain excluded by profile.ci"); }\n',
    )
    write(repo, "rust/crates/b/Cargo.toml", '[package]\nname = "crate-b"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "rust/crates/b/src/lib.rs", "#[test] fn ok_b() {}\n")
    subprocess.run(
        ["cargo", "generate-lockfile", "--offline", "--manifest-path", "rust/Cargo.toml"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    base = commit(repo)

    # Full run with profile="ci" must inherit [profile.ci] without exit 96 and preserve default-filter!
    res_full = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            manifest_path="rust/Cargo.toml",
            profile="ci",
            full=True,
            output_directory=tmp_path / "out-nested-full",
        )
    )
    assert res_full.exit_code == 0, res_full.executions
    assert res_full.complete is True

    # Scoped run on crate-a must ALSO preserve profile.ci's default-filter and resolve custom-store JUnit!
    write(
        repo,
        "rust/crates/a/src/lib.rs",
        "#[test] fn ok_a() { assert_eq!(1, 1); }\n"
        '#[test] fn excluded_fail() { panic!("must remain excluded by profile.ci"); }\n',
    )
    commit(repo)
    res_scoped = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            manifest_path="rust/Cargo.toml",
            base=base,
            profile="ci",
            selector="package",
            output_directory=tmp_path / "out-nested-scoped",
        )
    )
    assert res_scoped.exit_code == 0, res_scoped.executions
    assert res_scoped.mode == "scoped"
    assert res_scoped.selected_packages == ["crate-a"]
    assert res_scoped.complete is True

    # Verify nextest JUnit dialect also resolves nested workspace targets!
    junit_xml = tmp_path / "nested-fail.xml"
    junit_xml.write_text(
        '<testsuite name="crate-a"><testcase classname="crate-a" name="ok_a"><failure/></testcase></testsuite>',
        encoding="utf-8",
    )
    canary = plan_failure_canary([junit_xml], working_directory=repo, dialect=DIALECTS["nextest"])
    assert canary.selected_files == ["rust/crates/a/src/lib.rs"]


@requires_cargo_nextest
def test_real_nextest_flaky_pass_vs_configured_flaky_fail(tmp_path: Path):
    """Architect #8 / Rust Advisor #2: real nextest 0.9.155 flaky-result=pass vs flaky-result=fail."""
    repo = tmp_path / "flaky-ws"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    marker = tmp_path / "flaky-marker.txt"
    write(repo, ".gitignore", "target/\n")
    write(repo, "Cargo.toml", '[package]\nname = "flaky-pkg"\nversion = "0.1.0"\nedition = "2021"\n')
    write(
        repo,
        "src/lib.rs",
        "#[test]\nfn flaky_case() {\n"
        f"    let p = std::path::Path::new({json.dumps(str(marker))});\n"
        '    if !p.exists() { std::fs::write(p, "1").unwrap(); panic!("first try"); }\n'
        "}\n",
    )
    write(repo, ".config/nextest.toml", '[profile.default]\nretries = 1\nflaky-result = "pass"\n')
    commit(repo)

    # 1. flaky-result = "pass": green run, empty failed_files, learn_junit_timings accepts it!
    marker.unlink(missing_ok=True)
    out_pass = tmp_path / "out-pass"
    res_pass = run_cargo_tests(CargoRunRequest(cwd=repo, full=True, output_directory=out_pass))
    assert res_pass.exit_code == 0
    assert res_pass.failed_files == []
    junit_pass = list(out_pass.glob("junit-*.xml"))
    assert nextest_failed_tests(junit_pass) == []
    learned = learn_junit_timings(junit_pass, working_directory=repo, dialect=DIALECTS["nextest"])
    assert "src/lib.rs" in learned.durations

    # 2. flaky-result = "fail": red run, terminal failure recorded in failed_files and canary!
    write(repo, ".config/nextest.toml", '[profile.default]\nretries = 1\nflaky-result = "fail"\n')
    commit(repo)
    marker.unlink(missing_ok=True)
    out_fail = tmp_path / "out-fail"
    res_fail = run_cargo_tests(CargoRunRequest(cwd=repo, full=True, output_directory=out_fail))
    assert res_fail.exit_code != 0
    assert res_fail.failed_files == ["src/lib.rs"]
    junit_fail = list(out_fail.glob("junit-*.xml"))
    assert nextest_failed_tests(junit_fail) == [("flaky-pkg", "flaky_case")]
    assert plan_failure_canary(junit_fail, working_directory=repo, dialect=DIALECTS["nextest"]).selected_files == [
        "src/lib.rs"
    ]


@requires_cargo_nextest
def test_doctest_only_library_and_independent_doctest_reporting(tmp_path: Path):
    """GV #4 / Architect #10/#16: [lib] test=false, doctest=true selected; doctest status/duration independent."""
    repo, _base = _init_rust_workspace(tmp_path)
    write(
        repo,
        "Cargo.toml",
        '[workspace]\nmembers = ["crates/core", "crates/app", "crates/devutil", "crates/cli-notests", "crates/doconly"]\n'
        'exclude = ["vendor/ext"]\nresolver = "2"\n',
    )
    write(
        repo,
        "crates/doconly/Cargo.toml",
        '[package]\nname = "doconly"\nversion = "0.1.0"\nedition = "2021"\n'
        "[lib]\ntest = false\ndoctest = true\n",
    )
    write(repo, "crates/doconly/src/lib.rs", "/// ```\n/// assert_eq!(doconly::val(), 1);\n/// ```\npub fn val() -> i32 { 1 }\n")
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True, capture_output=True)
    base = commit(repo)

    # Break doctest in doconly!
    write(repo, "crates/doconly/src/lib.rs", "/// ```\n/// assert_eq!(doconly::val(), 999);\n/// ```\npub fn val() -> i32 { 1 }\n")
    head_broken = commit(repo)

    # plan_work must select doconly's lane!
    config = LaneConfig(
        graph=ImpactConfig(module_roots=["."], test_roots=["crates"]),
        lanes={
            "core": Lane(roots=["crates/core"]),
            "doconly": Lane(roots=["crates/doconly"]),
        },
        global_inputs=["uv.lock"],
    )
    lp = plan_work(repo, config, base, head_broken)
    assert lp.lanes["doconly"] is True, lp.lane_reasons

    # run_cargo_tests(run_doctests=True) must select doconly, run cargo test --doc, fail aggregate exit,
    # and report Cargo tests = passed/unaffected independently of Rust doctests = failed!
    res = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            base=base,
            output_directory=tmp_path / "out-doconly",
            selector="package",
            run_doctests=True,
        )
    )
    assert res.exit_code != 0
    assert res.nextest_exit_code == 0
    assert res.doctest_packages == ["doconly"]
    assert res.doctest_exit_code != 0
    report = cargo_work_selection_report(res, ReportContext(run_id=1, attempt=1, head_sha=res.tested_sha))
    assert [d.name for d in report.decisions] == ["Cargo tests", "Rust doctests"]
    assert report.decisions[0].execution is not None and report.decisions[0].execution.status == "passed"
    assert report.decisions[1].execution is not None and report.decisions[1].execution.status == "failed"

    # Unaffected doctest crate (only cli-notests changed) still emits Rust doctests as "unaffected"!
    write(repo, "crates/cli-notests/src/main.rs", 'fn main() { println!("v2"); }\n')
    commit(repo)
    res_unaff = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            base=head_broken,
            output_directory=tmp_path / "out-unaff",
            selector="package",
            run_doctests=True,
        )
    )
    assert res_unaff.exit_code == 0
    rep_unaff = cargo_work_selection_report(res_unaff, ReportContext(run_id=2, attempt=1, head_sha=res_unaff.tested_sha))
    assert [d.name for d in rep_unaff.decisions] == ["Cargo tests", "Rust doctests"]
    assert rep_unaff.decisions[1].decision == "unaffected"


@requires_cargo_nextest
def test_passing_canary_followed_by_remainder_compile_error_preserves_evidence(tmp_path: Path):
    """GV #5: passing canary + remainder compile error writes cargo-execution.json without raising."""
    repo, base = _init_rust_workspace(tmp_path)
    write(repo, "crates/app/src/lib.rs", "pub fn broken_syntax( -> i32 { }\n")
    commit(repo)

    out_dir = tmp_path / "out-compile-err"
    res = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            base=base,
            output_directory=out_dir,
            selector="package",
            previous_failures=["crates/core/tests/integ.rs"],
            stop_on_previous_failure=True,
        )
    )
    assert res.exit_code != 0
    assert res.complete is False
    assert res.previous_failures_outcome == "passed"
    assert res.executed_files is None
    assert (out_dir / "cargo-execution.json").is_file()


@requires_cargo_nextest
def test_graph_soundness_unmodeled_rs_deleted_helper_examples_external_cfg_dep_and_missing_cargo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """GV #3 / Architect #5/#6/#7: unmodeled .rs, deleted helper, examples, cfg target dep, missing cargo."""
    repo, _base = _init_rust_workspace(tmp_path)
    write(repo, "shared/value.rs", "pub const VAL: i32 = 42;\n")
    write(repo, "crates/app/src/helper.rs", "pub fn h() -> i32 { 1 }\n")
    write(repo, "crates/app/examples/ex.rs", "fn main() {}\n")
    write(
        repo,
        "crates/app/src/lib.rs",
        "mod helper;\n"
        'include!("../../../shared/value.rs");\n'
        "pub fn run() -> i32 { core_lib::compute() + helper::h() - 1 }\n"
        "#[cfg(test)]\nmod tests {\n  #[test] fn app_ok() { assert_eq!(super::run(), VAL); }\n}\n",
    )
    # Add target-specific path dependency from external vendor/ext back to workspace member devutil!
    write(
        repo,
        "vendor/ext/Cargo.toml",
        '[package]\nname = "ext-helper"\nversion = "0.1.0"\nedition = "2021"\n'
        "[target.'cfg(unix)'.dependencies]\ndevutil = { path = \"../../crates/devutil\" }\n",
    )
    base = commit(repo)
    workspace = load_workspace(repo)
    # External path package resolves [target.'cfg(unix)'.dependencies] via cargo metadata!
    assert "devutil" in workspace.packages["ext-helper"].normal_deps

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

    # 1. Editing devutil now reaches ext-helper -> core-lib -> app-crate via cfg(unix) dep!
    write(repo, "crates/devutil/src/lib.rs", "pub fn expected() -> i32 { 42 } // cfg-dep\n")
    head1 = commit(repo)
    plan_cfg = select_affected(
        CargoRunRequest(cwd=repo, base=base, output_directory=tmp_path / "o-cfg", selector="package"),
        CargoRunner(selector="package", workspace=workspace),
    )
    assert plan_cfg.mode == "scoped"
    assert "crates/app/src/lib.rs" in (plan_cfg.selected_files or [])

    # 2. Editing unmodeled shared/value.rs (outside any package) falls back in BOTH select_affected & plan_work!
    write(repo, "shared/value.rs", "pub const VAL: i32 = 99;\n")
    head2 = commit(repo)
    plan_shared = select_affected(
        CargoRunRequest(cwd=repo, base=head1, output_directory=tmp_path / "o-shared", selector="package"),
        CargoRunner(selector="package", workspace=workspace),
    )
    assert plan_shared.mode == "full"
    lp_shared = plan_work(repo, config, head1, head2)
    assert all(lp_shared.lanes.values()), lp_shared.lane_reasons

    # 3. Editing crates/app/examples/ex.rs selects app-crate (included in package compile inputs)!
    write(repo, "crates/app/examples/ex.rs", 'fn main() { println!("ex"); }\n')
    head3 = commit(repo)
    plan_ex = select_affected(
        CargoRunRequest(cwd=repo, base=head2, output_directory=tmp_path / "o-ex", selector="package"),
        CargoRunner(selector="package", workspace=workspace),
    )
    assert plan_ex.mode == "scoped"
    assert "crates/app/src/lib.rs" in (plan_ex.selected_files or [])

    # 4. Deleting crates/app/src/helper.rs falls back in BOTH select_affected & plan_work!
    (repo / "crates/app/src/helper.rs").unlink()
    head4 = commit(repo)
    plan_del = select_affected(
        CargoRunRequest(cwd=repo, base=head3, output_directory=tmp_path / "o-del", selector="package"),
        CargoRunner(selector="package", workspace=workspace),
    )
    assert plan_del.mode == "full"
    lp_del = plan_work(repo, config, head3, head4)
    assert all(lp_del.lanes.values()), lp_del.lane_reasons

    # 5. Missing `cargo` executable (while git remains on PATH) does NOT crash plan_work; returns conservative fallback!
    git_only_bin = tmp_path / "git-only-bin"
    git_only_bin.mkdir()
    git_path = shutil.which("git")
    assert git_path is not None
    (git_only_bin / "git").symlink_to(git_path)
    monkeypatch.setenv("PATH", str(git_only_bin))
    lp_nocargo = plan_work(repo, config, head2, head3)
    assert all(lp_nocargo.lanes.values()), lp_nocargo.lane_reasons
    assert any("Cargo dependency graph unavailable" in r for r in lp_nocargo.lane_reasons["app"])
