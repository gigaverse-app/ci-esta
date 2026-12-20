"""Internal contract for opt-in runner price catalogs."""

from abc import ABC, abstractmethod
from decimal import Decimal
from typing import ClassVar, Self

from ci_esta.ci_observability.models import RunnerSkuRateV1


class PluginRate(RunnerSkuRateV1, ABC):
    """A resolved list rate. Plugins own eligibility, billing granularity and price provenance."""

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
