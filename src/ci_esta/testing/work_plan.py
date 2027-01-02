"""Plan complete lanes from the language selector and CI-esta's workflow graph.

pytest-selective decides which Python tests a change affects. The workflow graph decides which
lanes a change to CI reaches: a changed job selects the lanes its conditions read, a changed file
selects the lanes of the jobs that execute it, and the planner job reaches every lane. With the
built-in input policy, nothing under `.github/` is a global input any more: a pull-request template
or an unused helper selects nothing. Explicit `global_inputs` in the lane file are kept exactly.

The output is pytest-selective's `LanePlan`, so lane conditions, the validation gate and the
CI-esta report read it unchanged.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from pathlib import Path

from pytest_selective.checkpoint import full_checkpoint_reason
from pytest_selective.ci import LaneConfig, LanePlan, plan
from pytest_selective.impact_graph import DependencyDeclarationError
from pytest_selective.input_policy import DEFAULT_GLOBAL_INPUTS

from ci_esta.git import git
from ci_esta.package_inputs import PackageInputsUnavailable, PackageKind, changed_package_inputs
from ci_esta.testing.baseline_policy import BaselineKind, comparison
from ci_esta.testing.bun.graph import bun_lane_reasons
from ci_esta.testing.cargo.lanes import CargoPlanCache, cargo_check_lanes, cargo_lane_reasons
from ci_esta.testing.cargo.packages import WorkPlan
from ci_esta.testing.lane_inference import (
    LaneRunner,
    cargo_commands,
    lanes_for_runner,
    resolve,
)
from ci_esta.testing.lane_report import render
from ci_esta.testing.lane_rules import (
    BUN_ENVIRONMENT,
    CARGO_ENVIRONMENT,
    PYTHON_ENVIRONMENT,
    Rule,
    by_name,
    effective,
)
from ci_esta.workflow_graph import ALL, WorkflowGraph, changed_job_lanes, downstream_workflow_edit


def admit_previous_failures(result: LanePlan, config: LaneConfig, failures: list[str]) -> LanePlan:
    """Select every lane that owns a previously failing test file, naming the file as the reason."""
    lanes, evidence = dict(result.lanes), {name: list(values) for name, values in result.lane_reasons.items()}
    for name, lane in config.lanes.items():
        owned = [file for file in failures if lane.contains_test(file)]
        if owned and not lanes.get(name):
            lanes[name] = True
            evidence[name] = [f"previous failure: {file}" for file in owned]
    return result.model_copy(update={"lanes": lanes, "lane_reasons": evidence})


def _environment_when(rules: list[Rule], name: str, select_target: str) -> list[str] | None:
    rule = by_name(rules, name)
    return rule.when if rule is not None and rule.select == [select_target] else None


def plan_work(
    repo: Path,
    config: LaneConfig,
    base: str,
    head: str,
    *,
    full: bool = False,
    bun: str = "bun",
    rules: list[Rule] | None = None,
    previous_failures: list[str] | None = None,
    runner_roots: Mapping[str, Mapping[LaneRunner, list[str]]] | None = None,
) -> WorkPlan:
    """pytest-selective's lane plan, with CI changes routed through the workflow graph.

    `rules` are the rules in force (`ci-esta lanes` lists them); None keeps the built-in defaults.
    `previous_failures` are test files that failed in the previous run: their lanes run even when this
    change reaches none of them, so a fix elsewhere still has to prove them.
    `runner_roots` narrows each lane's test roots per runner; None keeps every lane unscoped.
    """
    rules = effective([], []) if rules is None else rules
    python = by_name(rules, PYTHON_ENVIRONMENT)
    if python is None or python.origin != "built-in":
        # A replaced or disabled Python environment rule decides what is global, for the graph too.
        patterns = python.when if python is not None and python.select == ["all"] else []
        graph = config.graph.model_copy(update={"global_inputs": patterns})
        config = config.model_copy(update={"graph": graph, "global_inputs": patterns})
    bun_environment = _environment_when(rules, BUN_ENVIRONMENT, "bun")
    cargo_environment = _environment_when(rules, CARGO_ENVIRONMENT, "cargo")
    built_in_pairs = {(PYTHON_ENVIRONMENT, ("all",)), (BUN_ENVIRONMENT, ("bun",)), (CARGO_ENVIRONMENT, ("cargo",))}
    generic = [rule for rule in rules if (rule.name, tuple(rule.select)) not in built_in_pairs]
    if config.global_inputs is None:
        # The selector's built-in policy treats non-Markdown .github/ files as global inputs because
        # it cannot see workflows. The workflow graph can, so keep only the environment defaults.
        config = config.model_copy(update={"global_inputs": list(DEFAULT_GLOBAL_INPUTS)})
    python_lanes = lanes_for_runner(config.lanes, runner_roots, LaneRunner.PYTHON)
    python_config = config.model_copy(update={"lanes": python_lanes}) if runner_roots else config
    cache = CargoPlanCache(repo)
    check_lanes = lanes_for_runner(config.lanes, runner_roots, LaneRunner.CARGO_CHECK)
    check_manifests: dict[str, set[str]] = {}
    downstream: set[str] = set()

    def finish(result: LanePlan) -> WorkPlan:
        # Only a lane admitted solely by compile units may narrow its Cargo command.
        result = admit_previous_failures(result, config, previous_failures or [])
        return cargo_check_lanes(cache, result, check_lanes, check_manifests, cargo_environment, downstream)

    result = plan(repo, python_config, base, head, full=full)
    complete = full or not result.changed or result.reason.startswith("full-suite fallback")
    # A rooted override can inherit a check command even on a full checkpoint.
    unscoped = {name for name, lane in config.lanes.items() if lane.roots and name not in (runner_roots or {})}
    if complete and not unscoped:
        return finish(result)
    try:
        after = WorkflowGraph.for_revision(repo, head)
        unknown: set[str] = set()
        commands = cargo_commands(after, unknown=unknown)
        check_manifests = commands[LaneRunner.CARGO_CHECK]
        check_lanes.update({name: config.lanes[name] for name in unscoped & check_manifests.keys()})
        if complete:
            return finish(result)
        before = WorkflowGraph.for_revision(repo, base)
        reasons = changed_job_lanes(before, after, set(result.changed))
        if uncertain := unknown & set(check_lanes):
            reasons["full-suite fallback: unknown Cargo command"] = uncertain
        for reason, lanes in python_entry_lanes(repo, config, base, head, (before, after), set(result.changed)).items():
            reasons.setdefault(reason, set()).update(lanes)
    except DependencyDeclarationError:
        # An authoring error to fix, as pytest-selective treats it, never a silent full run.
        raise
    except Exception as error:  # noqa: BLE001 - an unreadable workflow must run work, never skip it
        reason = f"full-suite fallback: workflow graph unavailable: {error}"
        return finish(result.model_copy(
            update={"lanes": dict.fromkeys(config.lanes, True), "reason": reason,
                    "lane_reasons": {name: [reason] for name in config.lanes}}
        ))
    # Bun and Cargo tests reach lanes through their native dependency graphs, built from the checked-out head.
    selected_files = set(result.selected)
    admitted = {name for name, selected in result.lanes.items() if selected}
    downstream = {
        path for path in result.changed
        if downstream_workflow_edit(before.documents.get(path, {}), after.documents.get(path, {}))
    }
    bun_lanes = lanes_for_runner(config.lanes, runner_roots, LaneRunner.BUN)
    cargo_lanes = lanes_for_runner(config.lanes, runner_roots, LaneRunner.CARGO)
    explicit_cargo_lanes = {
        name for name, by_runner in (runner_roots or {}).items() if LaneRunner.CARGO in by_runner
    }
    test_commands = commands[LaneRunner.CARGO]
    # A check-only override cannot prove the runtime inputs of a test command or alias.
    if misplaced := (test_commands.keys() & check_lanes.keys()) - cargo_lanes.keys():
        reasons["full-suite fallback: Cargo test command in a check-only lane"] = misplaced
    cargo_claimants = (explicit_cargo_lanes | set(test_commands)) & set(cargo_lanes)
    cargo_manifests = {name: paths for name, paths in test_commands.items() if name in cargo_lanes and paths}
    bun_reasons = bun_lane_reasons(
        repo, bun_lanes, set(result.changed), bun, bun_environment,
        admitted=admitted, selected_files=selected_files, downstream_workflows=downstream,
    )
    cargo_reasons = cargo_lane_reasons(
        repo, cargo_lanes, set(result.changed), cargo_environment,
        admitted=admitted, selected_files=selected_files, downstream_workflows=downstream,
        claimants=cargo_claimants, command_manifests=cargo_manifests, cache=cache if check_lanes else None,
    )
    # A job that builds a package runs when that ecosystem's package inputs change, as the build tools list them.
    package_lanes = after.package_lanes()
    node_dirs = after.node_package_directories()
    for kind in PackageKind:
        kind_lanes = after.package_lanes(kind)
        if kind_lanes - admitted:
            try:
                found = changed_package_inputs(
                    repo,
                    after.files,
                    set(result.changed),
                    kinds={kind},
                    node_directories=node_dirs if kind is PackageKind.NODE else None,
                )
            except (PackageInputsUnavailable, ValueError, OSError) as error:
                found = [f"full-suite fallback: package inputs unavailable: {error}"]
            for reason in found:
                reasons.setdefault(reason, set()).update(kind_lanes)
    for rule in generic:
        for path in rule.fired_by(set(result.changed)):
            reasons[f"rule {rule.name}: {path}" + (f" ({rule.reason})" if rule.reason else "")] = targets(
                rule, after, package_lanes, set(bun_reasons), set(cargo_reasons) | set(check_lanes)
            )
    lanes = dict(result.lanes)
    evidence = {
        name: [
            value.replace("global input: ", f"rule {PYTHON_ENVIRONMENT}: ", 1) if python is not None else value
            for value in values
        ]
        for name, values in result.lane_reasons.items()
    }
    for name in config.lanes:
        added = [reason for reason, selected in reasons.items() if ALL in selected or name in selected]
        added += bun_reasons.get(name, []) + cargo_reasons.get(name, [])
        if added:
            if not lanes[name]:
                evidence[name] = []
            lanes[name] = True
            evidence[name].extend(added)
    reason = result.reason
    if len(selected_files) != len(result.selected) and reason.startswith("dependency closure:"):
        reason = f"dependency closure: {len(selected_files)} test files"
    return finish(result.model_copy(
        update={"lanes": lanes, "lane_reasons": evidence, "selected": sorted(selected_files), "reason": reason}
    ))


def python_entry_lanes(
    repo: Path, config: LaneConfig, base: str, head: str, graphs: tuple[WorkflowGraph, ...], changed: set[str]
) -> dict[str, set[str]]:
    """Lanes of the jobs whose Python entry points import a changed file, through pytest-selective's graph.

    A job that runs `python -m pkg.tool`, a console script or `python scripts/x.py` depends on what that
    module imports, not on the whole package: a change outside the import closure leaves the job alone.
    """
    from pytest_selective.ast_imports import normalized_name
    from pytest_selective.impact_graph import GraphCache, ModuleIndex, reachable, reverse_edges, seed_nodes, union_edges
    from pytest_selective.impact_models import contents_node

    jobs = [
        (f"{path}#{name}", job)
        for graph in graphs
        for (path, name), job in graph.jobs.items()
        if job.lanes and ALL not in job.lanes and (job.modules or any(item.endswith(".py") for item in job.inputs))
    ]
    if not jobs or not changed:
        return {}
    cache = GraphCache(repo / ".test-impact/cache.sqlite3")
    try:
        snapshots = [cache.snapshot(repo, revision, config.graph) for revision in (base, head)]
    finally:
        cache.close()
    edges = union_edges(*snapshots)
    impacted = reachable(reverse_edges(edges), seed_nodes(sorted(changed)))
    index = ModuleIndex(
        {path for snapshot in snapshots for path in snapshot.files if path.endswith(".py")},
        config.graph.module_roots,
        [],
    )
    reasons: dict[str, set[str]] = {}
    for label, job in jobs:
        # A name counts only when it is a module of this repository, not a prefix of one or an attribute path.
        modules = {
            path
            for module in job.modules
            for name in (module, f"{module}.__main__")
            if normalized_name(name) in index.modules
            for path in index.resolve(name)
        }
        # A changed file the job names is a workflow input already; a module it runs by name is not, so a
        # change to that module selects the job here, as does anything the module imports.
        named = {path for path in job.inputs if path.endswith(".py")}
        for entry in sorted(modules & set(changed)):
            reasons.setdefault(f"workflow input: {entry} (run by {label})", set()).update(job.lanes)
        entries = (modules | named) - changed
        for entry in sorted(entries & impacted):
            closure = reachable(edges, {entry})
            via = sorted(path for path in changed if path in closure or contents_node(path) in closure)
            if via:
                reasons.setdefault(f"workflow input: {via[0]} reaches {entry} (run by {label})", set()).update(
                    job.lanes
                )
                break
    return reasons


def targets(
    rule: Rule,
    graph: WorkflowGraph,
    package_lanes: set[str],
    bun_lanes: set[str],
    cargo_lanes: set[str] = frozenset(),
) -> set[str]:
    """The lanes a rule selects."""
    selected: set[str] = set()
    for value in rule.select:
        if value == "all":
            selected.add(ALL)
        elif value == "package":
            selected |= package_lanes
        elif value == "bun":
            selected |= bun_lanes
        elif value == "cargo":
            selected |= cargo_lanes
        elif value.startswith("lane:"):
            selected.add(value.removeprefix("lane:"))
        else:
            workflow, _, job = value.removeprefix("job:").partition("#")
            if (workflow, job) not in graph.jobs:
                raise ValueError(f"rule {rule.name}: {workflow} has no job {job!r}")
            selected |= graph.jobs[(workflow, job)].lanes
    return selected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="lane file; omitted, lanes are inferred from the workflows")
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--base", required=True, help="base commit; empty or all zeros runs every lane")
    parser.add_argument("--head", default="HEAD")
    # A pull request's head: when `--head` is GitHub's merge of it, plan against the merge's actual base.
    parser.add_argument("--pr-head", default="")
    parser.add_argument(
        "--full", nargs="?", const="true", default="false", type=full_checkpoint_reason, metavar="auto|true|false"
    )
    outputs = parser.add_mutually_exclusive_group()
    outputs.add_argument("--github-output", type=Path, help="write each lane and the lanes JSON")
    outputs.add_argument("--action-output", type=Path, help="write the public plan-work action outputs")
    parser.add_argument("--bun", default="bun", help="Bun executable, for repositories with Bun tests")
    parser.add_argument("--summary", type=Path, help="append a readable table of the plan (step summary)")
    parser.add_argument("--previous-failures", type=Path,
                        help="newline-delimited test files that failed last time; their lanes always run")
    args = parser.parse_args(argv)
    failures = ([line.strip() for line in args.previous_failures.read_text(encoding="utf-8").splitlines()
                 if line.strip()] if args.previous_failures and args.previous_failures.is_file() else [])
    baseline = comparison(
        args.repo,
        args.base,
        args.head,
        BaselineKind.CHECKOUT_MERGE if args.pr_head else BaselineKind.EXACT,
        pr_head=args.pr_head,
    )
    if baseline.full:
        args.full, args.base = f"full run: {baseline.reason}", args.head
    else:
        args.base = baseline.base
    try:
        resolved = resolve(args.repo, args.base, args.head, args.config)
        config = resolved.config
        result = plan_work(
            args.repo, config, args.base, args.head, full=args.full is not None, bun=args.bun, rules=resolved.rules,
            previous_failures=failures, runner_roots=resolved.runner_roots,
        )
        if args.full is not None:
            result.reason = args.full
    except (ValueError, OSError, DependencyDeclarationError) as error:
        print(f"Invalid lane configuration/dependency: {error}", file=sys.stderr)
        return 2
    print(result.model_dump_json(indent=2))
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as summary:
            summary.write("### Lane selection\n\n" + render(resolved, result) + "\n")
    output_path = args.action_output or args.github_output
    if output_path:
        with output_path.open("a", encoding="utf-8") as output:
            if args.action_output:
                # A lane can itself be named selection-base. Only the lanes JSON contains user keys here.
                selection_base = ""
                if args.full is None and not result.reason.startswith("full-suite fallback"):
                    selection_base = git(
                        args.repo, "rev-parse", "--verify", "--end-of-options", f"{args.base}^{{commit}}"
                    ).strip()
                output.write(f"selection-base={selection_base}\n")
            else:
                for name, enabled in result.lanes.items():
                    output.write(f"{name}={str(enabled).lower()}\n")
            output.write(f"lanes={json.dumps(result.lanes)}\n")
            if args.action_output or result.cargo_packages:
                output.write(f"cargo-packages={json.dumps(result.cargo_packages)}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
