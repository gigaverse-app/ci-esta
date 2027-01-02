"""Whole-lane admission for Cargo test targets."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ci_esta.git import tracked_files
from ci_esta.testing.cargo.graph import CargoRunner
from ci_esta.testing.cargo.models import CARGO_ENVIRONMENT_FILES
from ci_esta.testing.cargo.workspace import load_workspace
from ci_esta.testing.cargo_targets import discover_cargo_manifests
from ci_esta.testing.native.lanes import native_lane_reasons
from ci_esta.testing.native.runner import failure, repository_path

if TYPE_CHECKING:
    from pytest_selective.ci import Lane


def _resolve_lane_manifests(
    repo: Path,
    lanes: dict[str, Lane],
    manifest_path: str,
    claimants: set[str] | None = None,
) -> list[str]:
    if (repo / manifest_path).is_file():
        return [manifest_path]
    if manifest_path != "Cargo.toml":
        return []
    from pytest_selective.impact_graph import within

    discovered = [repository_path(manifest, repo) for manifest in discover_cargo_manifests(repo)]
    candidates: list[str] = []
    for rel in discovered:
        rel_dir = rel.rsplit("/", 1)[0] if "/" in rel else "."
        if any(within(rel, root) or within(root, rel_dir) for lane in lanes.values() for root in lane.roots):
            candidates.append(rel)
    if not candidates and claimants and (claimants & set(lanes)):
        return discovered
    return candidates


def _fallback_rust_lanes(
    repo: Path,
    lanes: dict[str, Lane],
    changed: set[str],
    admitted: set[str],
    reason: str,
    claimants: set[str] | None = None,
) -> dict[str, list[str]]:
    """Conservatively select every Cargo lane and claimant when metadata is unavailable."""
    from pytest_selective.impact_graph import within

    all_paths = set(tracked_files(repo)) | changed
    rs_paths = {path for path in all_paths if path.endswith(".rs")}
    if not rs_paths:
        return {}
    rust_lanes = [
        name
        for name, lane in lanes.items()
        if name not in admitted
        and any(lane.contains_test(path) or any(within(path, root) for root in lane.roots) for path in rs_paths)
    ]
    unclaimed = {
        path
        for path in rs_paths
        if not any(lane.contains_test(path) or any(within(path, root) for root in lane.roots) for lane in lanes.values())
    }
    claimant_lanes = [name for name in lanes if name in (claimants or set()) and name not in admitted]
    if rust_lanes or claimant_lanes:
        target_lanes = list(dict.fromkeys([*rust_lanes, *(claimant_lanes if unclaimed or not rust_lanes else ())]))
        return {name: [reason] for name in target_lanes}
    if claimants is not None:
        if unclaimed:
            print(
                "::notice::Unowned Cargo targets outside all lane roots (no Cargo lane claims them): "
                + ", ".join(sorted(unclaimed)),
                file=sys.stderr,
            )
        return {}
    target_lanes = [name for name in lanes if name not in admitted]
    return {name: [reason] for name in target_lanes}


def cargo_lane_reasons(
    repo: Path,
    lanes: dict[str, Lane],
    changed: set[str],
    environment: list[str] | None = CARGO_ENVIRONMENT_FILES,
    *,
    manifest_path: str = "Cargo.toml",
    selector: Literal["auto", "package", "module"] = "auto",
    cargo_selective: str = "cargo-selective",
    admitted: set[str] | None = None,
    downstream_workflows: set[str] | None = None,
    selected_files: set[str] | None = None,
    claimants: set[str] | None = None,
) -> dict[str, list[str]]:
    """Reasons each lane with Cargo tests is selected; lanes without them are absent."""
    effective_claimants = set() if claimants is None else set(claimants)
    manifests = _resolve_lane_manifests(repo, lanes, manifest_path, effective_claimants)
    if not manifests:
        return {}
    if len(manifests) > 1:
        reason = f"full-suite fallback: multiple nested Cargo workspaces found: {', '.join(manifests)}"
        return _fallback_rust_lanes(repo, lanes, changed, admitted or set(), reason, effective_claimants)

    resolved_manifest = manifests[0]
    try:
        workspace = load_workspace(repo, manifest_path=resolved_manifest)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        # Fallback across every Cargo lane/claimant (including custom `[lib] path = "..."`!).
        reason = f"full-suite fallback: Cargo dependency graph unavailable: {failure(error)}"
        return _fallback_rust_lanes(repo, lanes, changed, admitted or set(), reason, effective_claimants)

    return native_lane_reasons(
        CargoRunner(
            manifest_path=resolved_manifest,
            selector=selector,
            cargo_selective=cargo_selective,
            workspace=workspace,
            include_doctests=True,
        ),
        repo,
        lanes,
        changed,
        environment,
        admitted=admitted,
        downstream_workflows=downstream_workflows,
        selected_files=selected_files,
        claimants=effective_claimants,
    )
