"""Runner-neutral whole-lane admission from any `NativeRunner`'s dependency graph."""

from __future__ import annotations

import subprocess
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
) -> tuple[dict[str, list[str]], dict[str, list[str]], set[str], set[str]]:
    """Partition runner tests into per-lane active, per-lane deleted, unclaimed, and removed-unclaimed."""
    from pytest_selective.impact_graph import within

    tests = runner.tests(repo, file_set)
    deleted_tests = runner.tests(repo, deleted) if deleted else []
    candidates = {
        test
        for test in [*tests, *deleted_tests]
        if any(within(test, root) for lane in lanes.values() for root in lane.roots)
    }
    unclaimed = {test for test in candidates if not any(lane.contains_test(test) for lane in lanes.values())}
    lane_tests = {
        name: [test for test in tests if lane.contains_test(test)]
        for name, lane in lanes.items()
        if name not in admitted
    }
    lane_deleted = {
        name: [path for path in deleted_tests if lane.contains_test(path)]
        for name, lane in lanes.items()
        if name not in admitted
    }
    return lane_tests, lane_deleted, unclaimed, unclaimed & deleted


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
) -> dict[str, list[str]]:
    """Reasons each lane with tests owned by `runner` is selected; lanes without them are absent.

    `environment` is the runner's environment rule patterns (`None` disables the rule); a change to
    one runs every lane that holds tests for `runner`. If supplied, `selected_files` collects the
    tracked tests reached by observed graph edges.
    """
    label = runner.display_name

    def unmapped_reasons(paths: set[str]) -> dict[str, list[str]]:
        reason = f"full-suite fallback: unmapped affected {label} test: " + ", ".join(sorted(paths))
        return {name: [reason] for name in lanes}

    file_set = set(tracked_files(repo))
    lane_tests, lane_deleted, unclaimed, removed_unclaimed = _lane_membership(
        runner, repo, lanes, file_set, changed - file_set, admitted or set()
    )
    if removed_unclaimed:
        return unmapped_reasons(removed_unclaimed)
    runner_lanes = [name for name in lane_tests if lane_tests[name] or lane_deleted[name]]
    if not runner_lanes and not unclaimed:
        return {}
    reasons: dict[str, list[str]] = {
        name: [f"deleted test: {path}" for path in lane_deleted[name]] for name in runner_lanes
    }
    env_patterns = (
        environment_patterns(runner.environment)
        if environment is _USE_RUNNER_ENVIRONMENT
        else environment
    )
    fired = sorted(path for path in changed if env_patterns is not None and matches_environment(path, env_patterns))
    if fired:
        if unclaimed:
            return unmapped_reasons(unclaimed)
        for name in runner_lanes:
            reasons[name].extend(f"rule {runner.name}-environment: {path}" for path in fired)
        return reasons
    present = sorted({test for name in runner_lanes for test in lane_tests[name]} | unclaimed)
    try:
        declarations = declared_edges(repo, file_set)
        graph = finalize_graph(present, runner.graph(repo, present, file_set, declarations), declarations)
    except DependencyDeclarationError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        reason = f"full-suite fallback: {label} {runner.graph_kind} unavailable: {failure(error)}"
        return {name: [reason] for name in (lanes if unclaimed else runner_lanes)}
    # WorkflowGraph already evaluated these downstream workflows, and lane_deleted already
    # attributed deleted test units to their owning lanes. A test or setup unit can still
    # read workflow YAML, so keep the complete change set for dependency edges.
    accounted_deleted = {path for paths in lane_deleted.values() for path in paths}
    unexplained_candidates = changed - (downstream_workflows or set()) - accounted_deleted
    if unknown := unexplained_inputs(unexplained_candidates, graph, file_set, runner.can_ignore):
        reason = f"full-suite fallback: undeclared non-import input: {unknown[0]}"
        return {name: [reason] for name in (lanes if unclaimed else runner_lanes)}
    setup_changed = any(deps & changed for deps in graph.setup.values()) if present else False
    if unmapped := {test for test in unclaimed if setup_changed or (graph.inputs[test] & changed)}:
        return unmapped_reasons(unmapped)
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
