"""Compile-lane admission and shell-safe package arguments for Cargo workspace commands."""

from __future__ import annotations

import re
import sys

from pydantic import Field
from pytest_selective.ci import Lane, LanePlan
from pytest_selective.impact_graph import within

from ci_esta.testing.cargo.graph import CHECK_ENVIRONMENT, CargoGraph, CargoRunner, _owner_package, _package_roots
from ci_esta.testing.cargo.models import CARGO_ENVIRONMENT_FILES
from ci_esta.testing.cargo.workspace import CargoWorkspace
from ci_esta.testing.native.lanes import native_lane_reasons
from ci_esta.testing.native.runner import environment_patterns


class WorkPlan(LanePlan):
    """Keep the strict LanePlan artifact and test inventory unchanged."""

    cargo_packages: dict[str, str] = Field(default_factory=dict, exclude=True)


def _members(workspace: CargoWorkspace, lane: Lane) -> set[str]:
    """Full MSRV runs must stay within the supported portion of the workspace."""
    roots = {
        name
        for name in workspace.workspace_members
        if any(within(workspace.packages[name].package_root, root) for root in lane.roots)
    }
    # A source-only root can claim the nearest owning package, even at the
    # workspace root. An ancestor's example inside a nested member cannot.
    package_roots = _package_roots(workspace)
    return roots | {
        t.package for t in workspace.targets
        if any(within(t.file, root) for root in lane.roots) and _owner_package(t.file, package_roots) == t.package
    }


def _compile_lane(workspace: CargoWorkspace, lane: Lane, members: set[str]) -> Lane:
    # A member can place targets outside its directory. Do not expand to their parent directories.
    outside = {
        t.file
        for t in workspace.targets
        if t.package in members and not any(within(t.file, root) for root in lane.roots)
    }
    return lane.model_copy(update={"roots": [*lane.roots, *sorted(outside)]})


def _arguments(workspace: CargoWorkspace, lane: str, packages: set[str]) -> str:
    # Only workspace members can be selected with -p. Excluded path crates are closure nodes.
    if not packages:
        print(f"::notice::Cargo lane {lane!r} covers no workspace members. Using --workspace.", file=sys.stderr)
        return "--workspace"
    if packages == set(workspace.workspace_members):
        return "--workspace"
    # The workflow expands this output unquoted. Never emit an unvalidated manifest name.
    if any(not re.fullmatch(r"[A-Za-z0-9_-]+", name) for name in packages):
        print(f"::notice::Cargo lane {lane!r} has an unsafe package name. Using --workspace.", file=sys.stderr)
        return "--workspace"
    return " ".join(f"-p {name}" for name in sorted(packages))


def full_arguments(workspace: CargoWorkspace, name: str, lane: Lane) -> str:
    """Restrict the full run to supported members even when test identity is ambiguous."""
    return _arguments(workspace, name, _members(workspace, lane))


def plan_cargo_checks(
    plan: LanePlan,
    lanes: dict[str, Lane],
    workspace: CargoWorkspace,
    graph: CargoGraph | None = None,
    *,
    environment: list[str] | None = CARGO_ENVIRONMENT_FILES,
    downstream_workflows: set[str] | None = None,
) -> WorkPlan:
    """Apply last, after workflow, rule, previous failure and other non-compile admissions.

    Pass only the cargo-check lane view. Reuse the test planner's metadata and graph, but
    keep compile roots separate from the selected test files used by reports and receipts.
    """
    result = plan.model_copy(deep=True) if isinstance(plan, WorkPlan) else WorkPlan.model_validate(plan.model_dump())
    if not lanes:
        return result
    coverage = {name: _members(workspace, lane) for name, lane in lanes.items()}
    views = {name: _compile_lane(workspace, lane, coverage[name]) for name, lane in lanes.items()}
    uncovered = set(workspace.workspace_members).difference(*coverage.values())
    if uncovered:
        print(f"::notice::No cargo-check lane covers {', '.join(sorted(uncovered))}", file=sys.stderr)

    admitted = {name for name, active in plan.lanes.items() if active}
    selected: set[str] = set()
    runner = CargoRunner(workspace=workspace, cargo_graph=graph, units="all")
    reasons = native_lane_reasons(
        runner,
        workspace.repo,
        views,
        set(plan.changed),
        [*(environment or ()), *environment_patterns(CHECK_ENVIRONMENT)],
        admitted=admitted,
        downstream_workflows=downstream_workflows,
        selected_files=selected,
    )
    for name, lane in views.items():
        members = coverage[name]
        affected = None
        if name not in admitted:
            evidence = reasons.get(name)
            if not evidence:
                continue
            result.lanes[name] = True
            prefix = f"affected {runner.display_name} test: "
            result.lane_reasons[name] = [reason.replace(prefix, "affected Cargo target: ", 1) for reason in evidence]
            # A setup, deletion, unmapped unit or fallback reason makes narrowing unsafe.
            if all(reason.startswith(prefix) for reason in evidence):
                affected = {
                    target.package
                    for target in workspace.targets
                    if target.package in members and target.file in selected and lane.contains_test(target.file)
                }
        result.cargo_packages[name] = _arguments(workspace, name, affected or members)
    return result
