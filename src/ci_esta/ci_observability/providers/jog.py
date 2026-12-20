"""Jog and Jog Max list prices verified 2026-12-20."""

from decimal import ROUND_CEILING, Decimal
from typing import Self

from ci_esta.ci_observability.providers.base import PluginRate

# Jog Max uses the same sizes at twice the standard list price.
_RATES = {
    tier if cores == 2 else f"{tier}-{cores}vcpu": (cores, Decimal(price) * multiplier)
    for cores, price in ((2, "0.0012"), (4, "0.0024"), (8, "0.0044"), (16, "0.0088"), (32, "0.0176"))
    for tier, multiplier in (("jog", 1), ("jog-max", 2))
}


class JogRate(PluginRate):
    name = "jog"
    billing_unit = "per second"
    description = ("[Jog pricing](https://usejog.com/docs/pricing/) · 2026-12-20 · per second before credits. "
                   "Each job rounds up to a millionth of a dollar.")

    @classmethod
    def match(cls, label: str, repository_private: bool | None) -> Self | None:
        if label not in _RATES:
            return None
        cores, rate = _RATES[label]
        return cls(sku=f"list_20261220_{label}", runner_label=label, allocated_cores=cores, usd_per_minute=rate)

    def charge(self, seconds: Decimal) -> Decimal:
        """https://usejog.com/docs/costs/ specifies per-job rounding before aggregation."""
        return (seconds * self.usd_per_minute / 60).quantize(Decimal("0.000001"), rounding=ROUND_CEILING)
