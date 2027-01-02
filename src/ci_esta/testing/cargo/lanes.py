"""Whole-lane admission for Cargo test targets."""

from __future__ import annotations

import subprocess
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal

from ci_esta.git import tracked_files
from ci_esta.testing.cargo.graph import CargoRunner
from ci_esta.testing.cargo.models import CARGO_ENVIRONMENT_FILES
from ci_esta.testing.cargo.workspace import CargoWorkspace, load_workspace
from ci_esta.testing.cargo_targets import discover_cargo_manifests
from ci_esta.testing.native.lanes import native_lane_reasons
from ci_esta.testing.native.runner import failure, repository_path

if TYPE_CHECKING:
    from pytest_selective.ci import Lane


def _manifest_dir(manifest: str) -> str:
    return manifest.rsplit("/", 1)[0] if "/" in manifest else "."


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
        rel_dir = _manifest_dir(rel)
        if any(within(rel, root) or within(root, rel_dir) for lane in lanes.values() for root in lane.roots):
            candidates.append(rel)
    if not candidates and claimants and (claimants & set(lanes)):
        return discovered
    return candidates


def _uncovered_nested_manifests(
    repo: Path,
    lanes: dict[str, Lane],
    covered_manifests: set[str],
    claimants: set[str],
) -> list[tuple[str, dict[str, Lane]]]:
    """Find tracked `Cargo.toml` roots outside `covered_manifests` (e.g. excluded `fuzz/` workspaces)."""
    from pytest_selective.impact_graph import within

    tracked_manifests = sorted(
        (path for path in tracked_files(repo) if PurePosixPath(path).name == "Cargo.toml" and path not in covered_manifests),
        key=lambda path: (path.count("/"), path),
    )
    if not tracked_manifests:
        return []
    # Keep only top-level uncovered manifests (skip member manifests inside an already-selected uncovered dir).
    uncovered_roots: list[str] = []
    for manifest in tracked_manifests:
        mdir = _manifest_dir(manifest)
        if any(within(manifest, _manifest_dir(existing)) for existing in uncovered_roots):
            continue
        matching_lanes = {
            name: lane
            for name, lane in lanes.items()
            if any(within(manifest, root) or within(root, mdir) for root in lane.roots)
        }
        if matching_lanes or (claimants & set(lanes)):
            uncovered_roots.append(manifest)
    results: list[tuple[str, dict[str, Lane]]] = []
    for manifest in uncovered_roots:
        mdir = _manifest_dir(manifest)
        matching_lanes = {
            name: lane
            for name, lane in lanes.items()
            if any(within(manifest, root) or within(root, mdir) for root in lane.roots)
        }
        if matching_lanes:
            results.append((manifest, matching_lanes))
    return results


def _fallback_rust_lanes(
    repo: Path,
    lanes: dict[str, Lane],
    changed: set[str],
    admitted: set[str],
    reason: str,
    claimants: set[str] | None = None,
) -> dict[str, list[str]]:
    """Conservatively select every Cargo lane and claimant when metadata is unavailable.

    When no lane owns a Rust file or claims Cargo explicitly (for example an unscoped `just test`
    lane), fall back across every unadmitted lane in the Cargo view (`lanes`), preserving
    conservative execution. Python-only and Bun-only lanes are already filtered out of `lanes`.
    """
    from pytest_selective.impact_graph import within

    all_paths = set(tracked_files(repo)) | changed
    rs_paths = {path for path in all_paths if path.endswith(".rs")}
    if not rs_paths and not any(PurePosixPath(path).name == "Cargo.toml" for path in changed):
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
    target_lanes = [name for name in lanes if name not in admitted]
    return {name: [reason] for name in target_lanes}


def _evaluate_workspace_lanes(
    repo: Path,
    resolved_manifest: str,
    lanes: dict[str, Lane],
    changed: set[str],
    environment: list[str] | None,
    *,
    selector: Literal["auto", "package", "module"],
    cargo_selective: str,
    admitted: set[str],
    downstream_workflows: set[str] | None,
    selected_files: set[str] | None,
    claimants: set[str],
) -> tuple[CargoWorkspace | None, dict[str, list[str]]]:
    try:
        workspace = load_workspace(repo, manifest_path=resolved_manifest)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        reason = f"full-suite fallback: Cargo dependency graph unavailable: {failure(error)}"
        return None, _fallback_rust_lanes(repo, lanes, changed, admitted, reason, claimants)
    reasons = native_lane_reasons(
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
        claimants=claimants,
    )
    return workspace, reasons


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
    admitted_set = admitted or set()
    effective_claimants = set() if claimants is None else set(claimants)
    manifests = _resolve_lane_manifests(repo, lanes, manifest_path, effective_claimants)
    if not manifests:
        deleted_manifests = sorted(
            path for path in changed if PurePosixPath(path).name == "Cargo.toml" and not (repo / path).is_file()
        )
        if deleted_manifests:
            reason = f"full-suite fallback: Cargo manifest deleted: {', '.join(deleted_manifests)}"
            return _fallback_rust_lanes(repo, lanes, changed, admitted_set, reason, effective_claimants)
        unadmitted_claimants = [name for name in lanes if name in effective_claimants and name not in admitted_set]
        if unadmitted_claimants and any(path.endswith(".rs") for path in set(tracked_files(repo)) | changed):
            reason = "full-suite fallback: no Cargo manifest found for Cargo lane"
            return {name: [reason] for name in unadmitted_claimants}
        return {}
    if len(manifests) > 1:
        reason = f"full-suite fallback: multiple nested Cargo workspaces found: {', '.join(manifests)}"
        return _fallback_rust_lanes(repo, lanes, changed, admitted_set, reason, effective_claimants)

    resolved_manifest = manifests[0]
    workspace, reasons = _evaluate_workspace_lanes(
        repo,
        resolved_manifest,
        lanes,
        changed,
        environment,
        selector=selector,
        cargo_selective=cargo_selective,
        admitted=admitted_set,
        downstream_workflows=downstream_workflows,
        selected_files=selected_files,
        claimants=effective_claimants,
    )
    if workspace is None or manifest_path != "Cargo.toml":
        return reasons

    # Evaluate any uncovered nested/excluded Cargo workspaces (e.g. `exclude = ["fuzz"]`) whose
    # manifests lie outside the primary workspace so their lanes never skip edits.
    covered_manifests = {workspace.manifest_path, *(pkg.manifest_path for pkg in workspace.packages.values())}
    for extra_manifest, extra_lanes in _uncovered_nested_manifests(repo, lanes, covered_manifests, effective_claimants):
        extra_claimants = effective_claimants & set(extra_lanes)
        _extra_ws, extra_reasons = _evaluate_workspace_lanes(
            repo,
            extra_manifest,
            extra_lanes,
            changed,
            environment,
            selector=selector,
            cargo_selective=cargo_selective,
            admitted=admitted_set,
            downstream_workflows=downstream_workflows,
            selected_files=selected_files,
            claimants=extra_claimants,
        )
        for name, values in extra_reasons.items():
            bucket = reasons.setdefault(name, [])
            for value in values:
                if value not in bucket:
                    bucket.append(value)
    return reasons
