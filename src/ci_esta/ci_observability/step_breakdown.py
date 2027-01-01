"""Intra-job step-level breakdown and overhead findings over saved `ci-esta runs` history.

Invariants enforced in this module:
- I1 (reuse existing owners): Delegates base step lifecycle classification to
  `ci_esta.ci_observability.bottlenecks.classify_step_phase`, run/job deduplication to
  `ci_esta.ci_observability.waste.history`, and elapsed-time arithmetic to
  `ci_esta.timing.elapsed_seconds`.
- I2 (unknown timings are never zero): Jobs lacking queue timestamps are excluded from
  queue totals (`total_queue_seconds=None` when `jobs_with_queue == 0`); skipped or
  untimed steps are excluded from bucket totals rather than coerced to `0.0`.
- I3 (deterministic threshold-gated findings): Intra-job findings fire strictly from
  the named module threshold constants below across deduplicated completed billed jobs.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from statistics import median
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ci_esta.ci_observability.bottlenecks import StepPhase, classify_step_phase
from ci_esta.ci_observability.waste.history import RunLineV1, Work, is_unbilled, unique_runs, was_read, worked_jobs
from ci_esta.timing import elapsed_seconds

# Named finding thresholds (Invariant I3).
CONTAINER_INIT_MIN_MEDIAN_SECONDS: float = 15.0
CONTAINER_INIT_MIN_TOTAL_SECONDS: float = 120.0
SETUP_DOMINATED_MIN_SHARE: float = 0.50
SETUP_DOMINATED_MIN_TOTAL_SECONDS: float = 300.0
CACHE_OVERHEAD_MIN_SHARE: float = 0.20
CACHE_OVERHEAD_MIN_TOTAL_SECONDS: float = 180.0

_MAX_EVIDENCE_ITEMS = 5


class StepBucket(StrEnum):
    """High-level intra-job time buckets derived from step lifecycle and command hints."""

    CONTAINERS = "containers"
    SETUP_INSTALL = "setup_install"
    CACHE = "cache"
    BUILD = "build"
    TESTS = "tests"
    OTHER = "other"


BUCKET_ORDER: tuple[StepBucket, ...] = (
    StepBucket.CONTAINERS,
    StepBucket.SETUP_INSTALL,
    StepBucket.CACHE,
    StepBucket.BUILD,
    StepBucket.TESTS,
    StepBucket.OTHER,
)

# Narrow sub-bucket refinements layered on top of `bottlenecks.classify_step_phase`.
_EXACT_CONTAINER_STEPS = frozenset({"Initialize containers", "Stop containers"})
_NATIVE_SERVICE_PATTERN = re.compile(
    r"\b(?:setup-native-postgres|native\s+(?:postgres(?:ql)?|redis|mysql|service))\b",
    re.IGNORECASE,
)
_CONTAINER_PATTERN = re.compile(
    r"(?:\bservice-container\b"
    r"|\b(?:initialize|init|start|pull|boot|launch|wait\s+for)\b.*\b"
    r"(?:containers?|services?|postgres(?:ql)?|redis|mysql|mongodb|mongo|kafka|rabbitmq|elasticsearch)\b"
    r"|\bstop\s+containers?\b"
    r"|\bdocker[\s-]+compose\s+(?:up|start|pull)\b)",
    re.IGNORECASE,
)
_CACHE_ACTION_PATTERN = re.compile(
    r"(?:^|\b)(?:actions/cache(?:/(?:restore|save))?|usejog/cache(?:/(?:restore|save))?|setup-cached-[\w-]+)\b",
    re.IGNORECASE,
)
_CACHE_HINT_PATTERN = re.compile(
    r"(?:\b(?:restore|save|warm|hydrate|populate)\b.*\bcache\b"
    r"|\bcache\b.*\b(?:restore|save|hit|miss|deps|dependencies|packages)\b"
    r"|^(?:post\s+)?cache\b)",
    re.IGNORECASE,
)
_EXTRA_TEST_PATTERN = re.compile(
    r"\b(?:lake\s+build|cargo\s+test|go\s+test|(?:npm|pnpm|yarn|bun)\s+test)\b",
    re.IGNORECASE,
)
_BUILD_PATTERN = re.compile(
    r"(?:\bdocker\s+buildx?\b|\bdocker/build-push-action\b"
    r"|\b(?:compile|bundle|webpack|esbuild|rollup|tsup)\b"
    r"|\b(?:vite|next|nuxt|uv|hatch|cargo|go|npm\s+run|pnpm\s+run|yarn|bun\s+run)\s+build\b"
    r"|^\s*(?:run\s+)?build\b"
    r"|\bbuild\s+(?:image|container|package|wheel|dist|app|frontend|backend|assets|binary|artifacts?)\b)",
    re.IGNORECASE,
)
_EXTRA_SETUP_PATTERN = re.compile(r"^\s*(?:run\s+)?(?:install|configure)\b", re.IGNORECASE)


class StepBucketSummaryV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    bucket: StepBucket
    seconds: float = Field(ge=0)
    share: float = Field(ge=0, le=1)
    step_count: int = Field(ge=0)
    job_count: int = Field(ge=0)


class StepFindingV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    id: Literal["container-init-overhead", "setup-dominated-ci", "cache-overhead"]
    priority: Literal["high", "medium", "low"]
    title: str
    advice: str
    runner_seconds: float = Field(ge=0)
    runs: int = Field(ge=0)
    jobs: int = Field(ge=0)
    evidence: list[str] = Field(default_factory=list)
    command: str | None = None


class StepBreakdownV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    runs: int = Field(ge=0)
    jobs_analyzed: int = Field(ge=0)
    jobs_with_steps: int = Field(ge=0)
    jobs_with_queue: int = Field(ge=0)
    total_queue_seconds: float | None = Field(default=None, ge=0)
    median_queue_seconds: float | None = Field(default=None, ge=0)
    total_step_seconds: float = Field(ge=0)
    buckets: list[StepBucketSummaryV1] = Field(default_factory=list)
    findings: list[StepFindingV1] = Field(default_factory=list)


def classify_step_bucket(name: str, *, prior_step_names: frozenset[str] = frozenset()) -> StepBucket:
    """Map one GitHub Actions step name to its `StepBucket` via `bottlenecks.classify_step_phase` (Invariant I1)."""
    stripped = name.strip()
    phase, _, _ = classify_step_phase(stripped, prior_step_names=prior_step_names)
    inner = stripped[5:].strip() if stripped.startswith("Post ") else stripped

    if stripped in _EXACT_CONTAINER_STEPS or (
        _CONTAINER_PATTERN.search(inner) and not _NATIVE_SERVICE_PATTERN.search(inner)
    ):
        return StepBucket.CONTAINERS

    if _CACHE_ACTION_PATTERN.search(inner) or (
        phase is not StepPhase.WORK and _CACHE_HINT_PATTERN.search(stripped)
    ):
        return StepBucket.CACHE

    if _EXTRA_TEST_PATTERN.search(stripped) or phase is StepPhase.WORK:
        return StepBucket.TESTS

    if _BUILD_PATTERN.search(stripped):
        return StepBucket.BUILD

    if phase is StepPhase.SETUP or (phase is StepPhase.UNKNOWN and _EXTRA_SETUP_PATTERN.search(stripped)):
        return StepBucket.SETUP_INSTALL

    return StepBucket.OTHER


def _is_container_init_step(name: str, bucket: StepBucket) -> bool:
    """Return True for container/service initialization steps (excluding Stop/Post teardown)."""
    if bucket is not StepBucket.CONTAINERS:
        return False
    stripped = name.strip()
    return stripped != "Stop containers" and not stripped.lower().startswith(("stop ", "post "))


def _top_evidence(counts: dict[str, float]) -> list[str]:
    ordered = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    return [label for label, _ in ordered[:_MAX_EVIDENCE_ITEMS]]


@dataclass
class _StepAccumulator:
    """Mutable per-history accumulator for step buckets, queue times, and finding inputs."""

    bucket_seconds: dict[StepBucket, float] = field(default_factory=lambda: {b: 0.0 for b in BUCKET_ORDER})
    bucket_step_counts: dict[StepBucket, int] = field(default_factory=lambda: {b: 0 for b in BUCKET_ORDER})
    bucket_job_counts: dict[StepBucket, int] = field(default_factory=lambda: {b: 0 for b in BUCKET_ORDER})
    queue_durations: list[float] = field(default_factory=list)
    container_init_per_job: list[float] = field(default_factory=list)
    container_init_run_ids: set[int] = field(default_factory=set)
    container_init_evidence: dict[str, float] = field(default_factory=dict)
    cache_run_ids: set[int] = field(default_factory=set)
    cache_evidence: dict[str, float] = field(default_factory=dict)
    step_run_ids: set[int] = field(default_factory=set)
    step_evidence: dict[str, float] = field(default_factory=dict)
    jobs_analyzed: int = 0
    jobs_with_steps: int = 0

    def add_job(self, run_id: int, workflow_label: str, work: Work) -> None:
        self.jobs_analyzed += 1

        # Queue time: unknown timings are never coerced to 0 (Invariant I2).
        queue_s = elapsed_seconds(work.job.created_at, work.job.started_at)
        if queue_s is not None:
            self.queue_durations.append(queue_s)

        if not (was_read(work.job, "steps") and work.job.steps):
            return

        seen_names: set[str] = set()
        job_buckets_seen: set[StepBucket] = set()
        job_step_total = 0.0
        job_container_init = 0.0
        job_cache_total = 0.0

        for step in sorted(work.job.steps, key=lambda item: item.number):
            bucket = classify_step_bucket(step.name, prior_step_names=frozenset(seen_names))
            seen_names.add(step.name.strip())
            if step.conclusion == "skipped":
                continue
            duration = elapsed_seconds(step.started_at, step.completed_at)
            if duration is None:
                continue
            self.bucket_seconds[bucket] += duration
            self.bucket_step_counts[bucket] += 1
            job_buckets_seen.add(bucket)
            job_step_total += duration
            if _is_container_init_step(step.name, bucket):
                job_container_init += duration
            if bucket is StepBucket.CACHE:
                job_cache_total += duration

        if job_buckets_seen:
            self.jobs_with_steps += 1
            self.step_run_ids.add(run_id)
            self.step_evidence[workflow_label] = self.step_evidence.get(workflow_label, 0.0) + job_step_total
            for bucket in job_buckets_seen:
                self.bucket_job_counts[bucket] += 1

        if job_container_init > 0:
            self.container_init_per_job.append(job_container_init)
            self.container_init_run_ids.add(run_id)
            self.container_init_evidence[workflow_label] = (
                self.container_init_evidence.get(workflow_label, 0.0) + job_container_init
            )

        if job_cache_total > 0:
            self.cache_run_ids.add(run_id)
            self.cache_evidence[workflow_label] = self.cache_evidence.get(workflow_label, 0.0) + job_cache_total


def _detect_findings(acc: _StepAccumulator, total_step_seconds: float) -> list[StepFindingV1]:
    """Detect high-impact intra-job bottlenecks using module threshold constants (Invariant I3)."""
    findings: list[StepFindingV1] = []

    if acc.container_init_per_job:
        total_init = sum(acc.container_init_per_job)
        median_init = median(acc.container_init_per_job)
        if median_init >= CONTAINER_INIT_MIN_MEDIAN_SECONDS and total_init >= CONTAINER_INIT_MIN_TOTAL_SECONDS:
            findings.append(
                StepFindingV1(
                    id="container-init-overhead",
                    priority="high",
                    title="Container initialization burns significant runner time",
                    advice=(
                        f"Container startup steps took a {median_init:.1f}s median per job "
                        f"({total_init:.0f}s total across {len(acc.container_init_per_job):,} job(s)). "
                        "Replace heavy Docker service containers with a runner-local native service where "
                        "applicable, or gate the job with `resolve-lane-evidence` so unaffected runs skip container "
                        "startup."
                    ),
                    runner_seconds=round(total_init, 1),
                    runs=len(acc.container_init_run_ids),
                    jobs=len(acc.container_init_per_job),
                    evidence=_top_evidence(acc.container_init_evidence),
                    command="ci-esta add evidence-reuse",
                )
            )

    if total_step_seconds <= 0:
        return findings

    non_test_setup = (
        acc.bucket_seconds[StepBucket.CONTAINERS]
        + acc.bucket_seconds[StepBucket.SETUP_INSTALL]
        + acc.bucket_seconds[StepBucket.CACHE]
    )
    setup_share = non_test_setup / total_step_seconds
    tests_seconds = acc.bucket_seconds[StepBucket.TESTS]
    tests_share = tests_seconds / total_step_seconds
    # Since setup_share + tests_share <= 1.0, setup_share >= 0.50 and tests_seconds < non_test_setup
    # guarantees tests are strictly a minority (< 50%).
    if (
        non_test_setup >= SETUP_DOMINATED_MIN_TOTAL_SECONDS
        and setup_share >= SETUP_DOMINATED_MIN_SHARE
        and tests_seconds < non_test_setup
    ):
        findings.append(
            StepFindingV1(
                id="setup-dominated-ci",
                priority="high",
                title="Non-test setup dominates measured step time",
                advice=(
                    f"Containers, environment setup/install, and caching consumed {setup_share * 100:.1f}% "
                    f"({non_test_setup:.0f}s of {total_step_seconds:.0f}s across {acc.jobs_with_steps:,} job(s)), "
                    f"while tests accounted for {tests_share * 100:.1f}% ({tests_seconds:.0f}s). "
                    "Caching, native services/containers, or packing jobs onto fewer runners will beat test selection."
                ),
                runner_seconds=round(non_test_setup, 1),
                runs=len(acc.step_run_ids),
                jobs=acc.jobs_with_steps,
                evidence=_top_evidence(acc.step_evidence),
            )
        )

    cache_seconds = acc.bucket_seconds[StepBucket.CACHE]
    cache_share = cache_seconds / total_step_seconds
    if cache_seconds >= CACHE_OVERHEAD_MIN_TOTAL_SECONDS and cache_share >= CACHE_OVERHEAD_MIN_SHARE:
        cache_jobs = acc.bucket_job_counts[StepBucket.CACHE]
        findings.append(
            StepFindingV1(
                id="cache-overhead",
                priority="medium",
                title="Cache restore and save steps consume a large share of CI time",
                advice=(
                    f"Cache steps consumed {cache_share * 100:.1f}% ({cache_seconds:.0f}s of "
                    f"{total_step_seconds:.0f}s across {cache_jobs:,} job(s)). "
                    "Measure cold vs warm cache hit rates and trim oversized cache paths or split volatile entries."
                ),
                runner_seconds=round(cache_seconds, 1),
                runs=len(acc.cache_run_ids),
                jobs=cache_jobs,
                evidence=_top_evidence(acc.cache_evidence),
            )
        )

    return findings


def analyze_step_breakdown(lines: Iterable[RunLineV1]) -> StepBreakdownV1 | None:
    """Compute a deterministic `StepBreakdownV1` across completed billed runs.

    Returns `None` when no completed jobs have timed steps or queue timestamps (Invariant I2).
    """
    finished = [
        line
        for line in unique_runs(lines)
        if not is_unbilled(line.run) and line.run.status == "completed"
    ]
    if not finished:
        return None

    acc = _StepAccumulator()
    for line in finished:
        workflow_label = line.run.path or line.run.name
        for work in worked_jobs(line):
            acc.add_job(line.run.id, workflow_label, work)

    if acc.jobs_with_steps == 0 and not acc.queue_durations:
        return None

    total_step_seconds = round(sum(acc.bucket_seconds.values()), 3)
    buckets = [
        StepBucketSummaryV1(
            bucket=bucket,
            seconds=round(acc.bucket_seconds[bucket], 3),
            share=(
                min(1.0, round(acc.bucket_seconds[bucket] / total_step_seconds, 4))
                if total_step_seconds > 0
                else 0.0
            ),
            step_count=acc.bucket_step_counts[bucket],
            job_count=acc.bucket_job_counts[bucket],
        )
        for bucket in BUCKET_ORDER
    ]

    return StepBreakdownV1(
        runs=len(finished),
        jobs_analyzed=acc.jobs_analyzed,
        jobs_with_steps=acc.jobs_with_steps,
        jobs_with_queue=len(acc.queue_durations),
        total_queue_seconds=round(sum(acc.queue_durations), 3) if acc.queue_durations else None,
        median_queue_seconds=round(median(acc.queue_durations), 3) if acc.queue_durations else None,
        total_step_seconds=total_step_seconds,
        buckets=buckets,
        findings=_detect_findings(acc, total_step_seconds),
    )
