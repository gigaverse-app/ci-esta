"""Extract and deduplicate historical runner sizing samples from saved CI reports."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from decimal import Decimal

from ci_esta.ci_observability.job_names import job_family
from ci_esta.ci_observability.models import (
    CiObservabilityReportV1,
    ObservedJobV1,
    RunnerSkuRateV1,
    TimingStatus,
)
from ci_esta.ci_observability.pricing import PUBLIC_FREE_SKUS
from ci_esta.ci_observability.providers import read_evidence
from ci_esta.ci_observability.providers.jog_api import JogEvidence, JogJobTelemetryV1, JogStepResourcesV1
from ci_esta.ci_observability.sizing.catalog import (
    charge_runner_spec,
    resolve_runner_spec,
    strip_sku_prefix,
)
from ci_esta.ci_observability.sizing.models import (
    JobSizingSampleV1,
    StepPhase,
    StepSizingSampleV1,
    WorkloadScope,
)
from ci_esta.measurements import ShardPoolMeasurement

_SETUP_STEP_RE = re.compile(
    r"^(?:"
    r"set up job"
    r"|run actions/checkout\b"
    r"|checkout\b"
    r"|check out\b"
    r"|setup[\s_-]"
    r"|set up\b"
    r"|run .*/setup-"
    r"|restore\b.*cache"
    r"|cache\b"
    r"|install\b"
    r"|sync\b.*(?:env|dep|uv|venv|package)"
    r"|uv sync\b"
    r"|download\b.*artifact"
    r"|configure\b"
    r"|login\b|log in\b"
    r"|pull\b.*image"
    r"|measure runner cpu"
    r")",
    re.IGNORECASE,
)

_TEARDOWN_STEP_RE = re.compile(
    r"^(?:"
    r"post\b"
    r"|complete job$"
    r"|upload\b.*artifact"
    r"|save\b.*cache"
    r"|cleanup\b|clean up\b"
    r"|teardown\b|tear down\b"
    r")",
    re.IGNORECASE,
)


def classify_step_phase(step_name: str) -> StepPhase:
    """Classify a GitHub Actions step into setup, teardown, or work."""
    cleaned = step_name.strip()
    if not cleaned:
        return StepPhase.UNKNOWN
    if _TEARDOWN_STEP_RE.search(cleaned):
        return StepPhase.TEARDOWN
    if _SETUP_STEP_RE.search(cleaned):
        return StepPhase.SETUP
    return StepPhase.WORK


def _infer_report_privacy(report: CiObservabilityReportV1) -> bool | None:
    for entry in report.runner_cost.by_sku:
        if entry.sku.startswith("github_public_"):
            return False
        base = strip_sku_prefix(entry.sku)
        if entry.sku.startswith("github_20261024_") and base in PUBLIC_FREE_SKUS and entry.usd_per_minute > 0:
            return True
    return None


def _recorded_rates(report: CiObservabilityReportV1) -> tuple[list[RunnerSkuRateV1], dict[str, tuple[str, str, Decimal]]]:
    """Return non-plugin recorded SKU rates plus plugin-recorded (provider, raw_sku, usd_per_minute) by label."""
    rates: list[RunnerSkuRateV1] = []
    plugin_recorded: dict[str, tuple[str, str, Decimal]] = {}
    seen: set[str] = set()
    for entry in report.runner_cost.by_sku:
        if entry.runner_label in seen:
            continue
        seen.add(entry.runner_label)
        if ":" in entry.sku:
            provider, _, raw_sku = entry.sku.partition(":")
            plugin_recorded[entry.runner_label] = (provider, raw_sku, entry.usd_per_minute)
            continue
        rates.append(
            RunnerSkuRateV1(
                sku=entry.sku,
                runner_label=entry.runner_label,
                usd_per_minute=entry.usd_per_minute,
            )
        )
    return rates, plugin_recorded


def _report_workload_scope(report: CiObservabilityReportV1) -> WorkloadScope:
    if report.work_selection is not None:
        ws = report.work_selection
        if ws.fallback:
            return WorkloadScope.FULL
        if any(
            item.decision != "run"
            or (item.execution is not None and item.execution.mode in {"scoped", "none", "reused"})
            for item in ws.decisions
        ):
            return WorkloadScope.SELECTED
        if all(
            item.decision == "run" and item.execution is not None and item.execution.mode == "full"
            for item in ws.decisions
        ):
            return WorkloadScope.FULL
    ts = report.test_selection
    if ts is not None:
        if isinstance(ts, dict):
            explanation = ts.get("explanation")
            if isinstance(explanation, dict):
                sel, total = explanation.get("selected"), explanation.get("total")
                if isinstance(sel, int) and isinstance(total, int) and total > 0:
                    return WorkloadScope.FULL if sel >= total else WorkloadScope.SELECTED
        else:
            dumped = ts.model_dump(mode="python")
            explanation = dumped.get("explanation")
            if isinstance(explanation, dict):
                sel, total = explanation.get("selected"), explanation.get("total")
                if isinstance(sel, int) and isinstance(total, int) and total > 0:
                    return WorkloadScope.FULL if sel >= total else WorkloadScope.SELECTED
    ls = report.lane_selection
    if ls is not None:
        dumped = ls if isinstance(ls, dict) else ls.model_dump(mode="python")
        plan = dumped.get("plan")
        if isinstance(plan, dict) and isinstance(plan.get("lanes"), dict) and plan["lanes"]:
            lanes = plan["lanes"]
            if all(isinstance(v, bool) for v in lanes.values()):
                return WorkloadScope.FULL if all(lanes.values()) else WorkloadScope.SELECTED
    return WorkloadScope.UNKNOWN


def _merge_steps(
    job: ObservedJobV1,
    jog_telemetry: JogJobTelemetryV1 | None,
) -> list[StepSizingSampleV1]:
    jog_by_num: dict[int, JogStepResourcesV1] = (
        {step.step_number: step for step in jog_telemetry.steps} if jog_telemetry is not None else {}
    )
    merged: list[StepSizingSampleV1] = []
    seen_numbers: set[int] = set()

    for step in job.steps:
        if step.conclusion == "skipped":
            continue
        jog_step = jog_by_num.get(step.number)
        wall = step.wall_seconds if step.wall_seconds is not None else (jog_step.measured_seconds if jog_step else None)
        if wall is None:
            continue
        seen_numbers.add(step.number)
        merged.append(
            StepSizingSampleV1(
                step_number=step.number,
                step_name=step.name,
                phase=classify_step_phase(step.name),
                wall_seconds=wall,
                avg_cores=jog_step.avg_cores if jog_step else None,
                memory_peak_bytes=jog_step.memory_peak_bytes if jog_step else None,
                io_stall_seconds=jog_step.io_stall_seconds if jog_step else None,
            )
        )

    for number, jog_step in sorted(jog_by_num.items()):
        if number in seen_numbers:
            continue
        name = jog_step.step_name or f"step #{number}"
        merged.append(
            StepSizingSampleV1(
                step_number=number,
                step_name=name,
                phase=classify_step_phase(name),
                wall_seconds=jog_step.measured_seconds,
                avg_cores=jog_step.avg_cores,
                memory_peak_bytes=jog_step.memory_peak_bytes,
                io_stall_seconds=jog_step.io_stall_seconds,
            )
        )

    return merged


def _matching_shard_pool(job: ObservedJobV1, pools: Sequence[ShardPoolMeasurement]) -> ShardPoolMeasurement | None:
    exact = [pool for pool in pools if pool.pool == job.name]
    if len(exact) == 1:
        return exact[0]
    fam = job_family(job.name)
    by_family = [pool for pool in pools if job_family(pool.pool) == fam]
    if len(by_family) == 1:
        return by_family[0]
    return None


def _sample_completeness_key(sample: JobSizingSampleV1) -> tuple[int, int, int, float, int, int, float]:
    """Deterministic preference order when deduplicating the same (repo, run_id, job_id, attempt)."""
    return (
        1 if sample.status == "completed" else 0,
        1 if sample.cost_is_authoritative else 0,
        1 if sample.effective_memory_peak_bytes is not None else 0,
        sample.covered_cpu_seconds or 0.0,
        1 if sample.critical_path_complete else 0,
        len(sample.steps),
        sample.observed_at.timestamp() if sample.observed_at is not None else 0.0,
    )


def deduplicate_samples(samples: Iterable[JobSizingSampleV1]) -> list[JobSizingSampleV1]:
    """Deduplicate samples by (repository, run_id, job_id, run_attempt) in a permutation-invariant way.

    INVARIANT: Feeding the same reports in any order or repeating reports produces
    the exact same deduplicated sample list.
    """
    best_by_key: dict[tuple[str, int, int, int], JobSizingSampleV1] = {}
    for sample in samples:
        key = (sample.repository, sample.run_id, sample.job_id, sample.run_attempt)
        existing = best_by_key.get(key)
        if existing is None or _sample_completeness_key(sample) > _sample_completeness_key(existing):
            best_by_key[key] = sample
    return sorted(
        best_by_key.values(),
        key=lambda item: (
            item.repository,
            item.workflow_name,
            item.job_name,
            item.run_id,
            item.run_attempt,
            item.job_id,
        ),
    )


def _extract_job_sample(
    report: CiObservabilityReportV1,
    job: ObservedJobV1,
    *,
    jog: JogJobTelemetryV1 | None,
    shard_pools: Sequence[ShardPoolMeasurement],
    cp_slacks: dict[str, float],
    cp_exec_set: set[str],
    cp_obs_set: set[str],
    effective_rates: Sequence[RunnerSkuRateV1],
    plugin_recorded: dict[str, tuple[str, str, Decimal]],
    effective_private: bool | None,
    pricing_plugins: tuple[str, ...],
    scope: WorkloadScope,
    has_explicit_rates: bool,
) -> JobSizingSampleV1:
    cpu = job.cpu_allocation
    labels = [jog.size] if (jog is not None and not job.runner_labels) else list(job.runner_labels)
    recorded_plugin = plugin_recorded.get(labels[0]) if len(labels) == 1 else None
    spec = resolve_runner_spec(
        labels,
        runner_name=job.runner_name,
        rates=effective_rates,
        repository_private=effective_private,
        pricing_plugins=pricing_plugins,
        observed_cores=cpu.cores if cpu is not None else None,
        observed_memory_limit_bytes=jog.memory_limit_bytes if jog is not None else None,
        explicit_sku=recorded_plugin[1] if recorded_plugin else None,
    )
    if recorded_plugin is not None and not has_explicit_rates and spec.usd_per_minute != recorded_plugin[2]:
        spec = spec.model_copy(update={"usd_per_minute": recorded_plugin[2]})

    covered_cpu: float | None = None
    used_core_s: float | None = None
    peak_cores: float | None = None
    if jog is not None and jog.covered_seconds > 0 and jog.used_core_seconds is not None:
        covered_cpu = min(jog.covered_seconds, job.wall_seconds) if job.wall_seconds else jog.covered_seconds
        used_core_s = jog.used_core_seconds * covered_cpu / jog.covered_seconds if jog.covered_seconds > 0 else jog.used_core_seconds
        peak_cores = jog.peak_cores
    elif cpu is not None and cpu.covered_seconds > 0 and cpu.used_core_seconds is not None:
        covered_cpu = cpu.covered_seconds
        used_core_s = cpu.used_core_seconds
        peak_cores = cpu.peak_sampled_cores
    elif jog is not None and jog.peak_cores is not None:
        peak_cores = jog.peak_cores

    wall_seconds = job.wall_seconds if job.timing_status == TimingStatus.COMPLETE else None
    billed_seconds = jog.billed_seconds if jog is not None else wall_seconds
    billed_cost = jog.billed_cost_usd if jog is not None else None
    estimated_cost = charge_runner_spec(spec, wall_seconds) if wall_seconds is not None else None

    pool = _matching_shard_pool(job, shard_pools)
    slot_occupancy = pool.active_seconds / pool.capacity_seconds if pool is not None and pool.capacity_seconds > 0 else None
    is_latest = job.parent_run_attempt is None and job.run_attempt == report.provenance.run_attempt
    cp_slack = cp_slacks.get(job.name) if is_latest else None
    cp_found = cp_slack is not None

    return JobSizingSampleV1(
        repository=report.provenance.repository,
        workflow_name=report.provenance.workflow_name,
        run_id=job.source_run_id or report.provenance.run_id,
        job_id=job.job_id,
        run_attempt=job.run_attempt,
        job_name=job.name,
        job_family=job_family(job.name),
        status=job.status,
        conclusion=job.conclusion,
        started_at=job.started_at,
        completed_at=job.completed_at,
        observed_at=report.provenance.observed_at,
        wall_seconds=wall_seconds,
        billed_seconds=billed_seconds,
        queue_seconds=job.queue_seconds,
        runner_labels=list(job.runner_labels),
        runner_label=spec.runner_label,
        runner_name=job.runner_name,
        runner_group_name=job.runner_group_name,
        provider=spec.provider,
        sku=spec.sku,
        repository_private=effective_private,
        allocated_cores=spec.cores,
        covered_cpu_seconds=covered_cpu,
        used_core_seconds=used_core_s,
        peak_cores=peak_cores,
        memory_anon_peak_bytes=jog.memory_anon_peak_bytes if jog is not None else None,
        memory_peak_bytes=jog.memory_peak_bytes if jog is not None else None,
        memory_limit_bytes=spec.memory_limit_bytes,
        memory_kills=jog.memory_kills if jog is not None else 0,
        io_stall_seconds=jog.io_stall_seconds if jog is not None else None,
        billed_cost_usd=billed_cost,
        estimated_cost_usd=estimated_cost,
        cost_is_authoritative=billed_cost is not None,
        slot_occupancy=slot_occupancy,
        configured_shards=pool.configured_shards if pool is not None else None,
        critical_path_complete=cp_found,
        on_execution_path=(job.name in cp_exec_set) if cp_found else None,
        on_observed_path=(job.name in cp_obs_set) if cp_found else None,
        slack_seconds=cp_slack if cp_found else None,
        workload_scope=scope,
        steps=_merge_steps(job, jog),
    )


def extract_report_samples(
    report: CiObservabilityReportV1,
    *,
    rates: Sequence[RunnerSkuRateV1] = (),
    repository_private: bool | None = None,
    pricing_plugins: tuple[str, ...] = ("auto",),
) -> list[JobSizingSampleV1]:
    """Extract typed historical job sizing samples from one saved CiObservabilityReportV1."""
    effective_private = repository_private if repository_private is not None else _infer_report_privacy(report)
    recorded_rates, plugin_recorded = _recorded_rates(report)
    effective_rates = list(rates) if rates else recorded_rates
    scope = _report_workload_scope(report)

    jog_by_job_id: dict[int, JogJobTelemetryV1] = {}
    for evidence in read_evidence(report):
        if isinstance(evidence, JogEvidence):
            jog_by_job_id.update(evidence.jobs)

    shard_pools = [m for m in report.measurements if isinstance(m, ShardPoolMeasurement)]
    cp = report.critical_path if report.critical_path and report.critical_path.status == "complete" else None
    cp_slacks: dict[str, float] = {node.name: node.slack_seconds for node in cp.nodes} if cp is not None else {}
    cp_exec_set = set(cp.execution_path) if cp is not None else set()
    cp_obs_set = set(cp.observed_path) if cp is not None else set()

    return [
        _extract_job_sample(
            report,
            job,
            jog=jog_by_job_id.get(job.job_id),
            shard_pools=shard_pools,
            cp_slacks=cp_slacks,
            cp_exec_set=cp_exec_set,
            cp_obs_set=cp_obs_set,
            effective_rates=effective_rates,
            plugin_recorded=plugin_recorded,
            effective_private=effective_private,
            pricing_plugins=pricing_plugins,
            scope=scope,
            has_explicit_rates=bool(rates),
        )
        for job in report.billing_jobs
    ]


def extract_reports(
    reports: Iterable[CiObservabilityReportV1],
    *,
    rates: Sequence[RunnerSkuRateV1] = (),
    repository_private: bool | None = None,
    pricing_plugins: tuple[str, ...] = ("auto",),
) -> tuple[int, list[JobSizingSampleV1]]:
    """Extract and deduplicate samples across multiple saved reports.

    Returns ``(raw_sample_count, deduplicated_samples)``.
    """
    raw: list[JobSizingSampleV1] = []
    for report in reports:
        raw.extend(
            extract_report_samples(
                report,
                rates=rates,
                repository_private=repository_private,
                pricing_plugins=pricing_plugins,
            )
        )
    return len(raw), deduplicate_samples(raw)
