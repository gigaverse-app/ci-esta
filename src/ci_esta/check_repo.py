"""Unified local pre-push and CI static contract gate (`ci-esta check-repo`).

Validates every static CI-esta workflow contract across a repository in one fast pass
by composing the canonical owners rather than reimplementing checks:
1. ``ci_esta.testing.workflow_policy`` — base-branch-filtered PR triggers, cancel-immune
   ``always()`` jobs, implicit ``success()`` jobs behind skipped ancestors, and
   ``actions/release-scope`` wiring defects.
2. ``ci_esta.adoption.inspect()`` — concrete broken wiring findings (permissions,
   sticky concurrency, indirect gates, missing receipts/ownership markers, path-list
   gaps, release refresh races, duplicate push+PR triggers, ``type=gha`` Docker cache
   in shell ``run:`` steps), plus stale reviews, missing cancel rules, and
   ``reuse-after-merge`` cache starvation when ``strict=True``.
3. ``ci_esta.testing.workflow_adoption.check()`` — auto-discovered workflows using
   ``validation-gate`` without ``required:`` mode (skipped gracefully when the optional
   ``selection`` extra is not installed).
4. ``actions/resolve-lane-evidence/per_lane_inputs.py`` — strict schema and lane-plan
   soundness validation for every literal ``lanes-config:`` file referenced by
   ``resolve-lane-evidence`` so ``roots`` / ``extends`` / ``rules`` footguns fail locally.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from enum import StrEnum
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field
from selective_deps import DependencyDeclarationError

from ci_esta.adoption import REVIEWED_FILE
from ci_esta.adoption import inspect as inspect_adoption
from ci_esta.extras import SELECTION_INSTALL, SELECTION_MODULES
from ci_esta.resources import load_per_lane_inputs
from ci_esta.testing.workflow_policy import (
    find_base_branch_filtered_triggers,
    find_cancel_immune_jobs,
    find_implicit_success_on_skipped_ancestors,
    find_release_scope_wiring_issues,
    iter_workflow_files,
)
from ci_esta.workflow_contracts import (
    is_ci_esta_action,
    iter_resolve_lane_evidence_steps,
    load_repo_lanes_config,
    normalize_uses_target,
    parse_static_input_paths,
    parse_static_json_map,
    resolve_static_input_text,
)
from ci_esta.yaml_io import safe_load_yaml

PROG = "ci-esta check-repo"

#: Broken wiring adoption suggestion IDs that always fail `check-repo`.
BLOCKING_ADOPTION_IDS: frozenset[str] = frozenset(
    {
        "resolve-lane-evidence-permissions",
        "reuse-after-merge-permissions",
        "sticky-permissions",
        "sticky-concurrency",
        "gate-indirect",
        "reuse-receipt",
        "per-lane-receipt-mismatch",
        "planner-job-mismatch",
        "reuse-no-lanes",
        "reuse-ownership-marker",
        "path-list-gap",
        "release-refresh-timing",
        "push-and-pull-request",
        "gha-cache-in-shell",
    }
)

#: Additional adoption suggestion IDs enforced when ``strict=True``.
STRICT_ADOPTION_IDS: frozenset[str] = frozenset(
    {
        "no-cancel-rule",
        "reuse-after-merge-starves-cache",
    }
)

_EXTERNAL_LANE_PLANNERS = frozenset({"gigaverse-app/pytest-selective/actions/plan-lanes"})


class CheckSource(StrEnum):
    WORKFLOW_POLICY = "workflow_policy"
    ADOPTION = "adoption"
    WORKFLOW_ADOPTION = "workflow_adoption"
    LANES_CONFIG = "lanes_config"


class CheckStatus(StrEnum):
    PASS = "pass"
    FAIL = "fail"


class RepoCheckFindingV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    source: CheckSource
    message: str
    evidence: list[str] = Field(default_factory=list)
    key: str | None = None
    guide: str | None = None


class RepoCheckReportV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["ci-esta/check-repo/v1"] = "ci-esta/check-repo/v1"
    status: CheckStatus
    strict: bool = False
    root: str
    inspected_workflows: int
    checked_gates: list[str] = Field(default_factory=list)
    checked_lanes_configs: list[str] = Field(default_factory=list)
    failures: list[RepoCheckFindingV1] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status is CheckStatus.PASS


def _is_ignored(finding_id: str, ignored: set[str], *, key: str | None = None) -> bool:
    return finding_id in ignored or (key is not None and (key in ignored or f"{finding_id}:{key}" in ignored))


def _is_validation_gate_step(step: dict[object, object]) -> bool:
    uses = step.get("uses")
    return is_ci_esta_action(uses, "validation-gate") or (
        isinstance(uses, str) and "/validation-gate" in uses
    )


def _is_lane_planner_step(step: dict[object, object]) -> bool:
    uses = step.get("uses")
    if is_ci_esta_action(uses, "plan-work"):
        return True
    target = normalize_uses_target(uses)
    if target in _EXTERNAL_LANE_PLANNERS:
        return True
    return isinstance(uses, str) and "/plan-lanes" in uses


def _load_parsed_workflows(
    root: Path, workflow_files: list[Path]
) -> tuple[list[tuple[Path, str, dict[object, object]]], list[RepoCheckFindingV1]]:
    parsed: list[tuple[Path, str, dict[object, object]]] = []
    errors: list[RepoCheckFindingV1] = []
    for path in workflow_files:
        rel = path.relative_to(root).as_posix()
        try:
            document = safe_load_yaml(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as error:
            errors.append(
                RepoCheckFindingV1(
                    id="workflow-yaml-error",
                    source=CheckSource.WORKFLOW_POLICY,
                    evidence=[rel],
                    key=path.name,
                    message=f"{rel}: could not parse workflow YAML: {error}",
                )
            )
            continue
        if isinstance(document, dict):
            parsed.append((path, rel, document))
    return parsed, errors


def _check_workflow_policy(workflow_dir: Path, ignored: set[str]) -> list[RepoCheckFindingV1]:
    findings: list[RepoCheckFindingV1] = []
    for trigger in find_base_branch_filtered_triggers(workflow_dir):
        if _is_ignored("base-branch-filtered-trigger", ignored, key=trigger.key):
            continue
        rel = f".github/workflows/{trigger.workflow}"
        findings.append(
            RepoCheckFindingV1(
                id="base-branch-filtered-trigger",
                source=CheckSource.WORKFLOW_POLICY,
                evidence=[rel],
                key=trigger.key,
                message=(
                    f"{rel}: `{trigger.event}` filters on PR base branch "
                    f"(`{trigger.filter_key}: {list(trigger.patterns)}`), skipping stacked PRs. "
                    f"Remove `{trigger.filter_key}` from `{trigger.event}`."
                ),
            )
        )

    for immune in find_cancel_immune_jobs(workflow_dir):
        if _is_ignored("cancel-immune-job", ignored, key=immune.key):
            continue
        rel = f".github/workflows/{immune.workflow}"
        findings.append(
            RepoCheckFindingV1(
                id="cancel-immune-job",
                source=CheckSource.WORKFLOW_POLICY,
                evidence=[rel],
                key=immune.key,
                message=(
                    f"{rel}: job '{immune.job_id}' uses `if: {immune.condition}` in a cancellable workflow, "
                    "ignoring `cancel-in-progress`. Replace `always()` with `!cancelled()`."
                ),
            )
        )

    for implicit in find_implicit_success_on_skipped_ancestors(workflow_dir):
        if _is_ignored("implicit-success-job", ignored, key=implicit.key):
            continue
        rel = f".github/workflows/{implicit.workflow}"
        ancestors = ", ".join(implicit.skipped_ancestors)
        findings.append(
            RepoCheckFindingV1(
                id="implicit-success-job",
                source=CheckSource.WORKFLOW_POLICY,
                evidence=[rel],
                key=implicit.key,
                message=(
                    f"{rel}: job '{implicit.job_id}' relies on implicit `success()` behind skipped ancestor(s) "
                    f"{ancestors}. Guard with `!cancelled()` and explicit direct-need checks."
                ),
            )
        )

    for issue in find_release_scope_wiring_issues(workflow_dir):
        if _is_ignored("release-scope-wiring", ignored, key=issue.key):
            continue
        rel = f".github/workflows/{issue.workflow}"
        findings.append(
            RepoCheckFindingV1(
                id="release-scope-wiring",
                source=CheckSource.WORKFLOW_POLICY,
                evidence=[rel],
                key=issue.key,
                message=f"{rel}: job '{issue.job_id}' ({issue.code.value}): {issue.detail}",
            )
        )

    return findings


def _check_adoption(
    root: Path,
    *,
    strict: bool,
    ignored: set[str],
) -> tuple[list[RepoCheckFindingV1], list[str]]:
    # Inspect without `ignore` so `_apply_reviews` computes true stale reviews even when an ID is ignored.
    report = inspect_adoption(root)
    active_ids = BLOCKING_ADOPTION_IDS | (STRICT_ADOPTION_IDS if strict else frozenset())
    findings: list[RepoCheckFindingV1] = []
    notes: list[str] = []

    for item in report.suggestions:
        if item.id not in active_ids:
            continue
        if _is_ignored(item.id, ignored):
            continue
        findings.append(
            RepoCheckFindingV1(
                id=item.id,
                source=CheckSource.ADOPTION,
                evidence=list(item.evidence),
                message=item.advice,
                guide=item.guide,
            )
        )

    if report.stale_reviews:
        if strict:
            for entry in report.stale_reviews:
                key = f"{entry.suggestion}:{entry.evidence}"
                if _is_ignored("stale-review", ignored, key=key):
                    continue
                match_part = f" matching {entry.match!r}" if entry.match else ""
                findings.append(
                    RepoCheckFindingV1(
                        id="stale-review",
                        source=CheckSource.ADOPTION,
                        evidence=[REVIEWED_FILE, entry.evidence],
                        key=key,
                        message=(
                            f"{REVIEWED_FILE}: stale review entry for `{entry.suggestion}` on "
                            f"`{entry.evidence}`{match_part}; the finding is gone, so delete the entry."
                        ),
                    )
                )
        else:
            notes.append(
                f"{REVIEWED_FILE} has {len(report.stale_reviews)} stale entry/entries; "
                "re-run with --strict to enforce removal."
            )

    return findings, notes


def _discover_planner_lanes_config(
    root: Path,
    jobs: dict[object, object],
    planner_id: str,
) -> tuple[Path | None, str | None]:
    """Return ``(resolved_lanes_path, error_message)`` for a workflow's lane planner step."""
    ordered_jobs: list[dict[object, object]] = []
    preferred = jobs.get(planner_id)
    if isinstance(preferred, dict):
        ordered_jobs.append(preferred)
    for job_id, job in jobs.items():
        if job_id != planner_id and isinstance(job, dict):
            ordered_jobs.append(job)

    for job in ordered_jobs:
        steps = job.get("steps")
        if not isinstance(steps, list):
            continue
        for step in steps:
            if not isinstance(step, dict) or not _is_lane_planner_step(step):
                continue
            inputs = step.get("with")
            if not isinstance(inputs, dict):
                continue
            raw_config = inputs.get("config")
            if not isinstance(raw_config, str):
                continue
            config_text = raw_config.strip()
            if not config_text or "${{" in config_text:
                continue
            candidate = (root / config_text).resolve()
            if not candidate.is_relative_to(root) or not candidate.is_file():
                return None, f"planner config {config_text!r} does not exist inside repository root"
            return candidate, None
    return None, None


def _check_workflow_adoption(
    root: Path,
    parsed_workflows: list[tuple[Path, str, dict[object, object]]],
    ignored: set[str],
) -> tuple[list[RepoCheckFindingV1], list[str], list[str]]:
    findings: list[RepoCheckFindingV1] = []
    notes: list[str] = []
    checked_gates: list[str] = []

    if "workflow-adoption" in ignored:
        return findings, notes, checked_gates

    discovered: list[tuple[Path, str, dict[object, object], str, str]] = []
    for path, rel, document in parsed_workflows:
        raw_jobs = document.get("jobs")
        if not isinstance(raw_jobs, dict):
            continue
        for raw_job_id, job in raw_jobs.items():
            if not isinstance(job, dict):
                continue
            steps = job.get("steps")
            if not isinstance(steps, list):
                continue
            gate_steps = [step for step in steps if isinstance(step, dict) and _is_validation_gate_step(step)]
            if not gate_steps:
                continue
            gate_name = str(job.get("name") or raw_job_id)
            inputs = gate_steps[0].get("with")
            inputs_map = inputs if isinstance(inputs, dict) else {}
            if len(gate_steps) == 1 and inputs_map.get("required"):
                notes.append(
                    f"{rel}: skipped workflow-adoption check for gate '{gate_name}' "
                    "(uses explicit `required:` map mode)."
                )
                continue
            planner_id = str(inputs_map.get("planner") or "select-tests")
            discovered.append((path, rel, raw_jobs, gate_name, planner_id))

    if not discovered:
        return findings, notes, checked_gates

    try:
        from ci_esta.testing.workflow_adoption import check as check_workflow
    except ModuleNotFoundError as error:
        if (error.name or "").split(".", 1)[0] in SELECTION_MODULES:
            notes.append(
                f"Skipped workflow-adoption gate checks ({len(discovered)} gate(s)) because optional "
                f"`selection` extra ({error.name}) is not installed. Install with: {SELECTION_INSTALL}"
            )
            return findings, notes, checked_gates
        raise

    for path, rel, raw_jobs, gate_name, planner_id in discovered:
        key = f"{path.name}:{gate_name}"
        if _is_ignored("workflow-adoption", ignored, key=key):
            continue
        lanes_path, config_error = _discover_planner_lanes_config(root, raw_jobs, planner_id)
        if config_error is not None:
            findings.append(
                RepoCheckFindingV1(
                    id="workflow-adoption",
                    source=CheckSource.WORKFLOW_ADOPTION,
                    evidence=[rel],
                    key=key,
                    message=f"{rel} (gate '{gate_name}'): {config_error}",
                )
            )
            continue
        try:
            check_workflow(path, lanes_path, repo=root, gate_name=gate_name)
        except (ValueError, KeyError, DependencyDeclarationError) as error:
            findings.append(
                RepoCheckFindingV1(
                    id="workflow-adoption",
                    source=CheckSource.WORKFLOW_ADOPTION,
                    evidence=[rel],
                    key=key,
                    message=f"{rel} (gate '{gate_name}'): {error}",
                )
            )
        except subprocess.CalledProcessError:
            notes.append(
                f"{rel}: skipped inferred-lane gate check for '{gate_name}' "
                "(lane inference requires a Git checkout with HEAD)."
            )
        else:
            checked_gates.append(f"{rel}:{gate_name}")

    return findings, notes, checked_gates


def _check_lanes_configs(
    root: Path,
    parsed_workflows: list[tuple[Path, str, dict[object, object]]],
    ignored: set[str],
) -> tuple[list[RepoCheckFindingV1], list[str]]:
    findings: list[RepoCheckFindingV1] = []
    checked_configs: list[str] = []

    if "lanes-config-invalid" in ignored:
        return findings, checked_configs

    references: list[
        tuple[str, str, dict[object, object], dict[str, object], str | None, bool, str | None, bool]
    ] = []
    for _path, rel, document in parsed_workflows:
        for job_id, _job, step, env_map in iter_resolve_lane_evidence_steps(document, include_disabled=True):
            inputs = step.get("with")
            if not isinstance(inputs, dict):
                continue
            config_text, config_dynamic = resolve_static_input_text(inputs.get("lanes-config"), env_map)
            override_text, override_dynamic = resolve_static_input_text(inputs.get("lane-input-paths"), env_map)
            if (config_text is None or config_dynamic) and (override_text is None or override_dynamic):
                continue
            references.append(
                (rel, job_id, inputs, env_map, config_text, config_dynamic, override_text, override_dynamic)
            )

    if not references:
        return findings, checked_configs

    per_lane = load_per_lane_inputs()
    seen_configs: set[str] = set()

    for rel, job_id, inputs, env_map, config_text, config_dynamic, override_text, overrides_dynamic in references:
        parsed_config = None
        normalized_path: str | None = None
        evidence_files = [rel]

        if config_text is not None and not config_dynamic:
            normalized_path, parsed_config, error_kind, error_message = load_repo_lanes_config(root, config_text)
            if error_kind == "invalid_path":
                key = f"{rel}:{job_id}:{config_text}"
                if not _is_ignored("lanes-config-invalid", ignored, key=key):
                    findings.append(
                        RepoCheckFindingV1(
                            id="lanes-config-invalid",
                            source=CheckSource.LANES_CONFIG,
                            evidence=[rel],
                            key=key,
                            message=f"{rel}: job '{job_id}' has invalid lanes-config {config_text!r}: {error_message}",
                        )
                    )
                continue

            assert normalized_path is not None
            seen_configs.add(normalized_path)
            evidence_files = [rel, normalized_path]
            if error_kind == "file":
                key = f"{rel}:{job_id}:{normalized_path}"
                if not _is_ignored("lanes-config-invalid", ignored, key=key):
                    findings.append(
                        RepoCheckFindingV1(
                            id="lanes-config-invalid",
                            source=CheckSource.LANES_CONFIG,
                            evidence=evidence_files,
                            key=key,
                            message=f"{rel}: job '{job_id}' references lanes-config '{normalized_path}', which {error_message}.",
                        )
                    )
                continue

            if error_kind == "schema":
                key = f"{normalized_path}:schema"
                if not _is_ignored("lanes-config-invalid", ignored, key=key):
                    findings.append(
                        RepoCheckFindingV1(
                            id="lanes-config-invalid",
                            source=CheckSource.LANES_CONFIG,
                            evidence=evidence_files,
                            key=key,
                            message=f"{rel}: job '{job_id}' lanes-config '{normalized_path}': {error_message}",
                        )
                    )
                continue

        # Validate optional literal `lane-input-paths` overrides alongside or instead of `lanes-config`.
        overrides: dict[str, tuple[str, ...]] | None = None
        if override_text is not None and not overrides_dynamic:
            try:
                parsed_overrides = per_lane.parse_lane_input_paths(override_text)
                overrides = parsed_overrides if parsed_overrides else None
            except ValueError as error:
                key = f"{rel}:{job_id}:lane-input-paths"
                if not _is_ignored("lanes-config-invalid", ignored, key=key):
                    findings.append(
                        RepoCheckFindingV1(
                            id="lanes-config-invalid",
                            source=CheckSource.LANES_CONFIG,
                            evidence=evidence_files,
                            key=key,
                            message=f"{rel}: job '{job_id}' lane-input-paths: {error}",
                        )
                    )
                continue

        if parsed_config is None and overrides is None:
            continue

        explicit_global, global_dynamic, global_error = parse_static_input_paths(inputs.get("input-paths"), env_map)
        lanes_map, lanes_dynamic, lanes_error = parse_static_json_map(inputs.get("lanes"), env_map, "lanes")
        lane_keys_map, lane_keys_dynamic, lane_keys_error = parse_static_json_map(
            inputs.get("lane-keys"), env_map, "lane-keys"
        )
        for field_name, parse_error in (
            ("input-paths", global_error),
            ("lanes", lanes_error),
            ("lane-keys", lane_keys_error),
        ):
            if parse_error is not None:
                key = f"{rel}:{job_id}:{field_name}"
                if not _is_ignored("lanes-config-invalid", ignored, key=key):
                    findings.append(
                        RepoCheckFindingV1(
                            id="lanes-config-invalid",
                            source=CheckSource.LANES_CONFIG,
                            evidence=evidence_files,
                            key=key,
                            message=f"{rel}: job '{job_id}' {parse_error}",
                        )
                    )
        if global_error or lanes_error or lane_keys_error:
            continue

        label = normalized_path or "lane-input-paths"
        if lanes_map and not lanes_dynamic and not lane_keys_dynamic and not overrides_dynamic and not global_dynamic:
            _, _, plan_failures = per_lane.resolve_lane_plans(
                list(lanes_map.keys()),
                planner_lane_keys=lane_keys_map or {},
                explicit_global_paths=explicit_global,
                config=parsed_config,
                overrides=overrides,
            )
            for lane_key, failure in sorted(plan_failures.items()):
                key = f"{label}:{lane_key}"
                if _is_ignored("lanes-config-invalid", ignored, key=key):
                    continue
                findings.append(
                    RepoCheckFindingV1(
                        id="lanes-config-invalid",
                        source=CheckSource.LANES_CONFIG,
                        evidence=evidence_files,
                        key=key,
                        message=(
                            f"{rel}: job '{job_id}' {label} ({failure.reason_code}): {failure.reason}"
                        ),
                    )
                )
        elif parsed_config is not None:
            for lane_name, entry in sorted(parsed_config.lanes.items()):
                if not entry.unsupported_reason:
                    continue
                key = f"{label}:{lane_name}"
                if _is_ignored("lanes-config-invalid", ignored, key=key):
                    continue
                findings.append(
                    RepoCheckFindingV1(
                        id="lanes-config-invalid",
                        source=CheckSource.LANES_CONFIG,
                        evidence=evidence_files,
                        key=key,
                        message=f"{rel}: job '{job_id}' lanes-config '{label}': {entry.unsupported_reason}",
                    )
                )

    return findings, sorted(seen_configs)


def check_repo(
    root: Path = Path("."),
    *,
    strict: bool = False,
    ignore: set[str] | None = None,
) -> RepoCheckReportV1:
    """Validate all static CI-esta contracts across a repository."""
    resolved_root = root.resolve()
    if not resolved_root.is_dir():
        raise ValueError(f"{root}: repository root directory does not exist")

    ignored = set(ignore or ())
    workflow_dir = resolved_root / ".github" / "workflows"
    workflow_files = iter_workflow_files(workflow_dir) if workflow_dir.is_dir() else []

    failures: list[RepoCheckFindingV1] = []
    notes: list[str] = []
    checked_gates: list[str] = []
    checked_lanes_configs: list[str] = []

    if workflow_files:
        parsed_workflows, yaml_errors = _load_parsed_workflows(resolved_root, workflow_files)
        failures.extend(item for item in yaml_errors if not _is_ignored(item.id, ignored, key=item.key))
        if not yaml_errors:
            failures.extend(_check_workflow_policy(workflow_dir, ignored))
        else:
            notes.append("Skipped directory-wide workflow policy checks until YAML syntax errors are fixed.")

        gate_failures, gate_notes, checked_gates = _check_workflow_adoption(resolved_root, parsed_workflows, ignored)
        failures.extend(gate_failures)
        notes.extend(gate_notes)

        lanes_failures, checked_lanes_configs = _check_lanes_configs(resolved_root, parsed_workflows, ignored)
        failures.extend(lanes_failures)
    else:
        notes.append("No .github/workflows/*.yml or *.yaml files found; workflow policy checks skipped.")

    adoption_failures, adoption_notes = _check_adoption(resolved_root, strict=strict, ignored=ignored)
    failures.extend(adoption_failures)
    notes.extend(adoption_notes)

    status = CheckStatus.PASS if not failures else CheckStatus.FAIL
    return RepoCheckReportV1(
        status=status,
        strict=strict,
        root=str(resolved_root),
        inspected_workflows=len(workflow_files),
        checked_gates=checked_gates,
        checked_lanes_configs=checked_lanes_configs,
        failures=failures,
        notes=list(dict.fromkeys(notes)),
    )


def render(report: RepoCheckReportV1) -> str:
    """Render a concise human-readable report for terminal and CI logs."""
    mode = " (strict)" if report.strict else ""
    lines = [f"# CI-esta check-repo{mode}", ""]
    if report.ok:
        lines.append(
            f"PASS: 0 blocking contract violations across {report.inspected_workflows} workflow file(s)."
        )
    else:
        lines.append(
            f"FAIL: {len(report.failures)} blocking contract violation(s) across "
            f"{report.inspected_workflows} workflow file(s)."
        )

    if report.checked_gates:
        lines.append(f"Checked validation gates: {', '.join(report.checked_gates)}")
    if report.checked_lanes_configs:
        lines.append(f"Checked lanes-config files: {', '.join(report.checked_lanes_configs)}")

    if report.failures:
        lines.extend(["", "## Failures", ""])
        for index, item in enumerate(report.failures, start=1):
            lines.append(f"{index}. [{item.source.value}] `{item.id}`: {item.message}")
            if item.evidence:
                lines.append(f"   Evidence: {', '.join(item.evidence)}")
            if item.guide:
                lines.append(f"   Guide: {item.guide}")

    if report.notes:
        lines.extend(["", "## Notes", ""])
        lines.extend(f"- {note}" for note in report.notes)

    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description=(
            "Validate all static CI-esta workflow contracts across a repository "
            "(workflow policy, broken adoption wiring, validation-gate contracts, and lanes-config soundness)."
        ),
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root to check (default: .)")
    parser.add_argument(
        "--strict",
        action="store_true",
        help=(
            "Also fail on stale .github/ci-esta-reviewed.yaml entries, workflows missing "
            "concurrency cancellation, and reuse-after-merge cache starvation"
        ),
    )
    parser.add_argument(
        "--ignore",
        action="append",
        default=[],
        metavar="CHECK_ID",
        help="Check ID (or finding key) to ignore; repeat for multiple",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        report = check_repo(args.root, strict=args.strict, ignore=set(args.ignore))
    except (OSError, ValueError) as error:
        print(f"{PROG}: {error}", file=sys.stderr)
        return 2

    print(report.model_dump_json(indent=2) if args.json else render(report), end="\n" if args.json else "")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
