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
from ci_esta.testing import work_plan
from ci_esta.testing.cargo import lanes as cargo_lanes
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
from ci_esta.testing.lane_inference import LaneRunner, infer, resolve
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


def _selective_binary() -> str:
    binary = os.environ.get("CI_CARGO_SELECTIVE") or shutil.which("cargo-selective")
    if not binary:
        pytest.skip("requires cargo-selective")
    return binary


def _real_module_graph(ws: CargoWorkspace) -> CargoGraph:
    binary = _selective_binary()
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


def _workflow(repo: Path, **commands: str) -> str:
    workflow = """on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
"""
    for name, command in commands.items():
        workflow += f"""  {name}:
    needs: plan
    if: ${{{{ fromJSON(needs.plan.outputs.lanes).{name} }}}}
    runs-on: ubuntu-latest
    steps:
      - run: {command}
"""
    write(repo, ".github/workflows/ci.yml", workflow)
    return commit(repo)


@pytest.mark.parametrize("command", ["check", "ck", "+stable clippy", "doc", "build", "fmt"])
def test_zero_config_check_commands(tmp_path: Path, command: str):
    repo, _ = _init_rust_workspace(tmp_path)
    if command == "ck":
        write(repo, ".cargo/config.toml", '[alias]\nck = "check"\n')
    base = _workflow(repo, check=f"cargo {command}")
    write(repo, APP, "pub fn changed() {}\n")
    head = commit(repo)
    resolved = infer(repo, base, head)
    assert resolved.runner_roots == {"check": {LaneRunner.CARGO_CHECK: ["."]}}
    result = work_plan.plan_work(repo, resolved.config, base, head, runner_roots=resolved.runner_roots)
    assert result.cargo_packages == {"check": "-p app-crate"}, result.lane_reasons
    assert result.selected == []
    assert result.lanes == {"check": True}


def test_exempt_commands_and_combined_job(tmp_path: Path):
    repo, _ = _init_rust_workspace(tmp_path)
    base = _workflow(
        repo,
        setup="cargo install tool && cargo binstall just && cargo fetch && cargo login && cargo metadata && cargo clean",
        rust="cargo test && cargo check",
    )
    assert infer(repo, base, base).runner_roots == {"rust": {LaneRunner.CARGO: ["."], LaneRunner.CARGO_CHECK: ["."]}}


def test_plan_work_outputs_and_lanes_report(tmp_path: Path, capsys):
    repo, _ = _init_rust_workspace(tmp_path)
    base = _workflow(repo, check="cargo check --all-targets")
    write(repo, APP, "pub fn changed() {}\n")
    head = commit(repo)
    args = ["--repo", str(repo), "--base", base, "--head", head]
    output, summary = tmp_path / "output", tmp_path / "summary"
    assert work_plan.main([*args, "--action-output", str(output), "--summary", str(summary)]) == 0
    artifact = LanePlan.model_validate_json(capsys.readouterr().out)
    assert artifact.lanes == {"check": True} and artifact.selected == []
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert json.loads(outputs["cargo-packages"]) == {"check": "-p app-crate"}
    assert "`-p app-crate`" in summary.read_text()
    assert main(["lanes", *args, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["plan"]["cargo_packages"] == {"check": "-p app-crate"}
    _check(repo, json.loads(outputs["cargo-packages"])["check"])


def test_non_unit_admission_keeps_all_supported_packages(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("PATH", str(Path(_selective_binary()).parent), prepend=os.pathsep)
    repo, _ = _init_rust_workspace(tmp_path)
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True)
    base = commit(repo)
    config = tmp_path / "lanes.json"
    config.write_text(json.dumps({
        "graph": {"test_roots": ["tests"]},
        "lanes": {
            "check": {"roots": ["."], "runners": ["cargo-check"], "inputs": ["justfile"]},
            "msrv": {"roots": ["crates/core", "crates/app"], "runners": ["cargo-check"], "inputs": ["justfile"]},
        },
    }))
    write(repo, "docs/guide.md", "# Updated\n")
    docs = commit(repo)
    resolved = resolve(repo, base, docs, config)

    def planned(head, **kwargs):
        return work_plan.plan_work(repo, resolved.config, base, head, runner_roots=resolved.runner_roots, **kwargs)

    full = {"check": "--workspace", "msrv": "-p app-crate -p core-lib"}
    assert planned(docs).cargo_packages == {}
    assert planned(docs, full=True).cargo_packages == full
    assert planned(docs, previous_failures=[APP]).cargo_packages == full
    write(repo, APP, "pub fn changed() {}\n")
    leaf = commit(repo)
    assert planned(leaf).cargo_packages == {"check": "-p app-crate", "msrv": "-p app-crate"}

    def failed_graph(*args, **kwargs):
        raise ValueError("unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(cargo_lanes, "load_graph", failed_graph)
        assert planned(leaf).cargo_packages == full
    write(repo, "justfile", "check:\n    cargo check\n")
    assert planned(commit(repo)).cargo_packages == full


def test_check_and_test_share_a_workspace_and_graph(tmp_path: Path, monkeypatch):
    repo, _ = _init_rust_workspace(tmp_path)
    base = _workflow(repo, check="cargo check", rust="cargo test")
    write(repo, APP, "pub fn changed() {}\n")
    head = commit(repo)
    resolved = infer(repo, base, head)
    calls = []

    def count(loader):
        def counted(*args, **kwargs):
            calls.append(loader.__name__)
            return loader(*args, **kwargs)

        return counted

    monkeypatch.setattr(cargo_lanes, "load_workspace", count(load_workspace))
    monkeypatch.setattr(cargo_lanes, "load_graph", count(load_graph))
    result = work_plan.plan_work(repo, resolved.config, base, head, runner_roots=resolved.runner_roots)
    assert calls == ["load_workspace", "load_graph"]
    assert result.lanes == {"rust": True, "check": True}
    assert result.selected == [APP]
    assert result.cargo_packages == {"check": "-p app-crate"}


def test_ambiguous_workspace_forces_explicit_full_arguments(tmp_path: Path):
    repo, _ = _init_rust_workspace(tmp_path)
    with (repo / "crates/cli-notests/Cargo.toml").open("a") as manifest:
        for name in ("foo", "bar"):
            manifest.write(f'[[bin]]\nname="{name}"\npath="src/main.rs"\n')
    base = _workflow(repo, check="cargo clippy")
    write(repo, CLI, "fn main() { panic!() }\n")
    head = commit(repo)
    resolved = infer(repo, base, head)
    result = work_plan.plan_work(repo, resolved.config, base, head, runner_roots=resolved.runner_roots)
    assert result.lanes == {"check": True}
    assert result.cargo_packages == {"check": "--workspace"}
    assert "Multiple Cargo test targets" in result.lane_reasons["check"][0]


def test_patch_registry_build_dep_reader_cannot_be_ignored(tmp_path: Path, monkeypatch):
    repo, _ = _init_rust_workspace(tmp_path)
    monkeypatch.setenv("CARGO_NET_OFFLINE", "true")
    with (repo / "Cargo.toml").open("a") as manifest:
        manifest.write('[patch.crates-io]\next-helper = { path = "vendor/ext" }\n')
    with (repo / "crates/app/Cargo.toml").open("a") as app:
        app.write('[build-dependencies]\next-helper = "0.1.0"\n')
    write(repo, BUILD, "fn main() { ext_helper::validate(); }\n")
    write(repo, f"{BUILD}.gv-dependency.yaml", "dependencies:\n  - inputs: []\n    reason: Delegates to ext-helper\n")
    with (repo / "vendor/ext/src/lib.rs").open("a") as source:
        source.write("""
pub fn validate() {
    let name = std::env::var("GEN_INPUT_NAME").unwrap_or_else(|_| "gen.txt".into());
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..").join(name);
    assert_eq!(std::fs::read_to_string(path).unwrap(), "valid", "compile-time read failed");
}
""")
    write(repo, "gen.txt", "broken")
    commit(repo)
    ws = load_workspace(repo)
    assert "ext-helper" in ws.packages["app-crate"].build_deps
    graph = _real_module_graph(ws)
    assert any(item.file == "vendor/ext/src/lib.rs" and item.kind == "fs_read" for item in graph.unresolved)
    result = _plan(ws, graph, "gen.txt")
    assert result.cargo_packages == {"check": "--workspace"}
    _check(repo, result.cargo_packages["check"], error="compile-time read failed")


@pytest.mark.parametrize("command", ["just check", "cargo check && just check-tools"])
def test_unevaluated_nested_workspace_runs_the_whole_check_lane(tmp_path: Path, monkeypatch, command: str):
    monkeypatch.setenv("PATH", str(Path(_selective_binary()).parent), prepend=os.pathsep)
    repo, _ = _init_rust_workspace(tmp_path)
    write(repo, "tools/Cargo.toml", '[workspace]\n[package]\nname="tool"\nversion="0.1.0"\nedition="2021"\n')
    write(repo, "tools/src/lib.rs", "pub fn tool() {}\n")
    write(
        repo, "justfile",
        "check: check-tools\n    cargo check\ncheck-tools:\n    cargo check --manifest-path tools/Cargo.toml\n",
    )
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True)
    base = _workflow(repo, check=command)
    config = LaneConfig(graph=ImpactConfig(test_roots=["tests"]), lanes=LANES)
    roots = {"check": {LaneRunner.CARGO_CHECK: ["."]}}
    write(repo, "README.md", "# Changed\n")
    assert not work_plan.plan_work(repo, config, base, commit(repo), runner_roots=roots).cargo_packages
    write(repo, "tools/src/lib.rs", 'compile_error!("broken tool");\n')
    result = work_plan.plan_work(repo, config, base, commit(repo), runner_roots=roots)
    assert result.cargo_packages == {"check": "--workspace"}
    assert "unmapped Cargo manifest input: tools/src/lib.rs" in str(result.lane_reasons)
    _check(repo, result.cargo_packages["check"], "--manifest-path", "tools/Cargo.toml", error="broken tool")


@pytest.mark.parametrize("command", ["binstall just", "custom-installer"])
def test_tool_setup_preserves_python_docs_skip_without_a_manifest(tmp_path: Path, command: str):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, "tests/test_ok.py", "def test_ok(): pass\n")
    write(tmp_path, "README.md", "# Before\n")
    base = _workflow(tmp_path, py=f"cargo {command} && pytest tests")
    write(tmp_path, "README.md", "# After\n")
    head = commit(tmp_path)
    resolved = infer(tmp_path, base, head)
    assert not resolved.lanes_for(LaneRunner.CARGO_CHECK)
    result = work_plan.plan_work(tmp_path, resolved.config, base, head, runner_roots=resolved.runner_roots)
    assert result.lanes == {"py": False}, result.lane_reasons


def test_package_graph_attributes_external_example_modules_to_declaring_member(tmp_path: Path):
    repo, _ = _init_rust_workspace(tmp_path)
    with (repo / "crates/app/Cargo.toml").open("a") as manifest:
        manifest.write('[[example]]\nname="demo"\npath="../cli-notests/extra/demo.rs"\n')
    folder = "crates/cli-notests/extra"
    write(repo, f"{folder}/demo.rs", "mod bar; fn main() {}\n")
    write(repo, f"{folder}/bar.rs")
    commit(repo)
    _check(repo, "--workspace")
    conflict = f"{folder}/bar/mod.rs"
    write(repo, conflict)
    commit(repo)
    ws = load_workspace(repo)
    lanes = {**LANES, "msrv": Lane(roots=["crates/app"])}
    result = _plan(ws, package_graph(ws, set(tracked_files(repo))), conflict, lanes=lanes)
    assert result.cargo_packages == {"check": "-p app-crate -p cli-notests", "msrv": "-p app-crate"}
    _check(repo, "-p cli-notests")
    _check(repo, result.cargo_packages["msrv"], "--target-dir", "target/fresh", error="E0761")


@pytest.mark.parametrize("alias", ['"test -p app-crate"', '["test", "-p", "app-crate"]'])
def test_test_alias_keeps_runtime_inputs_and_unknown_commands_run_full(tmp_path: Path, monkeypatch, alias: str):
    monkeypatch.setenv("PATH", str(Path(_selective_binary()).parent), prepend=os.pathsep)
    repo, _ = _init_rust_workspace(tmp_path)
    write(repo, ".cargo/config.toml", f"[alias]\nverify = {alias}\n")
    write(repo, APP, """
#[test]
fn runtime() {
    assert_eq!(std::fs::read_to_string("data.txt").unwrap(), "ok");
}
""")
    write(repo, "crates/app/data.txt", "ok")
    command = ["cargo", "verify", "--offline"]
    subprocess.run(command, cwd=repo, check=True, capture_output=True)
    base = _workflow(
        repo, verify="cargo verify", direct="cargo test -p app-crate",
        unknown="cargo mystery", package="cargo package --locked --no-verify",
    )
    write(repo, "crates/app/data.txt", "broken")
    head = commit(repo)
    resolved = infer(repo, base, head)
    assert resolved.runner_roots["verify"] == resolved.runner_roots["direct"] == {LaneRunner.CARGO: ["."]}
    result = work_plan.plan_work(repo, resolved.config, base, head, runner_roots=resolved.runner_roots)
    assert result.lanes == {"verify": True, "direct": True, "unknown": True, "package": True}, result.lane_reasons
    assert result.cargo_packages == {"unknown": "--workspace", "package": "--workspace"}
    override = {**resolved.runner_roots, "verify": {LaneRunner.CARGO_CHECK: ["."]}}
    forced = work_plan.plan_work(repo, resolved.config, base, head, runner_roots=override)
    assert forced.cargo_packages["verify"] == "--workspace"
    failed = subprocess.run(command, cwd=repo, capture_output=True, text=True)
    assert failed.returncode == 101 and "runtime ... FAILED" in failed.stdout


@pytest.mark.parametrize("collision", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
def test_msrv_keeps_member_roots_on_full_and_fallback(tmp_path: Path, collision: bool, explicit: bool):
    repo, _ = _init_rust_workspace(tmp_path)
    with (repo / "crates/cli-notests/Cargo.toml").open("a") as manifest:
        manifest.write('[[example]]\nname="foreign"\npath="../app/extra/demo.rs"\n')
        if collision:
            for name in ("one", "two"):
                manifest.write(f'[[bin]]\nname="{name}"\npath="src/main.rs"\n')
    write(repo, "crates/app/extra/demo.rs", "fn main() {}\n")
    write(repo, CLI, 'compile_error!("unsupported cli"); fn main() {}\n')
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True)
    base = _workflow(repo, msrv="cargo check")
    with (repo / "Cargo.lock").open("a") as lock:
        lock.write("# edit\n")
    head = commit(repo)
    lane = Lane(roots=["crates/app", "crates/core"])
    config = LaneConfig(graph=ImpactConfig(test_roots=["tests"]), lanes={"msrv": lane})
    roots = {"msrv": {LaneRunner.CARGO_CHECK: lane.roots}} if explicit else None
    for full in (False, True):
        result = work_plan.plan_work(repo, config, base, head, full=full, runner_roots=roots)
        assert result.cargo_packages == {"msrv": "-p app-crate -p core-lib"}, result.lane_reasons
    _check(repo, result.cargo_packages["msrv"])
    _check(repo, "--workspace", error="unsupported cli")


def test_package_graph_links_conflicting_modules_across_nested_members(tmp_path: Path):
    repo, _ = _init_rust_workspace(tmp_path)
    write(
        repo, "Cargo.toml",
        '[workspace]\nmembers = ["examples/bar", "crates/devutil"]\nresolver = "2"\n'
        '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\nautoexamples = false\n'
        '[[example]]\nname = "demo"\npath = "examples/demo.rs"\n',
    )
    write(repo, "examples/demo.rs", "mod bar; fn main() {}\n")
    write(repo, "examples/bar.rs")
    write(repo, "examples/bar/Cargo.toml", '[package]\nname = "bar"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "examples/bar/src/lib.rs")
    _check(repo, "--workspace")
    commit(repo)
    conflict = "examples/bar/mod.rs"
    write(repo, conflict)
    commit(repo)
    ws = load_workspace(repo)
    result = _plan(ws, package_graph(ws, set(tracked_files(repo))), conflict)
    assert result.cargo_packages == {"check": "-p app -p bar"}
    _check(repo, "-p bar")
    _check(repo, result.cargo_packages["check"], "--target-dir", "target/fresh", error="E0761")


def test_msrv_excludes_ancestor_with_example_inside_supported_member(tmp_path: Path):
    repo, _ = _init_rust_workspace(tmp_path)
    with (repo / "Cargo.toml").open("a") as manifest:
        manifest.write(
            '[package]\nname = "unsupported"\nversion = "0.1.0"\nedition = "2021"\nrust-version = "1.255.0"\n'
            '[[example]]\nname = "foreign"\npath = "crates/app/extra/demo.rs"\n'
        )
    write(repo, "crates/app/extra/demo.rs", "fn main() {}\n")
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True)
    base = _workflow(repo, msrv="cargo check")
    with (repo / "Cargo.lock").open("a") as lock:
        lock.write("# edit\n")
    head = commit(repo)
    config = LaneConfig(graph=ImpactConfig(test_roots=["tests"]), lanes={"msrv": Lane(roots=["crates"])})
    for full in (False, True):
        result = work_plan.plan_work(repo, config, base, head, full=full)
        assert result.cargo_packages == {"msrv": "-p app-crate -p cli-notests -p core-lib -p devutil"}
    _check(repo, result.cargo_packages["msrv"])
    _check(repo, "--workspace", error="1.255.0")
