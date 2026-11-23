"""Shared battle-report and raid-launch aggregation math for `raids.py` and `telemetry_summary.py`."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import math
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.catalog import safe_big_ratio
from backend.db.dto import TargetRaidStats
from backend.db.models import BattleReport
from backend.db.repos._helpers import (
    RESOURCE_KEYS,
    clamp_int64,
    is_battle_win,
    normalize_coords,
    sanitize_text,
    spice_equivalent_from_counts,
    to_float,
    to_int,
)


@dataclass(frozen=True)
class LaunchSample:
    """Normalized launch row read from `raid_history`."""

    target_coords: str
    attacked_ts: float
    outcome: str


@dataclass(frozen=True)
class BattleSample:
    """Normalized battle report row read from `battle_reports`."""

    target_coords: str
    ts: float
    outcome: str
    loot: dict[str, int]
    loot_spice_eq: float
    won: bool


def normalize_battle_sample(
    target_coords: object,
    ts: object,
    outcome: object,
    pig_iron: object,
    metal: object,
    kryptonite: object,
    spice: object,
    loot_spice_eq: object,
) -> BattleSample:
    """Normalize raw `battle_reports` columns into a typed `BattleSample`."""
    pig = clamp_int64(max(0, to_int(pig_iron, 0)))
    met = clamp_int64(max(0, to_int(metal, 0)))
    kry = clamp_int64(max(0, to_int(kryptonite, 0)))
    spi = clamp_int64(max(0, to_int(spice, 0)))
    loot = {"pig_iron": pig, "metal": met, "kryptonite": kry, "spice": spi}
    raw_sp = max(0.0, to_float(loot_spice_eq, 0.0))
    sp = round(spice_equivalent_from_counts(pig, met, kry, spi), 3) if (pig or met or kry or spi) else round(raw_sp, 3)
    out_txt = sanitize_text(outcome or "")
    return BattleSample(
        target_coords=normalize_coords(str(target_coords or "")),
        ts=to_float(ts, 0.0),
        outcome=out_txt,
        loot=loot,
        loot_spice_eq=sp,
        won=is_battle_win(out_txt),
    )


def load_norm_battle_samples(
    session: Session,
    *,
    window_seconds: float | None = None,
    now: float | None = None,
) -> list[BattleSample]:
    """Load ordered `BattleSample` rows from `battle_reports` with optional window cutoff."""
    stmt = select(
        BattleReport.target_coords,
        BattleReport.ts,
        BattleReport.outcome,
        BattleReport.pig_iron,
        BattleReport.metal,
        BattleReport.kryptonite,
        BattleReport.spice,
        BattleReport.loot_spice_eq,
    )
    win_f = to_float(window_seconds, -1.0) if window_seconds is not None else -1.0
    if win_f >= 0.0:
        ref = to_float(now, -1.0) if now is not None else -1.0
        if ref < 0.0:
            ref = time.time()
        stmt = stmt.where(BattleReport.ts >= ref - win_f)
    rows = session.execute(stmt.order_by(BattleReport.ts.asc(), BattleReport.id.asc())).all()
    return [normalize_battle_sample(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7]) for r in rows]


def _compute_battle_loot_rollups(
    battles: Sequence[BattleSample],
    *,
    ref_ts: float,
) -> tuple[dict[str, int], float, float, float]:
    tot_loot: dict[str, int] = {rk: 0 for rk in RESOURCE_KEYS}
    n = len(battles)
    if n == 0:
        return tot_loot, 0.0, 0.0, 0.0
    tot_sp = 0.0
    order_weights: list[float] = []
    combined_weights: list[float] = []
    sp_values: list[float] = []
    for idx, b in enumerate(battles):
        for rk in RESOURCE_KEYS:
            tot_loot[rk] += max(0, int(b.loot[rk]))
        sp_values.append(b.loot_spice_eq)
        tot_sp += b.loot_spice_eq
        ow = 0.65 ** ((n - 1) - idx)
        tw = math.exp(-max(0.0, ref_ts - b.ts) / (3.0 * 86400.0)) if (b.ts > 0.0 and ref_ts > 0.0) else 0.75
        order_weights.append(ow)
        combined_weights.append(ow * tw)
    w_tot = sum(combined_weights)
    weights = order_weights if w_tot <= 1e-12 else combined_weights
    w_tot = sum(weights)
    w_sum = sum(w * sp for w, sp in zip(weights, sp_values, strict=True))
    return (
        tot_loot,
        round(tot_sp, 3),
        round(tot_sp / n, 3),
        round(w_sum / max(1e-12, w_tot), 3),
    )


def aggregate_raid_slice_dto(
    target_coords: str,
    launches: Sequence[LaunchSample],
    battles: Sequence[BattleSample],
    *,
    ref_ts: float,
) -> TargetRaidStats:
    """Aggregate launches and battle reports into a `TargetRaidStats` DTO."""
    attacks = len(launches)
    n_battles = len(battles)
    wins = sum(1 for b in battles if b.won)
    losses = n_battles - wins
    pending = max(0, attacks - n_battles)
    sr = round(wins / n_battles, 6) if n_battles > 0 else 0.0
    tot_loot, tot_sp, avg_sp, recency_sp = _compute_battle_loot_rollups(battles, ref_ts=ref_ts)
    last_ts = launches[-1].attacked_ts if launches else (battles[-1].ts if battles else None)
    last_out = battles[-1].outcome if battles else (launches[-1].outcome if launches else "")
    return TargetRaidStats(
        target_coords=target_coords,
        attempts=attacks,
        wins=wins,
        losses=losses,
        success_rate=sr,
        pig_iron=tot_loot["pig_iron"],
        metal=tot_loot["metal"],
        kryptonite=tot_loot["kryptonite"],
        spice=tot_loot["spice"],
        total_loot_spice_eq=tot_sp,
        avg_loot_spice_eq=avg_sp,
        recency_weighted_loot_spice_eq=recency_sp,
        last_attacked_ts=last_ts,
        last_outcome=last_out,
        attacks=attacks,
        battles=n_battles,
        attack_wins=wins,
        attack_losses=losses,
        attacks_pending=pending,
        attack_success_rate=sr,
    )


def aggregate_raid_slice_dict(
    launches: Sequence[LaunchSample],
    battles: Sequence[BattleSample],
    *,
    ref_ts: float,
) -> dict[str, object]:
    """Aggregate launches and battle reports into the `get_raid_stats` JSON dictionary contract."""
    attacks = len(launches)
    n_battles = len(battles)
    wins = sum(1 for b in battles if b.won)
    losses = n_battles - wins
    pending = max(0, attacks - n_battles)
    sr = round(wins / n_battles, 6) if n_battles > 0 else 0.0
    tot_loot, tot_sp, avg_sp, recency_sp = _compute_battle_loot_rollups(battles, ref_ts=ref_ts)
    avg_loot = (
        {rk: round(safe_big_ratio(tot_loot[rk], n_battles, cap=1e200), 3) for rk in RESOURCE_KEYS}
        if n_battles > 0
        else {rk: 0.0 for rk in RESOURCE_KEYS}
    )
    return {
        "attacks": attacks,
        "attempts": attacks,
        "battles": n_battles,
        "wins": wins,
        "attack_wins": wins,
        "losses": losses,
        "attack_losses": losses,
        "attacks_pending": pending,
        "success_rate": sr,
        "attack_success_rate": sr,
        "total_loot": tot_loot,
        "avg_loot": avg_loot,
        "total_loot_spice_eq": tot_sp,
        "avg_loot_spice_eq": avg_sp,
        "recency_weighted_loot_spice_eq": recency_sp,
    }


__all__ = [
    "BattleSample",
    "LaunchSample",
    "aggregate_raid_slice_dict",
    "aggregate_raid_slice_dto",
    "load_norm_battle_samples",
    "normalize_battle_sample",
]
