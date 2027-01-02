"""Cargo compile planning controls against real workspace metadata and cargo check."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from pytest_selective.ci import Lane, LaneConfig, LanePlan, plan
from pytest_selective.impact_models import ImpactConfig

from ci_esta.cli import main
from ci_esta.git import tracked_files
from ci_esta.resources import load_per_lane_inputs
from ci_esta.testing.cargo.graph import (
    CargoGraph,
    CargoRunner,
    UnresolvedDependency,
    UnresolvedScope,
    close_cargo_graph,
    load_graph,
    package_graph,
)
from ci_esta.testing.cargo.packages import WorkPlan, plan_cargo_checks
from ci_esta.testing.cargo.workspace import CargoWorkspace, load_workspace
from tests.testing.git_repo import commit, write
from tests.testing.test_cargo_declarations import _make_fake_tool
from tests.testing.test_cargo_selection import _init_rust_workspace

pytestmark = pytest.mark.skipif(shutil.which("cargo") is None, reason="requires cargo")
APP = "crates/app/src/lib.rs"
CORE = "crates/core/src/lib.rs"
DEV = "crates/devutil/src/lib.rs"
CLI = "crates/cli-notests/src/main.rs"
BUILD = "crates/app/build.rs"
LANES = {"check": Lane(roots=["."])}


def _check(repo: Path, args: str, *flags: str, error: str | None = None) -> None:
    run = subprocess.run(
        ["cargo", "check", "--offline", "--all-targets", *args.split(), *flags],
        cwd=repo,
        text=True,
        capture_output=True,
    )
    if error:
        assert run.returncode and error in run.stderr, run.stderr
    else:
        assert run.returncode == 0, run.stderr


def _graph(workspace: CargoWorkspace, *, module: bool = True) -> CargoGraph:
    graph = package_graph(workspace, set(tracked_files(workspace.repo)))
    if module:
        # Model the graph/v1 boundary. Only library roots and build scripts feed package nodes.
        graph = graph.model_copy(update={"precision": "module"})
        roots = {t.file for t in workspace.targets if t.kind in {"lib", "proc-macro"}}
        roots.update(pkg.build_script for pkg in workspace.packages.values() if pkg.build_script)
        for node, paths in graph.edges.items():
            graph.edges[node] = [
                path
                for path in paths
                if path in roots
                or path.startswith("package:")
                or path.endswith("Cargo.toml")
                or path == "vendor/ext/src/lib.rs"
            ]
    return graph


def _plan(workspace: CargoWorkspace, graph: CargoGraph, *changed: str, lanes: dict[str, Lane] = LANES) -> WorkPlan:
    initial = LanePlan(lanes=dict.fromkeys(lanes, False), changed=list(changed), reason="dependency closure")
    return plan_cargo_checks(initial, lanes, workspace, graph)


def _testless_core(repo: Path) -> None:
    with (repo / "crates/core/Cargo.toml").open("a") as manifest:
        manifest.write("[lib]\ntest = false\ndoctest = false\n")
    (repo / "crates/core/tests/integ.rs").unlink()
    commit(repo)


@pytest.mark.parametrize("module", [False, True])
def test_testless_lib_compiles_dev_deps_without_propagating_them(tmp_path: Path, module: bool):
    repo, _ = _init_rust_workspace(tmp_path)
    _testless_core(repo)
    _check(repo, "--workspace")
    write(repo, DEV, "pub fn renamed() -> i32 { 42 }\n")
    commit(repo)
    ws = load_workspace(repo)
    graph = _graph(ws, module=module)
    assert CORE not in CargoRunner(workspace=ws).tests(repo, set(tracked_files(repo)))
    result = _plan(ws, graph, DEV)
    assert result.cargo_packages == {"check": "-p core-lib -p devutil"}
    assert result.selected == []
    assert LanePlan.model_validate_json(result.model_dump_json()).lanes == {"check": True}
    _check(repo, "-p devutil")
    _check(repo, result.cargo_packages["check"], error="cannot find function `expected`")


def test_testless_bin_and_incomplete_inventory(tmp_path: Path):
    repo, _ = _init_rust_workspace(tmp_path)
    with (repo / "crates/cli-notests/Cargo.toml").open("a") as manifest:
        manifest.write('[[bin]]\nname="cli-notests"\npath="src/main.rs"\ntest=false\n')
    write(repo, CLI, 'compile_error!("leaf broke"); fn main() {}\n')
    commit(repo)
    ws = load_workspace(repo)
    graph = _graph(ws)
    result = _plan(ws, graph, CLI)
    assert result.cargo_packages == {"check": "-p cli-notests"}
    _check(repo, result.cargo_packages["check"], error="leaf broke")
    graph.targets[:] = [t for t in graph.targets if t.file != CLI]
    tool = _make_fake_tool(tmp_path / "selective", graph.model_dump_json())
    files = set(tracked_files(repo))
    load_graph(repo, ws, files, selector="module", cargo_selective=str(tool))
    with pytest.raises(ValueError, match="targets do not match"):
        load_graph(repo, ws, files, selector="module", cargo_selective=str(tool), units="all")
    assert _plan(ws, graph, APP).cargo_packages == {"check": "--workspace"}


def test_ambiguous_new_module_must_be_checked(tmp_path: Path):
    repo, _ = _init_rust_workspace(tmp_path)
    write(repo, APP, "mod foo;\n")
    write(repo, "crates/app/src/foo.rs")
    commit(repo)
    _check(repo, "--workspace")
    conflict = "crates/app/src/foo/mod.rs"
    write(repo, conflict)
    commit(repo)
    ws = load_workspace(repo)
    graph = _graph(ws)
    graph.edges[APP] = ["crates/app/src/foo.rs"]
    result = _plan(ws, graph, conflict)
    assert result.cargo_packages == {"check": "-p app-crate"}
    # Rebuild as in a fresh checkout. The old dep-info only lists foo.rs.
    _check(repo, result.cargo_packages["check"], "--target-dir", "target/fresh", error="E0761")


def test_shared_target_root_unions_inputs_and_owners(tmp_path: Path):
    repo, _ = _init_rust_workspace(tmp_path)
    with (repo / "crates/cli-notests/Cargo.toml").open("a") as manifest:
        manifest.write('[lib]\npath="../app/src/lib.rs"\ntest=false\ndoctest=false\n')
    commit(repo)
    ws = load_workspace(repo)
    graph = _graph(ws)
    for target in graph.targets:
        if target.file == APP:
            target.inputs.append(f"{target.package}.txt")
    closed = close_cargo_graph(graph, [APP], set(tracked_files(repo)), {}, workspace=ws, units="all")
    assert {"app-crate.txt", "cli-notests.txt"} <= closed.inputs[APP]
    assert _plan(ws, graph, APP).cargo_packages == {"check": "-p app-crate -p cli-notests"}


def test_docs_leaf_external_crate_and_feature_flags(tmp_path: Path):
    repo, _ = _init_rust_workspace(tmp_path)
    with (repo / "crates/core/Cargo.toml").open("a") as manifest:
        manifest.write("[features]\nextra = []\n")
    commit(repo)
    ws = load_workspace(repo)
    graph = _graph(ws)
    docs = _plan(ws, graph, "docs/guide.md")
    assert docs.lanes == {"check": False} and not docs.cargo_packages
    external = _plan(ws, graph, "vendor/ext/src/lib.rs")
    assert external.cargo_packages == {"check": "-p app-crate -p core-lib"}
    _check(repo, external.cargo_packages["check"])
    leaf = _plan(ws, graph, APP).cargo_packages["check"]
    assert leaf == "-p app-crate"
    _check(repo, "--workspace", "--features", "extra")
    _check(repo, leaf, "--features", "extra", error="extra")
    _check(repo, leaf, "--all-features")
    graph.edges[CORE] = ["crates/core/README.md"]
    assert _plan(ws, graph, "crates/core/README.md").cargo_packages == external.cargo_packages


def test_non_unit_admission_and_msrv_scope(tmp_path: Path, capsys):
    repo, base = _init_rust_workspace(tmp_path)
    write(repo, "justfile", "check:\n    cargo check\n")
    write(repo, APP, "pub fn updated() {}\n")
    head = commit(repo)
    lanes = {
        "check": Lane(roots=["."], inputs=["justfile"]),
        "msrv": Lane(roots=["crates/core", "crates/devutil"], inputs=["justfile"]),
    }
    initial = plan(repo, LaneConfig(graph=ImpactConfig(test_roots=["tests"]), lanes=lanes), base, head)
    assert all(initial.lanes.values()) and "justfile" in str(initial.lane_reasons)
    ws = load_workspace(repo)
    graph = _graph(ws)
    result = plan_cargo_checks(initial, lanes, ws, graph)
    assert result.cargo_packages == {"check": "--workspace", "msrv": "-p core-lib -p devutil"}
    _check(repo, result.cargo_packages["msrv"])
    msrv = {"msrv": lanes["msrv"]}
    assert not _plan(ws, graph, CLI, lanes=msrv).cargo_packages
    assert "cli-notests" in capsys.readouterr().err
    assert _plan(ws, graph, "Cargo.lock", lanes=msrv).cargo_packages == {"msrv": "-p core-lib -p devutil"}


def test_environment_deletion_and_setup_require_full(tmp_path: Path):
    repo, _ = _init_rust_workspace(tmp_path)
    configs = ("clippy.toml", ".clippy.toml", "rustfmt.toml", ".rustfmt.toml")
    for name in (*configs, "deny.toml"):
        write(repo, f"crates/app/{name}")
    commit(repo)
    ws = load_workspace(repo)
    graph = _graph(ws)
    runner = CargoRunner(workspace=ws, cargo_graph=graph, units="all")
    files = set(tracked_files(repo))
    closed = runner.graph(repo, [APP], files, {})
    for name in configs:
        assert name in runner.environment and name not in CargoRunner().environment
        path = f"crates/app/{name}"
        assert not closed.can_ignore(path, files)
        assert _plan(ws, graph, path, APP).cargo_packages == {"check": "--workspace"}
    _check(repo, "--workspace")
    assert not _plan(ws, graph, "crates/app/deny.toml").cargo_packages
    graph.global_inputs.append("README.md")
    for path in ("Cargo.toml", "Cargo.lock", ".cargo/config", "rust-toolchain", "deleted.rs", "README.md"):
        assert _plan(ws, graph, path, APP).cargo_packages == {"check": "--workspace"}


@pytest.mark.parametrize("kind", ["fs_read", "process"])
def test_runtime_readers_filtered_except_compile_time_closure(tmp_path: Path, kind: str):
    repo, _ = _init_rust_workspace(tmp_path)
    write(repo, BUILD, "fn main() {}\n")
    with (repo / "crates/app/Cargo.toml").open("a") as manifest:
        manifest.write('[build-dependencies]\ndevutil = {path="../devutil"}\n')
    with (repo / "crates/core/Cargo.toml").open("a") as manifest:
        manifest.write("[lib]\nproc-macro=true\n")
    commit(repo)
    ws = load_workspace(repo)
    assert ws.packages["app-crate"].build_deps == ("devutil",)
    assert "devutil" in ws.packages["app-crate"].normal_deps
    graph = _graph(ws)
    graph.unresolved.append(UnresolvedDependency(file=CLI, kind=kind, scope=UnresolvedScope()))
    assert _plan(ws, graph, CLI).cargo_packages == {"check": "-p cli-notests"}
    with pytest.raises(ValueError, match="Undeclared"):
        close_cargo_graph(graph, [CLI], set(tracked_files(repo)), {})
    reader = "shared/reader.rs"
    graph.unresolved.append(UnresolvedDependency(file=reader, kind=kind, scope=UnresolvedScope()))
    for root in (BUILD, CORE, DEV):
        graph.edges[root] = [reader]
        assert _plan(ws, graph, CLI).cargo_packages == {"check": "--workspace"}
        del graph.edges[root]
    graph.unresolved.append(UnresolvedDependency(file=CLI, kind="include", scope=UnresolvedScope()))
    assert _plan(ws, graph, CLI).cargo_packages == {"check": "--workspace"}


def test_compile_only_audit_keeps_build_declarations_by_default(tmp_path: Path, capsys):
    repo, _ = _init_rust_workspace(tmp_path)
    _testless_core(repo)
    # Remove the only testable dependent of core so its readers really are compile-only.
    write(repo, "crates/app/Cargo.toml", '[package]\nname="app-crate"\nversion="0.1.0"\n')
    build = "crates/core/build.rs"
    write(repo, build, "fn main() {}\n")
    write(repo, f"{build}.gv-dependency.yaml", "dependencies:\n  - inputs: []\n    reason: No repo inputs\n")
    commit(repo)
    graph = _graph(load_workspace(repo))
    graph.unresolved.append(UnresolvedDependency(file=CORE, kind="include", scope=UnresolvedScope()))
    tool = _make_fake_tool(tmp_path / "selective", graph.model_dump_json())
    args = ["cargo-declarations", "--repo", str(repo), "--cargo-selective", str(tool), "--strict", "--json"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["unreached"] == []
    assert main([*args, "--units", "all"]) == 2
    assert json.loads(capsys.readouterr().out)["undeclared"] == [CORE]


def test_build_dependency_can_read_inputs_at_compile_time(tmp_path: Path):
    repo, _ = _init_rust_workspace(tmp_path)
    with (repo / "crates/app/Cargo.toml").open("a") as manifest:
        manifest.write('[build-dependencies]\ndevutil = {path="../devutil"}\n')
    write(repo, BUILD, "fn main() { devutil::validate(); }\n")
    write(
        repo,
        DEV,
        (repo / DEV).read_text()
        + """
pub fn validate() {
    let data = std::fs::read_to_string("../../input.txt").unwrap();
    assert_eq!(data, "valid", "invalid build input");
}
""",
    )
    write(repo, "input.txt", "broken")
    commit(repo)
    ws = load_workspace(repo)
    graph = _graph(ws)
    graph.unresolved.append(UnresolvedDependency(file=DEV, kind="fs_read", scope=UnresolvedScope()))
    result = _plan(ws, graph, "input.txt")
    assert result.cargo_packages == {"check": "--workspace"}
    _check(repo, "-p devutil")
    _check(repo, result.cargo_packages["check"], error="invalid build input")
    assert _plan(ws, _graph(ws, module=False), CLI).cargo_packages == {"check": "--workspace"}


def test_unsafe_name_and_whole_workspace_selection_never_emit_package_flags(tmp_path: Path, capsys):
    repo, _ = _init_rust_workspace(tmp_path)
    write(repo, "crates/app/Cargo.toml", '[package]\nname="café"\nversion="0.1.0"\n')
    write(repo, APP, "pub fn updated() {}\n")
    commit(repo)
    ws = load_workspace(repo)
    graph = _graph(ws)
    assert _plan(ws, graph, APP).cargo_packages == {"check": "--workspace"}
    assert "unsafe package name" in capsys.readouterr().err
    initial = LanePlan(lanes={"msrv": True}, reason="explicit full-suite checkpoint")
    result = plan_cargo_checks(initial, {"msrv": Lane(roots=["missing"])}, ws, graph)
    assert result.cargo_packages == {"msrv": "--workspace"}
    assert "covers no workspace members" in capsys.readouterr().err
    assert _plan(ws, graph, APP, DEV, CLI).cargo_packages == {"check": "--workspace"}
    _check(repo, "--workspace")


def test_compile_lanes_cannot_reuse_closed_input_receipts():
    config = {"lanes": {"check": {"runners": ["cargo-check"], "roots": ["."], "inputs": ["justfile"]}}}
    parsed = load_per_lane_inputs().parse_lanes_config(json.dumps(config))
    assert parsed.lanes["check"].unsupported_reason


def _real_module_graph(ws: CargoWorkspace) -> CargoGraph:
    binary = os.environ.get("CI_CARGO_SELECTIVE") or shutil.which("cargo-selective")
    if not binary:
        pytest.skip("requires cargo-selective")
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=ws.repo, check=True)
    graph, _ = load_graph(
        ws.repo, ws, set(tracked_files(ws.repo)), selector="module", cargo_selective=binary, units="all"
    )
    assert graph.precision == "module"
    return graph


@pytest.mark.parametrize("module", [False, True])
def test_lane_covering_src_checks_root_package(tmp_path: Path, module: bool):
    repo, _ = _init_rust_workspace(tmp_path)
    with (repo / "Cargo.toml").open("a") as manifest:
        manifest.write('[package]\nname = "rootpkg"\nversion = "0.1.0"\n')
    write(repo, "src/lib.rs", 'compile_error!("root package broke");\n')
    commit(repo)
    ws = load_workspace(repo)
    graph = _real_module_graph(ws) if module else _graph(ws, module=False)
    lanes = {"check": Lane(roots=["src", "crates"])}
    result = _plan(ws, graph, "src/lib.rs", lanes=lanes)
    assert result.cargo_packages == {"check": "-p rootpkg"}
    _check(repo, result.cargo_packages["check"], error="root package broke")
    assert _plan(ws, graph, "Cargo.toml", lanes=lanes).cargo_packages == {"check": "--workspace"}


def test_member_example_outside_roots_is_checked_without_widening_msrv(tmp_path: Path):
    repo, _ = _init_rust_workspace(tmp_path)
    example = "examples/demo.rs"
    for member in ("app", "cli-notests"):
        with (repo / f"crates/{member}/Cargo.toml").open("a") as manifest:
            manifest.write(f'[[example]]\nname="demo"\npath="../../{example}"\ntest=false\n')
    write(repo, example, 'compile_error!("example broke"); fn main() {}\n')
    commit(repo)
    ws = load_workspace(repo)
    lanes = {"check": Lane(roots=["crates"]), "msrv": Lane(roots=["crates/app"])}
    result = _plan(ws, _real_module_graph(ws), example, lanes=lanes)
    assert result.cargo_packages == {"check": "-p app-crate -p cli-notests", "msrv": "-p app-crate"}
    _check(repo, result.cargo_packages["msrv"], error="example broke")


@pytest.mark.parametrize("folder", ["shared", "crates/cli-notests/extra", "crates/core/src"])
def test_module_twins_reach_the_compiler_across_package_boundaries(tmp_path: Path, folder: str):
    repo, _ = _init_rust_workspace(tmp_path)
    if folder == "crates/core/src":
        write(repo, CORE, "mod bar;\n" + (repo / CORE).read_text())
        lane = Lane(roots=["crates/app"])
    else:
        write(repo, APP, f'#[path = "../../../{folder}/entry.rs"] mod shared;\n')
        write(repo, f"{folder}/entry.rs", "mod bar;\n")
        lane = Lane(roots=["."])
    write(repo, f"{folder}/bar.rs")
    commit(repo)
    _check(repo, "--workspace")
    conflict = f"{folder}/bar/mod.rs"
    write(repo, conflict)
    commit(repo)
    ws = load_workspace(repo)
    result = _plan(ws, _real_module_graph(ws), conflict, lanes={"check": lane})
    assert result.cargo_packages == {"check": "-p app-crate"}, result.lane_reasons
    _check(repo, result.cargo_packages["check"], "--target-dir", "target/fresh", error="E0761")


@pytest.mark.parametrize("proc_macro", [True, False], ids=["proc-macro", "build-dependency"])
def test_package_precision_cannot_bound_compile_time_readers(tmp_path: Path, proc_macro: bool):
    repo, _ = _init_rust_workspace(tmp_path)
    manifest = '[package]\nname="reader"\nversion="0.1.0"\nedition="2021"\n'
    source = """
fn validate() {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../cli-notests/gen.txt");
    assert_eq!(std::fs::read_to_string(path).unwrap(), "valid", "compile-time read failed");
}
"""
    if proc_macro:
        manifest += "[lib]\nproc-macro=true\n"
        source += """
#[proc_macro]
pub fn check(_: proc_macro::TokenStream) -> proc_macro::TokenStream {
    validate();
    proc_macro::TokenStream::new()
}
"""
        write(repo, APP, "reader::check!();\n")
    else:
        source += "pub fn check() { validate(); }\n"
        write(repo, BUILD, "fn main() { reader::check(); }\n")
        write(repo, f"{BUILD}.gv-dependency.yaml", "dependencies:\n  - inputs: []\n    reason: Delegates to reader\n")
    write(repo, "crates/reader/Cargo.toml", manifest)
    write(repo, "crates/reader/src/lib.rs", source)
    with (repo / "crates/app/Cargo.toml").open("a") as app:
        if not proc_macro:
            app.write("[build-dependencies]\n")
        app.write('reader = { path = "../reader" }\n')
    changed = "crates/cli-notests/gen.txt"
    write(repo, changed, "broken")
    commit(repo)
    ws = load_workspace(repo)
    result = _plan(ws, _graph(ws, module=False), changed)
    assert result.cargo_packages == {"check": "--workspace"}
    _check(repo, "-p cli-notests")
    _check(repo, result.cargo_packages["check"], error="compile-time read failed")
