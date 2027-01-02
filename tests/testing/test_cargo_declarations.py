"""Unit and CLI tests for `audit_cargo_declarations` and `ci-esta cargo-declarations`."""

from __future__ import annotations

import json
import stat
import subprocess
from pathlib import Path

import pytest

from ci_esta.cli import main as cli_main
from ci_esta.testing.cargo import declarations_report as cargo_decl_mod
from ci_esta.testing.cargo.declarations_report import audit_cargo_declarations
from ci_esta.testing.cargo.graph import (
    CargoGraph,
    GraphGenerator,
    GraphTarget,
    UnresolvedDependency,
    UnresolvedScope,
    close_cargo_graph,
)
from ci_esta.testing.cargo.workspace import CargoPackage, CargoTarget, CargoWorkspace
from tests.testing.git_repo import commit, write


def _make_fake_tool(path: Path, payload: str) -> Path:
    path.write_text(f"#!/bin/sh\ncat <<'EOF'\n{payload}\nEOF\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _setup_audit_repo(tmp_path: Path) -> tuple[Path, CargoWorkspace, CargoGraph]:
    repo = tmp_path / "cargo-audit-repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["crates/core"]\n')
    write(repo, "crates/core/Cargo.toml", '[package]\nname = "core"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/core/src/lib.rs", "mod reader;\nmod reviewed;\nmod embed;\n")
    write(repo, "crates/core/src/reader.rs", "pub fn load() {}\n")
    write(repo, "crates/core/src/reviewed.rs", "pub fn load_tmp() {}\n")
    write(repo, "crates/core/src/embed.rs", "pub fn embedded() {}\n")
    write(repo, "crates/core/src/unreached_any.rs", "pub fn dead() {}\n")
    write(repo, "crates/core/src/unused.rs", "pub fn helper() {}\n")
    write(repo, "scripts/check.ts", "export const ok = true;\n")
    write(repo, "config/default.toml", "k = 1\n")

    # Two sidecars in crates/core/src/ (crowded), an unreached .rs reader inside the workspace,
    # and a non-.rs declaration owned by another language adapter.
    write(
        repo,
        "crates/core/src/reviewed.rs.gv-dependency.yaml",
        "dependencies:\n  - inputs: []\n    reason: Reads only caller-supplied temp paths\n",
    )
    write(
        repo,
        "crates/core/src/embed.rs.gv-dependency.yaml",
        "dependencies:\n  - inputs: ['//config/**']\n    kind: content\n    reason: Embeds config files\n",
    )
    write(
        repo,
        "crates/core/src/unused.rs.gv-dependency.yaml",
        "dependencies:\n  - inputs: []\n    reason: Unused helper\n",
    )
    write(
        repo,
        "scripts/check.ts.gv-dependency.yaml",
        "dependencies:\n  - inputs: []\n    reason: Non-Rust reader owned by Bun\n",
    )
    commit(repo)

    lib_target = CargoTarget(
        file="crates/core/src/lib.rs",
        package="core",
        kind="lib",
        name="core",
        binary_id="core",
        test=True,
        doctest=True,
        package_root="crates/core",
    )
    workspace = CargoWorkspace(
        repo=repo.resolve(),
        manifest_path="Cargo.toml",
        workspace_root=".",
        target_directory=repo.resolve() / "target",
        packages={
            "core": CargoPackage(
                name="core",
                package_root="crates/core",
                manifest_path="crates/core/Cargo.toml",
            )
        },
        workspace_members=("core",),
        targets=(lib_target,),
        test_targets=(lib_target,),
        doctest_targets=(lib_target,),
        binary_to_file={"core": "crates/core/src/lib.rs"},
        file_to_target={"crates/core/src/lib.rs": lib_target},
    )
    graph = CargoGraph(
        schema_version="cargo-selective/graph/v1",
        generator=GraphGenerator(name="cargo-selective", version="0.1.0"),
        precision="module",
        workspace_root=".",
        global_inputs=["Cargo.toml", "Cargo.lock"],
        targets=[
            GraphTarget(
                file="crates/core/src/lib.rs",
                package="core",
                kind="lib",
                name="core",
                binary_id="core",
                test=True,
                doctest=True,
                inputs=["crates/core/Cargo.toml", "crates/core/src/lib.rs"],
            )
        ],
        edges={
            "crates/core/src/lib.rs": [
                "crates/core/src/reader.rs",
                "crates/core/src/reviewed.rs",
                "crates/core/src/embed.rs",
            ]
        },
        directory_inputs={},
        unresolved=[
            UnresolvedDependency(
                file="crates/core/src/reader.rs",
                line=42,
                kind="fs_read",
                scope=UnresolvedScope(kind="any"),
                reason="fs::read_to_string()",
            ),
            UnresolvedDependency(
                file="crates/core/src/reviewed.rs",
                line=17,
                kind="fs_read",
                scope=UnresolvedScope(kind="any"),
                reason="fs::read()",
            ),
            UnresolvedDependency(
                file="crates/core/src/embed.rs",
                line=9,
                kind="dir_embed",
                scope=UnresolvedScope(kind="dir", path="config"),
                reason="RustEmbed",
            ),
            UnresolvedDependency(
                file="crates/core/src/unreached_any.rs",
                line=5,
                kind="fs_read",
                scope=UnresolvedScope(kind="any"),
                reason="unreachable reader",
            ),
        ],
    )
    return repo, workspace, graph


def test_audit_cargo_declarations_reports_undeclared_unreached_and_crowded(tmp_path: Path, monkeypatch):
    repo, workspace, graph = _setup_audit_repo(tmp_path)
    tool = _make_fake_tool(tmp_path / "cargo-selective", graph.model_dump_json())
    monkeypatch.setattr(cargo_decl_mod, "load_workspace", lambda *_a, **_kw: workspace)

    result = audit_cargo_declarations(repo, cargo_selective=str(tool))
    assert result.audit.undeclared == ["crates/core/src/reader.rs"]
    assert result.undeclared_details == {
        "crates/core/src/reader.rs": ["crates/core/src/reader.rs:42: fs::read_to_string()"]
    }
    # Non-Rust declarations (`scripts/check.ts`) are ignored; only unreached `.rs` readers are flagged.
    assert result.audit.unreached == ["crates/core/src/unused.rs"]
    assert result.audit.crowded == {
        "crates/core/src": [
            "crates/core/src/embed.rs.gv-dependency.yaml",
            "crates/core/src/reviewed.rs.gv-dependency.yaml",
            "crates/core/src/unused.rs.gv-dependency.yaml",
        ]
    }


@pytest.mark.parametrize("omitted_field", ["edges", "unresolved"])
def test_audit_cargo_declarations_fails_closed_when_wire_fields_omitted(
    tmp_path: Path, monkeypatch, capsys, omitted_field: str
):
    repo, workspace, graph = _setup_audit_repo(tmp_path)
    payload = graph.model_dump()
    del payload[omitted_field]
    tool = _make_fake_tool(tmp_path / f"cargo-selective-no-{omitted_field}", json.dumps(payload))
    monkeypatch.setattr(cargo_decl_mod, "load_workspace", lambda *_a, **_kw: workspace)

    with pytest.raises(ValueError, match=omitted_field):
        audit_cargo_declarations(repo, cargo_selective=str(tool))

    assert cli_main(["cargo-declarations", "--repo", str(repo), "--cargo-selective", str(tool), "--strict"]) == 1
    assert omitted_field in capsys.readouterr().err


def test_audit_cargo_declarations_requires_module_precision_and_tool(tmp_path: Path, monkeypatch):
    repo, workspace, graph = _setup_audit_repo(tmp_path)
    monkeypatch.setattr(cargo_decl_mod, "load_workspace", lambda *_a, **_kw: workspace)

    with pytest.raises(ValueError, match="not installed"):
        audit_cargo_declarations(repo, cargo_selective="no-such-cargo-selective")

    pkg_graph = graph.model_copy(update={"precision": "package"})
    pkg_tool = _make_fake_tool(tmp_path / "cargo-selective-pkg", pkg_graph.model_dump_json())
    with pytest.raises(ValueError, match="module precision"):
        audit_cargo_declarations(repo, cargo_selective=str(pkg_tool))


def test_cargo_declarations_cli_exit_codes_json_and_human_details(tmp_path: Path, monkeypatch, capsys):
    repo, workspace, graph = _setup_audit_repo(tmp_path)
    tool = _make_fake_tool(tmp_path / "cargo-selective", graph.model_dump_json())
    monkeypatch.setattr(cargo_decl_mod, "load_workspace", lambda *_a, **_kw: workspace)

    # 1. Undeclared reader present -> exit 2 (matches bun-declarations); JSON matches DeclarationAudit;
    # human output shows file:line:reason detail.
    assert cli_main(["cargo-declarations", "--repo", str(repo), "--cargo-selective", str(tool), "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "undeclared": ["crates/core/src/reader.rs"],
        "unreached": ["crates/core/src/unused.rs"],
        "crowded": {
            "crates/core/src": [
                "crates/core/src/embed.rs.gv-dependency.yaml",
                "crates/core/src/reviewed.rs.gv-dependency.yaml",
                "crates/core/src/unused.rs.gv-dependency.yaml",
            ]
        },
    }

    assert cli_main(["cargo-declarations", "--repo", str(repo), "--cargo-selective", str(tool), "--strict"]) == 2
    human = capsys.readouterr().out
    assert "crates/core/src/reader.rs:42: fs::read_to_string()" in human
    assert "crates/core/src/unused.rs" in human
    assert "crates/core/src/ (3 sidecars)" in human

    # 2. Declare the remaining reader as a reviewed inputs: [] sidecar; unreached & crowded remain.
    # Default exits 0; --strict exits 1!
    write(
        repo,
        "crates/core/src/reader.rs.gv-dependency.yaml",
        "dependencies:\n  - inputs: []\n    reason: Runtime CLI path reader\n",
    )
    commit(repo)
    assert cli_main(["cargo-declarations", "--repo", str(repo), "--cargo-selective", str(tool)]) == 0
    capsys.readouterr()
    assert cli_main(["cargo-declarations", "--repo", str(repo), "--cargo-selective", str(tool), "--strict"]) == 1
    capsys.readouterr()

    # 3. Consolidate into one .gv-dependencies.yaml and delete the unreached declaration -> --strict exits 0!
    for old in (
        "crates/core/src/reader.rs.gv-dependency.yaml",
        "crates/core/src/reviewed.rs.gv-dependency.yaml",
        "crates/core/src/embed.rs.gv-dependency.yaml",
        "crates/core/src/unused.rs.gv-dependency.yaml",
    ):
        (repo / old).unlink()
    write(
        repo,
        "crates/core/src/.gv-dependencies.yaml",
        "dependencies:\n"
        "  - readers: [reader.rs, reviewed.rs]\n"
        "    inputs: []\n"
        "    reason: Reviewed runtime readers\n"
        "  - readers: [embed.rs]\n"
        "    inputs: ['//config/**']\n"
        "    kind: content\n"
        "    reason: Embeds config files\n",
    )
    commit(repo)
    assert cli_main(["cargo-declarations", "--repo", str(repo), "--cargo-selective", str(tool), "--strict"]) == 0
    assert "Declarations are complete" in capsys.readouterr().out

    # 4. Missing cargo-selective fails closed with exit 1 and actionable stderr.
    assert cli_main(["cargo-declarations", "--repo", str(repo), "--cargo-selective", "no-such-bin", "--strict"]) == 1
    assert "not installed" in capsys.readouterr().err


def test_cargo_declarations_preserves_cargo_stderr_on_malformed_manifest(tmp_path: Path, monkeypatch, capsys):
    repo, _, graph = _setup_audit_repo(tmp_path)
    tool = _make_fake_tool(tmp_path / "cargo-selective", graph.model_dump_json())

    def _bad_manifest(*_a, **_kw):
        raise subprocess.CalledProcessError(
            101,
            ["cargo", "metadata"],
            stderr="error: failed to parse manifest at `Cargo.toml`\nCaused by:\n  expected `=`\n",
        )

    monkeypatch.setattr(cargo_decl_mod, "load_workspace", _bad_manifest)
    assert cli_main(["cargo-declarations", "--repo", str(repo), "--cargo-selective", str(tool), "--strict"]) == 1
    err = capsys.readouterr().err
    assert "failed to parse manifest" in err
    assert "returned non-zero exit status" not in err


def test_two_workspace_repo_scopes_unreached_and_crowded_to_audited_workspace(tmp_path: Path, monkeypatch):
    repo = tmp_path / "multi-ws"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for name in ("a", "b"):
        write(repo, f"{name}/Cargo.toml", f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n')
        write(repo, f"{name}/src/lib.rs", "pub fn f() {}\n")
        write(
            repo,
            f"{name}/src/.gv-dependencies.yaml",
            "dependencies:\n  - readers: [lib.rs]\n    inputs: []\n    reason: Reviewed runtime reader\n",
        )
    commit(repo)

    def _ws_and_graph(name: str) -> tuple[CargoWorkspace, CargoGraph]:
        target = CargoTarget(
            file=f"{name}/src/lib.rs",
            package=name,
            kind="lib",
            name=name,
            binary_id=name,
            test=True,
            doctest=True,
            package_root=name,
        )
        ws = CargoWorkspace(
            repo=repo.resolve(),
            manifest_path=f"{name}/Cargo.toml",
            workspace_root=name,
            target_directory=repo.resolve() / name / "target",
            packages={name: CargoPackage(name=name, package_root=name, manifest_path=f"{name}/Cargo.toml")},
            workspace_members=(name,),
            targets=(target,),
            test_targets=(target,),
            doctest_targets=(target,),
            binary_to_file={name: f"{name}/src/lib.rs"},
            file_to_target={f"{name}/src/lib.rs": target},
        )
        g = CargoGraph(
            schema_version="cargo-selective/graph/v1",
            generator=GraphGenerator(name="cargo-selective", version="0.1.0"),
            precision="module",
            workspace_root=name,
            global_inputs=[f"{name}/Cargo.toml"],
            targets=[
                GraphTarget(
                    file=f"{name}/src/lib.rs",
                    package=name,
                    kind="lib",
                    name=name,
                    binary_id=name,
                    test=True,
                    doctest=True,
                    inputs=[f"{name}/Cargo.toml", f"{name}/src/lib.rs"],
                )
            ],
            edges={f"{name}/src/lib.rs": []},
            directory_inputs={},
            unresolved=[
                UnresolvedDependency(
                    file=f"{name}/src/lib.rs",
                    line=1,
                    kind="fs_read",
                    scope=UnresolvedScope(kind="any"),
                    reason="fs::read_to_string()",
                )
            ],
        )
        return ws, g

    ws_a, graph_a = _ws_and_graph("a")
    ws_b, graph_b = _ws_and_graph("b")
    tool_a = _make_fake_tool(tmp_path / "cs-a", graph_a.model_dump_json())
    tool_b = _make_fake_tool(tmp_path / "cs-b", graph_b.model_dump_json())

    monkeypatch.setattr(
        cargo_decl_mod,
        "load_workspace",
        lambda _r, *, manifest_path="Cargo.toml": ws_a if manifest_path == "a/Cargo.toml" else ws_b,
    )

    # Auditing workspace `a` must NOT flag `b/src/lib.rs` as unreached (and vice versa).
    assert cli_main(["cargo-declarations", "--repo", str(repo), "--manifest-path", "a/Cargo.toml", "--cargo-selective", str(tool_a), "--strict"]) == 0
    assert cli_main(["cargo-declarations", "--repo", str(repo), "--manifest-path", "b/Cargo.toml", "--cargo-selective", str(tool_b), "--strict"]) == 0

    # An unreached declaration inside workspace `a` IS caught when auditing `a`, and NOT when auditing `b`.
    write(repo, "a/src/dead.rs", "pub fn dead() {}\n")
    write(
        repo,
        "a/src/.gv-dependencies.yaml",
        "dependencies:\n"
        "  - readers: [lib.rs, dead.rs]\n"
        "    inputs: []\n"
        "    reason: Reviewed runtime readers\n",
    )
    commit(repo)
    assert audit_cargo_declarations(repo, manifest_path="a/Cargo.toml", cargo_selective=str(tool_a)).audit.unreached == ["a/src/dead.rs"]
    assert audit_cargo_declarations(repo, manifest_path="b/Cargo.toml", cargo_selective=str(tool_b)).audit.unreached == []


def test_nested_workspace_under_member_crate_is_not_flagged_by_outer_audit(tmp_path: Path, monkeypatch):
    """Nested independent workspaces (e.g. `crates/core/fuzz`) belong to their nearest `Cargo.toml`."""
    repo = tmp_path / "nested-ws"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["crates/core"]\nexclude = ["crates/core/fuzz"]\n')
    for root, pkg_name in (("crates/core", "core"), ("crates/core/fuzz", "core-fuzz")):
        write(repo, f"{root}/Cargo.toml", f'[package]\nname = "{pkg_name}"\nversion = "0.1.0"\nedition = "2021"\n')
        write(repo, f"{root}/src/lib.rs", "pub fn run() {}\n")
        write(
            repo,
            f"{root}/src/.gv-dependencies.yaml",
            "dependencies:\n  - readers: [lib.rs]\n    inputs: []\n    reason: Reviewed runtime reader\n",
        )
    commit(repo)

    def _ws_and_graph(manifest_path: str, ws_root: str, pkg_root: str, pkg_name: str) -> tuple[CargoWorkspace, CargoGraph]:
        target = CargoTarget(
            file=f"{pkg_root}/src/lib.rs",
            package=pkg_name,
            kind="lib",
            name=pkg_name.replace("-", "_"),
            binary_id=pkg_name,
            test=True,
            doctest=True,
            package_root=pkg_root,
        )
        ws = CargoWorkspace(
            repo=repo.resolve(),
            manifest_path=manifest_path,
            workspace_root=ws_root,
            target_directory=repo.resolve() / "target",
            packages={pkg_name: CargoPackage(name=pkg_name, package_root=pkg_root, manifest_path=f"{pkg_root}/Cargo.toml")},
            workspace_members=(pkg_name,),
            targets=(target,),
            test_targets=(target,),
            doctest_targets=(target,),
            binary_to_file={pkg_name: f"{pkg_root}/src/lib.rs"},
            file_to_target={f"{pkg_root}/src/lib.rs": target},
        )
        g = CargoGraph(
            schema_version="cargo-selective/graph/v1",
            generator=GraphGenerator(name="cargo-selective", version="0.1.0"),
            precision="module",
            workspace_root=ws_root,
            global_inputs=[manifest_path],
            targets=[
                GraphTarget(
                    file=f"{pkg_root}/src/lib.rs",
                    package=pkg_name,
                    kind="lib",
                    name=pkg_name.replace("-", "_"),
                    binary_id=pkg_name,
                    test=True,
                    doctest=True,
                    inputs=[f"{pkg_root}/Cargo.toml", f"{pkg_root}/src/lib.rs"],
                )
            ],
            edges={f"{pkg_root}/src/lib.rs": []},
            directory_inputs={},
            unresolved=[
                UnresolvedDependency(
                    file=f"{pkg_root}/src/lib.rs",
                    line=1,
                    kind="fs_read",
                    scope=UnresolvedScope(kind="any"),
                    reason="fs::read_to_string()",
                )
            ],
        )
        return ws, g

    ws_outer, graph_outer = _ws_and_graph("Cargo.toml", ".", "crates/core", "core")
    ws_fuzz, graph_fuzz = _ws_and_graph("crates/core/fuzz/Cargo.toml", "crates/core/fuzz", "crates/core/fuzz", "core-fuzz")
    tool_outer = _make_fake_tool(tmp_path / "cs-outer", graph_outer.model_dump_json())
    tool_fuzz = _make_fake_tool(tmp_path / "cs-fuzz", graph_fuzz.model_dump_json())

    monkeypatch.setattr(
        cargo_decl_mod,
        "load_workspace",
        lambda _r, *, manifest_path="Cargo.toml": ws_outer if manifest_path == "Cargo.toml" else ws_fuzz,
    )

    assert cli_main(["cargo-declarations", "--repo", str(repo), "--cargo-selective", str(tool_outer), "--strict"]) == 0
    assert (
        cli_main(
            [
                "cargo-declarations",
                "--repo",
                str(repo),
                "--manifest-path",
                "crates/core/fuzz/Cargo.toml",
                "--cargo-selective",
                str(tool_fuzz),
                "--strict",
            ]
        )
        == 0
    )


def test_typed_scopes_survive_declarations_and_doctest_only_targets_are_audited(tmp_path: Path, monkeypatch):
    repo, workspace, graph = _setup_audit_repo(tmp_path)
    write(repo, "crates/doclib/Cargo.toml", '[package]\nname = "doclib"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/doclib/src/lib.rs", "mod doc_reader;\nmod doc_reviewed;\n")
    write(repo, "crates/doclib/src/doc_reader.rs", "pub fn r() {}\n")
    write(repo, "crates/doclib/src/doc_reviewed.rs", "pub fn ok() {}\n")
    write(
        repo,
        "crates/doclib/src/doc_reviewed.rs.gv-dependency.yaml",
        "dependencies:\n  - inputs: []\n    reason: Reviewed doctest helper\n",
    )
    # Give embed.rs an empty reviewed declaration too: its typed DirScope(path="config") MUST still expand!
    write(
        repo,
        "crates/core/src/embed.rs.gv-dependency.yaml",
        "dependencies:\n  - inputs: []\n    reason: Reviewed runtime read alongside typed dir embed\n",
    )
    commit(repo)

    doc_target = GraphTarget(
        file="crates/doclib/src/lib.rs",
        package="doclib",
        kind="lib",
        name="doclib",
        binary_id="doclib",
        test=False,
        doctest=True,
        inputs=["crates/doclib/Cargo.toml", "crates/doclib/src/lib.rs"],
    )
    doc_ws_target = CargoTarget(
        file="crates/doclib/src/lib.rs",
        package="doclib",
        kind="lib",
        name="doclib",
        binary_id="doclib",
        test=False,
        doctest=True,
        package_root="crates/doclib",
    )
    doc_workspace = CargoWorkspace(
        repo=workspace.repo,
        manifest_path=workspace.manifest_path,
        workspace_root=workspace.workspace_root,
        target_directory=workspace.target_directory,
        packages={
            **workspace.packages,
            "doclib": CargoPackage(
                name="doclib",
                package_root="crates/doclib",
                manifest_path="crates/doclib/Cargo.toml",
            ),
        },
        workspace_members=(*workspace.workspace_members, "doclib"),
        targets=(*workspace.targets, doc_ws_target),
        test_targets=workspace.test_targets,
        doctest_targets=(*workspace.doctest_targets, doc_ws_target),
        binary_to_file={**workspace.binary_to_file, "doclib": "crates/doclib/src/lib.rs"},
        file_to_target={**workspace.file_to_target, "crates/doclib/src/lib.rs": doc_ws_target},
    )
    doc_graph = graph.model_copy(
        update={
            "targets": [*graph.targets, doc_target],
            "edges": {
                **graph.edges,
                "crates/doclib/src/lib.rs": [
                    "crates/doclib/src/doc_reader.rs",
                    "crates/doclib/src/doc_reviewed.rs",
                ],
            },
            "unresolved": [
                *graph.unresolved,
                UnresolvedDependency(
                    file="crates/doclib/src/doc_reader.rs",
                    line=12,
                    kind="fs_read",
                    scope=UnresolvedScope(kind="any"),
                    reason="fs::read_to_string()",
                ),
            ],
        }
    )

    # Typed DirScope("config") on embed.rs must still expand even when embed.rs has a declaration.
    files = {
        "crates/core/Cargo.toml",
        "crates/core/src/lib.rs",
        "crates/core/src/reader.rs",
        "crates/core/src/reviewed.rs",
        "crates/core/src/embed.rs",
        "config/default.toml",
    }
    closed = close_cargo_graph(
        doc_graph,
        ["crates/core/src/lib.rs"],
        files,
        {
            "crates/core/src/reader.rs": set(),
            "crates/core/src/reviewed.rs": set(),
            "crates/core/src/embed.rs": set(),
        },
    )
    assert "config/default.toml" in closed.inputs["crates/core/src/lib.rs"]

    # Doctest-only target (`test=False, doctest=True`) seeds audit: its undeclared reader is caught
    # and its declared reader is NOT falsely reported as unreached.
    tool = _make_fake_tool(tmp_path / "cargo-selective-doc", doc_graph.model_dump_json())
    monkeypatch.setattr(cargo_decl_mod, "load_workspace", lambda *_a, **_kw: doc_workspace)
    result = audit_cargo_declarations(repo, cargo_selective=str(tool))
    assert "crates/doclib/src/doc_reader.rs" in result.audit.undeclared
    assert "crates/doclib/src/doc_reviewed.rs" not in result.audit.unreached


def test_cargo_declarations_scaffold_emits_conservative_templates_and_never_empty_inputs(
    tmp_path: Path, monkeypatch, capsys
):
    import yaml

    repo, workspace, graph = _setup_audit_repo(tmp_path)
    # Add a second undeclared reader in a second directory AND a second line in reader.rs.
    write(repo, "crates/core/tests/extra.rs", "#[test] fn extra() {}\n")
    commit(repo)
    extra_target = CargoTarget(
        file="crates/core/tests/extra.rs",
        package="core",
        kind="test",
        name="extra",
        binary_id="core::extra",
        test=True,
        doctest=False,
        package_root="crates/core",
    )
    ws2 = CargoWorkspace(
        repo=workspace.repo,
        manifest_path=workspace.manifest_path,
        workspace_root=workspace.workspace_root,
        target_directory=workspace.target_directory,
        packages=workspace.packages,
        workspace_members=workspace.workspace_members,
        targets=(*workspace.targets, extra_target),
        test_targets=(*workspace.test_targets, extra_target),
        doctest_targets=workspace.doctest_targets,
        binary_to_file={**workspace.binary_to_file, "core::extra": "crates/core/tests/extra.rs"},
        file_to_target={**workspace.file_to_target, "crates/core/tests/extra.rs": extra_target},
    )
    graph2 = graph.model_copy(
        update={
            "targets": [
                *graph.targets,
                GraphTarget(
                    file="crates/core/tests/extra.rs",
                    package="core",
                    kind="test",
                    name="extra",
                    binary_id="core::extra",
                    test=True,
                    doctest=False,
                    inputs=["crates/core/Cargo.toml", "crates/core/tests/extra.rs"],
                ),
            ],
            "edges": {**graph.edges, "crates/core/tests/extra.rs": []},
            "unresolved": [
                *graph.unresolved,
                UnresolvedDependency(
                    file="crates/core/src/reader.rs",
                    line=88,
                    kind="process",
                    scope=UnresolvedScope(kind="any"),
                    reason="Command::new()",
                ),
                UnresolvedDependency(
                    file="crates/core/tests/extra.rs",
                    line=10,
                    kind="fs_read",
                    scope=UnresolvedScope(kind="any"),
                    reason="fs::read_dir()",
                ),
            ],
        }
    )
    tool = _make_fake_tool(tmp_path / "cargo-selective-scaffold", graph2.model_dump_json())
    monkeypatch.setattr(cargo_decl_mod, "load_workspace", lambda *_a, **_kw: ws2)

    # --scaffold with --json is rejected cleanly.
    assert cli_main(["cargo-declarations", "--repo", str(repo), "--cargo-selective", str(tool), "--scaffold", "--json"]) == 1
    assert "--scaffold cannot be combined with --json" in capsys.readouterr().err

    # --scaffold emits conservative inputs: ["//**"] templates grouped by directory with file:line comments.
    assert cli_main(["cargo-declarations", "--repo", str(repo), "--cargo-selective", str(tool), "--scaffold"]) == 0
    out = capsys.readouterr().out
    assert "# crates/core/src/.gv-dependencies.yaml" in out
    assert "# crates/core/tests/.gv-dependencies.yaml" in out
    assert "# crates/core/src/reader.rs:42: fs::read_to_string()" in out
    assert "# crates/core/src/reader.rs:88: Command::new()" in out
    assert "# crates/core/tests/extra.rs:10: fs::read_dir()" in out
    assert "inputs: []" not in out

    docs = list(yaml.safe_load_all(out))
    assert len(docs) == 2
    assert docs[0] == {
        "dependencies": [
            {
                "readers": ["reader.rs"],
                "inputs": ["//**"],
                "kind": "content",
                "reason": "TODO: narrow to the files this reader opens",
            }
        ]
    }
    assert docs[1] == {
        "dependencies": [
            {
                "readers": ["extra.rs"],
                "inputs": ["//**"],
                "kind": "content",
                "reason": "TODO: narrow to the files this reader opens",
            }
        ]
    }

    # Writing the scaffolded manifests directly clears every undeclared reader without needing manual edits.
    sections = out.split("\n---\n")
    write(repo, "crates/core/src/.gv-dependencies.yaml", sections[0] + "\n")
    write(repo, "crates/core/tests/.gv-dependencies.yaml", sections[1] + "\n")
    commit(repo)
    assert audit_cargo_declarations(repo, cargo_selective=str(tool)).audit.undeclared == []

    # When already complete, --scaffold prints a clean comment and exits 0.
    assert cli_main(["cargo-declarations", "--repo", str(repo), "--cargo-selective", str(tool), "--scaffold"]) == 0
    assert "no undeclared readers" in capsys.readouterr().out
