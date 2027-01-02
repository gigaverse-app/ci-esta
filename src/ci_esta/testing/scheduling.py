"""Shared longest-processing-time-first (LPT) shard scheduling for complete test units."""

from __future__ import annotations

from collections.abc import Mapping, Sequence


def balanced_batches(items: Sequence[str], count: int, costs: Mapping[str, float]) -> list[list[str]]:
    """Learned costs schedule complete files; they never establish execution."""
    # Enforcement point: shard count must be positive for both empty and non-empty cost maps.
    if count < 1:
        raise ValueError("shard count must be at least 1")
    batches: list[list[str]] = [[] for _ in range(count)]
    totals = [0.0] * count
    if not costs:
        return [list(items[index::count]) for index in range(count)]
    default = sum(costs.values()) / len(costs) or 1.0
    for item in sorted(items, key=lambda path: (-costs.get(path, default), path)):
        index = min(range(count), key=lambda slot: (totals[slot], len(batches[slot]), slot))
        batches[index].append(item)
        totals[index] += costs.get(item, default)
    return batches
