"""Runner catalog, billing resolution and candidate generation built on existing pricing contracts."""

from __future__ import annotations

import math
from collections.abc import Sequence
from decimal import Decimal
from fractions import Fraction

from ci_esta.ci_observability.models import RunnerSkuRateV1
from ci_esta.ci_observability.pricing import (
    GITHUB_SKU_PRICES,
    PUBLIC_FREE_SKUS,
    STANDARD_LABEL_SKUS,
    job_charge,
    resolve_rate,
    standard_cores,
)
from ci_esta.ci_observability.providers import PLUGINS, PluginRate, plugin_rate
from ci_esta.ci_observability.providers.jog import JogRate
from ci_esta.ci_observability.providers.jog_catalog import JOG_RATES, jog_cores, jog_memory_bytes
from ci_esta.ci_observability.sizing.models import BillingUnit, RunnerSpecV1

GIB = 1024**3

# GitHub-hosted larger Linux/Windows runner specs: 4 GiB RAM per vCPU on standard/larger x64 VMs,
# 4 GiB/vCPU for ARM64 except 2-core (8 GiB), and 5 GiB for ubuntu-slim (1 vCPU).
_GITHUB_SKU_SPECS: dict[str, tuple[str, float, int]] = {
    "actions_linux_slim": ("github_linux_x64", 1.0, 5 * GIB),
    "linux_2_core_advanced": ("github_linux_x64", 2.0, 8 * GIB),
    "linux_4_core": ("github_linux_x64", 4.0, 16 * GIB),
    "linux_8_core": ("github_linux_x64", 8.0, 32 * GIB),
    "linux_16_core": ("github_linux_x64", 16.0, 64 * GIB),
    "linux_32_core": ("github_linux_x64", 32.0, 128 * GIB),
    "linux_64_core": ("github_linux_x64", 64.0, 256 * GIB),
    "linux_96_core": ("github_linux_x64", 96.0, 384 * GIB),
    "linux_2_core_arm": ("github_linux_arm64", 2.0, 8 * GIB),
    "linux_4_core_arm": ("github_linux_arm64", 4.0, 16 * GIB),
    "linux_8_core_arm": ("github_linux_arm64", 8.0, 32 * GIB),
    "linux_16_core_arm": ("github_linux_arm64", 16.0, 64 * GIB),
    "linux_32_core_arm": ("github_linux_arm64", 32.0, 128 * GIB),
    "linux_64_core_arm": ("github_linux_arm64", 64.0, 256 * GIB),
    "windows_4_core": ("github_windows_x64", 4.0, 16 * GIB),
    "windows_8_core": ("github_windows_x64", 8.0, 32 * GIB),
    "windows_16_core": ("github_windows_x64", 16.0, 64 * GIB),
    "windows_32_core": ("github_windows_x64", 32.0, 128 * GIB),
    "windows_64_core": ("github_windows_x64", 64.0, 256 * GIB),
    "windows_96_core": ("github_windows_x64", 96.0, 384 * GIB),
    "windows_2_core_arm": ("github_windows_arm64", 2.0, 8 * GIB),
    "windows_4_core_arm": ("github_windows_arm64", 4.0, 16 * GIB),
    "windows_8_core_arm": ("github_windows_arm64", 8.0, 32 * GIB),
    "windows_16_core_arm": ("github_windows_arm64", 16.0, 64 * GIB),
    "windows_32_core_arm": ("github_windows_arm64", 32.0, 128 * GIB),
    "windows_64_core_arm": ("github_windows_arm64", 64.0, 256 * GIB),
}

# Standard hosted labels share memory sizing with GitHub's published runner reference.
_STANDARD_FAMILIES: dict[str, str] = {
    "actions_linux": "github_linux_x64",
    "actions_linux_arm": "github_linux_arm64",
    "actions_linux_slim": "github_linux_x64",
    "actions_windows": "github_windows_x64",
    "actions_windows_arm": "github_windows_arm64",
    "actions_macos": "github_macos",
    "macos_l": "github_macos",
    "macos_xl": "github_macos",
}

_CANONICAL_JOG_STANDARD = ("jog", "jog-4vcpu", "jog-8vcpu", "jog-16vcpu", "jog-32vcpu")
_CANONICAL_JOG_MAX = ("jog-max", "jog-max-4vcpu", "jog-max-8vcpu", "jog-max-16vcpu", "jog-max-32vcpu")


def canonical_jog_label(label: str) -> str:
    """Normalize Jog 2vcpu aliases to their canonical catalog label."""
    if label == "jog-2vcpu":
        return "jog"
    if label == "jog-max-2vcpu":
        return "jog-max"
    return label


def strip_sku_prefix(sku: str | None) -> str | None:
    if not sku:
        return None
    for prefix in ("github_public_", "github_20261024_", "list_20261220_"):
        if sku.startswith(prefix):
            return sku.removeprefix(prefix)
    return sku


def _github_memory_bytes(base_sku: str | None, cores: float | None) -> int | None:
    if base_sku in _GITHUB_SKU_SPECS:
        return _GITHUB_SKU_SPECS[base_sku][2]
    if base_sku in {"actions_linux", "actions_linux_arm", "actions_windows", "actions_windows_arm"} and cores is not None:
        # GitHub standard hosted Linux/Windows: 7 GiB (private 2-core) or 16 GiB (public 4-core).
        return 7 * GIB if cores <= 2 else int(cores * 4 * GIB)
    return None


def _github_family(base_sku: str | None) -> str:
    if base_sku in _GITHUB_SKU_SPECS:
        return _GITHUB_SKU_SPECS[base_sku][0]
    if base_sku in _STANDARD_FAMILIES:
        return _STANDARD_FAMILIES[base_sku]
    return "custom"


def _github_cores(label: str, base_sku: str | None, repository_private: bool | None) -> float | None:
    if base_sku in _GITHUB_SKU_SPECS:
        return _GITHUB_SKU_SPECS[base_sku][1]
    std = standard_cores(label, repository_private)
    return float(std) if std is not None else None


def _priced_outside_sizing(labels: Sequence[str], repository_private: bool | None) -> bool:
    """Sizing replays only Jog's and GitHub's billing rules; another plugin's runner stays unpriced here."""
    others = tuple(name for name in PLUGINS if name != JogRate.name)
    return len(labels) == 1 and plugin_rate(labels[0], others, repository_private) is not None


def resolve_runner_spec(
    labels: Sequence[str],
    *,
    runner_name: str | None = None,
    rates: Sequence[RunnerSkuRateV1] = (),
    repository_private: bool | None = None,
    pricing_plugins: tuple[str, ...] = ("auto",),
    observed_cores: float | None = None,
    observed_memory_limit_bytes: int | None = None,
    explicit_sku: str | None = None,
) -> RunnerSpecV1:
    """Resolve one runner label set into a typed RunnerSpecV1 using existing pricing contracts."""
    normalized_labels = list(labels)
    rate: RunnerSkuRateV1 | None = None
    try:
        rate = resolve_rate(normalized_labels, runner_name, rates, repository_private, pricing_plugins)
    except ValueError:
        rate = None
    if (rate is None or isinstance(rate, PluginRate)) and _priced_outside_sizing(normalized_labels, repository_private):
        # Core counts alone could make the runner an upsize target, so drop them with the price.
        rate = observed_cores = None

    primary_label = (
        rate.runner_label
        if rate is not None
        else (normalized_labels[0] if len(normalized_labels) == 1 else ",".join(sorted(normalized_labels)) or "unknown")
    )
    if primary_label in JOG_RATES:
        primary_label = canonical_jog_label(primary_label)

    # Jog provider (either resolved via plugin or explicitly recognized when jog label + jog-* runner).
    if isinstance(rate, PluginRate):
        is_jog_max = primary_label.startswith("jog-max")
        cores = float(rate.allocated_cores) if rate.allocated_cores is not None else observed_cores
        mem_bytes = observed_memory_limit_bytes or (jog_memory_bytes(primary_label) if rate.name == "jog" else None)
        return RunnerSpecV1(
            runner_label=primary_label,
            provider=rate.name,
            family="jog_max" if is_jog_max else (f"{rate.name}_standard" if rate.name == "jog" else rate.name),
            sku=rate.sku,
            cores=cores,
            memory_limit_bytes=mem_bytes,
            usd_per_minute=rate.usd_per_minute,
            billing_unit=BillingUnit.PER_SECOND if rate.billing_unit == "per second" else BillingUnit.PER_MINUTE,
            is_premium_tier=is_jog_max,
        )

    if primary_label in JOG_RATES and (
        (runner_name or "").startswith("jog-")
        or (rate is not None and rate.sku.startswith("list_20261220_"))
    ):
        is_jog_max = primary_label.startswith("jog-max")
        jc = jog_cores(primary_label)
        usd_per_min = (
            rate.usd_per_minute
            if rate is not None and rate.usd_per_minute is not None
            else (JOG_RATES[primary_label][1] if "jog" in pricing_plugins or "auto" in pricing_plugins else None)
        )
        return RunnerSpecV1(
            runner_label=primary_label,
            provider="jog",
            family="jog_max" if is_jog_max else "jog_standard",
            sku=(rate.sku if rate is not None else explicit_sku) or f"list_20261220_{primary_label}",
            cores=float(jc) if jc is not None else observed_cores,
            memory_limit_bytes=observed_memory_limit_bytes or jog_memory_bytes(primary_label),
            usd_per_minute=usd_per_min,
            billing_unit=BillingUnit.PER_SECOND,
            is_premium_tier=is_jog_max,
        )

    # GitHub-hosted or caller-configured RunnerSkuRateV1.
    raw_sku = rate.sku if rate is not None else explicit_sku
    base_sku = strip_sku_prefix(raw_sku) or STANDARD_LABEL_SKUS.get(primary_label)
    cores = (
        float(rate.allocated_cores)
        if rate is not None and rate.allocated_cores is not None
        else (observed_cores if observed_cores is not None else _github_cores(primary_label, base_sku, repository_private))
    )
    memory_bytes = observed_memory_limit_bytes or _github_memory_bytes(base_sku, cores)
    is_github_catalog = base_sku in GITHUB_SKU_PRICES or primary_label in STANDARD_LABEL_SKUS
    provider = "github" if is_github_catalog else "custom"
    family = _github_family(base_sku) if is_github_catalog else "custom"
    billing_unit = BillingUnit.PER_MINUTE if (rate is not None or is_github_catalog) else BillingUnit.UNKNOWN
    return RunnerSpecV1(
        runner_label=primary_label,
        provider=provider,
        family=family,
        sku=raw_sku,
        cores=cores,
        memory_limit_bytes=memory_bytes,
        usd_per_minute=rate.usd_per_minute if rate is not None else None,
        billing_unit=billing_unit,
        is_premium_tier=False,
    )


def unrounded_cost_fraction(spec: RunnerSpecV1, wall_seconds: float) -> Fraction | None:
    if spec.usd_per_minute is None or wall_seconds < 0 or not math.isfinite(wall_seconds):
        return None
    return Fraction(Decimal(str(wall_seconds))) * Fraction(spec.usd_per_minute) / 60


def unrounded_cost_usd(spec: RunnerSpecV1, wall_seconds: float) -> Decimal | None:
    """Decimal display value. Thresholds use the exact fraction."""
    cost = unrounded_cost_fraction(spec, wall_seconds)
    return Decimal(cost.numerator) / Decimal(cost.denominator) if cost is not None else None


def charge_runner_spec(spec: RunnerSpecV1, wall_seconds: float) -> Decimal | None:
    """Compute exact USD charge for one attempt using existing pricing and provider contracts."""
    if spec.usd_per_minute is None or wall_seconds < 0 or not math.isfinite(wall_seconds):
        return None
    if spec.usd_per_minute == 0:
        return Decimal("0")
    if spec.billing_unit == BillingUnit.PER_SECOND:
        plugin_rate: RunnerSkuRateV1 = JogRate(
            sku="spec",
            runner_label=spec.runner_label,
            allocated_cores=spec.cores,
            usd_per_minute=spec.usd_per_minute,
        )
        return job_charge(plugin_rate, wall_seconds)
    if spec.billing_unit == BillingUnit.PER_MINUTE:
        rate = RunnerSkuRateV1(
            sku="spec",
            runner_label=spec.runner_label,
            allocated_cores=spec.cores,
            usd_per_minute=spec.usd_per_minute,
        )
        return job_charge(rate, wall_seconds)
    return None


def _jog_family_specs(*, include_max: bool) -> list[RunnerSpecV1]:
    labels = list(_CANONICAL_JOG_STANDARD)
    if include_max:
        labels.extend(_CANONICAL_JOG_MAX)
    specs: list[RunnerSpecV1] = []
    for label in labels:
        cores, rate = JOG_RATES[label]
        is_max = label.startswith("jog-max")
        specs.append(
            RunnerSpecV1(
                runner_label=label,
                provider="jog",
                family="jog_max" if is_max else "jog_standard",
                sku=f"list_20261220_{label}",
                cores=float(cores),
                memory_limit_bytes=jog_memory_bytes(label),
                usd_per_minute=rate,
                billing_unit=BillingUnit.PER_SECOND,
                is_premium_tier=is_max,
            )
        )
    return specs


def _github_family_specs(
    family: str,
    *,
    rates: Sequence[RunnerSkuRateV1],
    repository_private: bool | None,
) -> list[RunnerSpecV1]:
    specs: list[RunnerSpecV1] = []
    seen_labels: set[str] = set()

    # Include caller-configured labels in this family first (they represent actually provisioned labels).
    for rate in rates:
        resolved = resolve_runner_spec(
            [rate.runner_label],
            rates=rates,
            repository_private=repository_private,
            pricing_plugins=(),
        )
        if resolved.family == family and resolved.runner_label not in seen_labels:
            seen_labels.add(resolved.runner_label)
            specs.append(resolved)

    # Always include standard GitHub labels for matching OS/arch family so downsize-to-standard is evaluated.
    standard_by_family: dict[str, tuple[str, ...]] = {
        "github_linux_x64": ("ubuntu-slim", "ubuntu-latest"),
        "github_linux_arm64": ("ubuntu-24.04-arm",),
        "github_windows_x64": ("windows-latest",),
        "github_windows_arm64": ("windows-11-arm",),
    }
    for label in standard_by_family.get(family, ()):
        if label in seen_labels:
            continue
        resolved = resolve_runner_spec(
            [label],
            rates=rates,
            repository_private=repository_private,
            pricing_plugins=(),
        )
        if resolved.family == family:
            seen_labels.add(label)
            specs.append(resolved)

    # Include standard GitHub larger-runner catalog SKUs when repository is private (or unknown visibility),
    # unless already represented by caller-configured labels.
    if repository_private is not False:
        for sku_key, (sku_family, cores, mem_bytes) in _GITHUB_SKU_SPECS.items():
            if sku_family != family or sku_key in PUBLIC_FREE_SKUS:
                continue
            # Avoid duplicating a caller-provisioned label with the exact same SKU/cores.
            if any(strip_sku_prefix(s.sku) == sku_key for s in specs):
                continue
            price = GITHUB_SKU_PRICES.get(sku_key)
            if price is None:
                continue
            specs.append(
                RunnerSpecV1(
                    runner_label=sku_key,
                    provider="github",
                    family=family,
                    sku=f"github_20261024_{sku_key}",
                    cores=cores,
                    memory_limit_bytes=mem_bytes,
                    usd_per_minute=Decimal(price),
                    billing_unit=BillingUnit.PER_MINUTE,
                    is_premium_tier=False,
                )
            )
    return specs


def candidate_runners_for(
    current: RunnerSpecV1,
    *,
    rates: Sequence[RunnerSkuRateV1] = (),
    observed_alternatives: Sequence[RunnerSpecV1] = (),
    repository_private: bool | None = None,
    allow_cross_provider: bool = False,
    allow_jog_max: bool = False,
    extra_candidates: Sequence[RunnerSpecV1] = (),
) -> list[RunnerSpecV1]:
    """Return ordered, deduplicated candidate runners comparable to ``current``."""
    pool: dict[str, RunnerSpecV1] = {}

    def add(spec: RunnerSpecV1) -> None:
        if spec.runner_label == current.runner_label:
            return
        if spec.is_premium_tier and not allow_jog_max and not current.is_premium_tier:
            return
        pool.setdefault(spec.runner_label, spec)

    # Always include runners actually observed in this job's history (enables comparative A/B proof).
    for alt in observed_alternatives:
        if alt.provider != current.provider and not allow_cross_provider:
            # Cross-provider comparative proof is still allowed when explicitly observed in history!
            pass
        if alt.runner_label != current.runner_label:
            pool.setdefault(alt.runner_label, alt)

    for extra in extra_candidates:
        if extra.provider == current.provider or allow_cross_provider:
            add(extra)

    if current.provider == "jog":
        include_max = allow_jog_max or current.is_premium_tier
        for spec in _jog_family_specs(include_max=include_max):
            add(spec)
    elif current.provider == "github":
        for spec in _github_family_specs(current.family, rates=rates, repository_private=repository_private):
            add(spec)
        if allow_cross_provider and current.family == "github_linux_x64":
            for spec in _jog_family_specs(include_max=allow_jog_max):
                add(spec)
    else:
        # Custom/self-hosted pools: only evaluate explicitly configured caller rates/extra candidates.
        for rate in rates:
            resolved = resolve_runner_spec(
                [rate.runner_label],
                rates=rates,
                repository_private=repository_private,
                pricing_plugins=(),
            )
            if resolved.provider == current.provider or allow_cross_provider:
                add(resolved)

    return sorted(
        pool.values(),
        key=lambda spec: (
            spec.provider != current.provider,
            spec.is_premium_tier,
            spec.cores if spec.cores is not None else float("inf"),
            spec.runner_label,
        ),
    )
