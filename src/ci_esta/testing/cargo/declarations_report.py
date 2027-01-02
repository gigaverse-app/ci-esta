"""`ci-esta cargo-declarations`: what to declare, delete and merge, listed together in one run."""

from __future__ import annotations

import posixpath
from dataclasses import dataclass
from pathlib import Path

from selective_deps import crowded_sidecars

from ci_esta.git import tracked_files
from ci_esta.testing.cargo.graph import (
    CargoUnits,
    UnresolvedDependency,
    load_graph,
    reachable_nodes,
    resolve_cargo_readers,
    target_seeds,
)
from ci_esta.testing.cargo.workspace import CargoWorkspace, load_workspace
from ci_esta.testing.dependencies import declared_edges
from ci_esta.testing.native.declarations import emit_declaration_audit, render_declaration_scaffold
from ci_esta.testing.native.models import DeclarationAudit
from ci_esta.testing.native.runner import resolve_executable


@dataclass(frozen=True)
class CargoDeclarationAudit:
    """Structured Cargo declaration audit plus per-file `file:line: reason` details for human output."""

    audit: DeclarationAudit
    undeclared_details: dict[str, list[str]]


def _format_unresolved(item: UnresolvedDependency) -> str:
    detail = item.reason or item.kind
    return f"{item.file}:{item.line}: {detail}" if item.line is not None else f"{item.file}: {detail}"


def _workspace_owned_paths(workspace: CargoWorkspace, files: set[str]) -> set[str]:
    """Assign each tracked file to its nearest enclosing `Cargo.toml` and keep owned package roots."""
    roots = {pkg.package_root for pkg in workspace.packages.values()}
    manifest_dirs = roots | {
        posixpath.dirname(path) or "." for path in files if posixpath.basename(path) == "Cargo.toml"
    }

    def nearest_manifest(path: str) -> str | None:
        parent = posixpath.dirname(path)
        while parent and parent not in manifest_dirs:
            parent = posixpath.dirname(parent)
        return parent or ("." if "." in manifest_dirs else None)

    return {path for path in files if nearest_manifest(path) in roots}


def audit_cargo_declarations(
    repo: Path,
    *,
    manifest_path: str = "Cargo.toml",
    cargo_selective: str = "cargo-selective",
    units: CargoUnits = "tests",
) -> CargoDeclarationAudit:
    """List Cargo readers to declare, declared `.rs` readers no target reaches, and sidecars to merge."""
    try:
        resolve_executable(repo, cargo_selective)
    except FileNotFoundError as exc:
        raise ValueError(
            f"{cargo_selective} is not installed; install cargo-selective or pass "
            "--cargo-selective PATH to audit Cargo dependency declarations"
        ) from exc
    files = set(tracked_files(repo))
    workspace = load_workspace(repo, manifest_path=manifest_path)
    cargo_graph, _ = load_graph(
        repo, workspace, files, selector="module", cargo_selective=cargo_selective, units=units
    )
    if cargo_graph.precision != "module":
        raise ValueError(
            f"Declaration auditing requires module precision from {cargo_selective}, got {cargo_graph.precision!r}"
        )
    declarations = declared_edges(repo, files)
    # Even a tests-only audit must keep declarations needed by compile-only targets.
    cargo_graph, adj, undeclared_any = resolve_cargo_readers(cargo_graph, files, declarations, workspace, units)

    def reached_by(scope: CargoUnits) -> set[str]:
        seeds = target_seeds(cargo_graph, workspace, scope)
        return reachable_nodes((node for inputs in seeds.values() for node in inputs), adj)

    reached = reached_by("all")
    readers = reached if units == "all" else reached_by("tests")
    undeclared = sorted(readers & undeclared_any)
    undeclared_set = set(undeclared)
    details_by_file: dict[str, list[UnresolvedDependency]] = {}
    for item in cargo_graph.unresolved:
        if item.scope.kind == "any" and item.file in undeclared_set:
            details_by_file.setdefault(item.file, []).append(item)
    undeclared_details = {
        path: list(
            dict.fromkeys(
                _format_unresolved(item)
                for item in sorted(items, key=lambda u: (u.line if u.line is not None else -1, u.reason, u.kind))
            )
        )
        for path, items in details_by_file.items()
    }
    owned_files = _workspace_owned_paths(workspace, files)
    audit = DeclarationAudit(
        undeclared=undeclared,
        unreached=sorted(
            reader
            for reader in declarations
            if reader.endswith(".rs") and reader in owned_files and reader not in reached
        ),
        crowded=crowded_sidecars(owned_files),
    )
    return CargoDeclarationAudit(audit=audit, undeclared_details=undeclared_details)


def report(
    repo: Path,
    manifest_path: str = "Cargo.toml",
    cargo_selective: str = "cargo-selective",
    as_json: bool = False,
    strict: bool = False,
    units: CargoUnits = "tests",
    *,
    scaffold: bool = False,
) -> int:
    """Exit 2 while a reachable reader is undeclared: selection cannot narrow until it is.

    `strict` also fails (exit 1) on unreached or ungrouped declarations, so CI keeps them tidy.
    When `scaffold=True`, prints conservative `inputs: ["//**"]` `.gv-dependencies.yaml` templates
    grouped by directory and exits 0.
    """
    if scaffold and as_json:
        raise ValueError("--scaffold cannot be combined with --json")
    result = audit_cargo_declarations(
        repo,
        manifest_path=manifest_path,
        cargo_selective=cargo_selective,
        units=units,
    )
    if scaffold:
        print(render_declaration_scaffold(result.audit, result.undeclared_details))
        return 0
    return emit_declaration_audit(
        result.audit,
        as_json=as_json,
        strict=strict,
        undeclared_details=result.undeclared_details,
    )
