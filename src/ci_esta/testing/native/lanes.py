"""Runner-neutral whole-lane admission from any `NativeRunner`'s dependency graph."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

from selective_deps import DependencyDeclarationError

from ci_esta.git import tracked_files
from ci_esta.testing.dependencies import declared_edges
from ci_esta.testing.native.runner import (
    NativeRunner,
    environment_patterns,
    failure,
    finalize_graph,
    matches_environment,
    unexplained_inputs,
)

if TYPE_CHECKING:
    from pytest_selective.ci import Lane


class _DefaultEnvironment(Enum):
    USE_RUNNER = "use_runner"


_USE_RUNNER_ENVIRONMENT = _DefaultEnvironment.USE_RUNNER


def _lane_membership(
    runner: NativeRunner,
    repo: Path,
    lanes: dict[str, Lane],
    file_set: set[str],
    deleted: set[str],
    admitted: set[str],
) -> tuple[dict[str, list[str]], dict[str, list[str]], set[str], set[str], set[str], set[str], set[str]]:
    """Partition runner tests into per-lane active/deleted, owner lanes, inside-unclaimed, and outside-unclaimed."""
    from pytest_selective.impact_graph import within

    tests = runner.tests(repo, file_set)
    deleted_tests = runner.tests(repo, deleted) if deleted else []
    all_units = set(tests) | set(deleted_tests)
    inside = {
        test
        for test in all_units
        if any(within(test, root) for lane in lanes.values() for root in lane.roots)
    }
    inside_unclaimed = {test for test in inside if not any(lane.contains_test(test) for lane in lanes.values())}
    outside_unclaimed = all_units - inside
    all_lane_tests = {name: [test for test in tests if lane.contains_test(test)] for name, lane in lanes.items()}
    all_lane_deleted = {
        name: [path for path in deleted_tests if lane.contains_test(path)] for name, lane in lanes.items()
    }
    owner_lanes = {name for name in lanes if all_lane_tests[name] or all_lane_deleted[name]}
    lane_tests = {name: values for name, values in all_lane_tests.items() if name not in admitted}
    lane_deleted = {name: values for name, values in all_lane_deleted.items() if name not in admitted}
    return (
        lane_tests,
        lane_deleted,
        owner_lanes,
        inside_unclaimed,
        inside_unclaimed & deleted,
        outside_unclaimed,
        outside_unclaimed & deleted,
    )


def native_lane_reasons(
    runner: NativeRunner,
    repo: Path,
    lanes: dict[str, Lane],
    changed: set[str],
    environment: Sequence[str] | None | _DefaultEnvironment = _USE_RUNNER_ENVIRONMENT,
    *,
    admitted: set[str] | None = None,
    downstream_workflows: set[str] | None = None,
    selected_files: set[str] | None = None,
    claimants: set[str] | None = None,
) -> dict[str, list[str]]:
    """Reasons each lane with tests owned by `runner` is selected; lanes without them are absent.

    `environment` is the runner's environment rule patterns (`None` disables the rule); a change to
    one runs every lane that holds tests for `runner`. If supplied, `selected_files` collects the
    tracked tests reached by observed graph edges.

    `claimants` names lanes answerable for this runner's tests that lie outside every lane's roots;
    `None` leaves outside tests unclaimed (for runners where a repository may plan only some tests).
    Inside-unclaimed (pattern-excluded) and outside-unclaimed sets are kept separate so an outside
    test never pulls unrelated lanes into environment or graph fallbacks.
    """
    label = runner.display_name
    admitted_set = admitted or set()

    def unmapped_inside_reasons(paths: set[str]) -> dict[str, list[str]]:
        reason = f"full-suite fallback: unmapped affected {label} test: " + ", ".join(sorted(paths))
        return {name: [reason] for name in lanes}

    def unmapped_outside_reason(paths: set[str]) -> str:
        return f"unmapped affected {label} test: " + ", ".join(sorted(paths)) + "; add its root to a lane"

    file_set = set(tracked_files(repo))
    (
        lane_tests,
        lane_deleted,
        owner_lanes,
        inside_unclaimed,
        removed_inside,
        outside_unclaimed,
        removed_outside,
    ) = _lane_membership(runner, repo, lanes, file_set, changed - file_set, admitted_set)

    active_claimants: list[str] = []
    outside_tracked: set[str] = set()
    removed_outside_tracked: set[str] = set()
    if claimants is not None:
        all_claimants = (claimants & set(lanes)) | owner_lanes
        if outside_unclaimed and not all_claimants:
            print(
                f"::notice::Unowned {label} targets outside all lane roots (no {label} lane claims them): "
                + ", ".join(sorted(outside_unclaimed)),
                file=sys.stderr,
            )
        else:
            active_claimants = [name for name in lanes if name in all_claimants and name not in admitted_set]
            if outside_unclaimed and active_claimants:
                outside_tracked = outside_unclaimed
                removed_outside_tracked = removed_outside

    if removed_inside:
        return unmapped_inside_reasons(removed_inside)

    runner_lanes = [name for name in lane_tests if lane_tests[name] or lane_deleted[name]]
    env_patterns = (
        environment_patterns(runner.environment)
        if environment is _USE_RUNNER_ENVIRONMENT
        else environment
    )
    fired = sorted(path for path in changed if env_patterns is not None and matches_environment(path, env_patterns))
    if not runner_lanes and not inside_unclaimed and not outside_tracked and not (fired and active_claimants):
        return {}
    reasons: dict[str, list[str]] = {
        name: [f"deleted test: {path}" for path in lane_deleted[name]] for name in runner_lanes
    }
    if removed_outside_tracked:
        deleted_outside_reason = unmapped_outside_reason(removed_outside_tracked)
        for name in active_claimants:
            reasons.setdefault(name, []).append(deleted_outside_reason)
    outside_fallback_lanes = list(dict.fromkeys([*runner_lanes, *(active_claimants if outside_tracked else ())]))
    if fired:
        if inside_unclaimed:
            return unmapped_inside_reasons(inside_unclaimed)
        env_lanes = list(dict.fromkeys([*runner_lanes, *active_claimants]))
        for name in env_lanes:
            reasons.setdefault(name, []).extend(f"rule {runner.name}-environment: {path}" for path in fired)
        return reasons
    live_inside = inside_unclaimed - removed_inside
    live_outside = outside_tracked - removed_outside_tracked
    present = sorted({test for name in runner_lanes for test in lane_tests[name]} | live_inside | live_outside)
    try:
        declarations = declared_edges(repo, file_set)
        graph = finalize_graph(present, runner.graph(repo, present, file_set, declarations), declarations)
    except DependencyDeclarationError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        reason = f"full-suite fallback: {label} {runner.graph_kind} unavailable: {failure(error)}"
        target_lanes = list(lanes) if inside_unclaimed else outside_fallback_lanes
        return {name: [reason] for name in target_lanes}
    # WorkflowGraph already evaluated these downstream workflows, and lane_deleted / removed_outside_tracked
    # already attributed deleted test units. A test or setup unit can still read workflow YAML, so keep
    # the complete change set for dependency edges.
    accounted_deleted = {path for paths in lane_deleted.values() for path in paths} | removed_outside_tracked
    unexplained_candidates = changed - (downstream_workflows or set()) - accounted_deleted
    if unknown := unexplained_inputs(unexplained_candidates, graph, file_set, runner.can_ignore):
        reason = f"full-suite fallback: undeclared non-import input: {unknown[0]}"
        target_lanes = list(lanes) if inside_unclaimed else outside_fallback_lanes
        return {name: [reason] for name in target_lanes}
    setup_changed = any(deps & changed for deps in graph.setup.values()) if present else False
    if unmapped_inside := {test for test in live_inside if setup_changed or (graph.inputs[test] & changed)}:
        return unmapped_inside_reasons(unmapped_inside)
    if unmapped_outside := {test for test in live_outside if setup_changed or (graph.inputs[test] & changed)}:
        outside_reason = unmapped_outside_reason(unmapped_outside)
        for name in active_claimants:
            reasons.setdefault(name, []).append(outside_reason)
    selected_files = set() if selected_files is None else selected_files
    for setup_unit, deps in (graph.setup.items() if present else ()):
        if hit := sorted(deps & changed):
            for name in runner_lanes:
                reasons[name].append(
                    f"{label} test {runner.setup_label}: {setup_unit} ({runner.dependency_verb} {', '.join(hit)})"
                )
                selected_files.update(lane_tests[name])
    for name in runner_lanes:
        for test in lane_tests[name]:
            if hit := sorted(graph.inputs[test] & changed):
                reasons[name].append(
                    f"affected {label} test: {test} ({runner.dependency_verb} {', '.join(hit)})"
                )
                selected_files.add(test)
    return reasons
