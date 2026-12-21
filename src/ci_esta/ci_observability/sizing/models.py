"""Versioned structured contracts for historical runner sizing and opportunity ranking.

This module owns structured decision data only (no sticky PR layout, wording, or
markdown rendering). Every decision explicitly separates proven comparative
savings from single-runner modelled candidates, enforces ``P >= 10%`` inclusive
on estimated unrounded savings after overhead on the affected job, and exposes
one narrow ``SizingOutcomeV1`` contract for downstream renderers.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ci_esta.ci_observability.bottlenecks import StepPhase as StepPhase


class _SizingContract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class BillingUnit(StrEnum):
    PER_SECOND = "per_second"
    PER_MINUTE = "per_minute"
    UNKNOWN = "unknown"


class WorkloadScope(StrEnum):
    FULL = "full"
    SELECTED = "selected"
    UNKNOWN = "unknown"


class SizingAction(StrEnum):
    KEEP = "keep"
    DOWNSIZE = "downsize"
    UPSIZE = "upsize"
    SWITCH_PROVIDER = "switch_provider"
    HOLD = "hold"


class EvidenceTier(StrEnum):
    """Epistemic status of a sizing decision."""

    PROVEN = "proven"
    CANDIDATE = "candidate"
    INSUFFICIENT = "insufficient"


class DecisionConfidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class GuardSeverity(StrEnum):
    BLOCKER = "blocker"
    CAUTION = "caution"
    INFO = "info"


class GuardCode(StrEnum):
    UNKNOWN_WORKLOAD_SCOPE = "unknown_workload_scope"
    SPARSE_SAMPLES = "sparse_samples"
    MISSING_CPU_TELEMETRY = "missing_cpu_telemetry"
    LOW_CPU_COVERAGE = "low_cpu_coverage"
    MISSING_PEAK_CPU = "missing_peak_cpu"
    OCCUPANCY_NOT_CPU = "occupancy_not_cpu"
    SHARDS_EXCEED_TARGET_CORES = "shards_exceed_target_cores"
    SETUP_PEAK_ISOLATED = "setup_peak_isolated"
    SETUP_DOMINATED = "setup_dominated"
    OOM_KILLS_OBSERVED = "oom_kills_observed"
    MEMORY_PRESSURE_HIGH = "memory_pressure_high"
    MEMORY_HEADROOM_INSUFFICIENT = "memory_headroom_insufficient"
    MISSING_MEMORY_TELEMETRY = "missing_memory_telemetry"
    QUEUE_TIME_DOMINANT = "queue_time_dominant"
    QUEUE_REGRESSION = "queue_regression"
    UNSTABLE_JOB_RETRIES = "unstable_job_retries"
    FAILURE_RATE_REGRESSION = "failure_rate_regression"
    PRICE_BREAK_ELIMINATES_SAVINGS = "price_break_eliminates_savings"
    MINUTE_ROUNDING_CLIFF = "minute_rounding_cliff"
    ZERO_COST_BASELINE = "zero_cost_baseline"
    UNPRICED_RUNNER = "unpriced_runner"
    CRITICAL_PATH_REGRESSION = "critical_path_regression"
    CRITICAL_PATH_UNKNOWN = "critical_path_unknown"
    SELECTIVE_ONLY_COHORT = "selective_only_cohort"
    MIXED_WORKLOAD_SCOPE = "mixed_workload_scope"
    INSUFFICIENT_SAVINGS = "insufficient_savings"
    TARGET_OBSERVATIONS_SPARSE = "target_observations_sparse"
    CROSS_PROVIDER_DISALLOWED = "cross_provider_disallowed"


class RunnerSpecV1(_SizingContract):
    """Canonical description of one runner SKU used for sizing and pricing."""

    runner_label: str = Field(min_length=1, max_length=128)
    provider: str = Field(min_length=1, max_length=64)
    family: str = Field(min_length=1, max_length=64)
    sku: str | None = Field(default=None, max_length=128)
    cores: float | None = Field(default=None, gt=0)
    memory_limit_bytes: int | None = Field(default=None, ge=0)
    usd_per_minute: Decimal | None = Field(default=None, ge=0)
    billing_unit: BillingUnit = BillingUnit.UNKNOWN
    is_premium_tier: bool = False


class StepSizingSampleV1(_SizingContract):
    """One measured step within a historical job execution.

    ``phase`` remains ``StepPhase.UNKNOWN`` unless explicitly classified by
    structured phase evidence; step names alone never authorize phase discounting.
    """

    step_number: int = Field(ge=1)
    step_name: str = Field(min_length=1, max_length=500)
    phase: StepPhase = StepPhase.UNKNOWN
    wall_seconds: float = Field(ge=0)
    avg_cores: float | None = Field(default=None, ge=0)


class JobSizingSampleV1(_SizingContract):
    """One deduplicated historical job attempt with optional host/critical-path signals."""

    repository: str = Field(min_length=1, max_length=256)
    workflow_name: str = Field(default="", max_length=256)
    run_id: int = Field(ge=1)
    job_id: int = Field(ge=1)
    run_attempt: int = Field(default=1, ge=1)
    job_name: str = Field(min_length=1, max_length=500)
    job_family: str = Field(min_length=1, max_length=500)
    status: str = Field(min_length=1, max_length=64)
    conclusion: str | None = Field(default=None, max_length=64)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    observed_at: datetime | None = None
    wall_seconds: float | None = Field(default=None, ge=0)
    billed_seconds: float | None = Field(default=None, ge=0)
    queue_seconds: float | None = Field(default=None, ge=0)
    runner_labels: list[str] = Field(default_factory=list)
    runner_label: str | None = Field(default=None, max_length=128)
    runner_name: str | None = Field(default=None, max_length=256)
    runner_group_name: str | None = Field(default=None, max_length=256)
    provider: str | None = Field(default=None, max_length=64)
    sku: str | None = Field(default=None, max_length=128)
    repository_private: bool | None = None
    allocated_cores: float | None = Field(default=None, gt=0)
    covered_cpu_seconds: float | None = Field(default=None, ge=0)
    used_core_seconds: float | None = Field(default=None, ge=0)
    peak_cores: float | None = Field(default=None, ge=0)
    memory_anon_peak_bytes: int | None = Field(default=None, ge=0)
    memory_peak_bytes: int | None = Field(default=None, ge=0)
    memory_limit_bytes: int | None = Field(default=None, ge=0)
    memory_kills: int = Field(default=0, ge=0)
    io_stall_seconds: float | None = Field(default=None, ge=0)
    billed_cost_usd: Decimal | None = Field(default=None, ge=0)
    estimated_cost_usd: Decimal | None = Field(default=None, ge=0)
    cost_is_authoritative: bool = False
    slot_occupancy: float | None = Field(default=None, ge=0)
    configured_shards: int | None = Field(default=None, ge=1)
    critical_path_complete: bool = False
    on_execution_path: bool | None = None
    on_observed_path: bool | None = None
    slack_seconds: float | None = Field(default=None, ge=0)
    workload_scope: WorkloadScope = WorkloadScope.UNKNOWN
    steps: list[StepSizingSampleV1] = Field(default_factory=list)

    @property
    def effective_memory_peak_bytes(self) -> int | None:
        if self.memory_anon_peak_bytes is not None:
            return self.memory_anon_peak_bytes
        return self.memory_peak_bytes

    @property
    def effective_cost_usd(self) -> Decimal | None:
        return self.billed_cost_usd if self.billed_cost_usd is not None else self.estimated_cost_usd

    @property
    def cpu_coverage_ratio(self) -> float | None:
        if self.covered_cpu_seconds is None or self.wall_seconds is None or self.wall_seconds <= 0:
            return None
        return min(self.covered_cpu_seconds / self.wall_seconds, 1.0)

    @property
    def avg_cores(self) -> float | None:
        if self.used_core_seconds is None or self.covered_cpu_seconds is None or self.covered_cpu_seconds <= 0:
            return None
        return self.used_core_seconds / self.covered_cpu_seconds


class SizingPolicyV1(_SizingContract):
    """Explicit, inspectable thresholds governing runner sizing decisions."""

    min_samples: int = Field(default=5, ge=2)
    min_comparative_samples: int = Field(default=5, ge=2)
    min_cpu_coverage: float = Field(default=0.75, gt=0, le=1.0)
    min_cpu_sample_share: float = Field(default=0.80, gt=0, le=1.0)
    min_memory_sample_share: float = Field(default=0.80, gt=0, le=1.0)
    memory_headroom_ratio: float = Field(default=0.75, gt=0, lt=1.0)
    high_memory_pressure_ratio: float = Field(default=0.88, gt=0, le=1.0)
    max_retry_rate_for_downsize: float = Field(default=0.15, ge=0, le=1.0)
    min_pass_rate_for_downsize: float = Field(default=0.85, gt=0, le=1.0)
    max_failure_rate_regression: float = Field(default=0.05, ge=0, le=1.0)
    max_critical_path_regression_seconds: float = Field(default=15.0, ge=0)
    max_critical_path_regression_ratio: float = Field(default=0.10, ge=0)
    max_wall_regression_ratio: float = Field(default=0.35, ge=0)
    min_savings_ratio: float = Field(default=0.10, ge=0, lt=1.0)
    min_savings_per_pass_usd: Decimal = Field(default=Decimal("0.000500"), ge=0)
    setup_peak_max_wall_share: float = Field(default=0.20, gt=0, lt=1.0)
    setup_dominated_wall_share: float = Field(default=0.50, gt=0, le=1.0)
    queue_dominant_share: float = Field(default=0.40, gt=0, le=1.0)
    upsize_cpu_saturation_ratio: float = Field(default=0.85, gt=0, le=1.0)
    upsize_avg_cpu_ratio: float = Field(default=0.65, gt=0, le=1.0)
    min_upsize_critical_path_savings_seconds: float = Field(default=20.0, ge=0)
    allow_cross_provider: bool = False
    allow_jog_max: bool = False
    require_peak_cpu_for_downsize: bool = True
    require_memory_for_downsize: bool = True

    @model_validator(mode="after")
    def ordered_ratios(self) -> Self:
        if self.memory_headroom_ratio >= self.high_memory_pressure_ratio:
            raise ValueError("memory_headroom_ratio must be strictly less than high_memory_pressure_ratio")
        return self


class SizingGuardV1(_SizingContract):
    """One structured guard evaluation attached to a candidate or job decision."""

    code: GuardCode
    severity: GuardSeverity
    detail: str = Field(min_length=1, max_length=400)
    observed: float | None = None
    threshold: float | None = None


class CohortStatsV1(_SizingContract):
    """Aggregated historical telemetry for one comparable job + runner cohort."""

    runner: RunnerSpecV1
    workload_scope: WorkloadScope
    distinct_runs: int = Field(ge=0)
    total_attempts: int = Field(ge=0)
    completed_passes: int = Field(ge=0)
    failed_attempts: int = Field(ge=0)
    cancelled_attempts: int = Field(ge=0)
    retried_runs: int = Field(ge=0)
    pass_rate: float | None = Field(default=None, ge=0, le=1.0)
    retry_rate: float | None = Field(default=None, ge=0, le=1.0)
    median_wall_seconds: float | None = Field(default=None, ge=0)
    p95_wall_seconds: float | None = Field(default=None, ge=0)
    median_queue_seconds: float | None = Field(default=None, ge=0)
    p95_queue_seconds: float | None = Field(default=None, ge=0)
    cpu_samples: int = Field(default=0, ge=0)
    median_cpu_coverage: float | None = Field(default=None, ge=0, le=1.0)
    median_avg_cores: float | None = Field(default=None, ge=0)
    p95_avg_cores: float | None = Field(default=None, ge=0)
    peak_cpu_samples: int = Field(default=0, ge=0)
    p95_peak_cores: float | None = Field(default=None, ge=0)
    max_peak_cores: float | None = Field(default=None, ge=0)
    memory_samples: int = Field(default=0, ge=0)
    p95_memory_peak_bytes: int | None = Field(default=None, ge=0)
    max_memory_peak_bytes: int | None = Field(default=None, ge=0)
    memory_kills: int = Field(default=0, ge=0)
    occupancy_samples: int = Field(default=0, ge=0)
    median_slot_occupancy: float | None = Field(default=None, ge=0)
    max_configured_shards: int | None = Field(default=None, ge=1)
    median_setup_wall_share: float | None = Field(default=None, ge=0, le=1.0)
    setup_peak_isolated: bool = False
    critical_path_samples: int = Field(default=0, ge=0)
    critical_path_rate: float | None = Field(default=None, ge=0, le=1.0)
    p10_slack_seconds: float | None = Field(default=None, ge=0)
    median_slack_seconds: float | None = Field(default=None, ge=0)
    priced_attempts: int = Field(default=0, ge=0)
    authoritative_cost_attempts: int = Field(default=0, ge=0)
    total_observed_cost_usd: Decimal | None = Field(default=None, ge=0)
    median_pass_cost_usd: Decimal | None = Field(default=None, ge=0)
    effective_cost_per_pass_usd: Decimal | None = Field(default=None, ge=0)
    effective_unrounded_cost_per_pass_usd: Decimal | None = Field(default=None, ge=0)


class CandidateEvaluationV1(_SizingContract):
    """Quantified cost/time tradeoff and guard verdict for one target runner."""

    target: RunnerSpecV1
    action: SizingAction
    evidence_tier: EvidenceTier
    confidence: DecisionConfidence
    eligible: bool
    comparative_samples: int = Field(default=0, ge=0)
    expected_wall_seconds: float | None = Field(default=None, ge=0)
    worst_case_wall_seconds: float | None = Field(default=None, ge=0)
    expected_wall_delta_seconds: float | None = None
    worst_case_wall_delta_seconds: float | None = None
    queue_delta_seconds: float | None = None
    projected_critical_path_delta_seconds: float | None = None
    current_cost_per_pass_usd: Decimal | None = Field(default=None, ge=0)
    expected_cost_per_pass_usd: Decimal | None = Field(default=None, ge=0)
    worst_case_cost_per_pass_usd: Decimal | None = Field(default=None, ge=0)
    expected_savings_per_pass_usd: Decimal | None = None
    conservative_savings_per_pass_usd: Decimal | None = None
    estimated_unrounded_savings_ratio: float | None = None
    expected_savings_ratio: float | None = None
    conservative_savings_ratio: float | None = None
    expected_window_savings_usd: Decimal | None = None
    conservative_window_savings_usd: Decimal | None = None
    break_even_slowdown_multiplier: float | None = Field(default=None, gt=0)
    rounding_cliff_share: float | None = Field(default=None, ge=0, le=1.0)
    guards: list[SizingGuardV1] = Field(default_factory=list)


class SizingOutcomeV1(_SizingContract):
    """Narrow, flat decision outcome consumed by downstream renderers."""

    repository: str
    workflow_name: str
    job_name: str
    job_family: str
    rank: int | None = Field(default=None, ge=1)
    action: SizingAction
    evidence_tier: EvidenceTier
    confidence: DecisionConfidence
    current_runner: str
    target_runner: str | None = None
    sample_count: int = Field(ge=0)
    comparative_samples: int = Field(default=0, ge=0)
    current_cost_per_pass_usd: Decimal | None = Field(default=None, ge=0)
    target_cost_per_pass_usd: Decimal | None = Field(default=None, ge=0)
    estimated_unrounded_savings_ratio: float | None = None
    savings_per_pass_usd: Decimal | None = None
    window_savings_usd: Decimal | None = None
    wall_delta_seconds: float | None = None
    critical_path_delta_seconds: float | None = None
    blocker_codes: list[GuardCode] = Field(default_factory=list)
    caution_codes: list[GuardCode] = Field(default_factory=list)


class SizingDecisionV1(_SizingContract):
    """Final per-job runner sizing decision composing its narrow renderer outcome and full evidence."""

    outcome: SizingOutcomeV1
    current: CohortStatsV1
    recommended: CandidateEvaluationV1 | None = None
    candidates: list[CandidateEvaluationV1] = Field(default_factory=list)
    observed_alternative_cohorts: list[CohortStatsV1] = Field(default_factory=list)
    guards: list[SizingGuardV1] = Field(default_factory=list)

    @model_validator(mode="after")
    def enforce_epistemic_invariants(self) -> Self:
        # INVARIANT I1: Weak/insufficient evidence can never produce an automatic downsize.
        if self.outcome.evidence_tier == EvidenceTier.INSUFFICIENT and self.outcome.action == SizingAction.DOWNSIZE:
            raise ValueError("insufficient evidence cannot recommend downsizing")
        # INVARIANT I2: A sizing change decision must name its recommended target.
        if self.outcome.action in {SizingAction.DOWNSIZE, SizingAction.UPSIZE, SizingAction.SWITCH_PROVIDER}:
            if self.recommended is None:
                raise ValueError(f"action {self.outcome.action} requires a recommended candidate")
        return self


class SizingSummaryV1(_SizingContract):
    """Aggregate accounting keeping proven savings strictly separate from candidates."""

    input_samples: int = Field(ge=0)
    deduplicated_samples: int = Field(ge=0)
    jobs_evaluated: int = Field(ge=0)
    opportunities_count: int = Field(ge=0)
    proven_opportunities: int = Field(ge=0)
    candidate_opportunities: int = Field(ge=0)
    oom_upsize_opportunities: int = Field(ge=0)
    kept_jobs: int = Field(ge=0)
    held_jobs: int = Field(ge=0)
    total_observed_cost_usd: Decimal | None = Field(default=None, ge=0)
    proven_window_savings_usd: Decimal = Field(default=Decimal("0"), ge=0)
    candidate_expected_window_savings_usd: Decimal = Field(default=Decimal("0"), ge=0)
    candidate_conservative_window_savings_usd: Decimal = Field(default=Decimal("0"), ge=0)


class SizingPlanV1(_SizingContract):
    """Top-level structured output of historical runner sizing and ranking."""

    schema_version: Literal["ci-esta/sizing-plan/v1"] = "ci-esta/sizing-plan/v1"
    policy: SizingPolicyV1
    summary: SizingSummaryV1
    opportunities: list[SizingDecisionV1] = Field(default_factory=list)
    decisions: list[SizingDecisionV1] = Field(default_factory=list)

    @property
    def outcomes(self) -> list[SizingOutcomeV1]:
        """Narrow renderer-facing outcomes in ranked decision order."""
        return [decision.outcome for decision in self.decisions]
