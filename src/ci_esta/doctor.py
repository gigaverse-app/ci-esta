"""Unified repository CI diagnosis (`ci-esta doctor`).

Combines:
1. Optional measured whole-run waste (`ci_observability.waste`) and intra-job step
   breakdown (`ci_observability.step_breakdown`) from saved `ci-esta runs` history
   (`--history`) or live GitHub Actions API collection (`--repository`),
2. High-impact static workflow bottlenecks (unguarded `services:` startup, missing
   `reuse-after-merge`),
3. Static adoption and workflow-waste inventory (`ci_esta.adoption`).

Invariants enforced in this module:
- I1 (measured-first ranking): Every measured finding (both whole-run waste and
  intra-job step bottlenecks) is ranked before static bottleneck and adoption findings,
  ordered strictly by `runner_seconds` descending (enforced by `_finding_sort_key()`).
- I2 (reuse existing owners): Delegates static inventory to `ci_esta.adoption.inspect()`,
  waste analysis to `ci_esta.ci_observability.waste.report.analyze()`, step breakdown to
  `ci_esta.ci_observability.step_breakdown.analyze_step_breakdown()`, and live GitHub
  collection/caching to `RunHistoryCollector`, `JobCache`, and `GitHubActionsClient`.
- I3 (CI drift-ratchet exit contract): `_exit_code()` returns `1` iff `--fail-on`
  matches a finding at or above the configured priority or `--fail-on-stale-reviews`
  sees `stale_review_count > 0`; operational/API/input errors return `2`; clean runs
  return `0`.
- I4 (never leak secrets): Tokens are resolved via `token_from_environment()` and never
  printed, logged, or embedded in reports or notes.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from ci_esta.adoption import REVIEWED_FILE, SUGGESTION_METADATA, AdoptionReport, Suggestion
from ci_esta.adoption import inspect as inspect_adoption
from ci_esta.ci_observability.github import GitHubGraphQLError, token_from_environment
from ci_esta.ci_observability.github_limits import GitHubRateLimitError
from ci_esta.ci_observability.run_history import JobDetail
from ci_esta.ci_observability.run_history_cli import (
    default_cache,
    moment,
    open_run_history_session,
    positive,
    serialize_run_line,
)
from ci_esta.ci_observability.step_breakdown import StepBreakdownV1, StepFindingV1, analyze_step_breakdown
from ci_esta.ci_observability.waste.amounts import dollars
from ci_esta.ci_observability.waste.causes import TITLES as WASTE_TITLES
from ci_esta.ci_observability.waste.code_history import GitReader
from ci_esta.ci_observability.waste.history import RunLineV1, is_unbilled, read_lines
from ci_esta.ci_observability.waste.models import Cause, FixV1, WasteReportV1
from ci_esta.ci_observability.waste.report import analyze as analyze_waste
from ci_esta.timing import format_duration
from ci_esta.workflow_contracts import is_ci_esta_action, normalize_uses_target

PROG = "ci-esta doctor"
DEFAULT_SINCE = "14d"
DEFAULT_HISTORY_LIMIT = 200
DEFAULT_API_URL = "https://api.github.com"

WASTE_FIX_COMMANDS: dict[Cause, str | None] = {
    Cause.SUPERSEDED: None,
    Cause.DUPLICATE_TRIGGER: None,
    Cause.SAME_CODE: "ci-esta add evidence-reuse",
    Cause.DOCUMENTATION_ONLY: None,
}

_EXTERNAL_GUARD_ACTIONS = frozenset({"gigaverse-app/pytest-selective/actions/plan-lanes"})
_STALE_CHECKOUT_FACTS = frozenset({"commits", "shallow", "default_tip"})


class Priority(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class FindingSource(StrEnum):
    MEASURED = "measured"
    BOTTLENECK = "bottleneck"
    ADOPTION = "adoption"


class HealthStatus(StrEnum):
    HEALTHY = "healthy"
    NEEDS_ATTENTION = "needs_attention"


class DoctorFindingV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    rank: int
    id: str
    source: FindingSource
    priority: Priority
    title: str
    advice: str
    evidence: list[str]
    runner_seconds: float | None = None
    billed_minutes: int | None = None
    estimated_cost_usd: Decimal | None = None
    runs: int | None = None
    jobs: int | None = None
    command: str | None = None
    guide: str | None = None


class HistorySummaryV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    repository: str
    runs: int
    jobs: int
    used_runner_seconds: float
    saving_runner_seconds: float
    saving_billed_minutes: int
    saving_cost_usd: Decimal | None = None


class DoctorReportV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["ci-esta/doctor/v1"] = "ci-esta/doctor/v1"
    status: HealthStatus
    root: str
    inspected_files: int
    high_priority_count: int
    stale_review_count: int = 0
    findings: list[DoctorFindingV1] = Field(default_factory=list)
    history: HistorySummaryV1 | None = None
    step_breakdown: StepBreakdownV1 | None = None
    next_steps: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


_PRIORITY_ORDER: dict[Priority, int] = {
    Priority.HIGH: 0,
    Priority.MEDIUM: 1,
    Priority.LOW: 2,
}

_SOURCE_ORDER: dict[FindingSource, int] = {
    FindingSource.MEASURED: 0,
    FindingSource.BOTTLENECK: 1,
    FindingSource.ADOPTION: 2,
}


def _is_guard_action(uses: str) -> bool:
    return (
        is_ci_esta_action(uses, "resolve-lane-evidence")
        or is_ci_esta_action(uses, "plan-work")
        or normalize_uses_target(uses) in _EXTERNAL_GUARD_ACTIONS
    )


def _detect_service_bottlenecks(adoption: AdoptionReport) -> list[DoctorFindingV1]:
    """Detect jobs starting service containers (e.g. postgres) without selection or reuse guards."""
    guarded_workflows = {action.source for action in adoption.actions if _is_guard_action(action.uses)}
    findings: list[DoctorFindingV1] = []
    for flow in adoption.workflows:
        if not ({"pull_request", "push"} & set(flow.triggers)):
            continue
        affected = [
            f"'{job.id}' ({', '.join(job.services)})"
            for job in flow.jobs
            if job.services and not (flow.source in guarded_workflows and job.has_admission_guard)
        ]
        if affected:
            findings.append(DoctorFindingV1(
                rank=0,
                id="service-container-overhead",
                source=FindingSource.BOTTLENECK,
                priority=Priority.HIGH,
                title=f"Service container initialization overhead in {flow.source}",
                advice=(
                    f"{flow.source}: {', '.join(affected)} start service container(s) on every run without "
                    "evidence reuse or lane selection guarding the job. Gate the job with `resolve-lane-evidence` "
                    "or `plan-work` so unaffected runs skip container startup."
                ),
                evidence=[flow.source],
                command="ci-esta add evidence-reuse",
            ))
    return findings


def _detect_missing_reuse_after_merge(adoption: AdoptionReport) -> list[DoctorFindingV1]:
    """Detect push+PR workflows that do not enable `reuse-after-merge`."""
    evidence_by_workflow: dict[str, list[str]] = {}
    for action in adoption.actions:
        if is_ci_esta_action(action.uses, "resolve-lane-evidence"):
            flag = str(action.inputs.get("reuse-after-merge", "")).lower()
            evidence_by_workflow.setdefault(action.source, []).append(flag)

    findings: list[DoctorFindingV1] = []
    for flow in adoption.workflows:
        if not (flow.runs_tests and "pull_request" in flow.triggers and "push" in flow.triggers):
            continue
        flags = evidence_by_workflow.get(flow.source, [])
        if any(flag == "true" for flag in flags):
            continue
        if flags:
            advice = (
                f"{flow.source}: wires `resolve-lane-evidence` on a push + pull_request workflow without "
                "`reuse-after-merge: 'true'`, so post-merge branch pushes rerun passing PR lanes. Enable "
                "`reuse-after-merge: 'true'` with complete `input-paths` and the PR evidence marker step."
            )
        else:
            advice = (
                f"{flow.source}: runs tests on both `pull_request` and `push` without `resolve-lane-evidence` "
                "and `reuse-after-merge: 'true'`, so merging a passing PR reruns identical work on the default branch."
            )
        findings.append(DoctorFindingV1(
            rank=0,
            id="missing-reuse-after-merge",
            source=FindingSource.BOTTLENECK,
            priority=Priority.MEDIUM,
            title=f"Missing post-merge evidence reuse in {flow.source}",
            advice=advice,
            evidence=[flow.source],
            command="ci-esta add evidence-reuse",
        ))
    return findings


def _from_adoption(suggestions: Sequence[Suggestion]) -> list[DoctorFindingV1]:
    findings: list[DoctorFindingV1] = []
    for item in suggestions:
        meta = SUGGESTION_METADATA.get(item.id)
        priority = Priority(meta.priority) if meta is not None else Priority.MEDIUM
        title = meta.title if meta is not None else item.id.replace("-", " ").capitalize()
        command = meta.fix_command if meta is not None else None
        findings.append(
            DoctorFindingV1(
                rank=0,
                id=item.id,
                source=FindingSource.ADOPTION,
                priority=priority,
                title=title,
                advice=item.advice,
                evidence=list(item.evidence),
                command=command,
                guide=item.guide,
            )
        )
    return findings


def _from_waste(fixes: Sequence[FixV1]) -> list[DoctorFindingV1]:
    return [
        DoctorFindingV1(
            rank=0,
            id=f"waste:{fix.cause.value}",
            source=FindingSource.MEASURED,
            priority=Priority.HIGH,
            title=f"{WASTE_TITLES[fix.cause]} in {fix.workflow}",
            advice=fix.advice,
            evidence=[fix.workflow],
            runner_seconds=fix.saves.runner_seconds,
            billed_minutes=fix.saves.billed_minutes,
            estimated_cost_usd=fix.saves.estimated_cost_usd,
            runs=fix.runs,
            jobs=fix.jobs,
            command=WASTE_FIX_COMMANDS.get(fix.cause),
        )
        for fix in fixes
        if fix.saves.runner_seconds > 0
    ]


def _format_step_finding(item: StepFindingV1) -> tuple[Priority, str, str, str | None]:
    if item.id == "container-init-overhead":
        median_value = item.median_seconds or 0.0
        return (
            Priority.HIGH,
            "Container initialization burns significant runner time",
            (
                f"Container startup steps took a {median_value:.1f}s median per job "
                f"({item.total_seconds:.0f}s total across {item.jobs:,} job(s)). "
                "Replace heavy Docker service containers with `gigaverse-app/ci-esta/actions/setup-native-postgres@v1` "
                "(or another runner-local native service) where applicable, or gate the job with "
                "`resolve-lane-evidence` so unaffected runs skip container startup."
            ),
            "ci-esta add evidence-reuse",
        )
    if item.id == "setup-dominated-ci":
        share_pct = (item.share or 0.0) * 100.0
        tests_pct = (item.tests_share or 0.0) * 100.0
        tests_sec = item.tests_seconds or 0.0
        return (
            Priority.HIGH,
            "Non-test setup dominates measured step time",
            (
                f"Containers, environment setup/install, and caching consumed {share_pct:.1f}% "
                f"({item.total_seconds:.0f}s of {item.total_step_seconds:.0f}s across {item.jobs:,} job(s)), "
                f"while tests and checks accounted for {tests_pct:.1f}% ({tests_sec:.0f}s). "
                "Caching, native services/containers, or packing jobs onto fewer runners will beat test selection."
            ),
            None,
        )
    share_pct = (item.share or 0.0) * 100.0
    return (
        Priority.MEDIUM,
        "Cache restore and save steps consume a large share of CI time",
        (
            f"Cache steps consumed {share_pct:.1f}% ({item.total_seconds:.0f}s of "
            f"{item.total_step_seconds:.0f}s across {item.jobs:,} job(s)). "
            "Measure cold vs warm cache hit rates and trim oversized cache paths or split volatile entries."
        ),
        None,
    )


def _from_step_findings(findings: Sequence[StepFindingV1]) -> list[DoctorFindingV1]:
    result: list[DoctorFindingV1] = []
    for item in findings:
        if item.total_seconds <= 0:
            continue
        priority, title, advice, command = _format_step_finding(item)
        result.append(
            DoctorFindingV1(
                rank=0,
                id=item.id,
                source=FindingSource.MEASURED,
                priority=priority,
                title=title,
                advice=advice,
                evidence=list(item.evidence),
                runner_seconds=item.total_seconds,
                runs=item.runs,
                jobs=item.jobs,
                command=command,
            )
        )
    return result


def _finding_sort_key(item: DoctorFindingV1) -> tuple[object, ...]:
    """Invariant I1: measured avoidable waste first, then measured intra-job overhead, then static by priority."""
    if item.source is FindingSource.MEASURED:
        # Proven avoidable waste (`waste:*`) ranks ahead of raw intra-job overhead findings so
        # total observed setup/container time never outranks directly avoidable runner minutes.
        measured_tier = 0 if item.id.startswith("waste:") else 1
        return (
            measured_tier,
            -(item.runner_seconds or 0.0),
            -(item.billed_minutes or 0),
            item.id,
            tuple(item.evidence),
        )
    return (
        2,
        _PRIORITY_ORDER[item.priority],
        _SOURCE_ORDER[item.source],
        item.id,
        tuple(item.evidence),
    )


def _resolve_since(since: datetime | str | None) -> datetime:
    if isinstance(since, datetime):
        return since
    raw = DEFAULT_SINCE if since is None else since
    try:
        return moment(raw)
    except argparse.ArgumentTypeError as error:
        raise ValueError(str(error)) from None


def _collect_live_lines(
    repository: str,
    *,
    since: datetime,
    limit: int,
    cache_dir: Path,
    api_url: str,
    token: str,
    transport: httpx.BaseTransport | None = None,
) -> list[RunLineV1]:
    """Collect recent runs with runner/step details via RunHistoryCollector + JobCache (Invariant I2 & I4)."""
    notify = lambda message: print(f"{PROG}: {message}", file=sys.stderr, flush=True)  # noqa: E731
    with open_run_history_session(
        repository,
        token,
        api_url,
        cache_dir,
        transport=transport,
        notify=notify,
    ) as (client, collector, _meter):
        runs = client.runs_created_between(since, datetime.now(timezone.utc), limit=limit)
        collected = collector.with_jobs(runs, JobDetail.RUNNERS)
    return [RunLineV1.model_validate(serialize_run_line(repository, item)) for item in collected]


def _analyze_run_lines(
    root: Path,
    lines: Sequence[RunLineV1],
    *,
    default_branch: str | None = None,
) -> tuple[WasteReportV1, StepBreakdownV1 | None, list[str]]:
    notes: list[str] = []
    reader: GitReader | None
    try:
        reader = GitReader(root)
    except ValueError:
        reader = None
        notes.append(
            f"{root} is not a Git checkout; commit-level history checks (documentation-only and merged tree reuse) were skipped."
        )
    waste_report = analyze_waste(lines, reader=reader, default_branch=default_branch)
    for fact in waste_report.missing:
        notes.append(f"{fact.detail} Remedy: {fact.remedy}" if fact.remedy else fact.detail)
    if any(fact.fact in _STALE_CHECKOUT_FACTS for fact in waste_report.missing):
        notes.append(
            "Checkout is missing commits from run history; run `git fetch origin` so commit-level reuse checks "
            "(same-code and documentation-only savings) are not silently reported as 0s."
        )
    breakdown = analyze_step_breakdown(lines)
    return waste_report, breakdown, notes


def diagnose(
    root: Path = Path("."),
    *,
    history: Path | Sequence[Path] | None = None,
    repository: str | None = None,
    since: datetime | str | None = None,
    limit: int = DEFAULT_HISTORY_LIMIT,
    cache_dir: Path | None = None,
    api_url: str = DEFAULT_API_URL,
    token: str | None = None,
    transport: httpx.BaseTransport | None = None,
    default_branch: str | None = None,
    ignore: set[str] | None = None,
) -> DoctorReportV1:
    """Run unified static + optional saved/live-history CI diagnosis (Invariants I1, I2 & I4)."""
    history_paths: list[Path]
    if history is None:
        history_paths = []
    elif isinstance(history, Path):
        history_paths = [history]
    else:
        history_paths = list(history)

    if history_paths and repository:
        raise ValueError("Specify either --history or --repository, not both.")

    ignored = ignore or set()
    resolved_root = root.resolve()
    # Evaluate adoption reviews against the full finding set so `--ignore` never turns
    # an active `.github/ci-esta-reviewed.yaml` decision into a false stale review.
    adoption = inspect_adoption(resolved_root)

    raw_findings: list[DoctorFindingV1] = []
    limitations = list(adoption.limitations)
    history_summary: HistorySummaryV1 | None = None
    step_breakdown: StepBreakdownV1 | None = None

    run_lines: list[RunLineV1] | None = None
    if history_paths:
        run_lines = read_lines([str(path) for path in history_paths], sys.stdin)
    elif repository:
        resolved_token = token if token is not None else token_from_environment(PROG)
        if resolved_token is None:
            raise ValueError("no GitHub token configured")
        collected = _collect_live_lines(
            repository,
            since=_resolve_since(since),
            limit=limit,
            cache_dir=cache_dir or default_cache(),
            api_url=api_url,
            token=resolved_token,
            transport=transport,
        )
        if any(not is_unbilled(line.run) and line.run.status == "completed" for line in collected):
            run_lines = collected
        else:
            limitations.append(
                f"No completed runs found for {repository} in the requested window; live waste and step breakdown were skipped."
            )

    if run_lines is not None:
        waste_report, step_breakdown, history_notes = _analyze_run_lines(
            resolved_root, run_lines, default_branch=default_branch
        )
        limitations.extend(history_notes)
        history_summary = HistorySummaryV1(
            repository=waste_report.repository,
            runs=waste_report.runs,
            jobs=waste_report.jobs,
            used_runner_seconds=waste_report.used.runner_seconds,
            saving_runner_seconds=waste_report.saving.runner_seconds,
            saving_billed_minutes=waste_report.saving.billed_minutes,
            saving_cost_usd=waste_report.saving.estimated_cost_usd,
        )
        raw_findings.extend(_from_waste(waste_report.fixes))
        if step_breakdown is not None:
            raw_findings.extend(_from_step_findings(step_breakdown.findings))

    raw_findings.extend(_detect_service_bottlenecks(adoption))
    raw_findings.extend(_detect_missing_reuse_after_merge(adoption))
    raw_findings.extend(_from_adoption(adoption.suggestions))

    filtered = [item for item in raw_findings if item.id not in ignored]
    ordered = sorted(filtered, key=_finding_sort_key)
    ranked = [item.model_copy(update={"rank": index}) for index, item in enumerate(ordered, start=1)]

    high_priority_count = sum(item.priority is Priority.HIGH for item in ranked)
    status = HealthStatus.HEALTHY if high_priority_count == 0 else HealthStatus.NEEDS_ATTENTION

    return DoctorReportV1(
        status=status,
        root=str(resolved_root),
        inspected_files=len(adoption.files),
        high_priority_count=high_priority_count,
        stale_review_count=len(adoption.stale_reviews),
        findings=ranked,
        history=history_summary,
        step_breakdown=step_breakdown,
        next_steps=list(adoption.next_steps),
        limitations=list(dict.fromkeys(limitations)),
    )


def _format_seconds(seconds: float) -> str:
    whole = f"{seconds:g}s"
    if seconds >= 60:
        return f"{format_duration(seconds)} ({whole})"
    return whole


def _render_step_breakdown(breakdown: StepBreakdownV1) -> list[str]:
    if breakdown.total_step_seconds <= 0 and breakdown.total_queue_seconds is None:
        return []
    queue_part = ""
    if breakdown.total_queue_seconds is not None and breakdown.median_queue_seconds is not None:
        queue_part = (
            f"; queue time: {_format_seconds(breakdown.total_queue_seconds)} "
            f"(median {_format_seconds(breakdown.median_queue_seconds)} across {breakdown.jobs_with_queue:,} job(s))"
        )
    lines = [
        "",
        "## Step breakdown",
        "",
        (
            f"Measured across {breakdown.runs:,} run(s), {breakdown.jobs_with_steps:,} job(s) with steps "
            f"(total step time: {_format_seconds(breakdown.total_step_seconds)}{queue_part})."
        ),
    ]
    if breakdown.total_step_seconds > 0:
        lines.extend([
            "",
            "| Bucket | Time | Share | Steps | Jobs |",
            "| --- | ---: | ---: | ---: | ---: |",
        ])
        for row in breakdown.buckets:
            lines.append(
                f"| {row.bucket.value} | {_format_seconds(row.seconds)} | {row.share * 100:.1f}% "
                f"| {row.step_count:,} | {row.job_count:,} |"
            )
    return lines


def render(report: DoctorReportV1) -> str:
    """Render a unified human-readable Markdown diagnosis report."""
    lines = ["# CI-esta doctor", ""]
    if report.status is HealthStatus.HEALTHY:
        if not report.findings:
            lines.append(
                f"Status: **healthy** — 0 findings across {report.inspected_files} workflow/action file(s)."
            )
        else:
            lines.append(
                f"Status: **healthy** — 0 high-priority findings "
                f"({len(report.findings)} optional advisory suggestion(s) across {report.inspected_files} file(s))."
            )
    else:
        lines.append(
            f"Status: **needs attention** — {report.high_priority_count} high-priority finding(s) "
            f"({len(report.findings)} total across {report.inspected_files} file(s))."
        )

    if report.stale_review_count > 0:
        lines.append(
            f"Stale reviews: {report.stale_review_count} entry/entries in `{REVIEWED_FILE}` no longer match any finding."
        )

    if report.history is not None:
        h = report.history
        cost_part = f", est. {dollars(h.saving_cost_usd, True)}" if h.saving_cost_usd is not None else ""
        lines.append(
            f"Run history ({h.repository}): {h.runs:,} completed run(s), {h.jobs:,} job(s), "
            f"{_format_seconds(h.used_runner_seconds)} used; "
            f"avoidable waste up to {_format_seconds(h.saving_runner_seconds)} "
            f"({h.saving_billed_minutes:,} billed min{cost_part})."
        )

    if report.step_breakdown is not None:
        lines.extend(_render_step_breakdown(report.step_breakdown))

    if report.findings:
        lines.extend(["", "## Ranked findings", ""])
        for item in report.findings:
            impact = ""
            if item.runner_seconds is not None:
                details = [_format_seconds(item.runner_seconds)]
                if item.billed_minutes is not None:
                    details.append(f"{item.billed_minutes:,} billed min")
                if item.runs is not None:
                    details.append(f"{item.runs:,} run(s)")
                if item.jobs is not None and not item.id.startswith("waste:"):
                    details.append(f"{item.jobs:,} job(s)")
                prefix = "saves up to" if item.id.startswith("waste:") else "measured"
                impact = f" — {prefix} {', '.join(details)}"
            lines.append(f"{item.rank}. **[{item.priority.value}]** `{item.id}` ({item.source.value}): {item.title}{impact}")
            lines.append(f"   {item.advice}")
            if item.evidence:
                lines.append(f"   Evidence: {', '.join(item.evidence)}")
            if item.command:
                lines.append(f"   Fix: `{item.command}`")
    else:
        lines.extend(["", "No actionable CI issues detected."])

    if report.history is None and report.findings:
        lines.extend([
            "",
            "Tip: run `ci-esta doctor --root . --repository OWNER/REPO` directly, or save recent runs with "
            "`ci-esta runs --repository OWNER/REPO --runners --since 14d > runs.jsonl` "
            "and re-run `ci-esta doctor --root . --history runs.jsonl` to rank findings by measured runner seconds.",
        ])

    if report.limitations:
        lines.extend(["", "## Notes", ""])
        lines.extend(f"- {note}" for note in report.limitations)

    return "\n".join(lines) + "\n"


def _exit_code(
    report: DoctorReportV1,
    *,
    fail_on: Priority | None,
    fail_on_stale_reviews: bool,
) -> int:
    """Enforce CI drift-ratchet exit codes (Invariant I3)."""
    if fail_on is not None:
        threshold = _PRIORITY_ORDER[fail_on]
        if any(_PRIORITY_ORDER[item.priority] <= threshold for item in report.findings):
            return 1
    if fail_on_stale_reviews and report.stale_review_count > 0:
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description=(
            "Diagnose CI workflows in one command: combines optional measured run waste and step breakdowns "
            "(--history or live --repository), high-impact workflow bottlenecks, and static adoption checks "
            "into one ranked report."
        ),
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root to inspect (default: .)")
    parser.add_argument(
        "--history",
        type=Path,
        action="append",
        default=[],
        metavar="PATH",
        help="Path to JSONL output from `ci-esta runs` (repeat for multiple files)",
    )
    parser.add_argument("--repository", default=None, metavar="OWNER/REPO", help="Collect live GitHub Actions history for OWNER/REPO")
    parser.add_argument(
        "--since",
        type=moment,
        default=DEFAULT_SINCE,
        metavar="WHEN",
        help=f"Live history lookback period (e.g. 24h, 14d) or UTC ISO date/time (default: {DEFAULT_SINCE})",
    )
    parser.add_argument(
        "--limit",
        type=positive,
        default=DEFAULT_HISTORY_LIMIT,
        metavar="N",
        help=f"Maximum newest runs to collect in --repository mode (default: {DEFAULT_HISTORY_LIMIT})",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=default_cache(),
        metavar="PATH",
        help="Cache directory for live run history (default: %(default)s)",
    )
    parser.add_argument("--api-url", default=DEFAULT_API_URL, help="GitHub API base URL (default: %(default)s)")
    parser.add_argument("--default-branch", default=None, help="Default branch name for history waste analysis")
    parser.add_argument("--ignore", action="append", default=[], metavar="FINDING_ID", help="Finding ID to ignore")
    parser.add_argument(
        "--fail-on",
        choices=[level.value for level in Priority],
        default=None,
        help="Exit 1 if any finding is at or above this priority (high, medium, low)",
    )
    parser.add_argument(
        "--fail-on-stale-reviews",
        action="store_true",
        help=f"Exit 1 if {REVIEWED_FILE} contains stale review entries",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    return parser


def main(argv: list[str] | None = None, *, transport: httpx.BaseTransport | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.history and args.repository:
        parser.error("--history and --repository cannot be used together")
    token: str | None = None
    if args.repository:
        token = token_from_environment(PROG)
        if token is None:
            return 2
    try:
        report = diagnose(
            args.root,
            history=args.history or None,
            repository=args.repository,
            since=args.since,
            limit=args.limit,
            cache_dir=args.cache_dir,
            api_url=args.api_url,
            token=token,
            transport=transport,
            default_branch=args.default_branch,
            ignore=set(args.ignore),
        )
    except subprocess.CalledProcessError as error:
        print(f"{PROG}: git failed: {(error.stderr or '').strip()}", file=sys.stderr)
        return 2
    except (OSError, ValueError, GitHubRateLimitError, GitHubGraphQLError, httpx.HTTPError) as error:
        print(f"{PROG}: {error}", file=sys.stderr)
        return 2

    print(report.model_dump_json(indent=2) if args.json else render(report), end="\n" if args.json else "")
    return _exit_code(
        report,
        fail_on=Priority(args.fail_on) if args.fail_on is not None else None,
        fail_on_stale_reviews=args.fail_on_stale_reviews,
    )


if __name__ == "__main__":
    raise SystemExit(main())
