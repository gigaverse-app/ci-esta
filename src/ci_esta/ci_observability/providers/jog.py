"""Jog and Jog Max list prices verified 2026-12-20."""

from decimal import ROUND_CEILING, Decimal
from typing import Self

from ci_esta.ci_observability.providers.base import PluginRate
from ci_esta.ci_observability.providers.jog_api import JogEvidence
from ci_esta.ci_observability.providers.jog_audit import audit
from ci_esta.ci_observability.providers.jog_catalog import JOG_RATES


class JogRate(PluginRate):
    audit = staticmethod(audit)
    cli_help = "Read Jog right-sizing advice and billing snapshots"
    adoption_tip = ("Use `runner-pricing-plugins: auto` for Jog estimates. For right-sizing, run "
                    "`ci-esta jog advice --repository OWNER/REPO` with a read-only advice token.")
    evidence = JogEvidence
    dedicated_vm = True
    runner_prefix = "jog-"
    name = "jog"
    billing_unit = "per second"
    description = ("[Jog pricing](https://usejog.com/docs/pricing/) · 2026-12-20 · per second before credits. "
                   "Each job rounds up to a millionth of a dollar.")

    @staticmethod
    def cli(argv: list[str]) -> int:
        from ci_esta.ci_observability.providers.jog_cli import main

        return main(argv)

    @classmethod
    def match(cls, label: str, repository_private: bool | None) -> Self | None:
        if label not in JOG_RATES:
            return None
        cores, rate = JOG_RATES[label]
        return cls(sku=f"list_20261220_{label}", runner_label=label, allocated_cores=cores, usd_per_minute=rate)

    def charge(self, seconds: Decimal) -> Decimal:
        """https://usejog.com/docs/costs/ specifies per-job rounding before aggregation."""
        return (seconds * self.usd_per_minute / 60).quantize(Decimal("0.000001"), rounding=ROUND_CEILING)
