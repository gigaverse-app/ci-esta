"""Internal contract for opt-in runner price catalogs."""

from abc import ABC, abstractmethod
from decimal import Decimal
from typing import ClassVar, Self

from pydantic import BaseModel, ConfigDict, Field

from ci_esta.ci_observability.models import ObservedJobV1, RunnerSkuRateV1


class JobEvidence(BaseModel):
    """One provider observation, keyed by GitHub job ID rather than display name."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)
    billed_cost_usd: Decimal = Field(ge=0)
    covered_seconds: float = Field(default=0, ge=0)
    used_core_seconds: float | None = Field(default=None, ge=0)
    peak_cores: float | None = Field(default=None, ge=0)


class ProviderEvidence(BaseModel):
    """Optional typed report extension. Replay only renders stored data."""

    jobs: dict[int, JobEvidence] = Field(default_factory=dict)

    @classmethod
    @abstractmethod
    def collect(cls, repository: str, workflow: str | None, jobs: list[ObservedJobV1]) -> Self | None:
        """Fetch optional measurements for jobs matched to this provider."""

    def section(self, jobs: list[ObservedJobV1]) -> list[str]:
        return []

    def metrics(self) -> list[str]:
        return []



class PluginRate(RunnerSkuRateV1, ABC):
    """A resolved list rate. Plugins own eligibility, billing granularity and price provenance."""

    evidence: ClassVar[type[ProviderEvidence] | None] = None
    dedicated_vm: ClassVar[bool] = False
    runner_prefix: ClassVar[str | None] = None
    name: ClassVar[str]
    description: ClassVar[str]
    billing_unit: ClassVar[str]
    usd_per_minute: Decimal

    @classmethod
    @abstractmethod
    def match(cls, label: str, repository_private: bool | None) -> Self | None:
        """Return a rate only for a recognized exact label."""

    @abstractmethod
    def charge(self, seconds: Decimal) -> Decimal:
        """Return USD for one timed attempt, including this provider's rounding."""
