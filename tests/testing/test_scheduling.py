"""Shared LPT shard packer tests and Bun re-export identity check."""

from __future__ import annotations

import pytest

from ci_esta.testing.bun.execution import balanced_batches as bun_balanced_batches
from ci_esta.testing.scheduling import balanced_batches


def test_bun_execution_reexports_canonical_balanced_batches() -> None:
    assert bun_balanced_batches is balanced_batches


def test_balanced_batches_rejects_non_positive_shard_count() -> None:
    for costs in ({}, {"a": 1.0}):
        with pytest.raises(ValueError, match="at least 1"):
            balanced_batches(["a"], 0, costs)
        with pytest.raises(ValueError, match="at least 1"):
            balanced_batches(["a"], -2, costs)


def test_balanced_batches_conserves_every_item_exactly_once() -> None:
    items = ["a", "b", "c", "d", "e"]
    for costs in ({}, {"a": 5.0, "c": 2.0}):
        batches = balanced_batches(items, 3, costs)
        assert len(batches) == 3
        flattened = [item for batch in batches for item in batch]
        assert sorted(flattened) == sorted(items)
        assert len(flattened) == len(items)


def test_balanced_batches_packs_heaviest_items_first_with_deterministic_ties() -> None:
    assert balanced_batches(["a", "b", "c", "d"], 2, {"a": 9.0, "b": 8.0, "c": 2.0, "d": 1.0}) == [
        ["a", "d"],
        ["b", "c"],
    ]


def test_balanced_batches_uses_mean_for_unknown_items_and_round_robin_without_costs() -> None:
    # Unknown item 'c' receives mean(6.0, 2.0) = 4.0, pairing with 'b' (2.0) against 'a' (6.0).
    assert balanced_batches(("a", "b", "c"), 2, {"a": 6.0, "b": 2.0}) == [["a"], ["c", "b"]]
    # Empty costs fall back to round-robin and always return list[list[str]] even for tuple input.
    batches = balanced_batches(("a", "b", "c", "d", "e"), 2, {})
    assert batches == [["a", "c", "e"], ["b", "d"]]
    assert all(isinstance(batch, list) for batch in batches)


def test_balanced_batches_handles_all_zero_costs_without_zero_default() -> None:
    # Mean is 0.0 -> falls back to 1.0 for unknown items so unseen items still get spread evenly.
    assert balanced_batches(["a", "b", "u1", "u2"], 2, {"a": 0.0, "b": 0.0}) == [["u1", "a"], ["u2", "b"]]
