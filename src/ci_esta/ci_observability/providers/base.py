"""Internal contract for opt-in runner price catalogs."""

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import TYPE_CHECKING, ClassVar, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ci_esta.ci_observability.models import ObservedJobV1, RunnerSkuRateV1

if TYPE_CHECKING:
    from ci_esta.adoption import Suggestion, _Job


class ResourceSample(BaseModel):
    """One provider-measured resource interval in Unix seconds, optionally bound to a GitHub step."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    start_seconds: float = Field(ge=0)
    end_seconds: float = Field(gt=0)
    avg_cores: float = Field(ge=0)
    step_number: int | None = Field(default=None, ge=1)
    step_name: str | None = None
    memory_bytes: int | None = Field(default=None, ge=0)
    io_stall_seconds: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def valid_window(self) -> Self:
        if self.end_seconds <= self.start_seconds:
            raise ValueError("Resource sample end_seconds must exceed start_seconds")
        return self

    @property
    def duration_seconds(self) -> float:
        return self.end_seconds - self.start_seconds


def clip_resource_samples(
    samples: Sequence[ResourceSample],
    *,
    window_start: float | None = None,
    window_end: float | None = None,
) -> tuple[list[ResourceSample], bool]:
    """Order, window-clip, and monotonically de-overlap resource samples.

    INVARIANT (I3): Single canonical enforcement point for non-overlapping, window-clipped
    interval series across all providers and allocation accounting. Returned samples satisfy
    ``s[i].end_seconds <= s[i + 1].start_seconds`` and lie within ``[window_start, window_end]``.
    """
    has_window = window_start is not None and window_end is not None
    if has_window:
        assert window_start is not None and window_end is not None
        if window_end <= window_start:
            return [], bool(samples)

    clipped = False
    ordered = sorted(samples, key=lambda item: (item.start_seconds, item.end_seconds))
    result: list[ResourceSample] = []
    cursor: float | None = window_start if has_window else None

    for sample in ordered:
        lo = sample.start_seconds
        hi = sample.end_seconds
        if has_window:
            assert window_start is not None and window_end is not None
            lo = max(lo, window_start)
            hi = min(hi, window_end)
            if hi <= lo:
                clipped = True
                continue
        if cursor is not None and hi <= cursor:
            clipped = True
            continue
        eff_lo = max(lo, cursor) if cursor is not None else lo
        if eff_lo > sample.start_seconds or hi < sample.end_seconds:
            clipped = True
            fraction = (hi - eff_lo) / sample.duration_seconds
            scaled_stall = (
                round(sample.io_stall_seconds * fraction, 6)
                if sample.io_stall_seconds is not None
                else None
            )
            sample = sample.model_copy(
                update={
                    "start_seconds": eff_lo,
                    "end_seconds": hi,
                    "io_stall_seconds": scaled_stall,
                }
            )
        cursor = hi
        result.append(sample)
    return result, clipped


class StepResourceEvidence(BaseModel):
    """Provider-measured resources attributed to one GitHub job step."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    step_number: int = Field(ge=1)
    step_name: str | None = None
    measured_seconds: float = Field(ge=0)
    avg_cores: float = Field(ge=0)
    peak_cores: float | None = Field(default=None, ge=0)
    memory_peak_bytes: int | None = Field(default=None, ge=0)
    io_stall_seconds: float | None = Field(default=None, ge=0)


class JobEvidence(BaseModel):
    """One provider observation, keyed by GitHub job ID rather than display name."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)
    provider: str | None = None
    job_id: int | None = None
    run_attempt: int | None = Field(default=None, ge=1)
    source_run_id: int | None = None
    billed_cost_usd: Decimal = Field(ge=0)
    covered_seconds: float = Field(default=0, ge=0)
    used_core_seconds: float | None = Field(default=None, ge=0)
    peak_cores: float | None = Field(default=None, ge=0)

    def resource_samples(self) -> tuple[ResourceSample, ...]:
        """Time-ordered native interval samples for this job, when captured by the provider."""
        return ()

    def step_resources(self) -> tuple[StepResourceEvidence, ...]:
        """Per-step native resource summaries for this job, when captured by the provider."""
        return ()


class ProviderEvidence(BaseModel, ABC):
    """Optional typed report extension. Replay only renders stored data."""

    provider: ClassVar[str] = ""
    jobs: Mapping[int, JobEvidence] = Field(default_factory=dict)

    @classmethod
    @abstractmethod
    def collect(cls, repository: str, workflow: str | None, jobs: list[ObservedJobV1]) -> Self | None:
        """Fetch optional measurements for jobs matched to this provider."""

    def job_samples(self, job_id: int) -> tuple[ResourceSample, ...]:
        """Native interval samples for one job, or empty when absent."""
        job = self.jobs.get(job_id)
        return job.resource_samples() if job is not None else ()

    def job_step_resources(self, job_id: int) -> tuple[StepResourceEvidence, ...]:
        """Per-step native resource summaries for one job, or empty when absent."""
        job = self.jobs.get(job_id)
        return job.step_resources() if job is not None else ()

    def section(self, jobs: list[ObservedJobV1]) -> list[str]:
        return []

    def metrics(self) -> list[str]:
        return []

    def memory_kills(self) -> Mapping[int, int]:
        return {}


class PluginRate(RunnerSkuRateV1, ABC):
    """A resolved list rate. Plugins own eligibility, billing granularity and price provenance."""

    cli_help: ClassVar[str] = ""
    adoption_tip: ClassVar[str] = ""
    evidence: ClassVar[type[ProviderEvidence] | None] = None
    dedicated_vm: ClassVar[bool] = False
    runner_prefix: ClassVar[str | None] = None
    name: ClassVar[str]
    description: ClassVar[str]
    billing_unit: ClassVar[str]
    usd_per_minute: Decimal

    @staticmethod
    def audit(source: str, job_id: str, job: "_Job") -> tuple[list[str], list["Suggestion"]]:
        return [], []

    @staticmethod
    def cli(argv: list[str]) -> int:
        raise NotImplementedError("Only providers with cli_help expose a command")

    @classmethod
    @abstractmethod
    def match(cls, label: str, repository_private: bool | None) -> Self | None:
        """Return a rate only for a recognized exact label."""

    @abstractmethod
    def charge(self, seconds: Decimal) -> Decimal:
        """Return USD for one timed attempt, including this provider's rounding."""
