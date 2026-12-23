"""Keep avoided work and runner efficiency grounded in observed execution facts."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from statistics import median
from typing import TYPE_CHECKING

from pydantic import TypeAdapter

from ci_esta.ci_observability import brand, markdown
from ci_esta.ci_observability._bars import format_nb_seconds, job_url, percent_bar, short_job_name
from ci_esta.ci_observability.enrichment.primitives import format_bytes, format_seconds
from ci_esta.ci_observability.enrichment.profiles import pytest_timings
from ci_esta.ci_observability.job_names import job_family
from ci_esta.ci_observability.models import CollectionStatus
from ci_esta.ci_observability.pricing import PRICING_URL
from ci_esta.ci_observability.providers import PLUGINS, read_job_evidence
from ci_esta.ci_observability.runner_sizing import format_up_to_pct, meets_opportunity_threshold
from ci_esta.ci_observability.workload import shard_pool_jobs
from ci_esta.measurements import (
    CacheMeasurement,
    CacheOperationMeasurement,
    ExecutionMeasurement,
    ImageReuseMeasurement,
    ReuseMeasurement,
    ShardPoolMeasurement,
)

if TYPE_CHECKING:
    from ci_esta.ci_observability.github import GitHubActionsClient
    from ci_esta.ci_observability.models import CiObservabilityReportV1, GitHubJobV1, GitHubRunV1, ObservedJobV1

MEASUREMENT = TypeAdapter(ExecutionMeasurement)


def _receipt_step(job: GitHubJobV1, receipt: str, conclusion: str) -> bool:
    steps = [step for step in job.steps if step.name == receipt]
    return len(steps) == 1 and steps[0].status == "completed" and steps[0].conclusion == conclusion


def collect_measurements(client: GitHubActionsClient, run: GitHubRunV1, jobs: list[GitHubJobV1]):
    """One artifact listing, exact source identity, and API timings for admitted proof jobs."""
    measurements, errors = [], []
    sources = {}
    identities = set()
    try:
        artifacts = client.list_artifacts(None, run_id=run.id)
    except Exception as error:
        return [], [f"Execution measurements unavailable: {error}"]
    artifacts = [artifact for artifact in artifacts
                 if artifact.name.startswith(("ci-esta-reuse-", "ci-esta-shards-", "ci-esta-cache-", "ci-esta-image-"))]
    for artifact, content in zip(artifacts, client.read_artifacts([item.id for item in artifacts]), strict=True):
        try:
            if not artifact.from_same_repository or artifact.workflow_run.id != run.id:
                raise ValueError("measurement artifact is not from this repository run")
            if isinstance(content, Exception):
                raise content
            item = MEASUREMENT.validate_json(content)
            if (item.run_id, item.run_attempt, item.head_sha) != (run.id, run.run_attempt, run.head_sha):
                # A run's artifact listing includes earlier attempts. They are not current evidence.
                continue
            if isinstance(item, ReuseMeasurement):
                lanes = []
                for lane in item.lanes:
                    current = [job for job in jobs if job_family(job.name) == job_family(lane.job)]
                    if not current or any(
                        job.conclusion != "skipped" and not (
                            job.status == "completed" and job.conclusion == "success"
                            and _receipt_step(job, item.receipt, "skipped")
                        ) for job in current
                    ):
                        continue
                    # An aggregate gate still validates reused children. Its
                    # exact completion receipt must be skipped, never reminted.
                    aggregate = any(job.conclusion != "skipped" for job in current)
                    try:
                        key = (lane.source_run_id, lane.source_attempt)
                        if key not in sources:
                            source = client.get_run(key[0], run_attempt=key[1])
                            source_jobs = client.list_jobs(key[0], include_all_attempts=False, run_attempt=key[1])
                            sources[key] = (source, source_jobs)
                        source, source_jobs = sources[key]
                        proof = next((job for job in source_jobs if job.id == lane.source_job_id), None)
                        if (source.id != lane.source_run_id or source.head_sha != lane.source_head_sha
                            or source.run_attempt != lane.source_attempt or run.workflow_id is None
                            or source.workflow_id != run.workflow_id or source.id == run.id
                            or proof is None or proof.run_attempt != lane.source_attempt
                            or proof.name != lane.job or proof.conclusion != "success"
                            or (aggregate and not _receipt_step(proof, item.receipt, "success"))):
                            raise ValueError("reuse source job does not match admitted evidence")
                        seconds = None
                        # The gate's own duration does not measure the child
                        # execution avoided. Keep that estimate unavailable.
                        if not aggregate and proof.started_at is not None and proof.completed_at is not None:
                            seconds = (proof.completed_at - proof.started_at).total_seconds()
                            if seconds < 0:
                                seconds = None
                        identity = ("reuse", proof.id)
                        if identity not in identities:
                            identities.add(identity)
                            lanes.append(lane.model_copy(update={"source_seconds": seconds}))
                    except Exception as error:
                        errors.append(f"{artifact.name} / {lane.lane}: {error}")
                measurements.append(item.model_copy(update={"lanes": lanes}))
            elif isinstance(item, ShardPoolMeasurement):
                identity = ("pool", item.pool)
                if identity in identities:
                    raise ValueError("duplicate shard pool measurement")
                identities.add(identity)
                measurements.append(item)
            else:
                identity = (item.schema_version, item.job, item.scope)
                if identity in identities:
                    raise ValueError("duplicate action measurement")
                identities.add(identity)
                if isinstance(item, CacheOperationMeasurement):
                    item = cache_step_timings(item, jobs)
                measurements.append(item)
        except Exception as error:
            errors.append(f"{artifact.name}: {error}")
    return measurements, errors


def cache_step_timings(item: CacheOperationMeasurement, jobs: list[GitHubJobV1]) -> CacheOperationMeasurement:
    candidates = [job for job in jobs if job.name == item.job and job.run_attempt == item.run_attempt]
    updates = {}
    for phase in ("restore", "save"):
        name = getattr(item, f"{phase}_step")
        if not name:
            continue
        updates[f"{phase}_seconds"] = None
        if len(candidates) != 1:
            continue
        steps = [step for step in candidates[0].steps if step.name == name]
        if (len(steps) == 1 and steps[0].status == "completed" and steps[0].conclusion != "skipped"
                and steps[0].started_at is not None and steps[0].completed_at is not None):
            seconds = (steps[0].completed_at - steps[0].started_at).total_seconds()
            if seconds >= 0:
                updates[f"{phase}_seconds"] = seconds
    return item.model_copy(update=updates)


def reused_lanes(report: CiObservabilityReportV1):
    return [lane for item in report.measurements if isinstance(item, ReuseMeasurement) for lane in item.lanes]


def execution_badge(report: CiObservabilityReportV1) -> brand.Badge:
    """Observed execution only: never turn a selected lane/file into a completed test."""
    pools = [item for item in report.measurements if isinstance(item, ShardPoolMeasurement)]
    if pools:
        count = sum(len(pool.shards) for pool in pools)
        return brand.Badge("executed", f"{count} {'shard' if count == 1 else 'shards'}", brand.BLUE)
    jobs = [job for job in report.latest_attempt_jobs if job.run_attempt == report.provenance.run_attempt]
    started = [job for job in jobs if job.started_at is not None and job.conclusion != "skipped"
               and job.status in ("in_progress", "completed")]
    if started or (jobs and all(job.conclusion == "skipped" for job in jobs)):
        return brand.Badge("executed", f"{len(started)} {'job' if len(started) == 1 else 'jobs'}", brand.BLUE)
    return brand.unavailable("executed")


def reused_lane_count(report: CiObservabilityReportV1) -> int:
    return len({(lane.lane, job_family(lane.job)) for lane in reused_lanes(report)})


def reuse_badge(report: CiObservabilityReportV1) -> brand.Badge:
    # Receipts and work decisions can describe the same work. Prefer measured
    # lanes, and never sum their count with provider work units.
    if any(isinstance(item, ReuseMeasurement) for item in report.measurements):
        return brand.Badge("reused", f"{reused_lane_count(report)} lanes", brand.BLUE)
    if report.work_selection is not None:
        decisions = report.work_selection.decisions
        return brand.quantity("reused", sum(item.decision == "reused" for item in decisions), len(decisions), "work units")
    return brand.unavailable("reused")


def cache_duration(seconds: float | None) -> str:
    if seconds is None:
        return "unavailable"
    return "&lt;1s" if seconds < 1 else format_seconds(seconds)


def _cache_columns(item: CacheMeasurement | CacheOperationMeasurement, detailed: bool) -> str:
    if not detailed:
        return ""
    size = format_bytes(item.cache_size_bytes) if item.cache_size_bytes is not None else "—"
    return f"{item.cache_source or '—'} | {size} | "


def _has_details(items: list[CacheMeasurement] | list[CacheOperationMeasurement]) -> bool:
    return any(item.cache_source is not None or item.cache_size_bytes is not None for item in items)


def render_avoided_work(report: CiObservabilityReportV1) -> str:
    lanes = reused_lanes(report)
    caches = [item for item in report.measurements if isinstance(item, CacheMeasurement)]
    operations = [item for item in report.measurements if isinstance(item, CacheOperationMeasurement)]
    counts = Counter(item.outcome for item in caches)
    known_reuse = any(isinstance(item, ReuseMeasurement) for item in report.measurements)
    metrics = [reuse_badge(report)]
    timed = [lane.source_seconds for lane in lanes if lane.source_seconds is not None]
    if timed:
        metrics.append(brand.Badge("est. runner time avoided", f"≈{format_seconds(sum(timed))}", brand.BLUE))
    lookups = sum(counts[key] for key in ("hit", "miss", "repaired"))
    if lookups:
        metrics.append(brand.Badge("environment cache hits", f"{counts['hit']}/{lookups}", brand.BLUE))
    if counts["disabled"]:
        metrics.append(brand.Badge("environment caches", f"{counts['disabled']} disabled", brand.GREY))
    if counts["unavailable"]:
        metrics.append(brand.Badge("environment caches", f"{counts['unavailable']} unmeasured", brand.GREY))
    if not caches and not operations:
        metrics.append(brand.Badge("environment caches", "not recorded", brand.GREY))
    if operations:
        hits = sum(item.outcome in {"exact-hit", "fallback-hit"} for item in operations)
        lookups = sum(item.outcome in {"exact-hit", "fallback-hit", "miss"} for item in operations)
        if lookups:
            metrics.append(brand.Badge("cache restores", f"{hits}/{lookups}", brand.BLUE))
        for outcome in ("skipped", "unavailable"):
            count = sum(item.outcome == outcome for item in operations)
            if count:
                metrics.append(brand.Badge("caches", f"{count} {outcome}", brand.GREY))
    body = ["#### Reused validation evidence", ""]
    if lanes:
        body += ["| Lane | Successful source | Source job duration |", "|:--|:--|--:|"]
        for lane in lanes:
            url = (f"https://github.com/{report.provenance.repository}/actions/runs/{lane.source_run_id}"
                   f"/job/{lane.source_job_id}")
            duration = format_seconds(lane.source_seconds) if lane.source_seconds is not None else "unavailable"
            body.append(f"| {markdown.cell(markdown.code(lane.lane))} | "
                        f"[{markdown.cell(markdown.code(lane.job))}, attempt {lane.source_attempt}]({url}) | {duration} |")
        body += ["", "Avoided runner time estimates the durations of the original successful jobs. "
                 "It is not a new execution measurement, a wall-clock saving, or billed minutes. "
                 "Only jobs skipped in this attempt are counted; missing source durations remain unknown.", ""]
    elif not known_reuse and report.work_selection is not None:
        receipts = [item for item in report.work_selection.decisions if item.decision == "reused"]
        body += ([f"- {markdown.code(item.name)}: receipt {markdown.code(item.receipt)}." for item in receipts]
                 if receipts else ["No work units were reused in the recorded plan."])
        body += ["", "Work-unit receipts do not establish avoided time or a file-level reuse count.", ""]
    else:
        body += ["No receipt-proven reuse in this attempt." if known_reuse else
                 "Reuse evidence was not recorded. Skipped jobs alone do not prove reuse.", ""]
    for item in report.measurements:
        if isinstance(item, ReuseMeasurement) and item.lanes:
            body += [f"Receipt: {markdown.code(item.receipt)}.",
                     f"Execution context: {markdown.code(item.execution_context or 'default')}.", ""]
    if caches or not operations:
        body += ["#### Environment caching", ""]
    if caches:
        detailed = _has_details(caches)
        columns = "Cache tier | Size | " if detailed else ""
        body += [f"| Job | Observed outcome after locked sync | {columns}Validation / sync |",
                 "|:--|:--|:--|--:|--:|" if detailed else "|:--|:--|--:|",
                 *(f"| {markdown.cell(markdown.code(item.job))} | {item.outcome} | {_cache_columns(item, detailed)}{format_seconds(item.sync_seconds)} |"
                   for item in caches), "",
                 "Every recorded environment passed locked synchronization. A restored but unusable environment "
                 "is recorded as repaired. Download caches are separate and are not included in these counts.", ""]
    elif not operations:
        body += ["No validated environment cache outcomes were recorded.", ""]
    if operations:
        detailed = _has_details(operations)
        columns = "Tier | Size | " if detailed else ""
        body += ["#### Download, build and tool caches", "",
                 f"| Job | Cache | Kind | Restore outcome | {columns}Restore | Save | Locked install |",
                 "|:--|:--|:--|:--|:--|--:|--:|--:|:--|" if detailed else "|:--|:--|:--|:--|--:|--:|:--|"]
        for item in operations:
            durations = [cache_duration(value)
                         for value in (item.restore_seconds, item.save_seconds, item.sync_seconds)]
            sync = f"{item.sync_outcome} ({durations[2]})" if item.sync_outcome else "not recorded"
            body.append(f"| {markdown.cell(markdown.code(item.job))} | {markdown.cell(markdown.code(item.scope))} | "
                        f"{item.cache_kind} | {item.outcome} | {_cache_columns(item, detailed)}{durations[0]} | {durations[1]} | {sync} |")
        body += ["", "A fallback hit restores an older compatible key. Cache restores do not establish test reuse. "
                 "Restore/save durations are overhead already included in job time; missing or skipped timings stay unavailable. "
                 "GitHub step timings have one-second resolution.", ""]
    has_pytest = (pytest_timings(report.extensions) is not None or report.test_selection is not None
                  or any(signal.key == "pytest_parallelism" for signal in report.repository_signals))
    if has_pytest and not any(isinstance(item, ShardPoolMeasurement) for item in report.measurements):
        body += ["Shard process intervals were not recorded. For pytest slot occupancy, run tests through "
                 "`ci-esta-pytest run-local` and upload its intervals with `publish-shard-measurements`. "
                 "Ordinary pytest/xdist and JUnit timings alone do not measure slot occupancy.", ""]
    body += ["Cache time saved is unavailable without a comparable cold run."]
    images = [item for item in report.measurements if isinstance(item, ImageReuseMeasurement)]
    if images:
        metrics.append(brand.Badge("verified image reuses", str(len(images)), brand.BLUE))
        body += ["", "#### Image reuse", "", "| Job | Verified image digest |", "|:--|:--|",
                 *(f"| {markdown.cell(markdown.code(item.job))} | {markdown.code(item.digest)} |" for item in images),
                 "", "The source and target image digests matched. Build time avoided is unknown without a comparable build; "
                 "image promotions are not added to lane-reuse totals."]
    cache_signals = [signal for signal in report.repository_signals if signal.key == "mean_docker_cache_hit"]
    body += ["", *(f"{markdown.inline(signal.label)}: {markdown.inline(signal.value)}." for signal in cache_signals)]
    body += ["", "Incremental test evidence is not inferred from skipped jobs or added to whole-lane reuse totals."]
    if report.measurement_errors:
        body += ["", "Measurement gaps:", *(f"- {markdown.inline(error)}" for error in report.measurement_errors)]
    return markdown.report_section("What else avoided work?", [], body, metrics=metrics)


def _format_spread(seconds: float) -> str:
    if seconds >= 60:
        return format_seconds(seconds)
    rounded = round(seconds, 1)
    return f"{int(rounded)}s" if rounded == int(rounded) else f"{rounded:.1f}s"


def _staggered(pool: ShardPoolMeasurement) -> bool:
    starts = [shard.start_seconds for shard in pool.shards]
    return max(starts) - min(starts) > 1.0


def _pool_finish_spread(pool: ShardPoolMeasurement) -> float | None:
    if len(pool.shards) < 2:
        return None
    ends = [shard.end_seconds for shard in pool.shards]
    return max(ends) - min(ends)


@dataclass(frozen=True)
class _ShardBalanceSummary:
    title: str
    subtitle: str
    opportunities: list[tuple[str, Decimal]]
    globally_complete: bool


def _pool_rebalance_net_gain(
    pool: ShardPoolMeasurement,
    matched_job: ObservedJobV1 | None,
) -> Decimal | None:
    """Upper-bound wall-time reduction (%) for the matched job after non-shard job overhead."""
    if len(pool.shards) < 2 or matched_job is None or matched_job.wall_seconds is None:
        return None
    if matched_job.wall_seconds < pool.wall_seconds:
        return None
    starts = [Decimal(str(shard.start_seconds)) for shard in pool.shards]
    ends = [Decimal(str(shard.end_seconds)) for shard in pool.shards]
    wall = max(ends) - min(starts)
    if wall <= 0:
        return None
    active = sum((end - start for start, end in zip(starts, ends, strict=True)), start=Decimal(0))
    ideal = active / Decimal(len(pool.shards))
    saving = max(Decimal(0), wall - ideal)
    return saving / Decimal(str(matched_job.wall_seconds)) * Decimal(100)


def _shard_balance_summary(
    pools: list[ShardPoolMeasurement],
    report: CiObservabilityReportV1,
) -> _ShardBalanceSummary:
    indices = [shard.index for pool in pools for shard in pool.shards]
    configured = {pool.configured_shards for pool in pools}
    # Individual intervals have already been validated as unique within each pool
    # and inside 1..configured_shards. Never allocate a range from an artifact.
    globally_complete = len(configured) == 1 and len(set(indices)) == len(indices) == pools[0].configured_shards
    each_pool_complete = all(len(pool.shards) == pool.configured_shards for pool in pools)
    complete = globally_complete or each_pool_complete
    failed_count = sum(1 for pool in pools for shard in pool.shards if shard.exit_code != 0)
    cpus = {pool.cpu_count for pool in pools}
    cpu_text = ""
    if len(cpus) == 1 and None not in cpus:
        cpu_count = next(iter(cpus))
        cpu_text = f" on {cpu_count} {'CPU' if cpu_count == 1 else 'CPUs'}"

    opportunities: list[tuple[str, Decimal]] = []
    if failed_count == 0 and complete:
        for pool in pools:
            candidates = shard_pool_jobs(pool, report)
            matched = candidates[0] if len(candidates) == 1 else None
            if matched is None or matched.conclusion != "success" or _staggered(pool):
                continue
            gain_pct = _pool_rebalance_net_gain(pool, matched)
            if gain_pct is not None and meets_opportunity_threshold(gain_pct):
                opportunities.append((pool.pool, gain_pct))

    total_shards = len(indices)
    if failed_count > 0:
        title = f"Shard balance · 🔴 {failed_count} {'shard' if failed_count == 1 else 'shards'} failed"
        if len(pools) == 1:
            subtitle = (
                f"{total_shards} {'shard' if total_shards == 1 else 'shards'}{cpu_text} · "
                f"{format_seconds(pools[0].wall_seconds)} elapsed · {failed_count} failed"
            )
        else:
            subtitle = f"{total_shards} shards across {len(pools)} pools{cpu_text} · {failed_count} failed"
        return _ShardBalanceSummary(title, subtitle, [], globally_complete)

    if not complete:
        title = "Shard balance · ⚪ Partial shard data"
        if len(pools) == 1:
            subtitle = (
                f"{total_shards} of {pools[0].configured_shards} shards recorded{cpu_text} · "
                f"{format_seconds(pools[0].wall_seconds)} elapsed"
            )
        else:
            subtitle = f"{total_shards} shards across {len(pools)} pools{cpu_text} · incomplete coverage"
        return _ShardBalanceSummary(title, subtitle, [], globally_complete)

    if opportunities:
        _, best_gain = max(opportunities, key=lambda item: item[1])
        title = f"Shard balance · 🟡 Uneven finish · {format_up_to_pct(best_gain)} faster"
    elif any(_staggered(pool) for pool in pools):
        title = "Shard balance · ⚪ Staggered starts"
    elif all(len(pool.shards) == 1 for pool in pools):
        title = "Shard balance · ⚪ Single shard" if total_shards == 1 else "Shard balance · ⚪ One shard per pool"
    elif all(
        pool.wall_seconds > 0 and (_pool_finish_spread(pool) or 0) <= pool.wall_seconds * 0.10
        for pool in pools
    ):
        title = "Shard balance · 🟢 Even finish"
    else:
        title = "Shard balance · ⚪ Finish times"

    if len(pools) == 1:
        pool = pools[0]
        parts = [
            f"{total_shards} {'shard' if total_shards == 1 else 'shards'}{cpu_text}",
            f"{format_seconds(pool.wall_seconds)} elapsed",
        ]
        spread = _pool_finish_spread(pool)
        if spread is not None:
            parts.append(f"{_format_spread(spread)} between first and last finish")
        subtitle = " · ".join(parts)
    else:
        max_wall = max(pool.wall_seconds for pool in pools)
        spreads = [value for pool in pools if (value := _pool_finish_spread(pool)) is not None]
        parts = [f"{total_shards} shards across {len(pools)} pools{cpu_text}", f"longest pool {format_seconds(max_wall)}"]
        if spreads:
            parts.append(f"up to {_format_spread(max(spreads))} between first and last finish")
        subtitle = " · ".join(parts)
    return _ShardBalanceSummary(title, subtitle, opportunities, globally_complete)


def render_sharding(report: CiObservabilityReportV1) -> str:
    pools = [item for item in report.measurements if isinstance(item, ShardPoolMeasurement)]
    timings = pytest_timings(report.extensions)
    if timings is None and report.test_selection is not None and not isinstance(report.test_selection, dict):
        timings = report.test_selection.pytest
    signals = [signal for signal in report.repository_signals if signal.key == "pytest_parallelism"]
    # An uninstrumented workflow has no shard/occupancy metric to display.
    if not pools and timings is None and not signals:
        return ""

    body: list[str] = []
    if pools:
        summary = _shard_balance_summary(pools, report)
        title, subtitle = summary.title, summary.subtitle
        if not summary.globally_complete:
            body += ["Overall occupancy unavailable (incomplete or overlapping pools).", ""]
        body += [
            "| Pool | Shards | CPUs | Elapsed | Finish spread | Slot occupancy | Idle slot-time | Tail / median |",
            "|:--|--:|--:|--:|--:|--:|--:|--:|",
        ]
        for pool in pools:
            durations = [shard.seconds for shard in pool.shards]
            middle = median(durations)
            balance = f"{max(durations) / middle:.2f}×" if middle else "unavailable"
            occupancy = f"{pool.active_seconds / pool.capacity_seconds:.0%}" if pool.capacity_seconds else "unavailable"
            idle = format_seconds(max(0.0, pool.capacity_seconds - pool.active_seconds))
            spread = _pool_finish_spread(pool)
            spread_text = _format_spread(spread) if spread is not None else "—"
            body.append(
                f"| {markdown.cell(markdown.code(pool.pool))} | {len(pool.shards)} | {pool.cpu_count or 'unknown'} | "
                f"{format_seconds(pool.wall_seconds)} | {spread_text} | {occupancy} | {idle} | {balance} |"
            )
        body += [
            "",
            "| Pool / shard | Start offset | End offset | Duration | Exit code |",
            "|:--|--:|--:|--:|--:|",
        ]
        for pool in pools:
            for shard in pool.shards:
                body.append(
                    f"| {markdown.cell(markdown.code(pool.pool))} / {shard.index} | {shard.start_seconds:.2f}s | "
                    f"{shard.end_seconds:.2f}s | {shard.seconds:.2f}s | {shard.exit_code} |"
                )
        for pool_name, gain_pct in summary.opportunities:
            body += [
                "",
                f"Rebalancing {markdown.code(pool_name)} could save {format_up_to_pct(gain_pct)} of job time "
                "(upper bound assuming an even split).",
            ]
        body += [
            "",
            "Slot occupancy = observed child-process time / (allocated shard slots × pool wall time); "
            "it is not CPU utilization.",
        ]
        if len(pools) > 1:
            body.append("Pool clocks are independent and are not summed into workflow duration.")
    else:
        title = "Shard balance · ⚪ Intervals not recorded"
        if timings:
            parts = [f"{timings.shard_count} {'shard' if timings.shard_count == 1 else 'shards'}"]
            if timings.wall_seconds is not None:
                parts.append(f"{format_seconds(timings.wall_seconds)} wall")
            subtitle = " · ".join(parts)
        else:
            subtitle = "Process intervals not recorded"
        body += ["Process intervals were not recorded. Aggregate JUnit durations cannot establish finish spread or pool occupancy."]

    if timings:
        wall = format_seconds(timings.wall_seconds) if timings.wall_seconds is not None else "unknown"
        total = format_seconds(timings.total_test_seconds) if timings.total_test_seconds is not None else "unknown"
        body += [
            "",
            f"Reported pytest timings: {timings.shard_count} shards, {wall} longest-shard wall, "
            f"{total} summed test time. JUnit durations omit work outside its timed suites.",
        ]
    elif signals:
        body += ["", *(f"{markdown.inline(signal.label)}: {markdown.inline(signal.value)}." for signal in signals)]
    return markdown.report_section(title, [subtitle], body)


#: Maximum per-shard rows before collapsing into a 5-bucket duration histogram.
PER_SHARD_BAR_LIMIT = 8
#: Number of equal-width duration buckets in the shard histogram.
SHARD_HISTOGRAM_BUCKETS = 5
#: Imbalance thresholds matching bottlenecks.py for shard-only ceiling attribution.
_SHARD_IMBALANCE_MAX_OCCUPANCY = 0.70
_SHARD_IMBALANCE_MIN_TAIL_RATIO = 1.5
_SHARD_IMBALANCE_MIN_WALL_SECONDS = 10.0


def _pool_shard_ceiling_seconds(pool: ShardPoolMeasurement) -> float | None:
    """Theoretical shard-wall headroom (seconds) for complete, passing, concurrent imbalanced pools.

    Returns None for failed, incomplete, staggered, single-shard, or balanced pools.
    """
    if (
        len(pool.shards) < 2
        or len(pool.shards) != pool.configured_shards
        or pool.wall_seconds < _SHARD_IMBALANCE_MIN_WALL_SECONDS
        or any(shard.exit_code != 0 for shard in pool.shards)
        or _staggered(pool)
        or pool.capacity_seconds <= 0
    ):
        return None
    durations = [shard.seconds for shard in pool.shards]
    mid = median(durations)
    tail_ratio = max(durations) / mid if mid > 0 else 0.0
    occupancy = pool.active_seconds / pool.capacity_seconds
    if not (occupancy <= _SHARD_IMBALANCE_MAX_OCCUPANCY or tail_ratio >= _SHARD_IMBALANCE_MIN_TAIL_RATIO):
        return None
    ideal = pool.active_seconds / len(pool.shards)
    saving = max(0.0, pool.wall_seconds - ideal)
    return round(saving, 1) if saving >= 5.0 else None


def _render_raw_shard_expander(pool: ShardPoolMeasurement) -> list[str]:
    rows = [
        f"| {markdown.code(str(shard.index))} | {shard.start_seconds:.1f}s | {shard.end_seconds:.1f}s | "
        f"{shard.seconds:.1f}s | {shard.exit_code} |"
        for shard in sorted(pool.shards, key=lambda item: (item.seconds, item.index), reverse=True)
    ]
    return [
        f"<details><summary>All {len(pool.shards)} shards (raw timings)</summary>",
        "",
        "| Shard | Start | End | Duration | Exit |",
        "| :--- | ---: | ---: | ---: | ---: |",
        *rows,
        "",
        "</details>",
    ]


def _render_pool_bars(pool: ShardPoolMeasurement, *, assets_base_url: str | None) -> list[str]:
    durations = sorted(shard.seconds for shard in pool.shards)
    mid = median(durations)
    max_dur = durations[-1] or 1.0
    failed_count = sum(1 for shard in pool.shards if shard.exit_code != 0)
    show_per_shard = len(pool.shards) <= PER_SHARD_BAR_LIMIT or (failed_count > 0 and len(pool.shards) <= 16)
    if show_per_shard:
        rows = ["| Shard | Duration vs slowest | Time |", "| :--- | :--- | ---: |"]
        for shard in sorted(pool.shards, key=lambda item: (item.exit_code == 0, -item.seconds, item.index)):
            if shard.exit_code != 0:
                kind = "fail"
                label = f"Shard {markdown.code(str(shard.index))} · **failed (exit {shard.exit_code})**"
                alt = f"failed exit {shard.exit_code}, {format_seconds(shard.seconds)}"
            elif mid > 0 and shard.seconds > mid * 1.4 and len(pool.shards) >= 2:
                kind = "warn"
                label = f"Shard {markdown.code(str(shard.index))} · slowest"
                alt = f"{format_seconds(shard.seconds)} ({shard.seconds / mid:.2f}x median)"
            else:
                kind = "run"
                label = f"Shard {markdown.code(str(shard.index))}"
                alt = format_seconds(shard.seconds)
            bar = percent_bar(
                [(kind, shard.seconds), ("track", max(0.0, max_dur - shard.seconds))],
                assets_base_url=assets_base_url,
                alt=alt,
            )
            rows.append(f"| {label} | {bar} | **{format_nb_seconds(shard.seconds)}** |")
        return rows

    lo, hi = durations[0], durations[-1]
    span = max(hi - lo, 1.0)
    counts = [0] * SHARD_HISTOGRAM_BUCKETS
    failed_in_bucket = [0] * SHARD_HISTOGRAM_BUCKETS
    ranges = [
        (lo + span * idx / SHARD_HISTOGRAM_BUCKETS, lo + span * (idx + 1) / SHARD_HISTOGRAM_BUCKETS)
        for idx in range(SHARD_HISTOGRAM_BUCKETS)
    ]
    for shard in pool.shards:
        bucket = min(SHARD_HISTOGRAM_BUCKETS - 1, int((shard.seconds - lo) / span * SHARD_HISTOGRAM_BUCKETS))
        counts[bucket] += 1
        if shard.exit_code != 0:
            failed_in_bucket[bucket] += 1
    max_count = max(counts) or 1
    rows = ["| Duration bucket | Distribution | Shards |", "| :--- | :--- | ---: |"]
    for (start_s, end_s), count, failed_in in zip(ranges, counts, failed_in_bucket, strict=True):
        kind = "fail" if failed_in else "run"
        alt = f"{count} shards" + (f" ({failed_in} failed)" if failed_in else "")
        bar = percent_bar(
            [(kind, count), ("track", max(0, max_count - count))] if count else [("track", 1)],
            assets_base_url=assets_base_url,
            alt=alt,
        )
        fail_note = f" ({failed_in} failed)" if failed_in else ""
        rows.append(f"| {markdown.code(f'{start_s:.0f}s–{end_s:.0f}s')} | {bar} | **{count}**{fail_note} |")
    return [*rows, "", *_render_raw_shard_expander(pool)]


def render_shard_diagnostics(
    report: CiObservabilityReportV1,
    *,
    assets_base_url: str | None = None,
) -> list[str]:
    """Render visual shard diagnostics (bars, histogram, nested raw timings) for the Runners fold."""
    pools = [item for item in report.measurements if isinstance(item, ShardPoolMeasurement)]
    timings = pytest_timings(report.extensions)
    if timings is None and report.test_selection is not None and not isinstance(report.test_selection, dict):
        timings = report.test_selection.pytest
    signals = [signal for signal in report.repository_signals if signal.key == "pytest_parallelism"]
    if not pools and timings is None and not signals:
        return []

    lines: list[str] = []
    if pools:
        for pool in pools:
            durations = sorted(shard.seconds for shard in pool.shards)
            mid = median(durations)
            tail_ratio = f"{durations[-1] / mid:.2f}×" if mid > 0 else "unavailable"
            occupancy = f"{pool.active_seconds / pool.capacity_seconds:.0%}" if pool.capacity_seconds > 0 else "unavailable"
            spread = _pool_finish_spread(pool)
            spread_text = _format_spread(spread) if spread is not None else "—"
            failed_count = sum(1 for shard in pool.shards if shard.exit_code != 0)
            complete = len(pool.shards) == pool.configured_shards
            ceiling = _pool_shard_ceiling_seconds(pool)
            cpus_text = f" on {pool.cpu_count} {'CPU' if pool.cpu_count == 1 else 'CPUs'}" if pool.cpu_count else ""

            if failed_count:
                status = f"**{failed_count} {'shard' if failed_count == 1 else 'shards'} failed**"
            elif not complete:
                status = f"**Partial shard data** ({len(pool.shards)} of {pool.configured_shards} recorded)"
            elif _staggered(pool):
                status = "**Staggered starts**"
            elif ceiling is not None:
                status = "**Uneven finish**"
            elif len(pool.shards) == 1:
                status = "**Single shard**"
            else:
                status = "**Even finish**"

            lines += [
                f"**Shard pool {markdown.code(pool.pool)}** ({len(pool.shards)} {'shard' if len(pool.shards) == 1 else 'shards'}{cpus_text}) — {status}",
                f"<sub>Wall **{format_seconds(pool.wall_seconds)}** · slot occupancy **{occupancy}** · "
                f"tail/median **{tail_ratio}** · finish spread **{spread_text}** "
                f"(fastest {durations[0]:.0f}s · median {mid:.0f}s · slowest {durations[-1]:.0f}s)</sub>",
                "",
                *_render_pool_bars(pool, assets_base_url=assets_base_url),
                "",
            ]
            if ceiling is not None:
                lines += [
                    f"<sub>Theoretical shard-wall ceiling: **up to {format_seconds(ceiling)}** "
                    f"assuming an even split at fixed work (pool wall only, not an end-to-end saving).</sub>",
                    "",
                ]
            elif failed_count:
                lines += ["<sub>Rebalance ceiling withheld on failed shard pool.</sub>", ""]
            elif not complete or _staggered(pool):
                lines += ["<sub>Rebalance ceiling withheld (incomplete or staggered pool).</sub>", ""]
        lines.append(
            "<sub>Slot occupancy is observed child-process time / (allocated shard slots × pool wall time); "
            "it is not CPU utilization.</sub>"
        )
    else:
        detail = ""
        if timings:
            wall = format_seconds(timings.wall_seconds) if timings.wall_seconds is not None else "unavailable"
            total = format_seconds(timings.total_test_seconds) if timings.total_test_seconds is not None else "unavailable"
            detail = f" Reported pytest timings: {timings.shard_count} shards, {wall} longest-shard wall, {total} summed test time."
        elif signals:
            detail = " " + "; ".join(f"{markdown.inline(s.label)}: {markdown.inline(s.value)}" for s in signals) + "."
        lines.append(
            "<sub>Shard process intervals were not recorded (publish with <code>publish-shard-measurements</code> "
            f"for finish spread and slot occupancy).{detail}</sub>"
        )
    return lines


def _format_money(value: Decimal) -> str:
    return format(value, "f")


def render_cost_diagnostics(report: CiObservabilityReportV1) -> list[str]:
    """Render concise per-SKU runner cost table plus nested per-job raw ledger for the Runners fold."""
    if report.collection_status == CollectionStatus.UNAVAILABLE:
        return ["<sub>Runner cost unavailable because run timing collection failed.</sub>"]

    cost = report.runner_cost
    plugins = {
        item.runner_label: PLUGINS[name]
        for item in cost.by_sku
        if (name := item.sku.partition(":")[0]) in PLUGINS and ":" in item.sku
    }
    lines: list[str] = []
    if cost.estimated_cost_usd is not None:
        total_line = f"**Estimated runner cost: ${_format_money(cost.estimated_cost_usd)}**"
    else:
        total_line = "**Estimated runner cost: withheld** (unpriced runner usage below)"
    raw_min = format_seconds(cost.raw_runner_seconds)
    lines.append(
        f"{total_line} · {raw_min} elapsed runner time ({cost.estimated_rounded_runner_minutes} rounded min)"
    )
    lines.append("")

    if cost.by_sku:
        lines += [
            "| Runner | Billing | Usage | Rate | Est. cost |",
            "| :--- | :--- | ---: | ---: | ---: |",
        ]
        skus_seen: list[str] = []
        has_catalog = False
        for item in cost.by_sku:
            provider, sep, _ = item.sku.partition(":")
            if sep and provider in PLUGINS:
                billing = f"{provider} per-second"
                usage = format_nb_seconds(item.raw_runner_seconds)
            else:
                billing = "GitHub per-minute"
                usage = f"{item.estimated_rounded_runner_minutes}&nbsp;min"
            if item.sku.startswith(("github_20261024_", "github_public_")):
                has_catalog = True
            skus_seen.append(item.sku)
            lines.append(
                f"| {markdown.cell(markdown.code(item.runner_label))} | {markdown.cell(billing)} | "
                f"{usage} | ${_format_money(item.usd_per_minute)}/m | **${_format_money(item.estimated_cost_usd)}** |"
            )
        lines.append("")
        catalog_note = (
            f" Hosted list rates: [GitHub pricing]({PRICING_URL}), verified 2026-10-24."
            if has_catalog
            else ""
        )
        sku_note = " SKUs: " + ", ".join(markdown.html_code(sku) for sku in skus_seen[:6]) + "."
        lines.append(
            f"<sub>Estimates apply each provider's list billing rules before allowances, credits, and discounts; "
            f"not an invoice.{catalog_note}{sku_note}</sub>"
        )
    if cost.unpriced_rounded_runner_minutes:
        lines += [
            "",
            f"<sub>Exact total withheld: {cost.unpriced_rounded_runner_minutes} rounded runner min had no "
            "matching SKU or explicit rate (<code>runner-sku-rates-json</code>).</sub>",
        ]
    if len(cost.billed_attempts) > 1:
        attempts = ", ".join(str(att) for att in cost.billed_attempts)
        lines += ["", f"<sub>Includes workflow attempts: {attempts}.</sub>"]

    overlap = report.overlapping_prior_runner_cost
    if overlap.runs:
        overlap_cost = (
            f" (${_format_money(overlap.estimated_cost_usd)} est.)"
            if overlap.estimated_cost_usd is not None
            else ""
        )
        lines += [
            "",
            f"<sub>Overlapping prior PR runs (not added to this run): {len(overlap.runs)} "
            f"{'run' if len(overlap.runs) == 1 else 'runs'}, {format_seconds(overlap.raw_runner_seconds)} raw "
            f"({overlap.estimated_rounded_runner_minutes} rounded min){overlap_cost}.</sub>",
        ]

    # Level-2 disclosure: per-job raw cost ledger
    timed_billing = sorted(
        (job for job in report.billing_jobs if job.wall_seconds is not None and job.rounded_minutes is not None),
        key=lambda item: (item.rounded_minutes or 0, item.wall_seconds or 0.0, item.name),
        reverse=True,
    )
    if timed_billing:
        estimates = report.extensions.get("ci-esta.estimated-job-usd")
        samples = read_job_evidence(report)
        job_rows: list[str] = [
            "| Job | Runner | Attempt | Wall | Est. cost |",
            "| :--- | :--- | ---: | ---: | ---: |",
        ]
        for job in timed_billing:
            name_text = markdown.cell(short_job_name(job.name))
            if job.source_run_id:
                name_text = f"[{name_text}]({job_url(report.provenance.repository, job.source_run_id, job.job_id)})"
            labels = ", ".join(markdown.cell(markdown.code(lbl)) for lbl in job.runner_labels) or "—"
            attempt = job.parent_run_attempt or job.run_attempt
            wall = format_nb_seconds(job.wall_seconds or 0.0)
            if sample := samples.get(job.job_id):
                cost_cell = f"${_format_money(sample.billed_cost_usd)} (measured)"
            elif isinstance(estimates, dict) and str(job.job_id) in estimates:
                cost_cell = f"${markdown.cell(str(estimates[str(job.job_id)]))}"
            elif plugins:
                cost_cell = "unpriced"
            else:
                cost_cell = f"{job.rounded_minutes}&nbsp;min"
            job_rows.append(f"| {name_text} | {labels} | {attempt} | {wall} | {cost_cell} |")
        lines += [
            "",
            f"<details><summary>Per-job runner cost ({len(timed_billing)} timed jobs, raw)</summary>",
            "",
            *job_rows,
            "",
            "</details>",
        ]
    return lines
