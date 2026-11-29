"""Automatic IDT batch selector (`x1`/`x5`/`x10`) honoring hourly, daily, and lock caps."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core.coercion import coerce_int
from backend.core.transmitter_hold import (
    MAX_TRANSMITTER_SPINS_PER_DAY,
    MAX_TRANSMITTER_SPINS_PER_HOUR,
    compute_transmitter_batch_headroom,
)


def select_transmitter_batch_play_count(
    batch_headroom: int,
    *,
    multi_spin_locked: bool = False,
    available_play_counts: Sequence[int] = (1, 5, 10),
) -> int:
    """Return largest allowed IDT batch size (`10`, `5`, or `1`) within `batch_headroom`."""
    if multi_spin_locked:
        return 1
    hr = max(0, coerce_int(batch_headroom, 0))
    allowed = {int(v) for v in available_play_counts if int(v) in (1, 5, 10)}
    for cand in (10, 5, 1):
        if cand in allowed and hr >= cand:
            return cand
    return 1


def select_transmitter_batch_from_status(
    tm_status: Mapping[str, object] | None,
    *,
    multi_spin_locked: bool = False,
    raid_stats: Mapping[str, object] | None = None,
) -> int:
    """Select `1`, `5`, or `10` spins from persisted/runtime `transmitter_status` headroom."""
    raw_lock = raid_stats.get("transmitter_multi_lock") if isinstance(raid_stats, Mapping) else None
    locked = (
        multi_spin_locked
        or (isinstance(tm_status, Mapping) and bool(tm_status.get("multi_spin_locked", False)))
        or (isinstance(raw_lock, Mapping) and bool(raw_lock.get("locked", False)))
    )
    if locked or not isinstance(tm_status, Mapping):
        return 1
    spend_raw = tm_status.get("spendable_spins")
    if spend_raw is None:
        spend_raw = tm_status.get("free_spins_remaining")
    if spend_raw is None:
        return 1
    hr = compute_transmitter_batch_headroom(
        spendable_spins=coerce_int(spend_raw, 0),
        spins_last_hour=coerce_int(tm_status.get("activations_last_hour"), 0),
        activations_today=coerce_int(tm_status.get("activations_today"), 0),
        daily_spin_cap=coerce_int(tm_status.get("daily_spin_cap"), MAX_TRANSMITTER_SPINS_PER_DAY),
        hourly_spin_cap=coerce_int(tm_status.get("hourly_spin_cap"), MAX_TRANSMITTER_SPINS_PER_HOUR),
    )
    return select_transmitter_batch_play_count(hr["batch_headroom"], multi_spin_locked=locked)


__all__ = [
    "select_transmitter_batch_from_status",
    "select_transmitter_batch_play_count",
]
