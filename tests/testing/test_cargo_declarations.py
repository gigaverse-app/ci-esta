"""Unit and CLI tests for `audit_cargo_declarations` and `ci-esta cargo-declarations`."""

from __future__ import annotations

import json
import stat
import subprocess
from pathlib import Path

import pytest

from ci_esta.cli import main as cli_main
from ci_esta.testing.cargo import graph as cargo_graph_mod
from ci_esta.testing.cargo.graph import (
    CargoGraph,
    GraphGenerator,
    GraphTarget,
    UnresolvedDependency,
    UnresolvedScope,
    audit_cargo_declarations,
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
    write(repo, "crates/tools/src/unused.rs", "pub fn helper() {}\n")
    write(repo, "scripts/check.ts", "export const ok = true;\n")
    write(repo, "config/default.toml", "k = 1\n")

    # Two sidecars in crates/core/src/ (crowded), plus an unreached .rs reader and a non-.rs declaration.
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
        "crates/tools/src/unused.rs.gv-dependency.yaml",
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
        generator=GraphGenerator(name="cargo-selective", version="0.1.0"),
        precision="module",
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
    monkeypatch.setattr(cargo_graph_mod, "load_workspace", lambda *_a, **_kw: workspace)

    audit = audit_cargo_declarations(repo, cargo_selective=str(tool))
    assert audit.undeclared == ["crates/core/src/reader.rs"]
    # Non-Rust declarations (`scripts/check.ts`) are ignored; only unreached `.rs` readers are flagged.
    assert audit.unreached == ["crates/tools/src/unused.rs"]
    assert audit.crowded == {
        "crates/core/src": [
            "crates/core/src/embed.rs.gv-dependency.yaml",
            "crates/core/src/reviewed.rs.gv-dependency.yaml",
        ]
    }


def test_audit_cargo_declarations_requires_module_precision_and_tool(tmp_path: Path, monkeypatch):
    repo, workspace, graph = _setup_audit_repo(tmp_path)
    monkeypatch.setattr(cargo_graph_mod, "load_workspace", lambda *_a, **_kw: workspace)

    with pytest.raises(ValueError, match="not installed"):
        audit_cargo_declarations(repo, cargo_selective="no-such-cargo-selective")

    with pytest.raises(ValueError, match="module precision"):
        audit_cargo_declarations(repo, selector="package")

    pkg_graph = graph.model_copy(update={"precision": "package"})
    pkg_tool = _make_fake_tool(tmp_path / "cargo-selective-pkg", pkg_graph.model_dump_json())
    with pytest.raises(ValueError, match="module precision"):
        audit_cargo_declarations(repo, cargo_selective=str(pkg_tool))


def test_cargo_declarations_cli_exit_codes_json_and_human_details(tmp_path: Path, monkeypatch, capsys):
    repo, workspace, graph = _setup_audit_repo(tmp_path)
    tool = _make_fake_tool(tmp_path / "cargo-selective", graph.model_dump_json())
    monkeypatch.setattr(cargo_graph_mod, "load_workspace", lambda *_a, **_kw: workspace)

    # 1. Undeclared reader present -> exit 2 (matches bun-declarations); JSON matches DeclarationAudit;
    # human output shows file:line:reason detail.
    assert cli_main(["cargo-declarations", "--repo", str(repo), "--cargo-selective", str(tool), "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "undeclared": ["crates/core/src/reader.rs"],
        "unreached": ["crates/tools/src/unused.rs"],
        "crowded": {
            "crates/core/src": [
                "crates/core/src/embed.rs.gv-dependency.yaml",
                "crates/core/src/reviewed.rs.gv-dependency.yaml",
            ]
        },
    }

    assert cli_main(["cargo-declarations", "--repo", str(repo), "--cargo-selective", str(tool), "--strict"]) == 2
    human = capsys.readouterr().out
    assert "crates/core/src/reader.rs:42: fs::read_to_string()" in human
    assert "crates/tools/src/unused.rs" in human
    assert "crates/core/src/ (2 sidecars)" in human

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
        "crates/tools/src/unused.rs.gv-dependency.yaml",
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
        packages=workspace.packages,
        workspace_members=workspace.workspace_members,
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
    monkeypatch.setattr(cargo_graph_mod, "load_workspace", lambda *_a, **_kw: doc_workspace)
    audit = audit_cargo_declarations(repo, cargo_selective=str(tool))
    assert "crates/doclib/src/doc_reader.rs" in audit.undeclared
    assert "crates/doclib/src/doc_reviewed.rs" not in audit.unreached
