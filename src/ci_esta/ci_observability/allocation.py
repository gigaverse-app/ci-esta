"""CPU reservations and measured counter intervals for completed CI jobs."""
import json
import math
import re
from collections.abc import Callable, Iterator, Set
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from itertools import pairwise

import httpx
from pydantic import BaseModel

from ci_esta.ci_observability import markdown
from ci_esta.ci_observability.models import (
    CpuScope,
    CpuSource,
    ObservedJobV1,
    ObservedStepV1,
    RunnerCpuAllocation,
    RunnerSkuRateV1,
    StepCpuAllocation,
)
from ci_esta.ci_observability.pricing import GITHUB_SKU_PRICES, STANDARD_LABEL_SKUS, matching_rate, standard_cores
from ci_esta.ci_observability.providers import PluginRate
from ci_esta.ci_observability.providers.base import JobEvidence


class CounterSeries(BaseModel):
    values: list[tuple[float, float]]


class QueryData(BaseModel):
    result: list[CounterSeries]


class QueryResponse(BaseModel):
    data: QueryData


def _measure_interval(
    counter: CounterSeries, start: float, end: float
) -> tuple[float, float | None, float | None, tuple[float, float] | None]:
    """Interpolate only between consecutive usable scrapes. Never extrapolate.

    Returns (covered_seconds, used_core_seconds, peak_sampled_cores, peak_interval).
    """
    covered = 0.0
    used: float | None = None
    peak: float | None = None
    peak_window: tuple[float, float] | None = None
    for (t0, v0), (t1, v1) in pairwise(counter.values):
        clip_start, clip_end = max(t0, start), min(t1, end)
        overlap = clip_end - clip_start
        if overlap <= 0 or not 0 < t1 - t0 <= 75 or not 0 <= v0 <= v1 or not math.isfinite(v1):
            continue
        cores = (v1 - v0) / (t1 - t0)
        covered += overlap
        used = (used or 0.0) + cores * overlap
        if peak is None or cores > peak:
            peak = cores
            peak_window = (clip_start, clip_end)
    return covered, used, peak, peak_window


def measure(counter: CounterSeries, start: float, end: float, allocation: RunnerCpuAllocation) -> None:
    """Interpolate only between consecutive usable scrapes. Never extrapolate."""
    covered, used, peak, _ = _measure_interval(counter, start, end)
    if covered <= 0:
        return
    allocation.covered_seconds += covered
    if used is not None:
        allocation.used_core_seconds = (allocation.used_core_seconds or 0.0) + used
    if peak is not None:
        allocation.peak_sampled_cores = max(peak, allocation.peak_sampled_cores or 0.0)


def _measure_series_with_steps(
    series: CounterSeries, job: ObservedJobV1, start: float, end: float, allocation: RunnerCpuAllocation
) -> None:
    """Measure whole-job and per-step CPU from one timestamped counter series."""
    covered, used, peak, peak_window = _measure_interval(series, start, end)
    if covered <= 0:
        return
    allocation.covered_seconds += covered
    if used is not None:
        allocation.used_core_seconds = (allocation.used_core_seconds or 0.0) + used
    if peak is not None and (allocation.peak_sampled_cores is None or peak > allocation.peak_sampled_cores):
        allocation.peak_sampled_cores = peak
        allocation.peak_scope = CpuScope.JOB
        allocation.peak_source = CpuSource.PROMETHEUS
        allocation.peak_step_number = None
        allocation.peak_step_name = None
    allocation.coverage_scope = CpuScope.JOB
    allocation.source = CpuSource.PROMETHEUS
    step_windows: list[tuple[ObservedStepV1, float, float]] = []
    measured_steps: list[StepCpuAllocation] = []
    for step in job.steps:
        if step.conclusion == "skipped" or not step.started_at or not step.completed_at:
            continue
        s_start = max(step.started_at.timestamp(), start)
        s_end = min(step.completed_at.timestamp(), end)
        if s_end <= s_start:
            continue
        step_windows.append((step, s_start, s_end))
        s_cov, s_used, s_peak, _ = _measure_interval(series, s_start, s_end)
        if s_cov > 0:
            measured_steps.append(
                StepCpuAllocation(
                    step_number=step.number,
                    step_name=step.name,
                    covered_seconds=round(s_cov, 3),
                    used_core_seconds=round(s_used, 6) if s_used is not None else None,
                    peak_sampled_cores=round(s_peak, 3) if s_peak is not None else None,
                    source=CpuSource.PROMETHEUS,
                )
            )
    if measured_steps:
        allocation.steps = measured_steps
    # Attribute the job peak to a step only when the peak scrape falls strictly inside one step.
    if peak_window is not None and allocation.peak_sampled_cores == peak:
        overlapping = [
            (step, s_start, s_end)
            for step, s_start, s_end in step_windows
            if min(s_end, peak_window[1]) > max(s_start, peak_window[0])
        ]
        if len(overlapping) == 1:
            step, s_start, s_end = overlapping[0]
            if s_start <= peak_window[0] and s_end >= peak_window[1]:
                allocation.peak_step_number = step.number
                allocation.peak_step_name = step.name


RESOURCE_LINE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T[\d:.]+Z) \[ci-test-resource\] "
    r"(?:(initial cpu\.stat|final cpu\.stat)$|(?:  |cpu\.stat )usage_usec (\d+)(?: .*)?$)", re.MULTILINE,
)


def resource_counters(log: str) -> Iterator[CounterSeries]:
    """Read each invocation of ci-esta-resources separately, including cancelled commands."""
    samples: list[tuple[float, float]] = []
    active = final = False
    for match in RESOURCE_LINE.finditer(log.replace("\r\n", "\n")):
        marker = match[2]
        if marker == "initial cpu.stat":
            if samples:
                yield CounterSeries(values=samples)
            samples = []
            active, final = True, False
        elif active and marker == "final cpu.stat":
            final = True
        elif active and match[3] is not None:
            time = datetime.fromisoformat(match[1]).timestamp()
            # Startup prints two reads in milliseconds. Log delivery is too
            # coarse to interpret such pairs as peaks in CPU usage.
            if not samples or time - samples[-1][0] >= 1:
                samples.append((time, int(match[3]) / 1_000_000))
            if final:
                yield CounterSeries(values=samples)
                samples = []
                active = final = False
    if samples:
        yield CounterSeries(values=samples)


JOB_CPU = re.compile(
    r"^(\S+Z) \[ci-esta-job-cpu\] start_ms=(\d{1,16}) end_ms=(\d{1,16}) used_usec=(\d{1,20})( scope=job-cgroup)?\r?$", re.MULTILINE,
)


def measure_job_counter(job: ObservedJobV1, names: Set[str], log: str, allocation: RunnerCpuAllocation,
                        *, job_cgroup: bool) -> None:
    # GitHub reports step bounds to the second. Each reading must fall in the
    # main step and its own post step. Multiple invocations can overlap.
    if "[ci-esta-job-cpu] " not in log:
        return
    steps = job.steps
    for match in JOB_CPU.finditer(log):
        if bool(match[5]) != job_cgroup:
            continue
        logged = datetime.fromisoformat(match[1]).timestamp()
        start, end = int(match[2]) / 1000, int(match[3]) / 1000
        elapsed = end - start
        if not allocation.covered_seconds < elapsed <= allocation.occupied_seconds:
            continue
        for step in steps:
            if step.name not in names or not step.started_at or not step.completed_at:
                continue
            if not step.started_at.timestamp() <= start < step.completed_at.timestamp() + 1:
                continue
            if any(post.name == f"Post {step.name}" and post.started_at and post.completed_at
                   and post.started_at.timestamp() <= min(end, logged)
                   and max(end, logged) < post.completed_at.timestamp() + 1 for post in steps):
                # A cumulative counter spans even long gaps. Two readings
                # give total CPU, while only the periodic sampler gives a peak.
                # Keep any existing step-scoped peak provenance untouched.
                allocation.covered_seconds = elapsed
                allocation.used_core_seconds = int(match[4]) / 1_000_000
                allocation.coverage_scope = CpuScope.JOB
                allocation.source = CpuSource.MIXED if allocation.steps else CpuSource.JOB_COUNTER
                break


def measure_log(job: ObservedJobV1, step_names: Set[str], read_job_log: Callable[[int], str],
                allocation: RunnerCpuAllocation, *, job_cgroup: bool) -> None:
    assert job.started_at and job.completed_at
    # An action with a custom display name can opt in through resource_steps.
    # Local actions and forks retain their default Actions step name.
    step_names = step_names.union(
        s.name for s in job.steps if s.name == "Measure runner CPU" or (
            s.name.startswith("Run ") and s.name.partition("@")[0].endswith("/actions/measure-runner-cpu")
        )
    )
    windows = [
        (step, max(step.started_at, job.started_at).timestamp(), min(step.completed_at, job.completed_at).timestamp())
        for step in job.steps
        if step.name in step_names and step.started_at and step.completed_at
    ]
    if not windows:
        return
    try:
        log = read_job_log(job.job_id)
        if not job_cgroup:
            # Periodic command samples use the VM root, which is shared on slim.
            step_totals: dict[int, tuple[ObservedStepV1, float, float, float | None]] = {}
            for counter in resource_counters(log):
                for step, start, end in windows:
                    if start <= counter.values[0][0] < end:
                        covered, used, peak, _ = _measure_interval(counter, start, end)
                        if covered > 0 and used is not None:
                            allocation.covered_seconds += covered
                            allocation.used_core_seconds = (allocation.used_core_seconds or 0.0) + used
                            allocation.coverage_scope = CpuScope.STEP
                            allocation.source = CpuSource.RESOURCE_LOG
                            if peak is not None and (
                                allocation.peak_sampled_cores is None or peak > allocation.peak_sampled_cores
                            ):
                                allocation.peak_sampled_cores = peak
                                allocation.peak_scope = CpuScope.STEP
                                allocation.peak_step_number = step.number
                                allocation.peak_step_name = step.name
                                allocation.peak_source = CpuSource.RESOURCE_LOG
                            prev = step_totals.get(step.number)
                            if prev is None:
                                step_totals[step.number] = (step, covered, used, peak)
                            else:
                                prev_peak = prev[3]
                                merged_peak = (
                                    max(prev_peak, peak)
                                    if prev_peak is not None and peak is not None
                                    else (peak if peak is not None else prev_peak)
                                )
                                step_totals[step.number] = (step, prev[1] + covered, prev[2] + used, merged_peak)
                        break
            if step_totals and not allocation.steps:
                allocation.steps = [
                    StepCpuAllocation(
                        step_number=step.number,
                        step_name=step.name,
                        covered_seconds=round(cov, 3),
                        used_core_seconds=round(used, 6),
                        peak_sampled_cores=round(peak, 3) if peak is not None else None,
                        source=CpuSource.RESOURCE_LOG,
                    )
                    for _, (step, cov, used, peak) in sorted(step_totals.items())
                ]
            if allocation.peak_source == CpuSource.PROVIDER_TELEMETRY and allocation.source == CpuSource.RESOURCE_LOG:
                allocation.source = CpuSource.MIXED
        measure_job_counter(job, step_names, log, allocation, job_cgroup=job_cgroup)
    except (httpx.HTTPError, ValueError, OverflowError):
        # Optional diagnostics must never stop an otherwise complete report.
        return


def provider_identity_matches(
    job: ObservedJobV1, sample: JobEvidence, run_id: int | None = None
) -> bool:
    """Verify a provider observation belongs to the exact same run, attempt, and job.

    INVARIANT: Never attributes provider telemetry across runs, attempts, or mismatched job IDs.
    """
    expected_run_id = job.source_run_id if job.source_run_id is not None else run_id
    return (
        (sample.job_id is None or sample.job_id == job.job_id)
        and (sample.run_attempt is None or sample.run_attempt == job.run_attempt)
        and (
            sample.source_run_id is None
            or expected_run_id is None
            or sample.source_run_id == expected_run_id
        )
    )


def provider_step_allocations(
    job: ObservedJobV1, sample: JobEvidence, run_id: int | None = None
) -> list[StepCpuAllocation]:
    """Convert provider StepResourceEvidence rows into StepCpuAllocation for exact matching steps."""
    if not provider_identity_matches(job, sample, run_id):
        return []
    step_name_by_number = {step.number: step.name for step in job.steps}
    return [
        StepCpuAllocation(
            step_number=row.step_number,
            step_name=row.step_name or step_name_by_number.get(row.step_number),
            covered_seconds=row.measured_seconds,
            used_core_seconds=round(row.avg_cores * row.measured_seconds, 6),
            peak_sampled_cores=row.peak_cores,
            source=CpuSource.PROVIDER_TELEMETRY,
        )
        for row in sample.step_resources()
        if row.measured_seconds > 0
        and (not step_name_by_number or row.step_number in step_name_by_number)
    ]


def _apply_provider_evidence(
    job: ObservedJobV1,
    sample: JobEvidence,
    allocation: RunnerCpuAllocation,
    run_id: int | None,
) -> bool:
    """Apply matched provider telemetry; returns True when whole-job CPU coverage is supplied."""
    if not provider_identity_matches(job, sample, run_id):
        return False
    step_rows = provider_step_allocations(job, sample, run_id)
    if step_rows:
        allocation.steps = step_rows
    allocation.peak_sampled_cores = sample.peak_cores
    if sample.peak_cores is not None:
        allocation.peak_scope = CpuScope.JOB
        allocation.peak_source = CpuSource.PROVIDER_TELEMETRY
        peak_steps = [
            row for row in allocation.steps
            if row.peak_sampled_cores is not None and row.peak_sampled_cores == sample.peak_cores
        ]
        if len(peak_steps) == 1:
            allocation.peak_step_number = peak_steps[0].step_number
            allocation.peak_step_name = peak_steps[0].step_name
    if sample.covered_seconds and sample.used_core_seconds is not None:
        # The host interval can include startup outside the GitHub job window.
        allocation.covered_seconds = min(sample.covered_seconds, allocation.occupied_seconds)
        allocation.used_core_seconds = sample.used_core_seconds * allocation.covered_seconds / sample.covered_seconds
        allocation.coverage_scope = CpuScope.JOB
        allocation.source = CpuSource.PROVIDER_TELEMETRY
        return True
    return False


def collect(jobs: list[ObservedJobV1], rates: list[RunnerSkuRateV1], url: str | None, namespace: str,
            *, repository_private: bool | None = None, pricing_plugins: tuple[str, ...] = (),
            evidence: dict[int, JobEvidence] | None = None, resource_steps: Set[str] = frozenset(),
            read_job_log: Callable[[int], str] | None = None, run_id: int | None = None) -> list[ObservedJobV1]:
    catalog = {r.runner_label: r for r in rates}
    with httpx.Client(timeout=5, trust_env=False) as client:
        def read(job: ObservedJobV1) -> ObservedJobV1:
            labels = catalog.keys() & job.runner_labels
            if (len(labels) > 1 or not job.runner_name or not job.started_at or not job.completed_at
                    or not job.wall_seconds or job.status != "completed" or job.conclusion == "skipped"):
                return job
            label = next(iter(labels), job.runner_labels[0] if len(job.runner_labels) == 1 else "")
            rate = catalog.get(label)
            cores = rate.allocated_cores if rate else None
            resolved = None
            if rate is None and pricing_plugins:
                resolved = matching_rate(job, rates, repository_private, pricing_plugins=pricing_plugins)
                if isinstance(resolved, PluginRate):
                    cores = resolved.allocated_cores
            standard_hosted = len(job.runner_labels) == 1 and job.runner_group_name in (None, "GitHub Actions")
            if cores is None and standard_hosted and (not rate or rate.sku == STANDARD_LABEL_SKUS.get(label)):
                cores = standard_cores(label, repository_private)
            if cores is None:
                return job
            allocation = RunnerCpuAllocation(pool=label, cores=cores, occupied_seconds=job.wall_seconds)
            allocated_job = job.model_copy(update={"cpu_allocation": allocation})
            if evidence and (sample := evidence.get(job.job_id)):
                if _apply_provider_evidence(job, sample, allocation, run_id):
                    return allocated_job
            sku = rate.sku if rate else STANDARD_LABEL_SKUS.get(label, "")
            dedicated_vm = (isinstance(resolved, PluginRate) and resolved.dedicated_vm
                            or standard_hosted and sku in {"actions_linux", "actions_linux_arm"}
                            or sku in GITHUB_SKU_PRICES and sku.startswith("linux_"))
            slim = standard_hosted and label == "ubuntu-slim" and sku == "actions_linux_slim"
            if (dedicated_vm or slim) and read_job_log:
                measure_log(job, resource_steps, read_job_log, allocation, job_cgroup=slim)
                if allocation.covered_seconds:
                    return allocated_job
            if not url or not rate or rate.allocated_cores is None or job.runner_group_name == "GitHub Actions":
                return allocated_job
            start, end = job.started_at.timestamp(), job.completed_at.timestamp()
            # The pod cgroup includes the runner, Docker daemon and child containers exactly once.
            selector = ('container_cpu_usage_seconds_total{container="",cpu="total",id=~".*pod[^/]+[.]slice",'
                        f'namespace={json.dumps(namespace)},pod={json.dumps(job.runner_name)}}}')
            try:
                response = client.get(url.rstrip("/") + "/api/v1/query", params={
                    "query": f"{selector}[{math.ceil(end-start)+151}s]", "time": end + 75})
                response.raise_for_status()
                series = QueryResponse.model_validate_json(response.content).data.result
                if len(series) == 1:
                    _measure_series_with_steps(series[0], job, start, end, allocation)
            except (httpx.HTTPError, ValueError):
                # Resource observations are optional and independent per job.
                pass
            return allocated_job

        with ThreadPoolExecutor(max_workers=6) as executor:
            return list(executor.map(read, jobs))


def section(jobs: list[ObservedJobV1]) -> list[str]:
    rows = [(j, j.cpu_allocation) for j in jobs if j.cpu_allocation]
    if not rows:
        return []
    rows.sort(key=lambda pair: (pair[1].used_core_seconds is not None, pair[1].unused_core_seconds or 0), reverse=True)
    total = sum(a.allocated_core_seconds for _, a in rows)
    covered = sum(a.covered_seconds * a.cores for _, a in rows)
    unused = sum(a.unused_core_seconds for _, a in rows if a.unused_core_seconds is not None)
    details = ["Unused = covered reservation minus measured CPU time. Bursts above reservation appear as negative values. "
               "Peak is the fastest sampled interval. Missing intervals are excluded.", "",
               "| Job (attempt) | Pool | Reserved cores | Coverage | Used / unused core-s | Peak cores | Queue |",
               "|---|---|---:|---:|---:|---:|---:|"]
    for j, a in rows[:15]:
        usage = f"{a.used_core_seconds:.0f} / {a.unused_core_seconds:.0f}" if a.covered_seconds else "unknown"
        peak = f"{a.peak_sampled_cores:.1f}" if a.peak_sampled_cores is not None else "unknown"
        queue = f"{j.queue_seconds:.0f} s" if j.queue_seconds is not None else "unknown"
        details.append(f"| {markdown.cell(j.name)} ({j.run_attempt}) | {markdown.cell(a.pool)} | {a.cores:g} | "
                       f"{a.covered_seconds/a.occupied_seconds:.0%} | {usage} | {peak} | {queue} |")
    headline = (f"{unused:,.0f} unused core-s over {covered:,.0f} measured core-s" if covered else "CPU usage unavailable")
    return [markdown.report_section("Runner CPU allocation", [headline, f"{covered/total:.0%} coverage of "
                                    f"{total:,.0f} reserved core-s across {len(rows)} jobs"], details)]


def metrics(jobs: list[ObservedJobV1]) -> list[str]:
    pools: dict[str, list[RunnerCpuAllocation]] = {}
    for job in jobs:
        if job.cpu_allocation:
            pools.setdefault(job.cpu_allocation.pool, []).append(job.cpu_allocation)
    lines = []
    for pool, rows in sorted(pools.items()):
        covered = sum(a.covered_seconds * a.cores for a in rows)
        values = {"allocated": sum(a.allocated_core_seconds for a in rows), "covered": covered}
        if covered:
            values.update(used=sum(a.used_core_seconds for a in rows if a.used_core_seconds is not None), unused=sum(a.unused_core_seconds for a in rows if a.unused_core_seconds is not None))
        for name, value in values.items():
            lines.append(f'ci_runner_cpu_{name}_core_seconds{{pool={json.dumps(pool)}}} {value:g}')
    return lines

