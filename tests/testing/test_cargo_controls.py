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
    assert any("crates/core/tests/gated.rs" in (b.error or "") for b in res_gated.executions)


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

    # 2a. Editing shared/value.rs (referenced via include!) accurately selects app-crate in BOTH entry points!
    write(repo, "shared/value.rs", "pub const VAL: i32 = 99;\n")
    head2a = commit(repo)
    plan_shared = select_affected(
        CargoRunRequest(cwd=repo, base=head1, output_directory=tmp_path / "o-shared", selector="package"),
        CargoRunner(selector="package", workspace=workspace),
    )
    assert plan_shared.mode == "scoped"
    assert plan_shared.selected_files == ["crates/app/src/lib.rs"]
    lp_shared = plan_work(repo, config, head1, head2a)
    assert lp_shared.lanes["app"] is True, lp_shared.lane_reasons

    # 2b. Editing an unmodeled .rs file outside all packages (e.g. vendored [patch] crate) falls back to full!
    write(repo, "patched/unmodeled.rs", "pub fn x() -> i32 { 1 }\n")
    head2 = commit(repo)
    plan_unmod = select_affected(
        CargoRunRequest(cwd=repo, base=head2a, output_directory=tmp_path / "o-unmod", selector="package"),
        CargoRunner(selector="package", workspace=workspace),
    )
    assert plan_unmod.mode == "full"
    lp_unmod = plan_work(repo, config, head2a, head2)
    assert all(lp_unmod.lanes.values()), lp_unmod.lane_reasons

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


@requires_cargo_nextest
def test_scoped_matrix_shards_with_unaffected_canary_and_diverging_timings_never_skip_tests(tmp_path: Path):
    """GV R2 #1 & Architect R2 #1: scoped canary on shard 1 and diverging local timings never drop cases."""
    from ci_esta.testing.cargo.nextest import parse_nextest_junit

    repo, base = _init_rust_workspace(tmp_path)
    # Break a test in crates/core/tests/integ.rs only (app-crate is unaffected!).
    write(
        repo,
        "crates/core/tests/integ.rs",
        '#[test] fn integ_fail() { panic!("must not be skipped"); }\n'
        "#[test] fn integ_ok_1() { assert_eq!(core_lib::compute(), 42); }\n"
        "#[test] fn integ_ok_2() { assert_eq!(core_lib::compute(), 42); }\n"
        "#[test] fn integ_ok_3() { assert_eq!(core_lib::compute(), 42); }\n",
    )
    commit(repo)

    # Shard 1 has unaffected canary `crates/app/src/lib.rs`, shard 2 has none.
    s1 = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            base=base,
            shards=2,
            shard_index=1,
            previous_failures=["crates/app/src/lib.rs"],
            output_directory=tmp_path / "out-scoped-s1",
            selector="package",
        )
    )
    s2 = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            base=base,
            shards=2,
            shard_index=2,
            output_directory=tmp_path / "out-scoped-s2",
            selector="package",
        )
    )
    # Plain unsharded run fails; combined matrix shards MUST also fail and cover all 4 integ tests!
    assert (s1.exit_code != 0) or (s2.exit_code != 0)
    obs1 = parse_nextest_junit(tmp_path / "out-scoped-s1/junit-0-affected.xml")
    obs2 = parse_nextest_junit(tmp_path / "out-scoped-s2/junit-1-affected.xml")
    assert obs1 is not None and obs2 is not None
    assert (obs1[0] | obs2[0]) == {
        ("core-lib::integ", "integ_fail"),
        ("core-lib::integ", "integ_ok_1"),
        ("core-lib::integ", "integ_ok_2"),
        ("core-lib::integ", "integ_ok_3"),
    }

    # Fix integ test, then test diverging local timing histories on full indexed shards WITHOUT shard_plan!
    write(repo, "crates/core/tests/integ.rs", "#[test] fn integ_compute() { assert_eq!(core_lib::compute(), 42); }\n")
    commit(repo)
    hist_a = tmp_path / "hist_a.json"
    hist_b = tmp_path / "hist_b.json"
    hist_a.write_text(json.dumps({"crates/core/src/lib.rs::tests::unit_compute": 100.0}))
    hist_b.write_text(json.dumps({"crates/app/src/lib.rs::tests::app_ok": 100.0}))
    f1 = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            full=True,
            shards=2,
            shard_index=1,
            timing_history=str(hist_a),
            output_directory=tmp_path / "out-full-h1",
        )
    )
    f2 = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            full=True,
            shards=2,
            shard_index=2,
            timing_history=str(hist_b),
            output_directory=tmp_path / "out-full-h2",
        )
    )
    assert f1.exit_code == 0 and f2.exit_code == 0
    fo1 = parse_nextest_junit(tmp_path / "out-full-h1/junit-0-full.xml")
    fo2 = parse_nextest_junit(tmp_path / "out-full-h2/junit-1-full.xml")
    assert fo1 is not None and fo2 is not None
    assert len(fo1[0] | fo2[0]) == 4


@requires_cargo_nextest
def test_saved_shard_plan_rejects_mismatched_features_args_profile_and_stale_sha(tmp_path: Path):
    """GV R2 #2 & Architect R2 #2: ShardPlan rejects cargo_args, nextest_args, profile, and SHA drift."""
    repo, _base = _init_rust_workspace(tmp_path)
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
        "crates/core/src/lib.rs",
        "pub fn compute() -> i32 { ext_helper::magic() + 2 }\n"
        "#[cfg(test)]\nmod tests {\n"
        "  #[test] fn unit_compute() { assert_eq!(super::compute(), devutil::expected()); }\n"
        "  #[test] #[ignore] fn unit_ignored() { panic!(\"ignored\"); }\n"
        '  #[cfg(feature = "extra")]\n'
        '  #[test] fn extra_fail() { panic!("extra feature boom"); }\n'
        "}\n",
    )
    write(repo, ".config/nextest.toml", "[profile.ci]\nretries = 0\n")
    commit(repo)

    plan_dir = tmp_path / "plan-default"
    assert cargo_cli_main(["plan-shards", "--repo", str(repo), "--shards", "2", "--output-dir", str(plan_dir)]) == 0
    plan_file = plan_dir / "shard-plan.json"

    # 1. Running with --all-features against default plan must FAIL!
    r_feat = run_cargo_tests(
        CargoRunRequest(
            cwd=repo, full=True, shard_plan=plan_file, shard_index=1,
            cargo_args=["--all-features"], output_directory=tmp_path / "o-feat",
        )
    )
    assert r_feat.exit_code != 0 and r_feat.complete is False

    # 2. Running with --run-ignored all against default plan must FAIL!
    r_ign = run_cargo_tests(
        CargoRunRequest(
            cwd=repo, full=True, shard_plan=plan_file, shard_index=1,
            nextest_args=["--run-ignored", "all"], output_directory=tmp_path / "o-ign",
        )
    )
    assert r_ign.exit_code != 0 and r_ign.complete is False

    # 3. Running with profile="ci" against profile="default" plan must FAIL!
    r_prof = run_cargo_tests(
        CargoRunRequest(
            cwd=repo, full=True, shard_plan=plan_file, shard_index=1,
            profile="ci", output_directory=tmp_path / "o-prof",
        )
    )
    assert r_prof.exit_code != 0 and r_prof.complete is False

    # 4. Stale plan from older commit after adding a new test must FAIL (even sequentially)!
    write(
        repo,
        "crates/app/src/lib.rs",
        "pub fn run() -> i32 { core_lib::compute() }\n"
        "#[cfg(test)]\nmod tests {\n"
        "  #[test] fn app_ok() { assert_eq!(super::run(), 42); }\n"
        '  #[test] fn app_new_fail() { panic!("new test"); }\n'
        "}\n",
    )
    commit(repo)
    r_stale = run_cargo_tests(
        CargoRunRequest(cwd=repo, full=True, shard_plan=plan_file, output_directory=tmp_path / "o-stale")
    )
    assert r_stale.exit_code != 0 and r_stale.complete is False

    # 5. Planning with --cargo-args '["--all-features"]' includes extra_fail and catches it!
    plan_feat_dir = tmp_path / "plan-feat"
    assert (
        cargo_cli_main(
            [
                "plan-shards", "--repo", str(repo), "--shards", "2",
                "--cargo-args", '["--all-features"]', "--output-dir", str(plan_feat_dir),
            ]
        )
        == 0
    )
    loaded = ShardPlan.model_validate_json((plan_feat_dir / "shard-plan.json").read_text(encoding="utf-8"))
    assert ("core-lib", "tests::extra_fail") in {c for s in loaded.shards for c in s.cases}


@requires_cargo_nextest
def test_package_graph_scans_cross_package_include_str_and_path_attr(tmp_path: Path):
    """Architect R2 #3: package_graph catches cross-package include_str! and #[path] reads."""
    repo = tmp_path / "cross"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    write(repo, ".gitignore", "target/\n")
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["crates/a", "crates/b"]\nresolver = "2"\n')
    write(repo, "crates/a/Cargo.toml", '[package]\nname = "crate-a"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/b/Cargo.toml", '[package]\nname = "crate-b"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/b/data/v.txt", "ok")
    write(repo, "crates/b/src/c.rs", "pub fn val() -> i32 { 7 }\n")
    write(repo, "crates/b/src/lib.rs", "#[test] fn b_ok() {}\n")
    write(
        repo,
        "crates/a/src/lib.rs",
        '#[path = "../../b/src/c.rs"]\nmod c;\n'
        'const DATA: &str = include_str!("../../b/data/v.txt");\n'
        '#[test] fn a_checks_b() { assert_eq!(DATA, "ok"); assert_eq!(c::val(), 7); }\n',
    )
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True, capture_output=True)
    base = commit(repo)

    # Editing b/data/v.txt must select crate-a and fail!
    write(repo, "crates/b/data/v.txt", "broken")
    head1 = commit(repo)
    res1 = run_cargo_tests(
        CargoRunRequest(cwd=repo, base=base, output_directory=tmp_path / "o1", selector="package")
    )
    assert res1.exit_code != 0
    assert "crate-a" in res1.selected_packages

    # Restore data, break b/src/c.rs via #[path]: must also select crate-a and fail!
    write(repo, "crates/b/data/v.txt", "ok")
    write(repo, "crates/b/src/c.rs", "pub fn val() -> i32 { 99 }\n")
    commit(repo)
    res2 = run_cargo_tests(
        CargoRunRequest(cwd=repo, base=head1, output_directory=tmp_path / "o2", selector="package")
    )
    assert res2.exit_code != 0
    assert "crate-a" in res2.selected_packages


@requires_cargo_nextest
def test_package_graph_nested_mod_behind_path_char_raw_strings_and_all_include_delimiters(tmp_path: Path):
    """GV R3 #1 & Architect R3 #1: nested mod behind #[path], char/raw string literals, and []/{} include!."""
    repo = tmp_path / "cross-edge"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    write(repo, ".gitignore", "target/\n")
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["crates/a", "crates/b"]\nresolver = "2"\n')
    write(repo, "crates/a/Cargo.toml", '[package]\nname = "crate-a"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/b/Cargo.toml", '[package]\nname = "crate-b"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/b/src/lib.rs", "#[test] fn b_ok() {}\n")
    write(repo, "crates/b/tests/common/mod.rs", "pub mod util;\n")
    write(repo, "crates/b/tests/common/util.rs", "pub const N: i32 = 1;\n")
    write(repo, "crates/b/data/bracket.txt", "ok-b")
    write(repo, "crates/b/data/brace.txt", "ok-c")
    write(
        repo,
        "crates/a/src/lib.rs",
        "#[allow(dead_code)] const QUOTE: char = '\"';\n"
        '#[allow(dead_code)] const RAW: &str = r"C:\\";\n'
        '#[allow(dead_code)] const GLOB: &str = "glob/*";\n'
        '#[path = "../../b/tests/common/mod.rs"]\nmod common;\n'
        'const BRACKET: &str = include_str!["../../b/data/bracket.txt"];\n'
        'const BRACE: &str = include_str!{"../../b/data/brace.txt"};\n'
        '#[test] fn a_ok() { assert_eq!(common::util::N, 1); assert_eq!(BRACKET, "ok-b"); assert_eq!(BRACE, "ok-c"); }\n',
    )
    write(
        repo,
        "crates/a/tests/it.rs",
        '#[path = "../../b/tests/common/mod.rs"]\nmod common;\n'
        "#[test] fn it_ok() { assert_eq!(common::util::N, 1); }\n",
    )
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True, capture_output=True)
    base = commit(repo)

    # 1. Editing nested b/tests/common/util.rs selects BOTH crate-a lib AND crate-a/tests/it.rs and fails!
    write(repo, "crates/b/tests/common/util.rs", "pub const N: i32 = 2;\n")
    commit(repo)
    r_mod = run_cargo_tests(CargoRunRequest(cwd=repo, base=base, output_directory=tmp_path / "o-mod", selector="package"))
    assert r_mod.exit_code != 0
    assert set(r_mod.failed_files or []) == {"crates/a/src/lib.rs", "crates/a/tests/it.rs"}

    # 2. Editing bracket-delimited include_str![...] after '"' and r"C:\" selects crate-a and fails!
    write(repo, "crates/b/tests/common/util.rs", "pub const N: i32 = 1;\n")
    head2 = commit(repo)
    write(repo, "crates/b/data/bracket.txt", "broken-b")
    commit(repo)
    r_bracket = run_cargo_tests(CargoRunRequest(cwd=repo, base=head2, output_directory=tmp_path / "o-brk", selector="package"))
    assert r_bracket.exit_code != 0
    assert r_bracket.failed_files == ["crates/a/src/lib.rs"]

    # 3. Editing brace-delimited include_str!{...} selects crate-a and fails!
    write(repo, "crates/b/data/bracket.txt", "ok-b")
    head4 = commit(repo)
    write(repo, "crates/b/data/brace.txt", "broken-c")
    commit(repo)
    r_brace = run_cargo_tests(CargoRunRequest(cwd=repo, base=head4, output_directory=tmp_path / "o-brc", selector="package"))
    assert r_brace.exit_code != 0
    assert r_brace.failed_files == ["crates/a/src/lib.rs"]


@requires_cargo_nextest
@pytest.mark.parametrize(
    ("lib_source", "shared_file", "shared_content", "edited_file", "edited_content"),
    [
        (
            '# [path = "../../b/src/shared/mod.rs"]\nmod shared;\n'
            "#[test] fn a_ok() { assert_eq!(shared::VALUE, 1); }\n",
            "crates/b/src/shared/mod.rs",
            "mod child;\npub use self::child::VALUE;\n",
            "crates/b/src/shared/child.rs",
            "pub const VALUE: i32 = 2;\n",
        ),
        (
            'const DATA: &str = include_str !["../../b/data.txt"];\n'
            '#[test] fn a_ok() { assert_eq!(DATA, "ok"); }\n',
            "crates/b/data.txt",
            "ok",
            "crates/b/data.txt",
            "broken",
        ),
        (
            '#[path = "../../b/src/shared/mod.inc"]\nmod shared;\n'
            "#[test] fn a_ok() { assert_eq!(shared::VALUE, 1); }\n",
            "crates/b/src/shared/mod.inc",
            "mod child;\npub use self::child::VALUE;\n",
            "crates/b/src/shared/child.rs",
            "pub const VALUE: i32 = 2;\n",
        ),
    ],
    ids=["spaced-path-attr", "spaced-include-str", "non-rs-path-inc"],
)
def test_package_graph_isolated_spaced_tokens_and_non_rs_path_module(
    tmp_path: Path,
    lib_source: str,
    shared_file: str,
    shared_content: str,
    edited_file: str,
    edited_content: str,
):
    """GV R4 #1 & #2: isolated repos proving spaced # [path]/include_str ! and .inc #[path] modules."""
    repo = tmp_path / "iso"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    write(repo, ".gitignore", "target/\n")
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["crates/a", "crates/b"]\nresolver = "2"\n')
    write(repo, "crates/a/Cargo.toml", '[package]\nname = "crate-a"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/b/Cargo.toml", '[package]\nname = "crate-b"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/b/src/lib.rs", "#[test] fn b_ok() {}\n")
    write(repo, shared_file, shared_content)
    if edited_file != shared_file:
        write(repo, edited_file, "pub const VALUE: i32 = 1;\n")
    write(repo, "crates/a/src/lib.rs", lib_source)
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True, capture_output=True)
    base = commit(repo)

    write(repo, edited_file, edited_content)
    commit(repo)
    res = run_cargo_tests(CargoRunRequest(cwd=repo, base=base, output_directory=tmp_path / "out", selector="package"))
    assert res.exit_code != 0
    assert res.failed_files == ["crates/a/src/lib.rs"]


@requires_cargo_nextest
def test_saved_shard_plan_rejects_partial_archive_omitting_testless_binaries(tmp_path: Path):
    """GV R3 #2: saved full shard plan fails closed if a partial archive drops binaries at the same SHA."""
    repo, _base = _init_rust_workspace(tmp_path)
    full_archive = tmp_path / "full.tar.zst"
    partial_archive = tmp_path / "partial-core-app.tar.zst"
    subprocess.run(
        ["cargo", "nextest", "archive", "--workspace", "--archive-file", str(full_archive)],
        cwd=repo, check=True, capture_output=True,
    )
    # Partial archive has all 4 matching test cases (core-lib + app-crate) but omits devutil and cli-notests!
    subprocess.run(
        ["cargo", "nextest", "archive", "-p", "core-lib", "-p", "app-crate", "--archive-file", str(partial_archive)],
        cwd=repo, check=True, capture_output=True,
    )
    plan_dir = tmp_path / "full-plan"
    assert (
        cargo_cli_main(
            [
                "plan-shards", "--repo", str(repo), "--shards", "2",
                "--archive-file", str(full_archive), "--output-dir", str(plan_dir),
            ]
        )
        == 0
    )
    plan_file = plan_dir / "shard-plan.json"

    # Both indexed shards and sequential execution against the partial archive MUST fail closed!
    for shard_index in (1, 2, None):
        res = run_cargo_tests(
            CargoRunRequest(
                cwd=repo,
                full=True,
                archive_file=str(partial_archive),
                shard_plan=plan_file,
                shard_index=shard_index,
                output_directory=tmp_path / f"out-part-{shard_index}",
            )
        )
        assert res.exit_code != 0
        assert res.complete is False
        assert any("binary mismatch" in (b.error or "") for b in res.executions)


@requires_cargo_nextest
def test_plan_work_custom_lib_path_without_cargo_and_multiple_nested_workspaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Architect R2 #4: missing cargo with custom [lib] path and multiple nested workspaces fall back safely."""
    # Case 1: custom [lib] path = "b.rs" with missing cargo must NOT skip lane b!
    repo1 = tmp_path / "custom-lib"
    subprocess.run(["git", "init", "-q", str(repo1)], check=True)
    write(repo1, "Cargo.toml", '[workspace]\nmembers = ["crates/a", "crates/b"]\nresolver = "2"\n')
    write(repo1, "crates/a/Cargo.toml", '[package]\nname = "a"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo1, "crates/a/src/lib.rs", "#[test] fn a_ok() {}\n")
    write(repo1, "crates/b/Cargo.toml", '[package]\nname = "b"\nversion = "0.1.0"\nedition = "2021"\n[lib]\npath = "b.rs"\n')
    write(repo1, "crates/b/b.rs", "#[test] fn b_ok() {}\n")
    base1 = commit(repo1)
    write(repo1, "crates/b/b.rs", "#[test] fn b_ok() { panic!(); }\n")
    head1 = commit(repo1)

    git_only = tmp_path / "git-only"
    git_only.mkdir()
    git_path = shutil.which("git")
    assert git_path is not None
    (git_only / "git").symlink_to(git_path)
    monkeypatch.setenv("PATH", str(git_only))

    cfg1 = LaneConfig(
        graph=ImpactConfig(module_roots=["."], test_roots=["crates"]),
        lanes={"a": Lane(roots=["crates/a"]), "b": Lane(roots=["crates/b"])},
        global_inputs=["uv.lock"],
    )
    lp1 = plan_work(repo1, cfg1, base1, head1)
    assert lp1.lanes == {"a": True, "b": True}, lp1.lane_reasons

    # Case 2: two nested workspaces r1/Cargo.toml and r2/Cargo.toml must NOT skip r1!
    repo2 = tmp_path / "two-nested"
    subprocess.run(["git", "init", "-q", str(repo2)], check=True)
    write(repo2, "r1/Cargo.toml", '[package]\nname = "r1"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo2, "r1/src/lib.rs", "#[test] fn r1_ok() {}\n")
    write(repo2, "r2/Cargo.toml", '[package]\nname = "r2"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo2, "r2/src/lib.rs", "#[test] fn r2_ok() {}\n")
    base2 = commit(repo2)
    write(repo2, "r1/src/lib.rs", "#[test] fn r1_ok() { panic!(); }\n")
    head2 = commit(repo2)
    cfg2 = LaneConfig(
        graph=ImpactConfig(module_roots=["."], test_roots=["r1", "r2"]),
        lanes={"r1": Lane(roots=["r1"]), "r2": Lane(roots=["r2"])},
        global_inputs=["uv.lock"],
    )
    lp2 = plan_work(repo2, cfg2, base2, head2)
    assert lp2.lanes == {"r1": True, "r2": True}, lp2.lane_reasons
    assert any("multiple nested Cargo workspaces" in r for r in lp2.lane_reasons["r1"])


@requires_cargo_nextest
def test_module_graph_omitting_doctest_only_target_falls_back_and_catches_doctest_failure(tmp_path: Path):
    """GV R2 #3 & Architect R2 #5: module graph missing a doctest-only target fails validation and falls back."""
    import stat

    from ci_esta.testing.cargo.graph import package_graph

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
    commit(repo)

    # Fake cargo-selective emitting all test=true targets while OMITTING doctest-only crates/doconly/src/lib.rs!
    ws = load_workspace(repo)
    files = set(subprocess.check_output(["git", "ls-files"], cwd=repo, text=True).splitlines())
    g = package_graph(ws, files)
    incomplete_g = g.model_copy(
        update={
            "precision": "module",
            "targets": [t for t in g.targets if t.file != "crates/doconly/src/lib.rs"],
        }
    )
    fake_bin = tmp_path / "fake-cargo-selective"
    fake_bin.write_text(f"#!/bin/sh\ncat <<'EOF'\n{incomplete_g.model_dump_json()}\nEOF\n", encoding="utf-8")
    fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR)

    res = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            base=base,
            output_directory=tmp_path / "out-mod-doc",
            selector="auto",
            cargo_selective=str(fake_bin),
            run_doctests=True,
        )
    )
    assert res.exit_code != 0
    assert res.doctest_packages == ["doconly"]
    assert res.doctest_exit_code != 0


@requires_cargo_nextest
def test_platform_default_filter_override_still_shards_and_external_cargo_target_dir_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Architect R2 #7 (platform default-filter override) + just#2 catch (external CARGO_TARGET_DIR)."""
    from ci_esta.testing.cargo.nextest import parse_nextest_junit

    repo, _base = _init_rust_workspace(tmp_path)
    write(
        repo,
        ".config/nextest.toml",
        '[profile.ci]\nretries = 0\n'
        '[[profile.ci.overrides]]\nplatform = "cfg(unix)"\ndefault-filter = "not test(=unit_ignored)"\n',
    )
    commit(repo)

    # 1. Platform override must NOT defeat sharding: 4 tests split across 2 shards (2 + 2, not 4 + 4)!
    res_ov = run_cargo_tests(
        CargoRunRequest(
            cwd=repo, full=True, profile="ci", shards=2, output_directory=tmp_path / "out-ov"
        )
    )
    assert res_ov.exit_code == 0 and res_ov.complete is True
    o1 = parse_nextest_junit(tmp_path / "out-ov/junit-0-full.xml")
    o2 = parse_nextest_junit(tmp_path / "out-ov/junit-1-full.xml")
    assert o1 is not None and o2 is not None
    assert len(o1[0]) < 4 and len(o2[0]) < 4 and len(o1[0] | o2[0]) == 4

    # 2. External CARGO_TARGET_DIR (non-archive AND archive) must find JUnit and pass!
    ext_target = tmp_path / "external-cargo-target"
    monkeypatch.setenv("CARGO_TARGET_DIR", str(ext_target))
    res_ext = run_cargo_tests(
        CargoRunRequest(cwd=repo, full=True, output_directory=tmp_path / "out-ext-target")
    )
    assert res_ext.exit_code == 0 and res_ext.complete is True

    archive = tmp_path / "ext-target.tar.zst"
    subprocess.run(
        ["cargo", "nextest", "archive", "--workspace", "--archive-file", str(archive)],
        cwd=repo, check=True, capture_output=True,
    )
    res_ext_arch = run_cargo_tests(
        CargoRunRequest(
            cwd=repo, full=True, archive_file=str(archive), output_directory=tmp_path / "out-ext-arch"
        )
    )
    assert res_ext_arch.exit_code == 0 and res_ext_arch.complete is True


def test_doctest_scope_packages_expands_to_all_compiled_library_packages(tmp_path: Path) -> None:
    """Unit test: scoped doctests include every library-bearing compiled package and exclude bin-only crates."""
    from ci_esta.testing.cargo.execution import _doctest_scope_packages
    from ci_esta.testing.cargo.workspace import CargoPackage, CargoTarget, CargoWorkspace

    targets = (
        CargoTarget("crates/core/src/lib.rs", "core-lib", "lib", "core_lib", "core-lib", True, True, "crates/core"),
        CargoTarget("crates/app/src/lib.rs", "app-crate", "lib", "app_crate", "app-crate", True, False, "crates/app"),
        CargoTarget("crates/mac/src/lib.rs", "mac-crate", "proc-macro", "mac_crate", "mac-crate", True, False, "crates/mac"),
        CargoTarget("crates/cli/src/main.rs", "cli-bin", "bin", "cli-bin", "cli-bin::bin/cli-bin", True, False, "crates/cli"),
        CargoTarget("crates/doconly/src/lib.rs", "doconly", "lib", "doconly", "doconly", False, True, "crates/doconly"),
    )
    ws = CargoWorkspace(
        repo=tmp_path,
        manifest_path="Cargo.toml",
        workspace_root=".",
        target_directory=tmp_path / "target",
        packages={
            t.package: CargoPackage(name=t.package, package_root=t.package_root, manifest_path=f"{t.package_root}/Cargo.toml")
            for t in targets
        },
        workspace_members=tuple(t.package for t in targets),
        targets=targets,
        test_targets=tuple(t for t in targets if t.test),
        doctest_targets=tuple(t for t in targets if t.doctest),
        binary_to_file={t.binary_id: t.file for t in targets},
        file_to_target={t.file: t for t in targets if t.test},
    )

    assert _doctest_scope_packages(ws, ["core-lib"], ["core-lib", "app-crate", "mac-crate", "cli-bin"]) == [
        "app-crate",
        "core-lib",
        "mac-crate",
    ]
    assert _doctest_scope_packages(ws, ["doconly"], ["core-lib"]) == ["core-lib", "doconly"]


@requires_cargo_nextest
def test_scoped_doctests_pass_matching_library_packages_to_preserve_feature_unification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real Cargo regression test: scoped doctests pass `-p` for all compiled lib packages to preserve feature unification."""
    from ci_esta.testing.cargo import execution as cargo_exec_mod

    repo, _base = _init_rust_workspace(tmp_path)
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
        "[lib]\ndoctest = false\n"
        '[dependencies]\ncore-lib = { path = "../core", features = ["extra"] }\n',
    )
    write(
        repo,
        "crates/core/src/lib.rs",
        "/// ```\n/// assert!(core_lib::has_extra_feature());\n/// ```\n"
        'pub fn has_extra_feature() -> bool { cfg!(feature = "extra") }\n'
        "pub fn compute() -> i32 { ext_helper::magic() + 2 }\n"
        "#[cfg(test)]\nmod tests {\n"
        "  #[test] fn unit_ok() { assert_eq!(super::compute(), devutil::expected()); }\n"
        "}\n",
    )
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True, capture_output=True)
    base = commit(repo)

    # Touch core-lib (selects core-lib + app-crate in nextest, while only core-lib has doctest=true).
    write(
        repo,
        "crates/core/src/lib.rs",
        "/// ```\n/// assert!(core_lib::has_extra_feature());\n/// ```\n"
        'pub fn has_extra_feature() -> bool { cfg!(feature = "extra") }\n'
        "pub fn compute() -> i32 { ext_helper::magic() + 2 }\n"
        "#[cfg(test)]\nmod tests {\n"
        "  #[test] fn unit_ok() { assert_eq!(super::compute(), devutil::expected()); }\n"
        "}\n// touch\n",
    )
    commit(repo)

    recorded_doctest_cmds: list[list[str]] = []
    real_run = cargo_exec_mod.subprocess.run

    def _spy_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd[:3] == ["cargo", "test", "--doc"]:
            recorded_doctest_cmds.append(list(cmd))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(cargo_exec_mod.subprocess, "run", _spy_run)
    res = run_cargo_tests(
        CargoRunRequest(
            cwd=repo,
            base=base,
            output_directory=tmp_path / "out-doctest-unify",
            selector="package",
            run_doctests=True,
        )
    )
    assert res.mode == "scoped"
    assert res.exit_code == 0
    assert res.doctest_exit_code == 0
    assert res.doctest_packages == ["core-lib"]
    assert len(recorded_doctest_cmds) == 1
    cmd = recorded_doctest_cmds[0]
    p_flags = [cmd[i + 1] for i in range(len(cmd) - 1) if cmd[i] == "-p"]
    assert p_flags == ["app-crate", "core-lib"]


def test_nextest_list_streams_stderr_in_real_time_and_preserves_json_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """_nextest_list streams stderr progress live without corrupting JSON stdout and preserves error text."""
    import sys

    from ci_esta.testing.cargo import execution as cargo_exec_mod
    from ci_esta.testing.cargo.execution import _nextest_list

    real_popen = subprocess.Popen
    sample_json = json.dumps({"rust-build-meta": {"target-directory": str(tmp_path / "target")}, "rust-suites": {}})

    def _fake_popen_ok(cmd, **kwargs):
        script = (
            "import sys\n"
            "sys.stderr.write('   Compiling core-lib v0.1.0\\n')\n"
            "sys.stderr.flush()\n"
            f"sys.stdout.write({sample_json!r})\n"
            "sys.stdout.flush()\n"
        )
        return real_popen([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr(cargo_exec_mod.subprocess, "Popen", _fake_popen_ok)
    req = CargoRunRequest(cwd=tmp_path, output_directory=tmp_path / "out")
    listed, rc, err = _nextest_list(req, [], {})
    captured = capsys.readouterr()
    assert rc == 0 and err is None and listed is not None
    assert "Compiling core-lib v0.1.0" in captured.err
    assert captured.out == ""

    def _fake_popen_fail(cmd, **kwargs):
        script = "import sys; sys.stderr.write('error: could not compile `app`\\n'); sys.exit(101)\n"
        return real_popen([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr(cargo_exec_mod.subprocess, "Popen", _fake_popen_fail)
    listed_fail, rc_fail, err_fail = _nextest_list(req, [], {})
    captured_fail = capsys.readouterr()
    assert listed_fail is None and rc_fail == 101
    assert err_fail is not None and "could not compile `app`" in err_fail
    assert "could not compile `app`" in captured_fail.err
