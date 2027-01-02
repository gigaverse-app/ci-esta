"""Runner-neutral native selection: prove Git history, check declarations, and narrow tests."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

from selective_deps import DependencyDeclarationError

from ci_esta.git import Change, committed_changes, git, require_committed_tree, tracked_files
from ci_esta.testing.baseline_policy import validated_comparison
from ci_esta.testing.dependencies import declared_edges
from ci_esta.testing.native.models import SelectionPlan, SelectionScope
from ci_esta.testing.native.runner import (
    NativeRunner,
    environment_patterns,
    failure,
    finalize_graph,
    matches_environment,
    unexplained_inputs,
)
from ci_esta.workflow_graph import downstream_workflow_edit, is_workflow, load_workflow

TScope = TypeVar("TScope", bound=SelectionScope)


@dataclass(frozen=True)
class ProvenChanges:
    """Committed changes between a validated base commit and the clean checked-out HEAD."""

    base: str
    tested_sha: str
    changes: tuple[Change, ...]

    @property
    def paths(self) -> list[str]:
        return [change.path for change in self.changes]


def safe_path(value: str) -> bool:
    return (
        bool(value)
        and not value.startswith("/")
        and not any(char in value for char in "\\\n\r\0:")
        and not any(part in {".", ".."} for part in value.split("/"))
    )


def read_previous_failures(path: str) -> list[str]:
    """Read newline-delimited safe test paths from `path`; a missing file means no evidence."""
    if not path or not Path(path).is_file():
        return []
    return [
        line.strip()
        for line in Path(path).read_text(encoding="utf-8").splitlines()
        if line.strip() and safe_path(line.strip())
    ]


def resolve_timing_history(path: str | None, repo: Path) -> Path | None:
    """Resolve an optional timing-history path and reject paths inside `repo`."""
    if not path:
        return None
    resolved = Path(path).resolve()
    if resolved.is_relative_to(repo.resolve()):
        raise ValueError("Timing history must be outside the checkout")
    return resolved


def proven_changes(
    repo: Path,
    base: str,
    *,
    validated_head: str = "",
) -> ProvenChanges:
    """Prove a validated comparison from `base` to the clean checked-out `HEAD`."""
    head = git(repo, "rev-parse", "HEAD").strip()
    resolved_base = validated_comparison(repo, base, head, validated_head=validated_head).base
    require_committed_tree(repo)
    changes = tuple(committed_changes(repo, resolved_base, head))
    return ProvenChanges(base=resolved_base, tested_sha=head, changes=changes)


def _declared_plan(
    scope: SelectionScope,
    plan: SelectionPlan,
    changes: Sequence[Change],
    runner: NativeRunner,
) -> SelectionPlan:
    files = set(tracked_files(scope.cwd))
    declarations = declared_edges(scope.cwd, files)
    env_patterns = environment_patterns(runner.environment)
    for change in changes:
        if change.status not in {"A", "M"} or matches_environment(change.path, env_patterns):
            return plan.model_copy(
                update={"reason": f"Full suite for environment or removed input: {change.path}"}
            )
    tests = scope.test_files if scope.test_files is not None else runner.tests(scope.cwd, files)
    if not set(tests).issubset(files):
        raise ValueError("Test inventory is outside the tracked inputs")
    graph = finalize_graph(tests, runner.graph(scope.cwd, tests, files, declarations), declarations)
    changed = set(plan.changed_files)
    if any(deps & changed for deps in graph.setup.values()):
        return plan.model_copy(
            update={"reason": f"Full suite for a changed {runner.setup_label} dependency"}
        )
    for path in unexplained_inputs(changed, graph, files, runner.can_ignore):
        # Only otherwise-unexplained inputs need their workflow changes checked. Direct test
        # and setup reads still see the complete change set.
        if is_workflow(path) and downstream_workflow_edit(
            load_workflow(scope.cwd, plan.base, path), load_workflow(scope.cwd, plan.tested_sha, path)
        ):
            continue
        return plan.model_copy(
            update={"reason": f"Full suite for an undeclared non-import input: {path}"}
        )
    affected = {test for test in tests if graph.inputs[test] & changed} - set(scope.always_run_files)
    return plan.model_copy(
        update={
            "mode": "scoped" if affected else "none",
            "selected_files": sorted(affected | set(scope.always_run_files)),
            "reason": (
                f"{graph.source} against {plan.base}; {len(affected)} affected files"
                if affected
                else "No test reaches a changed file; always-run tests still execute"
            ),
        }
    )


def evaluate_selection(
    scope: TScope,
    evaluate: Callable[[TScope, SelectionPlan, Sequence[Change]], SelectionPlan],
) -> SelectionPlan:
    """Run a proven-change selector with uniform full-checkpoint and fallback handling."""
    plan = SelectionPlan(
        reason=scope.checkpoint_reason or "Full checkpoint requested",
        fallback="fallback" in (scope.checkpoint_reason or ""),
        validated_head=scope.validated_head or None,
    )
    try:
        plan = plan.model_copy(update={"tested_sha": git(scope.cwd, "rev-parse", "HEAD").strip()})
        if scope.full:
            return plan
        proven = proven_changes(scope.cwd, scope.base, validated_head=scope.validated_head)
        plan = plan.model_copy(
            update={"base": proven.base, "tested_sha": proven.tested_sha, "changed_files": proven.paths}
        )
        return evaluate(scope, plan, proven.changes)
    except DependencyDeclarationError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        # Invariant: any fallback always resets to full mode with no narrowed selection.
        return SelectionPlan(
            mode="full",
            base=plan.base,
            tested_sha=plan.tested_sha,
            changed_files=list(plan.changed_files),
            validated_head=plan.validated_head,
            selected_files=None,
            fallback=True,
            reason=f"Selection unavailable; run the full suite: {failure(error)}",
        )


def select_affected(scope: SelectionScope, runner: NativeRunner) -> SelectionPlan:
    """Admit `runner`'s native selection only when Git and repository declarations prove its scope."""
    return evaluate_selection(scope, lambda current, plan, changes: _declared_plan(current, plan, changes, runner))


def read_selection_plan(
    path: Path,
    scope: TScope,
    planner: Callable[[TScope], SelectionPlan],
) -> SelectionPlan:
    """Re-verify a saved selection plan against the checked-out revision and current policy."""
    try:
        saved = SelectionPlan.model_validate_json(path.read_text(encoding="utf-8"))
        actual = planner(
            scope.model_copy(
                update={
                    "base": saved.base,
                    "validated_head": saved.validated_head or "",
                    "full": scope.full or saved.mode == "full",
                }
            )
        )
        if actual.tested_sha != saved.tested_sha or actual.mode != saved.mode:
            raise ValueError("Plan does not match the checked-out revision and current policy")
        return actual
    except (OSError, ValueError, json.JSONDecodeError) as error:
        return planner(scope.model_copy(update={"full": True})).model_copy(
            update={
                "fallback": True,
                "reason": f"Missing or invalid execution plan; run the full suite: {failure(error)}",
            }
        )


def admit_failed_tests(
    plan: SelectionPlan,
    inventory: Collection[str],
    previous_failures: Sequence[str],
) -> tuple[SelectionPlan, list[str]]:
    """Admit previously failing test units into `plan` so they run first even when unaffected.

    Returns `(updated_plan, admitted_failures)` where `admitted_failures` preserves input order,
    deduplicates entries, and drops units no longer in `inventory`.
    """
    known = set(inventory)
    admitted = [unit for unit in dict.fromkeys(previous_failures) if unit in known]
    if not admitted or plan.mode == "full":
        return plan, admitted
    updates: dict[str, object] = {
        "reason": f"{plan.reason}; {len(admitted)} previously failing files run first",
    }
    if plan.selected_files is not None:
        updates["selected_files"] = sorted(set(plan.selected_files) | set(admitted))
    if plan.mode == "none":
        updates["mode"] = "scoped"
    return plan.model_copy(update=updates), admitted
