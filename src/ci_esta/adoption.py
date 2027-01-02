"""Read-only, advisory inventory of checked-in CI adoption.

This inventories literal wiring, not execution or correctness. Remote reusable
workflows and arbitrary scripts are opaque; successful adoption needs real runs.
The output names what it found (workflows, gate candidates, matrices, pinning) so
the next step is a concrete measurement, not a generic suggestion.
"""
from __future__ import annotations

import json
import re
import shlex
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from selective_deps import DependencyDeclarationError

from ci_esta.ci_observability.providers import PLUGINS
from ci_esta.path_lists import UnlistedFiles, unlisted_files
from ci_esta.testing.cargo_targets import CARGO_NEXTEST, CARGO_TEST
from ci_esta.workflow_contracts import (
    PR_EVIDENCE_STEP_EXPRESSION_PATTERN,
    PR_EVIDENCE_STEP_TEMPLATE,
    active_resolve_lane_evidence_steps,
    is_ci_esta_action,
    is_ci_esta_workflow,
    is_ci_observability_call,
    iter_resolve_lane_evidence_steps,
    load_repo_lanes_config,
    missing_job_permissions,
    normalize_uses_target,
    parse_static_input_paths,
    parse_static_json_map,
    resolve_static_input_text,
    split_top_level_operator,
    strip_outer_parens,
    unwrap_expression,
)
from ci_esta.workflow_graph import WorkflowGraph, matrix_combinations, prerequisites
from ci_esta.workflow_waste import workflow_waste
from ci_esta.yaml_io import safe_load_yaml

Scalar = str | bool | int | float | None
GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/tutorials/adoption-checklist/"
PACKING_GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/pack-matrix-jobs/"
GATE_GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/selected-gates/"
PATH_LIST_GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/evidence-reuse/#lists-that-decide-whether-a-check-runs"
PER_LANE_GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/evidence-reuse/#guarding-lane-input-scoping-and-receipts"
REUSE_GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/evidence-reuse/"
OBSERVABILITY_GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/github-actions-observability/"
WASTE_GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/workflow-waste/"
FAILED_FIRST_GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/failed-first/"
RUST_GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/rust-test-selection/"
PYTHON_TESTS = re.compile(r"\b(pytest|tox|nox)(?:\s|$)")
BUN_TESTS = re.compile(r"\bbun\s+test\b")
# Words a shell or a wrapper program puts in front of the command it runs, as in `if ! nice lake build`.
COMMAND_PREFIXES = frozenset({"!", "{", "if", "then", "elif", "else", "while", "until", "do",
                              "time", "exec", "command", "env", "nice", "nohup", "sudo", "timeout"})
# What may follow such a word before the command: its options, `NAME=value`, and a priority or duration.
PREFIX_ARGUMENT = re.compile(r"-.*|\w+=.*|\d+[smhd]?")
SHELLS = frozenset({"bash", "sh", "dash", "zsh"})
# Lake options that take their value as the next word, as in `lake -d proof build`.
LAKE_VALUE_OPTIONS = frozenset({"-d", "--dir", "-f", "--file", "-K", "--packages", "--log-level", "--fail-level"})
# The Lean community's standard action, which GitHub resolves whatever the letter case.
LEAN_ACTION = "leanprover/lean-action"
BUN_RUNNER = "gigaverse-app/ci-esta/actions/run-bun-tests"
CARGO_RUNNER = "gigaverse-app/ci-esta/actions/run-cargo-tests"
RUST_CACHE_ACTIONS = ("swatinem/rust-cache", "mozilla-actions/sccache-action")
# Jobs that still run after a failed prerequisite; a gate reached only through one can miss that failure.
RUNS_AFTER_FAILURE = re.compile(r"always\(\)|!\s*cancelled\(\)|failure\(\)")
GATE_ACTIONS = ("re-actors/alls-green", "gigaverse-app/ci-esta/actions/validation-gate")
_CI_ESTA_REPORTING_ACTIONS = (
    "ci-observability-enrichment",
    "learn-test-timings",
    "publish-prometheus-snapshot",
    "publish-shard-measurements",
    "pytest-timings",
    "report-bun-tests",
    "report-cache",
)
_EXTERNAL_REPORTING_ACTIONS = frozenset({
    "gigaverse-app/pytest-obligation/report",
    "gigaverse-app/pytest-quint-connect/report",
})
#: An expression that reads prerequisites' outcomes: what makes a job a gate rather than ordered work.
JUDGES_RESULTS = re.compile(r"needs\.(?:\*|[\w-]+)\.result|toJSON\(\s*needs\s*\)")
# Planners whose output decides which entries share a runner; a matrix read from one is already packed.
PACKING_ACTIONS = (
    "gigaverse-app/ci-esta/actions/plan-runner-pools",
    "gigaverse-app/ci-esta/actions/plan-pytest-shards",
    "gigaverse-app/ci-esta/actions/plan-cargo-shards",
)
SHA_REF = re.compile(r"@[0-9a-f]{40}$")
_RESOLVE_LANE_EVIDENCE_REQUIRED_PERMISSIONS = {"actions": "read", "checks": "read"}
_REUSE_AFTER_MERGE_REQUIRED_PERMISSIONS = {"actions": "read", "checks": "read", "pull-requests": "read"}
_STICKY_REQUIRED_PERMISSIONS = {"pull-requests": "write", "actions": "read", "contents": "read"}
_ADMISSION_GUARD_TOKENS = (".outputs.reused", ".outputs.lanes", ".outputs.admitted-lanes", ".outputs.matrix")
# A matrix expression in runs-on (e.g. `${{ matrix.os }}`) targets distinct runners and cannot be packed onto one.
_MATRIX_RUNS_ON = re.compile(r"\$\{\{[^}]*\bmatrix(?:\.|\[)", re.IGNORECASE)
_PYTHON_SELECTION_TRIGGERS = frozenset({"pull_request", "push"})
_DOCKER_BUILD_PUSH_ACTION = "docker/build-push-action"
_CACHE_SAVE_ACTION = "actions/cache/save"
_PLANNER_LANE_OUTPUT_GUARD = re.compile(
    r"\bneeds\.([A-Za-z0-9_-]+)\.outputs(?:\.(?:admitted-lanes|lanes|reused)\b|\[['\"](?:admitted-lanes|lanes|reused)['\"]\])",
    re.IGNORECASE,
)
_WHOLE_EXPRESSION = re.compile(r"^\$\{\{(?:(?!\}\}).)*\}\}$", re.DOTALL)
_FALSY_LITERAL = re.compile(r"^(?:''|\"\"|false|null)$", re.IGNORECASE)
_EVENT_EQ_PUSH = re.compile(
    r"^(?:github\.event_name\s*==\s*'push'|'push'\s*==\s*github\.event_name)$",
    re.IGNORECASE,
)
_EVENT_EQ_DISPATCH = re.compile(
    r"^(?:github\.event_name\s*==\s*'workflow_dispatch'|'workflow_dispatch'\s*==\s*github\.event_name)$",
    re.IGNORECASE,
)
_EVENT_NE_PR = re.compile(
    r"^(?:github\.event_name\s*!=\s*'pull_request'"
    r"|'pull_request'\s*!=\s*github\.event_name"
    r"|!\s*\(\s*(?:github\.event_name\s*==\s*'pull_request'|'pull_request'\s*==\s*github\.event_name)\s*\))$",
    re.IGNORECASE,
)
_REF_EQ_BRANCH = re.compile(
    r"^(?:github\.ref\s*==\s*'refs/heads/[^']+'|'refs/heads/[^']+'\s*==\s*github\.ref"
    r"|github\.ref_name\s*==\s*'[^']+'|'[^']+'\s*==\s*github\.ref_name)$",
    re.IGNORECASE,
)


_OVERBROAD_CI_GLOBALS = frozenset(
    {
        ".github",
        ".github/*",
        ".github/**",
        ".github/workflows",
        ".github/workflows/*",
        ".github/workflows/**",
        ".github/actions",
        ".github/actions/*",
        ".github/actions/**",
        "*",
        "**",
    }
)
_OVERBROAD_DOC_GLOBALS = frozenset(
    {
        "readme.md",
        "readme.rst",
        "changelog.md",
        "docs",
        "docs/*",
        "docs/**",
        "docs/**/*.md",
        "documentation",
        "documentation/*",
        "documentation/**",
        "documentation/**/*.md",
        "*.md",
        "**/*.md",
    }
)


def _has_true_input(step: dict[object, object], name: str) -> bool:
    inputs = step.get("with")
    return isinstance(inputs, dict) and str(inputs.get(name, "")).strip().lower() == "true"


@dataclass(frozen=True)
class EvidencePermissionGap:
    """Missing read scopes on a job calling ``resolve-lane-evidence`` with explicit ``permissions:``."""

    job_id: str
    missing: list[str]
    uses_after_merge: bool
    merged_pr_flags: tuple[str, ...] = ()


def find_resolve_lane_evidence_permission_gaps(workflow: dict[object, object]) -> list[EvidencePermissionGap]:
    """Return permission gaps for jobs calling ``resolve-lane-evidence`` whose explicit ``permissions:``
    omit ``actions: read`` or ``checks: read`` (plus ``pull-requests: read`` when ``reuse-after-merge: 'true'``
    or ``reuse-version-only-release: 'true'``).

    Steps with static ``allow-reuse: 'false'`` make no GitHub API calls and are skipped.
    """
    raw_jobs = workflow.get("jobs")
    if not isinstance(raw_jobs, dict):
        return []
    gaps: list[EvidencePermissionGap] = []
    for job_id, job in raw_jobs.items():
        if not isinstance(job, dict):
            continue
        active_steps = active_resolve_lane_evidence_steps(job)
        if not active_steps:
            continue
        merged_pr_flags: list[str] = [
            flag
            for flag in ("reuse-after-merge", "reuse-version-only-release")
            if any(_has_true_input(step, flag) for step in active_steps)
        ]
        uses_after_merge = bool(merged_pr_flags)
        required = (
            _REUSE_AFTER_MERGE_REQUIRED_PERMISSIONS
            if uses_after_merge
            else _RESOLVE_LANE_EVIDENCE_REQUIRED_PERMISSIONS
        )
        missing = [
            scope
            for scope, _ in missing_job_permissions(
                workflow,
                job,
                required,
                default_grants_all=True,
            )
        ]
        if missing:
            gaps.append(
                EvidencePermissionGap(
                    job_id=str(job_id),
                    missing=missing,
                    uses_after_merge=uses_after_merge,
                    merged_pr_flags=tuple(merged_pr_flags),
                )
            )
    return gaps


def find_reuse_after_merge_permission_gaps(workflow: dict[object, object]) -> list[tuple[str, list[str]]]:
    """Return ``(job_id, missing_scopes)`` for jobs calling ``resolve-lane-evidence`` with
    ``reuse-after-merge: 'true'`` whose explicit ``permissions:`` omit required read scopes
    (``actions: read``, ``checks: read``, or ``pull-requests: read``).
    """
    return [
        (gap.job_id, gap.missing)
        for gap in find_resolve_lane_evidence_permission_gaps(workflow)
        if gap.uses_after_merge
    ]


def _is_starved_condition(expr: str, *, has_schedule_trigger: bool) -> bool:
    """True when a boolean GHA condition restricts execution exclusively to default-branch / non-PR runs."""
    text = strip_outer_parens(unwrap_expression(expr))
    if not text:
        return False
    or_parts = split_top_level_operator(text, "||")
    if len(or_parts) > 1:
        return all(_is_starved_condition(part, has_schedule_trigger=has_schedule_trigger) for part in or_parts)
    and_parts = split_top_level_operator(text, "&&")
    if len(and_parts) > 1:
        return any(_is_starved_condition(part, has_schedule_trigger=has_schedule_trigger) for part in and_parts)
    if _EVENT_EQ_PUSH.fullmatch(text):
        return True
    if not has_schedule_trigger and (
        _EVENT_NE_PR.fullmatch(text) or _REF_EQ_BRANCH.fullmatch(text) or _EVENT_EQ_DISPATCH.fullmatch(text)
    ):
        return True
    return False


def _is_starved_cache_to_expression(expr: str, *, has_schedule_trigger: bool) -> bool:
    """True when a single ``${{ ... }}`` ``cache-to`` expression only writes on default-branch / non-PR runs."""
    text = strip_outer_parens(unwrap_expression(expr))
    if not text:
        return False
    active_branches = [
        strip_outer_parens(branch)
        for branch in split_top_level_operator(text, "||")
        if not _FALSY_LITERAL.fullmatch(strip_outer_parens(branch))
    ]
    if not active_branches:
        return False
    return all(
        _is_starved_condition(branch, has_schedule_trigger=has_schedule_trigger)
        for branch in active_branches
    )


def _is_starved_cache_to_value(raw_value: object, *, has_schedule_trigger: bool) -> bool:
    """True when every non-empty ``cache-to`` entry is gated exclusively to default-branch / non-PR runs."""
    if not isinstance(raw_value, str):
        return False
    stripped = raw_value.strip()
    if not stripped:
        return False
    if _WHOLE_EXPRESSION.fullmatch(stripped):
        return _is_starved_cache_to_expression(stripped, has_schedule_trigger=has_schedule_trigger)
    entries = [line.strip() for line in stripped.splitlines() if line.strip()]
    return bool(entries) and all(
        bool(_WHOLE_EXPRESSION.fullmatch(entry))
        and _is_starved_cache_to_expression(entry, has_schedule_trigger=has_schedule_trigger)
        for entry in entries
    )


def _step_starves_cache(step: dict[object, object], *, has_schedule_trigger: bool) -> bool:
    """True when a step writes a Docker or Actions cache exclusively on default-branch / non-PR runs."""
    target = normalize_uses_target(step.get("uses"))
    if target is None:
        return False
    raw_if = step.get("if")
    step_if = str(raw_if).strip() if raw_if is not None else ""
    if unwrap_expression(step_if).lower() == "false":
        return False
    if target == _DOCKER_BUILD_PUSH_ACTION:
        inputs = step.get("with")
        if not isinstance(inputs, dict):
            return False
        cache_to = inputs.get("cache-to")
        if cache_to is None or str(cache_to).strip() == "":
            return False
        if _is_starved_cache_to_value(cache_to, has_schedule_trigger=has_schedule_trigger):
            return True
        return bool(step_if) and _is_starved_condition(step_if, has_schedule_trigger=has_schedule_trigger)
    if target == _CACHE_SAVE_ACTION:
        return bool(step_if) and _is_starved_condition(step_if, has_schedule_trigger=has_schedule_trigger)
    return False


def find_reuse_after_merge_cache_starvation(workflow: dict[object, object]) -> list[str]:
    """Return job IDs gated by a ``reuse-after-merge: 'true'`` planner whose cache-writing steps only run
    on default-branch / non-PR events (so skipping post-merge runs starves the cache to 0% hits).
    """
    triggers = set(_triggers(workflow))
    if triggers and triggers.issubset({"schedule", "workflow_dispatch"}):
        return []
    raw_jobs = workflow.get("jobs")
    if not isinstance(raw_jobs, dict):
        return []
    reuse_planners = {
        str(job_id).lower()
        for job_id, job in raw_jobs.items()
        if isinstance(job, dict)
        and any(_has_true_input(step, "reuse-after-merge") for step in active_resolve_lane_evidence_steps(job))
    }
    if not reuse_planners:
        return []

    has_schedule = "schedule" in triggers
    starved_jobs: list[str] = []
    for raw_job_id, job in raw_jobs.items():
        if not isinstance(job, dict):
            continue
        job_if = str(job.get("if") or "")
        if not any(match.group(1).lower() in reuse_planners for match in _PLANNER_LANE_OUTPUT_GUARD.finditer(job_if)):
            continue
        # Jobs that explicitly force execution on `push` (e.g. `github.event_name == 'push' || ...`)
        # opt out of post-merge skipping and are not starved.
        job_or_clauses = split_top_level_operator(strip_outer_parens(unwrap_expression(job_if)), "||")
        if any(_EVENT_EQ_PUSH.fullmatch(strip_outer_parens(clause)) for clause in job_or_clauses):
            continue
        steps = job.get("steps")
        if not isinstance(steps, list):
            continue
        if any(
            isinstance(step, dict) and _step_starves_cache(step, has_schedule_trigger=has_schedule)
            for step in steps
        ):
            starved_jobs.append(str(raw_job_id))
    return starved_jobs


def _service_descriptions(services: object) -> list[str]:
    """Describe container services declared on a job (dict, list, or compact scalar)."""
    if isinstance(services, dict):
        items: list[str] = []
        for name, spec in services.items():
            if isinstance(spec, dict) and spec.get("image"):
                items.append(f"{name} ({spec['image']})")
            elif isinstance(spec, str) and spec.strip():
                items.append(f"{name} ({spec.strip()})")
            else:
                items.append(str(name))
        return items
    if isinstance(services, str) and services.strip():
        return [services.strip()]
    if isinstance(services, list):
        return [str(entry) for entry in services if entry]
    return []


def _sticky_enabled(step: "_Step") -> bool:
    """Return True when a ci-observability call statically enables sticky PR comments."""
    if is_ci_esta_action(step.uses, "ci-observability"):
        default = True
    elif is_ci_esta_workflow(step.uses, "report.yml"):
        default = False
    else:
        return False
    raw_value = step.inputs.get("post-sticky")
    if raw_value is None:
        return default
    text = str(raw_value).strip()
    if "${{" in text:
        return False
    return text.lower() == "true"


class _Step(BaseModel):
    name: str = ""
    uses: str = ""
    run: str = ""
    inputs: dict[str, Scalar] = Field(default_factory=dict, alias="with")
    env: dict[str, Scalar] = Field(default_factory=dict)


class _Strategy(BaseModel):
    matrix: dict[str, object] | str | None = None


class _Job(_Step):
    name: str = ""
    runs_on: Scalar | list[Scalar] | dict[str, Scalar] = Field(default=None, alias="runs-on")
    needs: list[str] | str = Field(default_factory=list)
    concurrency: Scalar | dict[str, Scalar] = None
    condition: Scalar = Field(default=None, alias="if")
    strategy: _Strategy | None = None
    steps: list[_Step] = Field(default_factory=list)


class _Runs(BaseModel):
    steps: list[_Step] = Field(default_factory=list)


class _Source(BaseModel):
    name: str = ""
    jobs: dict[str, _Job] = Field(default_factory=dict)
    runs: _Runs = Field(default_factory=_Runs)


class ActionUse(BaseModel):
    """Public inventory exposes only adoption knobs, never arbitrary action inputs."""
    source: str
    uses: str
    inputs: dict[str, Scalar] = Field(default_factory=dict)


class Suggestion(BaseModel):
    id: str
    advice: str
    evidence: list[str]
    guide: str = GUIDE


@dataclass(frozen=True)
class SuggestionMeta:
    """Canonical priority, short title, and scaffold fix command for an adoption suggestion ID."""

    priority: Literal["high", "medium", "low"]
    title: str
    fix_command: str | None = None


SUGGESTION_METADATA: dict[str, SuggestionMeta] = {
    "reporting": SuggestionMeta("high", "Missing completed-run observer workflow", "ci-esta init observer"),
    "sticky-concurrency": SuggestionMeta(
        "high", "Staged PR report jobs lack a shared concurrency group", "ci-esta init observer"
    ),
    "sticky-permissions": SuggestionMeta(
        "high", "Sticky PR reporter lacks required workflow permissions", "ci-esta init observer"
    ),
    "resolve-lane-evidence-permissions": SuggestionMeta(
        "high", "resolve-lane-evidence lacks required read permissions", "ci-esta add evidence-reuse"
    ),
    "reuse-after-merge-permissions": SuggestionMeta(
        "high", "reuse-after-merge lacks required read permissions", "ci-esta add evidence-reuse"
    ),
    "service-container-overhead": SuggestionMeta(
        "high", "Service container initialization overhead", "ci-esta add evidence-reuse"
    ),
    "no-cancel-rule": SuggestionMeta("high", "Workflow does not cancel superseded runs"),
    "push-and-pull-request": SuggestionMeta("high", "Workflow runs twice on pull request branches"),
    "no-time-limit": SuggestionMeta("medium", "Jobs have no timeout-minutes limit"),
    "install-without-cache": SuggestionMeta("medium", "Dependency installation runs without a cache"),
    "gha-cache-in-shell": SuggestionMeta(
        "high", "Docker BuildKit `type=gha` cache used in shell `run:` step without runtime env"
    ),
    "reuse-after-merge-starves-cache": SuggestionMeta(
        "high", "Post-merge evidence reuse starves default-branch-only cache writers"
    ),
    "gate-indirect": SuggestionMeta(
        "high", "Aggregate gate reaches jobs through a failure-tolerant prerequisite"
    ),
    "reuse-receipt": SuggestionMeta(
        "high", "Evidence reuse lacks a completion receipt step", "ci-esta add evidence-reuse"
    ),
    "per-lane-receipt-mismatch": SuggestionMeta(
        "high", "Per-lane evidence reuse reads legacy singular receipt output", "ci-esta add evidence-reuse"
    ),
    "planner-job-mismatch": SuggestionMeta(
        "high", "resolve-lane-evidence planner-job does not match planner job display name", "ci-esta add evidence-reuse"
    ),
    "coarse-lane-inputs": SuggestionMeta(
        "medium", "Multiple lanes share one coarse global input-paths list", "ci-esta add evidence-reuse"
    ),
    "overbroad-global-inputs": SuggestionMeta(
        "medium", "lanes-config global_inputs includes catch-all CI or docs paths"
    ),
    "reuse-no-lanes": SuggestionMeta(
        "high", "Evidence reuse configured with empty lanes", "ci-esta add evidence-reuse"
    ),
    "reuse-ownership-marker": SuggestionMeta(
        "high", "reuse-after-merge lacks PR evidence ownership marker", "ci-esta add evidence-reuse"
    ),
    "path-list-gap": SuggestionMeta("high", "Path filter omits files executed by the job"),
    "release-refresh-timing": SuggestionMeta("high", "Release Please refresh races with main CI"),
    "python-selection": SuggestionMeta("medium", "Python tests run without affected-test selection"),
    "bun-reporting": SuggestionMeta("medium", "Bun tests run without CI-esta selection/reporting"),
    "cargo-nextest": SuggestionMeta("medium", "Cargo tests run without cargo-nextest"),
    "cargo-selection": SuggestionMeta("medium", "Cargo tests run without CI-esta selection/reporting"),
    "rust-cache": SuggestionMeta("medium", "Cargo workflow runs without Swatinem/rust-cache"),
    "failed-first": SuggestionMeta("low", "Previous failures are not re-run first"),
    "matrix-setup": SuggestionMeta("medium", "Matrix jobs may repeat setup across runners"),
    "checkpoint-policy": SuggestionMeta(
        "medium", "Copied full-run checkpoint policy", "ci-esta init weekly-checkpoint"
    ),
    "timing-feedback": SuggestionMeta("medium", "Timing history learned without shared restore"),
    "merged-pr-timing-promotion": SuggestionMeta("medium", "Timing history not restored before planning"),
    "history-restore": SuggestionMeta("medium", "Timing history written without a shared reader"),
    "history-writer": SuggestionMeta("low", "Timing history restored without a shared writer"),
}


class JobSummary(BaseModel):
    id: str
    #: The check name GitHub shows, which `--gate` and `required-gates-json` take.
    name: str
    needs: list[str] = Field(default_factory=list)
    #: Concrete matrix combinations, or None when the matrix is computed at run time.
    matrix_size: int | None = None
    matrix: bool = False
    #: `runs-on` references `${{ matrix.* }}`, so matrix cells need distinct runners and cannot be packed.
    matrix_runner: bool = False
    test_commands: list[str] = Field(default_factory=list)
    #: The job whose plan-runner-pools or plan-pytest-shards output builds this job's matrix, if any.
    packed_by: str | None = None
    #: `if: always()`, `!cancelled()` or `failure()`: the job runs, and can succeed, after a prerequisite failed.
    runs_after_failure: bool = False
    #: Uses an explicit aggregate gate action (`validation-gate` or `re-actors/alls-green`).
    explicit_gate: bool = False
    gate_candidate: bool = False
    #: Its steps read prerequisites' results; adding a job to `needs` is what a gap fix needs then.
    judges_results: bool = False
    runner_providers: dict[str, list[str]] = Field(default_factory=dict)
    services: list[str] = Field(default_factory=list)
    has_admission_guard: bool = False


class WorkflowSummary(BaseModel):
    source: str
    name: str
    triggers: list[str] = Field(default_factory=list)
    jobs: list[JobSummary] = Field(default_factory=list)
    #: Job IDs neither the gate nor anything it needs depends on: a failure there cannot fail the gate.
    outside_gate: list[str] = Field(default_factory=list)

    @property
    def explicit_gates(self) -> list[JobSummary]:
        return [job for job in self.jobs if job.explicit_gate]

    @property
    def gates(self) -> list[JobSummary]:
        return self.explicit_gates or [job for job in self.jobs if job.gate_candidate]

    @property
    def runs_tests(self) -> bool:
        return any(job.test_commands for job in self.jobs)


NO_RETENTION = "no shared history-key found"
# The rendered line explains the term: the inventory is often the first CI-esta output a reader sees.
RETENTION_HELP = (
    "a history-key keeps learned test timings across runs for timing-balanced pytest shards;"
    " nothing else needs one"
)


REVIEWED_FILE = ".github/ci-esta-reviewed.yaml"


class ReviewedDecision(BaseModel):
    """A suggestion the repository reviewed and decided against, with the reason a reader needs."""

    model_config = ConfigDict(extra="forbid")
    suggestion: str = Field(min_length=1)
    evidence: str = Field(min_length=1)
    #: Text the advice must contain, to pin one finding (a gate's name) among several in one file.
    match: str = ""
    reason: str = Field(min_length=1)

    def covers(self, item: "Suggestion") -> bool:
        return item.id == self.suggestion and self.evidence in item.evidence and self.match in item.advice


class ReviewedFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reviewed: list[ReviewedDecision] = Field(min_length=1)


class Reviewed(BaseModel):
    """A current finding and the recorded decision that covers it."""

    suggestion: Suggestion
    decision: ReviewedDecision


class AdoptionReport(BaseModel):
    files: list[str] = Field(default_factory=list)
    actions: list[ActionUse] = Field(default_factory=list)
    workflows: list[WorkflowSummary] = Field(default_factory=list)
    suggestions: list[Suggestion] = Field(default_factory=list)
    #: Suggestions the repository's REVIEWED_FILE records as decided, with its reasons.
    reviewed: list[Reviewed] = Field(default_factory=list)
    #: Recorded decisions no current suggestion matches: the finding is gone, so delete them.
    stale_reviews: list[ReviewedDecision] = Field(default_factory=list)
    retention: str = NO_RETENTION
    pinning: str = "no external actions found"
    project_files: list[str] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


def _shell_commands(script: str) -> Iterator[list[str]]:
    """Each simple command of a shell script as its words, with quotes resolved and comments dropped."""
    pending = ""
    # A backslash before a line end continues the command on the next line.
    for line in script.replace("\\\n", "").splitlines():
        lexer = shlex.shlex(pending + line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        try:
            tokens = list(lexer)
        except ValueError:
            # A quotation still open at the line end runs on, so read it together with the next line.
            pending += line + "\n"
            continue
        pending = ""
        words: list[str] = []
        for token in [*tokens, ";"]:
            if not token.strip(lexer.punctuation_chars):
                if words:
                    yield words
                words = []
            else:
                words.append(token)


def _runs_lake_build(script: str) -> bool:
    """Whether a shell script runs `lake build`, rather than naming it in an argument, a string or a comment."""
    for words in _shell_commands(script):
        while words:
            if words[0] in COMMAND_PREFIXES:
                words = words[1:]
                while words and PREFIX_ARGUMENT.fullmatch(words[0]):
                    words = words[1:]
            elif re.fullmatch(r"\w+=.*", words[0]):
                words = words[1:]
            elif words[:2] == ["elan", "run"]:
                words = words[2:]  # `elan run [options] <toolchain> <command>`
                while words and words[0].startswith("-"):
                    words = words[1:]
                words = words[1:]
            else:
                break
        if not words:
            continue
        program, arguments = PurePosixPath(words[0]).name, words[1:]
        if program in SHELLS:
            # `bash -c '<script>'`, also spelled `-ec` or after other options.
            inline = next((position for position, word in enumerate(arguments)
                           if re.fullmatch(r"-[a-z]*c", word)), None)
            if inline is not None and _runs_lake_build(" ".join(arguments[inline + 1:inline + 2])):
                return True
        elif program == "lake":
            while arguments and arguments[0].startswith("-"):
                arguments = arguments[2 if arguments[0] in LAKE_VALUE_OPTIONS else 1:]
            if arguments[:1] == ["build"]:
                return True
    return False


def _lean_action_builds(step: _Step) -> bool:
    """lean-action runs `lake build` when `build` is true, or when `auto-config` is on and `build` is not false."""
    if step.uses.split("@", 1)[0].lower() != LEAN_ACTION:
        return False
    build, auto_config = (str(step.inputs.get(name, default)).lower()
                          for name, default in (("build", "default"), ("auto-config", "true")))
    return build == "true" or (auto_config == "true" and build != "false")


def _triggers(raw: dict) -> list[str]:
    # YAML 1.1 reads the bare key `on` as boolean true.
    events = raw.get("on", raw.get(True))
    if isinstance(events, str):
        return [events]
    return [str(event) for event in events] if isinstance(events, (list, dict)) else []


def _matrix_size(matrix: dict[str, object] | str | None) -> int | None:
    combinations = matrix_combinations(matrix)
    return len(combinations) if combinations is not None else None


def _is_explicit_gate_action(uses: object) -> bool:
    """True when ``uses:`` invokes an explicit aggregate gate action (remote or local ``./`` path)."""
    target = normalize_uses_target(uses)
    if target is None:
        return False
    return target in GATE_ACTIONS or is_ci_esta_action(uses, "validation-gate")


def _is_reporting_action(uses: object) -> bool:
    """True when ``uses:`` invokes a CI reporting, observability, or timing action."""
    if is_ci_observability_call(uses):
        return True
    if any(is_ci_esta_action(uses, name) for name in _CI_ESTA_REPORTING_ACTIONS):
        return True
    target = normalize_uses_target(uses)
    return target in _EXTERNAL_REPORTING_ACTIONS if target is not None else False


def _distinct_lane_count(inputs: dict[object, object], env_map: dict[str, object]) -> int:
    """Return the number of distinct logical lanes declared on a ``resolve-lane-evidence`` step."""
    lanes_map, lanes_dynamic, lanes_error = parse_static_json_map(inputs.get("lanes"), env_map, "lanes")
    if lanes_dynamic or lanes_error or not lanes_map:
        return 0
    lane_keys_map, lane_keys_dynamic, lane_keys_error = parse_static_json_map(
        inputs.get("lane-keys"), env_map, "lane-keys"
    )
    if lane_keys_map and not lane_keys_dynamic and not lane_keys_error:
        return len(lane_keys_map)
    return len(lanes_map)


def _has_multiple_receipt_scopes(
    inputs: dict[object, object],
    env_map: dict[str, object],
    parsed_config: object | None,
) -> bool:
    """True when per-lane mode can produce distinct receipts across declared lanes."""
    lanes_map, lanes_dynamic, lanes_error = parse_static_json_map(inputs.get("lanes"), env_map, "lanes")
    if lanes_dynamic or lanes_error or not lanes_map or len(lanes_map) < 2:
        return False
    if parsed_config is not None and hasattr(parsed_config, "lanes"):
        lane_defs = getattr(parsed_config, "lanes")
        if isinstance(lane_defs, dict):
            distinct_patterns: set[tuple[str, ...]] = set()
            all_known = True
            for key in lanes_map:
                lane_entry = lane_defs.get(key)
                if lane_entry is None or not hasattr(lane_entry, "patterns"):
                    all_known = False
                    break
                distinct_patterns.add(tuple(sorted(set(lane_entry.patterns))))
            if all_known:
                return len(distinct_patterns) >= 2
    return _distinct_lane_count(inputs, env_map) >= 2


def _has_per_lane_inputs(inputs: dict[object, object], env_map: dict[str, object]) -> bool:
    """True when ``resolve-lane-evidence`` configures ``lanes-config`` or non-empty ``lane-input-paths``."""
    raw_config = inputs.get("lanes-config")
    if raw_config is not None and str(raw_config).strip():
        return True
    raw_overrides = inputs.get("lane-input-paths")
    if isinstance(raw_overrides, dict):
        return bool(raw_overrides)
    if raw_overrides is None:
        return False
    stripped = str(raw_overrides).strip()
    if not stripped or stripped == "{}":
        return False
    resolved, is_dynamic = resolve_static_input_text(raw_overrides, env_map)
    if is_dynamic:
        return True
    return bool(resolved and resolved != "{}")


def _has_non_empty_global_input_paths(inputs: dict[object, object], env_map: dict[str, object]) -> bool:
    """True when ``input-paths`` is explicitly supplied and not empty (``[]``)."""
    raw_paths = inputs.get("input-paths")
    if raw_paths is None:
        return False
    if isinstance(raw_paths, list):
        return bool(raw_paths)
    stripped = str(raw_paths).strip()
    if not stripped or stripped == "[]":
        return False
    resolved, is_dynamic = resolve_static_input_text(raw_paths, env_map)
    if is_dynamic:
        return True
    return bool(resolved and resolved != "[]")


def _classify_overbroad_globals(patterns: tuple[str, ...]) -> tuple[list[str], list[str]]:
    """Split global input patterns into catch-all CI/repo globs and pure documentation paths."""
    broad_ci = [pat for pat in patterns if pat.lower() in _OVERBROAD_CI_GLOBALS]
    broad_docs = [pat for pat in patterns if pat.lower() in _OVERBROAD_DOC_GLOBALS]
    return broad_ci, broad_docs


def _overbroad_global_advice(
    source: str,
    target_label: str,
    broad_ci: list[str],
    broad_docs: list[str],
) -> str:
    parts: list[str] = []
    if broad_ci:
        formatted = ", ".join(f"`{item}`" for item in broad_ci)
        parts.append(
            f"catch-all CI/repo pattern(s) {formatted} (list only specific files that affect every lane, "
            "such as `.github/ci-lanes.json`, `.github/workflows/ci.yml`, or `.github/actions/<shared>/**`, "
            "so edits to observer, dependabot, or checkpoint workflows do not invalidate all lanes)"
        )
    if broad_docs:
        formatted = ", ".join(f"`{item}`" for item in broad_docs)
        parts.append(
            f"documentation path(s) {formatted} (move `README.md` or docs out of `global_inputs` and list "
            "them only in the specific lane(s) whose tests, packaging, or doc checks actually read them)"
        )
    return (
        f"{source}: {target_label} includes "
        + " and ".join(parts)
        + ". Verify the narrowed config against run history with "
        "`ci-esta replay --root . --history runs.jsonl --lanes-config <path> --strict`."
    )


def _find_per_lane_receipt_mismatch(
    source: str,
    raw: dict[object, object],
    plan_job_id: str,
    plan_job: dict[object, object],
    step: dict[object, object],
) -> Suggestion | None:
    """Flag multi-lane per-lane ``resolve-lane-evidence`` wired to singular ``outputs.receipt``."""
    step_id = str(step.get("id") or "").strip()
    if not step_id:
        return None
    singular_step_ref = re.compile(rf"\bsteps\.{re.escape(step_id)}\.outputs\.receipt(?![A-Za-z0-9_-])")
    plural_step_ref = re.compile(rf"\bsteps\.{re.escape(step_id)}\.outputs\.receipts(?![A-Za-z0-9_-])")
    plan_outputs = plan_job.get("outputs") if isinstance(plan_job.get("outputs"), dict) else {}
    singular_job_outputs = [
        str(key)
        for key, value in plan_outputs.items()
        if singular_step_ref.search(str(value or "")) and not plural_step_ref.search(str(value or ""))
    ]
    plural_job_outputs = [
        str(key)
        for key, value in plan_outputs.items()
        if plural_step_ref.search(str(value or ""))
    ]
    missing_plural_output = bool(singular_job_outputs) and not plural_job_outputs

    plural_names = set(plural_job_outputs) | {"receipts"}
    # Only include the default "receipt" output name when the planner does not explicitly bind
    # "receipt" to a different step (e.g. a separate single-lane resolve-lane-evidence step).
    receipt_output_value = str(plan_outputs.get("receipt") or "")
    other_step_owns_receipt = bool(receipt_output_value) and not singular_step_ref.search(receipt_output_value)
    default_singular = set() if other_step_owns_receipt else ({"receipt"} - plural_names)
    singular_names = set(singular_job_outputs) | default_singular
    raw_jobs = raw.get("jobs") if isinstance(raw.get("jobs"), dict) else {}
    downstream_singular_jobs: list[str] = []
    if singular_names:
        singular_pattern = re.compile(
            rf"\bneeds\.{re.escape(plan_job_id)}\.outputs\.(?:{'|'.join(re.escape(n) for n in sorted(singular_names))})(?![A-Za-z0-9_-])",
            re.IGNORECASE,
        )
        plural_pattern = re.compile(
            rf"\bneeds\.{re.escape(plan_job_id)}\.outputs\.(?:{'|'.join(re.escape(n) for n in sorted(plural_names))})(?![A-Za-z0-9_-])",
            re.IGNORECASE,
        )
        for other_job_id, other_job in raw_jobs.items():
            if str(other_job_id) == plan_job_id or not isinstance(other_job, dict):
                continue
            other_steps = other_job.get("steps")
            if not isinstance(other_steps, list):
                continue
            for other_step in other_steps:
                if not isinstance(other_step, dict):
                    continue
                step_name = str(other_step.get("name") or "")
                if singular_pattern.search(step_name) and not plural_pattern.search(step_name):
                    downstream_singular_jobs.append(str(other_job_id))
                    break

    if not missing_plural_output and not downstream_singular_jobs:
        return None

    details: list[str] = []
    if missing_plural_output:
        details.append(
            f"planner job '{plan_job_id}' exports singular `steps.{step_id}.outputs.receipt` "
            f"without `steps.{step_id}.outputs.receipts`"
        )
    if downstream_singular_jobs:
        quoted = ", ".join(f"'{job_id}'" for job_id in downstream_singular_jobs)
        details.append(f"lane job(s) {quoted} still read singular `needs.{plan_job_id}.outputs.receipt`")
    return Suggestion(
        id="per-lane-receipt-mismatch",
        evidence=[source],
        guide=PER_LANE_GUIDE,
        advice=(
            f"{source}: "
            + " and ".join(details)
            + " while `resolve-lane-evidence` runs in per-lane mode with multiple lanes. "
            "Per-lane mode leaves singular `outputs.receipt` empty whenever lanes have distinct receipts, "
            "silently producing 0% reuse. Export `receipts: ${{ steps."
            f"{step_id}.outputs.receipts || '{{}}' }}` on '{plan_job_id}' and name each lane's receipt step "
            f"`${{{{ fromJSON(needs.{plan_job_id}.outputs.receipts || '{{}}').<lane> || 'Uncached validation completed' }}}}`."
        ),
    )


def _find_planner_job_mismatch(
    source: str,
    job_id: str,
    job: dict[object, object],
    inputs: dict[object, object],
    env_map: dict[str, object],
) -> Suggestion | None:
    """Flag ``resolve-lane-evidence`` steps whose ``planner-job`` disagrees with the job's GitHub display name."""
    raw_name = job.get("name")
    display_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else job_id
    if "${{" in display_name:
        return None
    configured, is_dynamic = resolve_static_input_text(inputs.get("planner-job"), env_map)
    if is_dynamic:
        return None
    effective = configured if configured else job_id
    if effective == display_name:
        return None
    detail = (
        f"omits `planner-job` (defaulting to job id `{job_id}`)"
        if not configured
        else f"sets `planner-job: {configured}`"
    )
    return Suggestion(
        id="planner-job-mismatch",
        evidence=[source],
        guide=REUSE_GUIDE,
        advice=(
            f"{source}: job '{job_id}' has display name '{display_name}', but `resolve-lane-evidence` "
            f"{detail}. `ci-observability` validates the lane-decisions artifact against the job's GitHub "
            "display name and silently discards the lane board when they differ. "
            f"Pass `planner-job: {display_name}`."
        ),
    )


def _find_lane_scoping_findings(
    source: str,
    raw: dict[object, object],
    root: Path,
) -> list[Suggestion]:
    """Detect coarse shared lane inputs, overbroad ``global_inputs``, and per-lane receipt mismatches."""
    findings: list[Suggestion] = []
    seen_configs: set[str] = set()

    for job_id, job, step, env_map in iter_resolve_lane_evidence_steps(raw, include_disabled=False):
        inputs = step.get("with")
        if not isinstance(inputs, dict):
            continue
        planner_mismatch = _find_planner_job_mismatch(source, job_id, job, inputs, env_map)
        if planner_mismatch is not None:
            findings.append(planner_mismatch)
        distinct_lanes = _distinct_lane_count(inputs, env_map)
        per_lane_mode = _has_per_lane_inputs(inputs, env_map)

        if distinct_lanes >= 2 and not per_lane_mode and _has_non_empty_global_input_paths(inputs, env_map):
            findings.append(
                Suggestion(
                    id="coarse-lane-inputs",
                    evidence=[source],
                    guide=PER_LANE_GUIDE,
                    advice=(
                        f"{source}: job '{job_id}' declares {distinct_lanes} lanes in `resolve-lane-evidence` "
                        "with one shared `input-paths` list instead of `lanes-config` or `lane-input-paths`, "
                        "so editing a file in one lane invalidates unrelated lanes. Move lane paths into "
                        "`.github/ci-lanes.json` with per-lane `receipts` and verify against run history with "
                        "`ci-esta replay --root . --history runs.jsonl --lanes-config .github/ci-lanes.json --strict`."
                    ),
                )
            )

        parsed_config = None
        config_text, config_dynamic = resolve_static_input_text(inputs.get("lanes-config"), env_map)
        if config_text is not None and not config_dynamic:
            normalized_path, loaded_config, error_kind, _ = load_repo_lanes_config(root, config_text)
            if error_kind is None and normalized_path is not None and loaded_config is not None:
                parsed_config = loaded_config
                if normalized_path not in seen_configs:
                    seen_configs.add(normalized_path)
                    broad_ci, broad_docs = _classify_overbroad_globals(parsed_config.global_inputs)
                    if broad_ci or broad_docs:
                        findings.append(
                            Suggestion(
                                id="overbroad-global-inputs",
                                evidence=[source, normalized_path],
                                guide=PER_LANE_GUIDE,
                                advice=_overbroad_global_advice(
                                    source,
                                    f"`{normalized_path}` `global_inputs`",
                                    broad_ci,
                                    broad_docs,
                                ),
                            )
                        )

        if per_lane_mode and _has_multiple_receipt_scopes(inputs, env_map, parsed_config):
            mismatch = _find_per_lane_receipt_mismatch(source, raw, job_id, job, step)
            if mismatch is not None:
                findings.append(mismatch)

        if per_lane_mode and inputs.get("input-paths") is not None:
            inline_paths, inline_dynamic, inline_error = parse_static_input_paths(inputs.get("input-paths"), env_map)
            if not inline_dynamic and inline_error is None:
                broad_ci, broad_docs = _classify_overbroad_globals(inline_paths)
                if broad_ci or broad_docs:
                    findings.append(
                        Suggestion(
                            id="overbroad-global-inputs",
                            evidence=[source],
                            guide=PER_LANE_GUIDE,
                            advice=_overbroad_global_advice(
                                source,
                                f"job '{job_id}' global `input-paths`",
                                broad_ci,
                                broad_docs,
                            ),
                        )
                    )

    return findings


def _summarize(source: str, parsed: _Source, raw: dict, root: Path) -> tuple[WorkflowSummary, list[Suggestion]]:
    jobs = []
    provider_findings: list[Suggestion] = []
    planners = {job_id for job_id, job in parsed.jobs.items()
                if any(step.uses.startswith(PACKING_ACTIONS) for step in job.steps)}
    explicit_gate_ids = {
        job_id
        for job_id, job in parsed.jobs.items()
        if any(_is_explicit_gate_action(step.uses) for step in job.steps)
    }
    explicit_gate_ids_lower = {job_id.lower() for job_id in explicit_gate_ids}
    needs_by_id = {
        job_id: ([job.needs] if isinstance(job.needs, str) else list(job.needs))
        for job_id, job in parsed.jobs.items()
    }
    needs_by_id_lower = {
        job_id.lower(): [need.lower() for need in job_needs]
        for job_id, job_needs in needs_by_id.items()
    }
    raw_jobs = raw.get("jobs") if isinstance(raw.get("jobs"), dict) else {}
    for job_id, job in parsed.jobs.items():
        needs = needs_by_id[job_id]
        commands = [command for step in job.steps if step.run for command in PYTHON_TESTS.findall(step.run)]
        commands += ["bun test" for step in job.steps
                     if BUN_TESTS.search(step.run) or step.uses.split("@", 1)[0] == BUN_RUNNER]
        commands += ["cargo nextest" for step in job.steps
                     if CARGO_NEXTEST.search(step.run) or step.uses.split("@", 1)[0] == CARGO_RUNNER]
        commands += ["cargo test" for step in job.steps if CARGO_TEST.search(step.run)]
        commands += ["lake build" for step in job.steps if _runs_lake_build(step.run) or _lean_action_builds(step)]
        aggregates = job_id in explicit_gate_ids
        reports_only = any(_is_reporting_action(step.uses) for step in job.steps)
        job_id_lower = job_id.lower()
        depends_on_explicit_gate = bool(
            explicit_gate_ids_lower
            and ((prerequisites(needs_by_id_lower, [job_id_lower]) - {job_id_lower}) & explicit_gate_ids_lower)
        )
        after_failure = bool(RUNS_AFTER_FAILURE.search(str(job.condition or "")))
        # A reusable-workflow call does work of its own; `always()` there orders it (one device, one tunnel),
        # it does not aggregate.
        reusable_call = bool(job.uses) and not job.steps
        # Steps, not `if`: a condition that reads results decides whether the job runs, not its verdict.
        expressions = [text for step in job.steps
                       for text in (step.run, *map(str, step.env.values()), *map(str, step.inputs.values()))]
        matrix = job.strategy.matrix if job.strategy else None
        packed_by = next((need for need in needs if need in planners
                          and re.search(rf"needs\.{re.escape(need)}\.outputs\.", str(matrix))), None)
        providers = {}
        for name, plugin in PLUGINS.items():
            labels, findings = plugin.audit(source, job_id, job)
            if labels:
                providers[name] = labels
            provider_findings.extend(findings)
        raw_job = raw_jobs.get(job_id) if isinstance(raw_jobs, dict) else None
        services = _service_descriptions(raw_job.get("services")) if isinstance(raw_job, dict) else []
        condition_text = str(job.condition or "")
        has_admission_guard = any(token in condition_text for token in _ADMISSION_GUARD_TOKENS)
        matrix_runner = bool(_MATRIX_RUNS_ON.search(str(job.runs_on or "")))
        jobs.append(JobSummary(
            id=job_id, name=job.name or job_id, needs=needs, matrix=matrix is not None, matrix_runner=matrix_runner,
            packed_by=packed_by,
            matrix_size=_matrix_size(matrix), test_commands=sorted(set(commands)), runs_after_failure=after_failure,
            explicit_gate=aggregates,
            gate_candidate=aggregates or (
                after_failure
                and len(needs) >= 2
                and not reusable_call
                and not commands
                and not reports_only
                and not depends_on_explicit_gate
            ),
            judges_results=aggregates or any(JUDGES_RESULTS.search(text) for text in expressions),
            runner_providers=providers,
            services=services,
            has_admission_guard=has_admission_guard,
        ))
    reporters = {job_id: job.concurrency for job_id, job in parsed.jobs.items()
                 if any(is_ci_esta_action(step.uses, "ci-observability") for step in job.steps)}
    groups = {str(group.get("group") if isinstance(group, dict) else group) for group in reporters.values()}
    if any(step.inputs.get("sticky-phase") for job in parsed.jobs.values() for step in job.steps) and (len(groups) > 1 or groups == {"None"}):
        provider_findings.append(Suggestion(
            id="sticky-concurrency", evidence=[source], guide=REUSE_GUIDE,
            advice=f"{source}: {', '.join(reporters)} edit one pull request comment in stages without sharing one `concurrency` "
                   "group, so an older page can replace a newer one. Give every job that writes the comment, the completed-run "
                   "observer included, the same group with `cancel-in-progress: false`."))
    triggers = _triggers(raw)
    if set(triggers) != {"workflow_call"}:
        for job_id, job in parsed.jobs.items():
            raw_job = raw_jobs.get(job_id) if isinstance(raw_jobs, dict) else None
            if not isinstance(raw_job, dict):
                continue
            if not any(step.uses and _sticky_enabled(step) for step in (job, *job.steps)):
                continue
            missing_sticky = missing_job_permissions(
                raw, raw_job, _STICKY_REQUIRED_PERMISSIONS, default_grants_all=True
            )
            if missing_sticky:
                needed = ", ".join(f"`{scope}: {level}`" for scope, level in missing_sticky)
                provider_findings.append(Suggestion(
                    id="sticky-permissions",
                    evidence=[source],
                    guide=OBSERVABILITY_GUIDE,
                    advice=(
                        f"{source}: job '{job_id}' runs ci-observability with sticky PR comments enabled "
                        f"(`post-sticky` defaults to `'true'` on the action) without {needed} in its "
                        "effective `permissions:` (job-level `permissions:` replaces workflow-level "
                        "`permissions:`). Grant `pull-requests: write`, `actions: read`, and "
                        "`contents: read`, or set `post-sticky: 'false'`."
                    ),
                ))
    for gap in find_resolve_lane_evidence_permission_gaps(raw):
        scopes = ", ".join(f"`{scope}: read`" for scope in gap.missing)
        if gap.uses_after_merge:
            flags_label = " and ".join(f"`{flag}: 'true'`" for flag in (gap.merged_pr_flags or ("reuse-after-merge",)))
            provider_findings.append(Suggestion(
                id="reuse-after-merge-permissions",
                evidence=[source],
                guide=REUSE_GUIDE,
                advice=(
                    f"{source}: job '{gap.job_id}' calls resolve-lane-evidence with {flags_label} "
                    f"without {scopes} in its effective `permissions:` (job-level `permissions:` replaces "
                    "workflow-level `permissions:`). Grant `actions: read`, `checks: read`, and "
                    "`pull-requests: read` — without them, workflow-run, `checks.listForRef`, or "
                    "`commits/{sha}/pulls` discovery fails with 403 (`permission_denied`) and reruns every lane."
                ),
            ))
        else:
            provider_findings.append(Suggestion(
                id="resolve-lane-evidence-permissions",
                evidence=[source],
                guide=REUSE_GUIDE,
                advice=(
                    f"{source}: job '{gap.job_id}' calls resolve-lane-evidence without {scopes} in its "
                    "effective `permissions:` (job-level `permissions:` replaces workflow-level `permissions:`). "
                    "Grant `actions: read` and `checks: read` — without them, workflow-run or "
                    "`checks.listForRef` discovery fails with 403 (`permission_denied`) and reruns every lane."
                ),
            ))
    starved_jobs = find_reuse_after_merge_cache_starvation(raw)
    if starved_jobs:
        quoted_jobs = ", ".join(f"'{job_id}'" for job_id in starved_jobs)
        verb = "gates" if len(starved_jobs) == 1 else "gate"
        provider_findings.append(Suggestion(
            id="reuse-after-merge-starves-cache",
            evidence=[source],
            guide=REUSE_GUIDE,
            advice=(
                f"{source}: {quoted_jobs} {verb} cache writes exclusively to default-branch/non-PR runs while "
                "`resolve-lane-evidence` enables `reuse-after-merge: 'true'`, so skipping the job on post-merge "
                "pushes starves the cache to 0% hits. Warm base layers conditionally on PR misses via "
                "`gigaverse-app/ci-esta/actions/docker-stage-key@v1`, use "
                "`gigaverse-app/ci-esta/actions/promote-merged-pr-timings@v1` for timing history, or add a "
                "scheduled cache warmer."
            ),
        ))
    provider_findings.extend(_find_lane_scoping_findings(source, raw, root))
    summary = WorkflowSummary(source=source, name=parsed.name or source, triggers=triggers, jobs=jobs)
    if summary.gates:
        reached = prerequisites({job.id: job.needs for job in jobs}, [gate.id for gate in summary.gates])
        summary.outside_gate = [job.id for job in jobs if job.id not in reached]
    return summary, provider_findings


def _inventory(root: Path) -> tuple[AdoptionReport, list[tuple[str, str]], list[tuple[str, str]], list[Suggestion]]:
    root = root.resolve()
    report = AdoptionReport()
    commands: list[tuple[str, str]] = []
    # Top-level job step names only: the jobs API, which evidence reuse reads, does not expose composite steps.
    job_steps: list[tuple[str, str]] = []
    provider_findings: list[Suggestion] = []
    documents: dict[str, object] = {}
    visited: set[Path] = set()

    def visit(path: Path, workflow: bool) -> None:
        path = path.resolve()
        if not path.is_relative_to(root):
            report.limitations.append("Local reference outside the repository was not followed")
            return
        if path in visited:
            return
        visited.add(path)
        source = path.relative_to(root).as_posix()
        report.files.append(source)
        try:
            raw = safe_load_yaml(path.read_text(encoding="utf-8"))
            parsed = _Source.model_validate(raw)
        except (OSError, ValueError, yaml.YAMLError, ValidationError):
            report.limitations.append(f"Could not inspect {source}; review it manually")
            return
        if workflow:
            documents[source] = raw
            summary, findings = _summarize(source, parsed, raw, root)
            report.workflows.append(summary)
            provider_findings.extend(findings)
        steps = [*parsed.runs.steps]
        for job in parsed.jobs.values():
            steps.extend([job, *job.steps])
            job_steps.extend((source, step.name) for step in job.steps if step.name)
        for step in steps:
            if step.run:
                commands.append((source, step.run))
            if not step.uses:
                continue
            report.actions.append(ActionUse(source=source, uses=step.uses, inputs={
                name: value for name, value in step.inputs.items()
                if name in {"full", "config", "history-key", "durations", "reuse-after-merge", "reuse-version-only-release", "timing-history", "lanes",
                            "previous-failures"}
            }))
            if step.uses.startswith(("./", "$/")):
                local = root / step.uses[2:]
                if local.suffix not in {".yml", ".yaml"}:
                    local = local / ("action.yaml" if (local / "action.yaml").is_file() else "action.yml")
                visit(local, workflow=local.parent == root / ".github/workflows")
            elif "/.github/workflows/" in step.uses and not step.uses.startswith("gigaverse-app/ci-esta/"):
                report.limitations.append(f"Remote workflow not expanded: {step.uses}")

    workflows = root / ".github/workflows"
    for path in sorted([*workflows.glob("*.yml"), *workflows.glob("*.yaml")]):
        visit(path, workflow=True)
    waste = [Suggestion(id=item.id, advice=item.advice, evidence=[item.source], guide=WASTE_GUIDE)
             for item in workflow_waste(documents)]
    if not report.files:
        report.limitations.append("No .github/workflows/*.yml or *.yaml files found")
    report.project_files = [
        name for name in ("uv.lock", "tox.ini", "noxfile.py", "pyproject.toml", "package.json", "bun.lock", "Cargo.toml", "Cargo.lock")
        if (root / name).is_file()
    ]
    return report, commands, job_steps, [*provider_findings, *waste]


def _pinning(actions: list[ActionUse], enforcers: list[str]) -> str:
    external = [item.uses for item in actions if not item.uses.startswith(("./", "$/", "docker://"))]
    if not external:
        return "no external actions found; use `@v1` for CI-esta actions"
    pinned = sum(bool(SHA_REF.search(uses)) for uses in external)
    # Tags are the default so releases reach adopters; a SHA pin is needed only where tooling rejects tags.
    sha_pin = ("pin CI-esta actions as `OWNER/REPO@<sha> # vX.Y.Z` "
               "(sha from `gh api repos/OWNER/REPO/commits/TAG --jq .sha`)")
    if enforcers:
        policy = f"{', '.join(enforcers)} runs zizmor, which rejects tag references by default: {sha_pin}"
    else:
        policy = (f"use `@v1` for CI-esta actions unless the repository's CI rejects tags; then {sha_pin}. "
                  "Copy existing references for third-party actions")
    if pinned == len(external):
        return f"all {pinned} external references are commit SHAs; {policy}"
    if pinned:
        return f"{pinned} of {len(external)} external references are commit SHAs; {policy}"
    return f"{len(external)} external references use tags; use `@v1` for CI-esta actions"


def _is_empty_map(value: Scalar) -> bool:
    try:
        return json.loads(str(value)) == {}
    except ValueError:
        return False


def _unlisted_files(root: Path, report: AdoptionReport) -> list[UnlistedFiles]:
    try:
        return unlisted_files(WorkflowGraph(root, None))
    except (OSError, ValueError, yaml.YAMLError, subprocess.CalledProcessError, DependencyDeclarationError):
        report.limitations.append("Path lists that decide whether a job runs were not checked: this needs a Git checkout "
                                  "whose workflows all parse")
        return []


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def primary_workflow(report: AdoptionReport) -> WorkflowSummary | None:
    """Pick the main validation workflow, excluding ``workflow_run`` observers."""
    non_observers = [flow for flow in report.workflows if "workflow_run" not in flow.triggers]
    if not non_observers:
        return None
    candidates = (
        [flow for flow in non_observers if "pull_request" in flow.triggers and flow.runs_tests]
        or [flow for flow in non_observers if flow.runs_tests]
        or [flow for flow in non_observers if "pull_request" in flow.triggers]
        or non_observers
    )
    return max(candidates, key=lambda item: (bool(item.gates), len(item.jobs), item.source))


def _next_steps(report: AdoptionReport) -> list[str]:
    candidates = [flow for flow in report.workflows if "pull_request" in flow.triggers and flow.runs_tests] or [
        flow for flow in report.workflows if flow.runs_tests]
    steps = ["Confirm the required checks: `gh api repos/OWNER/REPO/rules/branches/DEFAULT --jq "
             "'.[] | select(.type == \"required_status_checks\")'` (rulesets) or "
             "`gh api repos/OWNER/REPO/branches/DEFAULT/protection/required_status_checks --jq .contexts`."]
    if not candidates:
        steps.append("No workflow runs pytest, tox, nox, bun test or lake build; measure your main workflow's latest run.")
        return steps
    flow = max(candidates, key=lambda item: (bool(item.gates), len(item.jobs)))
    gate = f" --gate '{flow.gates[0].name}'" if flow.gates else ""
    steps.append(
        f"Measure the latest successful run of {flow.source} (export GH_TOKEN=\"$(gh auth token)\"): "
        f"`gh run list --repo OWNER/REPO --workflow {Path(flow.source).name} --status success --limit 1 "
        f"--json databaseId --jq '.[0].databaseId'`, then "
        f"`ci-esta report --repository OWNER/REPO --run-id RUN_ID{gate} --critical-path --output-dir ci-esta-report`."
    )
    if not flow.gates:
        steps.append(f"{flow.source} has no aggregate job; name the required job with --gate, or add a "
                     "validation gate before optimizing so skipped or failed work cannot pass.")
    detected = {name for wf in report.workflows for job in wf.jobs for name in job.runner_providers}
    steps.extend(PLUGINS[name].adoption_tip for name in sorted(detected) if PLUGINS[name].adoption_tip)
    return steps


def inspect(root: Path, *, ignore: set[str] | None = None) -> AdoptionReport:
    report, commands, job_steps, provider_findings = _inventory(root)

    def uses(*names: str) -> list[ActionUse]:
        return [item for item in report.actions if item.uses.split("@", 1)[0] in names]

    def ci(*names: str) -> list[ActionUse]:
        return uses(*(f"gigaverse-app/ci-esta/actions/{name}" for name in names))

    def advise(id: str, advice: str, sources: list[str], guide: str = GUIDE) -> None:
        if id not in (ignore or set()):
            report.suggestions.append(Suggestion(id=id, advice=advice, evidence=sorted(set(sources)), guide=guide))

    for finding in provider_findings:
        if finding.id not in (ignore or set()):
            report.suggestions.append(finding)

    file_selectors = uses("gigaverse-app/pytest-selective", "gigaverse-app/pytest-selective/actions/test-impact",
                          "gigaverse-app/ci-esta/actions/test-impact")
    selectors = [*file_selectors, *uses("gigaverse-app/pytest-selective/actions/plan-lanes")]
    copied = [item.source for item in [*selectors, *ci("run-bun-tests", "run-cargo-tests")] if "github." in str(item.inputs.get("full", ""))]
    if copied:
        advise("checkpoint-policy", "Review the copied full-run policy. Prefer the selector's auto default when equivalent; preserve coverage or manual-experiment overrides.", copied)
    python = [path for path, command in commands if PYTHON_TESTS.search(command)]
    bun = [path for path, command in commands if BUN_TESTS.search(command)]
    cargo_test = [path for path, command in commands if CARGO_TEST.search(command)]
    cargo_nextest = [path for path, command in commands if CARGO_NEXTEST.search(command)]
    cargo_runs = ci("run-cargo-tests")
    cargo_sources = sorted(set([*cargo_test, *cargo_nextest]))
    # plan-work is CI-esta's own lane selector, with the same `lanes` output as plan-lanes. It selects the
    # jobs of the workflow that calls it, so the pytest runs of other workflows are still unselected.
    planned = {item.source for item in ci("plan-work")}
    triggers_by_source = {flow.source: set(flow.triggers) for flow in report.workflows}
    _manual_only_triggers = frozenset({"workflow_dispatch", "schedule"})
    unselected = [
        path
        for path in python
        if path not in planned
        and (
            not (triggers := triggers_by_source.get(path))
            or not triggers.issubset(_manual_only_triggers)
        )
    ]
    if unselected and not selectors:
        advise("python-selection", "No shared Python selector call found. Consider file selection before collection or whole-lane selection before provisioning services; inspect existing scripts first. Measure first: selection pays only when tests, not setup, dominate the critical path.", unselected)
    runners = [path for path, command in commands if PYTHON_TESTS.search(command) or BUN_TESTS.search(command) or CARGO_TEST.search(command) or CARGO_NEXTEST.search(command)]
    bun_runs = ci("run-bun-tests")
    native_runs = [*bun_runs, *cargo_runs]
    if runners or native_runs:
        recheck = [
            item
            for item in report.actions
            if any(
                is_ci_esta_action(item.uses, name)
                for name in ("resolve-previous-failures", "pytest-failure-canary")
            )
        ]
        unfed = [item.source for item in native_runs if not item.inputs.get("previous-failures")]
        if not recheck or unfed:
            advise("failed-first", "Re-run what failed last time first: resolve-previous-failures reads the "
                   "previous failed run's JUnit, and run-bun-tests / run-cargo-tests `previous-failures` (or the pytest canary) "
                   "re-checks those files before everything else, even when the next push does not reach them. "
                   "A still-red PR answers in one small batch instead of a full run. To opt out, record the "
                   "decision in .github/ci-esta-reviewed.yaml.",
                   unfed or [item.source for item in native_runs] or runners, FAILED_FIRST_GUIDE)
    if bun and not ci("run-bun-tests", "report-bun-tests"):
        advise("bun-reporting", "Consider run-bun-tests for selection and evidence, or report-bun-tests around an existing executor. Keep the project's Bun runner and policy.", bun)
    if cargo_test and not cargo_nextest and not cargo_runs:
        advise("cargo-nextest", "Rust tests run with plain `cargo test`. Consider `cargo-nextest` for per-test JUnit reporting, faster parallel execution, and duration-balanced sharding.", cargo_test, RUST_GUIDE)
    if cargo_sources and not cargo_runs:
        advise("cargo-selection", "Consider `gigaverse-app/ci-esta/actions/run-cargo-tests@v1` with optional `cargo-selective` for module-level Rust test selection, compile-scope narrowing (`-p`), and execution evidence.", cargo_sources, RUST_GUIDE)
    if cargo_sources or cargo_runs:
        has_rust_cache = any(
            item.uses.split("@", 1)[0].lower() in RUST_CACHE_ACTIONS
            or (
                item.uses.split("@", 1)[0].lower() == "actions/cache"
                and any(
                    token in str(item.inputs.get("path", "")).lower()
                    for token in (".cargo", "target", "cargo", "rust")
                )
            )
            for item in report.actions
        )
        if not has_rust_cache:
            advise("rust-cache", "Cargo workflow runs without a Rust build cache. Consider `Swatinem/rust-cache@v2` to avoid recompiling dependencies on every run.", cargo_sources or [item.source for item in cargo_runs], RUST_GUIDE)
    for flow in report.workflows:
        by_id = {job.id: job for job in flow.jobs}
        # `flow.gates` prefers explicit aggregate gates when present, falling back to heuristic
        # candidates only when none exist; only result readers can be fixed by widening `needs`.
        for gate in (gate for gate in flow.gates if gate.judges_results):
            for need in gate.needs:
                prerequisite = by_id.get(need)
                if prerequisite is None or not prerequisite.runs_after_failure:
                    continue
                hidden = [job for job in prerequisite.needs if job not in gate.needs]
                if hidden:
                    advise("gate-indirect", f"{flow.source}: gate '{gate.name}' reaches {', '.join(hidden)} only through "
                           f"'{need}', which runs after failures; a failure in {', '.join(hidden)} may leave the gate "
                           f"green. Add {', '.join(hidden)} to the gate's needs and prove it with a failing probe.",
                           [flow.source], GATE_GUIDE)
        for job in flow.jobs:
            if (job.test_commands and job.matrix and not job.packed_by and not job.matrix_runner
                    and (job.matrix_size is None or job.matrix_size >= 3)):
                size = "a run-time matrix" if job.matrix_size is None else f"{job.matrix_size} matrix jobs"
                advise("matrix-setup", f"{flow.source}: '{job.id}' runs {', '.join(job.test_commands)} in {size}. "
                       "If the report shows per-job setup comparable to test time, pack several matrix entries per "
                       "runner with plan-runner-pools.", [flow.source], PACKING_GUIDE)
    if report.files and not any(is_ci_observability_call(item.uses) for item in report.actions):
        observed = [flow.source for flow in report.workflows if flow.runs_tests] or report.files[:1]
        advise("reporting", "No completed-run reporter found. Measure with `ci-esta report` first (see next steps); "
               "add the observer workflow once the change can merge to the default branch.", observed)
    evidence = [item for item in report.actions if is_ci_esta_action(item.uses, "resolve-lane-evidence")]
    # A called workflow names its step after the receipt the caller passes in, as `inputs.<name>receipt`
    # or `fromJSON(needs.plan.outputs.receipts).<lane>` in per-lane mode.
    if evidence and not any(re.search(r"(?:outputs|inputs)\.[a-z0-9_-]*receipts?(?![a-z0-9_-])", name)
                            for _, name in job_steps):
        advise("reuse-receipt", "resolve-lane-evidence is wired, but no job step is named after its receipt output. Without a final successful step named with the receipt, no run can ever be reused.", [item.source for item in evidence])
    laneless = [item.source for item in evidence if _is_empty_map(item.inputs.get("lanes"))]
    if laneless:
        advise("reuse-no-lanes", "resolve-lane-evidence is called with `lanes: '{}'`, so it can never let a job rest: it "
               "checks no earlier pass and its receipt goes unread. Name the jobs that may rest, or delete the step.",
               laneless, REUSE_GUIDE)
    for item in _unlisted_files(Path(root), report):
        more = f" and {len(item.files) - 3} more" if len(item.files) > 3 else ""
        advise("path-list-gap", f"{item.workflow}: '{item.job}' runs only when a hand-written path list matches, and the "
               f"list does not match {', '.join(item.files[:3])}{more}, which the job runs. A change to such a file skips "
               "the job. Check whether another job covers that change; if none does, add the file to the list. Look also "
               "for tool configuration and lock files the job reads, which this check does not judge.",
               [item.workflow], PATH_LIST_GUIDE)
    after_merge = [item for item in evidence if str(item.inputs.get("reuse-after-merge", "")).lower() == "true"]
    if after_merge and not any(PR_EVIDENCE_STEP_EXPRESSION_PATTERN.search(name) for _, name in job_steps):
        advise(
            "reuse-ownership-marker",
            "Reuse after a merge is enabled, but no top-level job step matches "
            f'`name: "{PR_EVIDENCE_STEP_TEMPLATE}"` '
            "(quote the value in YAML so `#` is not parsed as a comment). "
            "GitHub often omits a run's pull request, and without the marker the push after a merge "
            "rejects every PR run and reruns all lanes.",
            [item.source for item in after_merge],
            REUSE_GUIDE,
        )
    version_only = [item for item in evidence if str(item.inputs.get("reuse-version-only-release", "")).lower() == "true"]
    releasers = {item.source for item in [*uses("googleapis/release-please-action"), *ci("release-please")]}
    on_push = sorted(flow.source for flow in report.workflows
                     if flow.source in releasers and "push" in flow.triggers and "workflow_run" not in flow.triggers)
    if version_only and on_push:
        advise("release-refresh-timing", "Version-only release reuse is enabled, but Release Please refreshes the release PR on push. The release PR's CI then starts while main's CI on the same code is still running, finds no receipt and reruns every lane. Run Release Please from workflow_run after main's CI succeeds.", [*on_push, *(item.source for item in version_only)])
    learned = ci("learn-test-timings")
    restored = ci("restore-test-timings")
    if learned and not restored and (ci("plan-pytest-shards", "plan-runner-pools") or file_selectors):
        advise("timing-feedback", "Timing collection and file planning are present, but no shared restore was found. Inspect existing caches. Opt into retained history only for compatible complete-file observations, then restore before planning.", [item.source for item in learned])
    writers = [item for item in learned if item.inputs.get("history-key")]
    promoters = ci("promote-merged-pr-timings")
    if writers and not promoters and not restored:
        advise("merged-pr-timing-promotion", "Restore the same history key before planning. With current CI-esta installed in the pytest environment, existing learn/restore actions automatically use execution-stamped reports from final green merged PR producers. No collector workflow is needed for this default path. Keep scheduled full validation for unobserved files.", [item.source for item in writers])
    writers = [*writers, *(item for item in promoters if item.inputs.get("history-key"))]
    readers = [item for item in restored if item.inputs.get("history-key")]
    if writers or readers:
        report.retention = "configured; verify lane keys and trusted writers"
    if writers and not readers:
        advise("history-restore", "History learning is configured without a shared reader. Restore the same lane key before planning, or document the external consumer. Retention stays opt-in.", [item.source for item in writers])
    if readers and not writers:
        advise("history-writer", "History restore is configured without a shared writer. Verify a trusted producer exists for this lane; a read-only consumer may be intentional.", [item.source for item in readers])
    if any(item.inputs.get("timing-history") for item in ci("run-bun-tests")):
        bun_history = "Bun timing-history configured; verify persistence and successful-only writers"
        report.retention = bun_history if report.retention == NO_RETENTION else f"{report.retention}; {bun_history}"
    if any(item.inputs.get("timing-history") for item in ci("run-cargo-tests", "plan-cargo-shards")):
        cargo_history = "Cargo timing-history configured; verify persistence and successful-only writers"
        report.retention = cargo_history if report.retention == NO_RETENTION else f"{report.retention}; {cargo_history}"
    enforcers = sorted({path for path, command in commands if "zizmor" in command}
                       | {item.source for item in uses("zizmorcore/zizmor-action")}
                       | {name for name in (".pre-commit-config.yaml",)
                          if "zizmor" in _read(Path(root) / name)})
    report.pinning = _pinning(report.actions, enforcers)
    report.next_steps = _next_steps(report)
    report.limitations.append("Static wiring only: expressions, scripts and remote actions are not executed. Presence does not prove successful runs, equivalent lane keys, cache hits or savings. Required checks live in repository settings, not in workflow files.")
    _apply_reviews(Path(root), report)
    return report


def _apply_reviews(root: Path, report: AdoptionReport) -> None:
    """Move suggestions the repository recorded as decided into `reviewed`; an invalid file fails loudly."""
    path = root / REVIEWED_FILE
    if not path.is_file():
        return
    try:
        decisions = ReviewedFile.model_validate(safe_load_yaml(path.read_text(encoding="utf-8")) or {}).reviewed
    except (yaml.YAMLError, ValidationError) as error:
        raise ValueError(f"{REVIEWED_FILE}: {error}") from error
    open_items = []
    for item in report.suggestions:
        decision = next((decision for decision in decisions if decision.covers(item)), None)
        if decision is None:
            open_items.append(item)
        else:
            report.reviewed.append(Reviewed(suggestion=item, decision=decision))
    report.suggestions = open_items
    used = [entry.decision for entry in report.reviewed]
    report.stale_reviews = [decision for decision in decisions if decision not in used]


def render(report: AdoptionReport) -> str:
    retention = f"{report.retention} ({RETENTION_HELP})" if report.retention == NO_RETENTION else report.retention
    lines = [f"Inspected {len(report.files)} local workflow/action files; timing retention: {retention}."]
    lines.append(f"Action pinning: {report.pinning}.")
    if report.project_files:
        note = "" if "uv.lock" in report.project_files else (
            " No uv.lock: setup-cached-uv needs one; keep the existing Python setup or use astral-sh/setup-uv caching.")
        lines.append(f"Project files: {', '.join(report.project_files)}.{note}")
    if report.workflows:
        lines.append("Workflows:")
    for flow in report.workflows:
        gates = ", ".join(f"'{gate.name}'" for gate in flow.gates) or "none found"
        lines.append(f"- {flow.source} ({flow.name}; {', '.join(flow.triggers) or 'no triggers'}): "
                     f"{len(flow.jobs)} job{'' if len(flow.jobs) == 1 else 's'}; aggregate gate: {gates}")
        for job in flow.jobs:
            facts = []
            if job.matrix:
                facts.append("run-time matrix" if job.matrix_size is None else f"matrix of {job.matrix_size}")
            if job.packed_by:
                facts.append(f"packed by '{job.packed_by}'")
            if job.test_commands:
                facts.append("runs " + ", ".join(job.test_commands))
            for provider, labels in job.runner_providers.items():
                facts.append(f"{provider}: " + ", ".join(labels))
            if facts:
                lines.append(f"  {job.id}: {'; '.join(facts)}")
        if flow.outside_gate:
            lines.append(f"  not behind the gate: {', '.join(flow.outside_gate)}")
    if report.suggestions:
        lines.append("Suggestions:")
    lines.extend(f"- {item.id}: {item.advice}\n  Evidence: {', '.join(item.evidence)}\n  Guide: {item.guide}" for item in report.suggestions)
    if not report.suggestions:
        lines.append("No suggestions from these checks. Review the full adoption checklist for uninspected capabilities.")
    if report.reviewed:
        lines.append(f"Reviewed in {REVIEWED_FILE} ({len(report.reviewed)}):")
        lines.extend(f"- {entry.suggestion.id} ({', '.join(entry.suggestion.evidence)}): {entry.decision.reason}"
                     for entry in report.reviewed)
    if report.stale_reviews:
        lines.append(f"Stale entries in {REVIEWED_FILE}; their finding is no longer reported, so delete them:")
        lines.extend(f"- {entry.suggestion} ({entry.evidence}){f' matching {entry.match!r}' if entry.match else ''}"
                     for entry in report.stale_reviews)
    if report.next_steps:
        lines.append("Next steps:")
        lines.extend(f"{index}. {step}" for index, step in enumerate(report.next_steps, start=1))
    lines.extend(f"Note: {item}" for item in report.limitations)
    return "\n".join(lines)
