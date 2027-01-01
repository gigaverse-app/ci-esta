"""Keep avoided work and runner efficiency grounded in observed execution facts."""

from __future__ import annotations

from collections import Counter
from statistics import median
from typing import TYPE_CHECKING

from pydantic import TypeAdapter

from ci_esta.ci_observability import markdown
from ci_esta.ci_observability._bars import format_nb_seconds, percent_bar
from ci_esta.ci_observability.enrichment.primitives import format_bytes, format_seconds
from ci_esta.ci_observability.enrichment.profiles import pytest_timings
from ci_esta.ci_observability.job_names import job_family
from ci_esta.ci_observability.models import CollectionStatus
from ci_esta.ci_observability.pricing import PRICING_URL
from ci_esta.ci_observability.providers import PLUGINS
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
    from ci_esta.ci_observability.models import CiObservabilityReportV1, GitHubJobV1, GitHubRunV1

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
                    lane_receipt = lane.receipt or item.receipt
                    current = [job for job in jobs if job_family(job.name) == job_family(lane.job)]
                    if not current:
                        errors.append(f"{artifact.name} / {lane.lane}: its job is not listed in this run")
                    if not current or any(
                        job.conclusion != "skipped" and not (
                            job.status == "completed" and job.conclusion == "success"
                            and _receipt_step(job, lane_receipt, "skipped")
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
                            or (aggregate and not _receipt_step(proof, lane_receipt, "success"))):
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


def unchecked_reuses(report: CiObservabilityReportV1) -> int:
    """Claims of reuse whose earlier run could not be read: neither proven nor none."""
    return sum("ci-esta-reuse-" in error for error in report.measurement_errors)


def reused_lane_count(report: CiObservabilityReportV1) -> int:
    return len({(lane.lane, job_family(lane.job)) for lane in reused_lanes(report)})


def _reused(report: CiObservabilityReportV1) -> tuple[str, str]:
    # Receipts and work decisions can describe the same work. Prefer measured
    # lanes, and never sum their count with provider work units.
    if any(isinstance(item, ReuseMeasurement) for item in report.measurements):
        count = reused_lane_count(report)
        return f"{count} lane{'s' * (count != 1)}", "confirmed reused" if unchecked_reuses(report) else "reused"
    if report.work_selection is not None:
        decisions = report.work_selection.decisions
        return f"{sum(item.decision == 'reused' for item in decisions):,} / {len(decisions):,} work units", "reused"
    return "unavailable", "reused"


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
    metrics = [_reused(report)]
    if unchecked := unchecked_reuses(report):
        metrics.append((str(unchecked), "claimed but could not be checked"))
    timed = [lane.source_seconds for lane in lanes if lane.source_seconds is not None]
    if timed:
        metrics.append((f"≈{format_seconds(sum(timed))}", "est. runner time avoided"))
    lookups = sum(counts[key] for key in ("hit", "miss", "repaired"))
    if lookups:
        metrics.append((f"{counts['hit']}/{lookups}", "environment cache hits"))
    if counts["disabled"]:
        metrics.append((f"{counts['disabled']} disabled", "environment caches"))
    if counts["unavailable"]:
        metrics.append((f"{counts['unavailable']} unmeasured", "environment caches"))
    if not caches and not operations:
        metrics.append(("not recorded", "environment caches"))
    if operations:
        hits = sum(item.outcome in {"exact-hit", "fallback-hit"} for item in operations)
        lookups = sum(item.outcome in {"exact-hit", "fallback-hit", "miss"} for item in operations)
        if lookups:
            metrics.append((f"{hits}/{lookups}", "cache restores"))
        for outcome in ("skipped", "unavailable"):
            count = sum(item.outcome == outcome for item in operations)
            if count:
                metrics.append((f"{count} {outcome}", "caches"))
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
            per_lane_receipts = [
                (lane.lane, lane.receipt) for lane in item.lanes if lane.receipt is not None
            ]
            unique_lane_receipts = list(dict.fromkeys(receipt for _, receipt in per_lane_receipts))
            if len(unique_lane_receipts) > 1:
                listed = ", ".join(
                    f"{markdown.code(lane_name)}: {markdown.code(receipt)}"
                    for lane_name, receipt in per_lane_receipts
                )
                body += [f"Receipts: {listed}.",
                         f"Execution context: {markdown.code(item.execution_context or 'default')}.", ""]
            else:
                displayed = unique_lane_receipts[0] if unique_lane_receipts else item.receipt
                body += [f"Receipt: {markdown.code(displayed)}.",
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
    body += ["Cache time saved is unavailable without a comparable cold run."]
    images = [item for item in report.measurements if isinstance(item, ImageReuseMeasurement)]
    if images:
        metrics.append((str(len(images)), "verified image reuses"))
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


def staggered(pool: ShardPoolMeasurement) -> bool:
    starts = [shard.start_seconds for shard in pool.shards]
    return max(starts) - min(starts) > 1.0


def _pool_finish_spread(pool: ShardPoolMeasurement) -> float | None:
    if len(pool.shards) < 2:
        return None
    ends = [shard.end_seconds for shard in pool.shards]
    return max(ends) - min(ends)


#: Maximum per-shard rows before collapsing into a 5-bucket duration histogram.
PER_SHARD_BAR_LIMIT = 8
#: Number of equal-width duration buckets in the shard histogram.
SHARD_HISTOGRAM_BUCKETS = 5
#: Imbalance thresholds matching bottlenecks.py for shard-only ceiling attribution.
_SHARD_IMBALANCE_MAX_OCCUPANCY = 0.70
_SHARD_IMBALANCE_MIN_TAIL_RATIO = 1.5
_SHARD_IMBALANCE_MIN_WALL_SECONDS = 10.0


def pool_shard_ceiling_seconds(pool: ShardPoolMeasurement) -> float | None:
    """Theoretical shard-wall headroom (seconds) for complete, passing, concurrent imbalanced pools.

    Returns None for failed, incomplete, staggered, single-shard, or balanced pools.
    """
    if (
        len(pool.shards) < 2
        or len(pool.shards) != pool.configured_shards
        or pool.wall_seconds < _SHARD_IMBALANCE_MIN_WALL_SECONDS
        or any(shard.exit_code != 0 for shard in pool.shards)
        or staggered(pool)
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
    failed_shards = sorted(
        (shard for shard in pool.shards if shard.exit_code != 0),
        key=lambda item: (-item.seconds, item.index),
    )
    prefix: list[str] = []
    if failed_shards:
        listed = ", ".join(
            f"shard {markdown.code(str(s.index))} (exit {s.exit_code}, {format_seconds(s.seconds)})"
            for s in failed_shards[:5]
        )
        extra = f" (+{len(failed_shards) - 5} more)" if len(failed_shards) > 5 else ""
        prefix = [f"Failed shards: {listed}{extra}.", ""]
    return [*prefix, *rows, "", *_render_raw_shard_expander(pool)]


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
            ceiling = pool_shard_ceiling_seconds(pool)
            cpus_text = f" on {pool.cpu_count} {'CPU' if pool.cpu_count == 1 else 'CPUs'}" if pool.cpu_count else ""

            if failed_count:
                status = f"**{failed_count} {'shard' if failed_count == 1 else 'shards'} failed**"
            elif not complete:
                status = f"**Partial shard data** ({len(pool.shards)} of {pool.configured_shards} recorded)"
            elif staggered(pool):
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
            elif not complete or staggered(pool):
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
            "<sub>Shard process intervals were not recorded (run tests with <code>ci-esta-pytest run-local</code> "
            f"and upload with <code>publish-shard-measurements</code> for finish spread and slot occupancy).{detail}</sub>"
        )
    return lines


def render_cost_diagnostics(
    report: CiObservabilityReportV1,
    *,
    include_raw_ledger: bool = True,
) -> list[str]:
    """Render a compact per-SKU runner cost summary for the Runners fold.

    Keeps the primary view concise with humanized billing units and delegates the
    Level-2 raw per-job rate ledger to `report._cost_details` when requested.
    """
    if report.collection_status == CollectionStatus.UNAVAILABLE:
        return ["<sub>Runner cost unavailable because run timing collection failed.</sub>"]

    cost = report.runner_cost
    headline = (
        f"**Estimated runner cost: ${cost.estimated_cost_usd:f}**"
        if cost.estimated_cost_usd is not None
        else "**Estimated runner cost: withheld** (unpriced runner usage below)"
    )
    lines = [
        f"{headline} · {format_seconds(cost.raw_runner_seconds)} elapsed runner time "
        f"({cost.estimated_rounded_runner_minutes} rounded min)",
        "",
    ]

    if cost.by_sku:
        lines += [
            "| Runner | Billing | Usage | Rate | Est. cost |",
            "| :--- | :--- | ---: | ---: | ---: |",
        ]
        for item in cost.by_sku:
            provider, sep, _ = item.sku.partition(":")
            if sep and (plugin := PLUGINS.get(provider)):
                billing = f"{provider} {plugin.billing_unit.replace(' ', '-')}"
                usage = format_nb_seconds(item.raw_runner_seconds)
            else:
                billing, usage = "GitHub per-minute", f"{item.estimated_rounded_runner_minutes}&nbsp;min"
            lines.append(
                f"| {markdown.cell(markdown.code(item.runner_label))} | {markdown.cell(billing)} | "
                f"{usage} | ${item.usd_per_minute:f}/m | **${item.estimated_cost_usd:f}** |"
            )
        lines += [
            "",
            f"<sub>List-price estimates before allowances, credits, and discounts ([GitHub pricing]({PRICING_URL})); "
            "not an invoice.</sub>",
        ]
    if cost.unpriced_rounded_runner_minutes:
        lines += [
            "",
            f"<sub>Exact total withheld: {cost.unpriced_rounded_runner_minutes} rounded runner min had no "
            "matching SKU or explicit rate (<code>runner-sku-rates-json</code>).</sub>",
        ]
    if len(cost.billed_attempts) > 1:
        lines += ["", f"<sub>Includes workflow attempts: {', '.join(str(att) for att in cost.billed_attempts)}.</sub>"]

    overlap = report.overlapping_prior_runner_cost
    if overlap.runs:
        overlap_cost = f" (${overlap.estimated_cost_usd:f} est.)" if overlap.estimated_cost_usd is not None else ""
        lines += [
            "",
            f"<sub>Overlapping prior PR runs (not added to this run): {len(overlap.runs)} "
            f"{'run' if len(overlap.runs) == 1 else 'runs'}, {format_seconds(overlap.raw_runner_seconds)} raw "
            f"({overlap.estimated_rounded_runner_minutes} rounded min){overlap_cost}.</sub>",
        ]

    if include_raw_ledger and any(job.rounded_minutes is not None for job in report.billing_jobs):
        from ci_esta.ci_observability.report import _cost_details

        lines += ["", *_cost_details(report)]
    return lines
