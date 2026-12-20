"""Runner price catalogs, billing rules, and caller overrides."""

from __future__ import annotations

import math
from collections.abc import Sequence
from decimal import ROUND_CEILING, Decimal
from typing import Literal

from ci_esta.ci_observability.models import ObservedJobV1, RunnerSkuRateV1

PRICING_URL = "https://docs.github.com/en/billing/reference/actions-runner-pricing"
# Verified 2026-10-24 against PRICING_URL. Each SKU's price is defined once.
GITHUB_SKU_PRICES = {
    "actions_linux": "0.006",
    "actions_linux_arm": "0.005",
    "actions_linux_slim": "0.002",
    "actions_windows": "0.010",
    "actions_windows_arm": "0.010",
    "actions_macos": "0.062",
    "linux_2_core_advanced": "0.006",
    "linux_4_core": "0.012",
    "linux_8_core": "0.022",
    "linux_16_core": "0.042",
    "linux_32_core": "0.082",
    "linux_64_core": "0.162",
    "linux_96_core": "0.252",
    "windows_4_core": "0.022",
    "windows_8_core": "0.042",
    "windows_16_core": "0.082",
    "windows_32_core": "0.162",
    "windows_64_core": "0.322",
    "windows_96_core": "0.552",
    "macos_l": "0.077",
    "linux_2_core_arm": "0.005",
    "linux_4_core_arm": "0.008",
    "linux_8_core_arm": "0.014",
    "linux_16_core_arm": "0.026",
    "linux_32_core_arm": "0.050",
    "linux_64_core_arm": "0.098",
    "windows_2_core_arm": "0.008",
    "windows_4_core_arm": "0.014",
    "windows_8_core_arm": "0.026",
    "windows_16_core_arm": "0.050",
    "windows_32_core_arm": "0.098",
    "windows_64_core_arm": "0.194",
    "macos_xl": "0.102",
    "linux_4_core_gpu": "0.052",
    "windows_4_core_gpu": "0.102",
}

STANDARD_LABEL_SKUS = {
    **dict.fromkeys(("ubuntu-latest", "ubuntu-22.04", "ubuntu-24.04"), "actions_linux"),
    **dict.fromkeys(("ubuntu-22.04-arm", "ubuntu-24.04-arm"), "actions_linux_arm"),
    "ubuntu-slim": "actions_linux_slim",
    **dict.fromkeys(("windows-latest", "windows-2022", "windows-2025"), "actions_windows"),
    "windows-11-arm": "actions_windows_arm",
    **dict.fromkeys(("macos-latest", "macos-14", "macos-15", "macos-15-intel", "macos-26"), "actions_macos"),
}
OFFICIAL_LABEL_SKUS = {
    **STANDARD_LABEL_SKUS,
    **dict.fromkeys(("macos-latest-large", "macos-14-large", "macos-15-large", "macos-26-large"), "macos_l"),
    **dict.fromkeys(
        ("macos-latest-xlarge", "macos-14-xlarge", "macos-15-xlarge", "macos-26-xlarge", "xcode-27-xlarge"),
        "macos_xl",
    ),
}
PUBLIC_FREE_SKUS = frozenset(STANDARD_LABEL_SKUS.values())

JOG_PRICING_URL = "https://usejog.com/docs/pricing/"
JOG_PREFIX = "jog_20261220_"
GIB = 1024**3
JogPricingSetting = bool | Literal["auto", "true", "false", "on", "off"]


class JogRate(RunnerSkuRateV1):
    """A Jog catalog rate billed by the second. User-supplied rate mappings keep minute semantics."""

    usd_per_minute: Decimal

    def charge_seconds(self, seconds: float) -> Decimal:
        """https://usejog.com/docs/costs/ rounds each job up to one microdollar before summing."""
        if seconds <= 0:
            return Decimal("0.000000")
        amount = Decimal(str(seconds)) * self.usd_per_minute / 60
        return amount.quantize(Decimal("0.000001"), rounding=ROUND_CEILING)

    def charge_job(self, job: ObservedJobV1) -> Decimal:
        if job.jog_telemetry is not None:
            return job.jog_telemetry.billed_cost_usd
        assert job.wall_seconds is not None
        return self.charge_seconds(job.wall_seconds)

    def charge(self, jobs: list[ObservedJobV1]) -> Decimal:
        total = Decimal(0)
        for job in jobs:
            total += self.charge_job(job)
        return total


def _build_jog_rates() -> dict[str, JogRate]:
    # Verified 2026-12-20 against https://usejog.com/docs/runners.md and https://usejog.com/pricing.md.
    # Jog Max uses the same sizes at twice the standard list price.
    # Both `jog` and `jog-2vcpu` (and `jog-max` / `jog-max-2vcpu`) name the 2-vCPU tier.
    rates: dict[str, JogRate] = {}
    for cores, price in ((2, "0.0012"), (4, "0.0024"), (8, "0.0044"), (16, "0.0088"), (32, "0.0176")):
        for tier, multiplier in (("jog", 1), ("jog-max", 2)):
            labels = (tier, f"{tier}-2vcpu") if cores == 2 else (f"{tier}-{cores}vcpu",)
            canonical = tier if cores == 2 else f"{tier}-{cores}vcpu"
            for label in labels:
                rates[label] = JogRate(
                    sku=JOG_PREFIX + canonical,
                    runner_label=label,
                    allocated_cores=cores,
                    usd_per_minute=Decimal(price) * multiplier,
                )
    return rates


JOG_RATES: dict[str, JogRate] = _build_jog_rates()
JOG_LABELS: frozenset[str] = frozenset(JOG_RATES)


def parse_jog_pricing(value: JogPricingSetting) -> Literal["auto", "on", "off"]:
    if isinstance(value, bool):
        return "on" if value else "off"
    normalized = value.strip().lower()
    if normalized in {"auto", ""}:
        return "auto"
    if normalized in {"true", "on", "1", "yes"}:
        return "on"
    if normalized in {"false", "off", "0", "no"}:
        return "off"
    raise ValueError(f"Unsupported jog-pricing mode {value!r}; expected auto, true, or false")


def is_jog_runner_name(runner_name: str | None) -> bool:
    return bool(runner_name and runner_name.startswith("jog-"))


def is_jog_sku(sku: str) -> bool:
    return sku.startswith(JOG_PREFIX)


def is_catalog_sku(sku: str) -> bool:
    return sku.startswith(("github_20261024_", "github_public_", JOG_PREFIX))


def jog_label(
    labels: Sequence[str],
    runner_name: str | None = None,
    *,
    jog_pricing: JogPricingSetting = "auto",
) -> str | None:
    """Return the official Jog label when this job is verified or explicitly opted in as Jog."""
    mode = parse_jog_pricing(jog_pricing)
    if mode == "off" or len(labels) != 1 or labels[0] not in JOG_RATES:
        return None
    if mode == "on" or is_jog_runner_name(runner_name):
        return labels[0]
    return None


def jog_cores(label: str) -> int | None:
    rate = JOG_RATES.get(label)
    return int(rate.allocated_cores) if rate and rate.allocated_cores is not None else None


def jog_memory_bytes(label: str) -> int | None:
    """Jog provisions 4 GiB RAM per vCPU across every Jog and Jog Max size."""
    cores = jog_cores(label)
    return cores * 4 * GIB if cores is not None else None


def standard_cores(label: str, repository_private: bool | None) -> int | None:
    """Standard hosted specifications from GitHub's github-hosted-runners reference."""
    sku = STANDARD_LABEL_SKUS.get(label)
    if sku == "actions_linux_slim":
        return 1
    if sku in {"actions_linux", "actions_linux_arm", "actions_windows", "actions_windows_arm"}:
        if repository_private is not None:
            return 2 if repository_private else 4
    return None


def matching_rate(
    job: ObservedJobV1,
    rates: Sequence[RunnerSkuRateV1],
    repository_private: bool | None,
    *,
    jog_pricing: JogPricingSetting = "auto",
) -> RunnerSkuRateV1 | None:
    matches = [rate for rate in rates if rate.runner_label in job.runner_labels]
    if len(matches) > 1:
        raise ValueError(f"runner labels match multiple configured SKUs: {job.runner_labels}")
    if matches and matches[0].usd_per_minute is not None:
        return matches[0]
    if matches:
        label, sku = matches[0].runner_label, matches[0].sku
    elif (resolved_jog := jog_label(job.runner_labels, job.runner_name, jog_pricing=jog_pricing)) is not None:
        return JOG_RATES[resolved_jog]
    elif len(job.runner_labels) == 1 and job.runner_labels[0] in OFFICIAL_LABEL_SKUS:
        label = job.runner_labels[0]
        sku = OFFICIAL_LABEL_SKUS[label]
    else:
        # Never infer hardware from an OS label in a self-hosted/custom label set.
        return None
    if sku not in GITHUB_SKU_PRICES:
        return None
    public_free = repository_private is False and sku in PUBLIC_FREE_SKUS
    # Versioned SKU names preserve provenance within the existing v1 contract;
    # strict older report readers reject additional fields on SKU entries.
    prefix = "github_public_" if public_free else "github_20261024_"
    return RunnerSkuRateV1(
        sku=prefix + sku,
        runner_label=label,
        usd_per_minute=Decimal(0 if public_free else GITHUB_SKU_PRICES[sku]),
    )


def estimate_job_cost(
    labels: Sequence[str],
    wall_seconds: float,
    *,
    runner_name: str | None = None,
    rates: Sequence[RunnerSkuRateV1] = (),
    repository_private: bool | None = None,
    jog_pricing: JogPricingSetting = "auto",
) -> Decimal | None:
    """Single source of truth for estimating one job's USD cost across GitHub and Jog."""
    if wall_seconds < 0:
        return None
    stub = ObservedJobV1(
        job_id=0,
        name="estimate",
        run_attempt=1,
        status="completed",
        conclusion="success",
        timing_status="complete",
        started_at=None,
        completed_at=None,
        wall_seconds=wall_seconds,
        start_offset_seconds=None,
        end_offset_seconds=None,
        rounded_minutes=math.ceil(wall_seconds / 60) if wall_seconds > 0 else 0,
        rounding_waste_seconds=0.0,
        seconds_to_save_minute=0.0,
        seconds_until_next_minute=0.0,
        runner_labels=list(labels),
        runner_name=runner_name,
    )
    rate = matching_rate(stub, rates, repository_private, jog_pricing=jog_pricing)
    if rate is None or rate.usd_per_minute is None:
        return None
    if isinstance(rate, JogRate):
        return rate.charge_seconds(wall_seconds)
    return rate.usd_per_minute * (stub.rounded_minutes or 0)
