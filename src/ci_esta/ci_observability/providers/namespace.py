"""Namespace pay-as-you-go list prices verified 2026-12-29."""

import math
from decimal import Decimal
from typing import Self

from ci_esta.ci_observability.providers.base import PluginRate

# https://namespace.so/pricing: units per minute are max(vCPU, RAM GB / 2) times the platform multiplier.
UNIT_USD_PER_MINUTE = Decimal("0.0015")
# https://namespace.so/docs/reference/github-actions/runner-configuration
# macOS is absent: the pricing page's macOS price contradicts its own formula.
PLATFORM_MULTIPLIERS: dict[str, int] = {
    **{f"ubuntu-{version}-{arch}": 1
       for version in ("20.04", "22.04", "24.04", "26.04") for arch in ("amd64", "arm64")},
    "windows-2022-amd64": 2,
}
# (vCPU, RAM GB) from https://namespace.so/docs/architecture/compute/machine-shapes
# Machines with 64 vCPU or over 64 GB need special access, so they stay unpriced.
SHAPES = ((1, 2), (2, 4), (2, 8), (4, 8), (4, 16), (8, 16), (8, 32), (16, 32), (16, 64), (32, 64))
NAMESPACE_RATES: dict[str, tuple[int, Decimal]] = {
    f"nscloud-{platform}-{vcpu}x{memory}": (vcpu, UNIT_USD_PER_MINUTE * multiplier * max(vcpu, Decimal(memory) / 2))
    for platform, multiplier in PLATFORM_MULTIPLIERS.items()
    for vcpu, memory in SHAPES
}
# Labels append cache, features, builders in that order. Removing them in reverse accepts no other order.
OPTION_SUFFIXES = ("-with-builders", "-with-features", "-with-cache")

MINIMUM_MINUTES = 1
DROPPED_REMAINDER_SECONDS = 15


class NamespaceRate(PluginRate):
    # Seen on jobs; Namespace does not document the format. A different name stays unpriced under `auto`.
    runner_prefix = "nsc-runner-"
    name = "namespace"
    billing_unit = "per minute"
    description = ("[Namespace pricing](https://namespace.so/pricing) · 2026-12-29 · pay-as-you-go rate per minute "
                   "before credits. Each job is at least one minute; a remainder of 15 seconds or less is dropped.")

    @classmethod
    def match(cls, label: str, repository_private: bool | None) -> Self | None:
        base = label
        for suffix in OPTION_SUFFIXES:
            base = base.removesuffix(suffix)
        if base not in NAMESPACE_RATES:
            return None
        cores, rate = NAMESPACE_RATES[base]
        # SKU names allow no dots and at most 64 characters, so they leave out the options.
        return cls(sku=f"list_20261229_{base.replace('.', '_')}", runner_label=label, allocated_cores=cores,
                   usd_per_minute=rate)

    def charge(self, seconds: Decimal) -> Decimal:
        """https://namespace.so/docs/architecture/compute/machine-shapes specifies per-job minute rounding."""
        minutes = max(MINIMUM_MINUTES, math.ceil((seconds - DROPPED_REMAINDER_SECONDS) / 60))
        return self.usd_per_minute * minutes
