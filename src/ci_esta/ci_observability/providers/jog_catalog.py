"""Label aliases and capacity for the Jog plugin."""

from decimal import Decimal

# Jog Max uses the same sizes at twice the standard list price.
JOG_RATES = {
    tier if cores == 2 else f"{tier}-{cores}vcpu": (cores, Decimal(price) * multiplier)
    for cores, price in ((2, "0.0012"), (4, "0.0024"), (8, "0.0044"), (16, "0.0088"), (32, "0.0176"))
    for tier, multiplier in (("jog", 1), ("jog-max", 2))
}


for tier in ("jog", "jog-max"):
    JOG_RATES[f"{tier}-2vcpu"] = JOG_RATES[tier]


def jog_cores(label: str) -> int | None:
    return JOG_RATES[label][0] if label in JOG_RATES else None


def jog_memory_bytes(label: str) -> int | None:
    cores = jog_cores(label)
    return cores * 4 * 1024**3 if cores else None
