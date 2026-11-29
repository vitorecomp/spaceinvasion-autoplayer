"""Shared battle-report and raid-launch aggregation math for `raids.py` and `telemetry_summary.py`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import math
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.battle_loot_fallback import has_unsplit_battle_loot, resolve_battle_loot_counts
from backend.core.catalog import safe_big_ratio
from backend.core.coords import extract_coords_from_text
from backend.db.dto import TargetRaidStats
from backend.db.models import ActionHistory, BattleReport
from backend.db.repos._battle_loot import (
    TargetLootHistoryMap,
    load_target_reference_loot_history,
    resolve_battle_row_with_history,
)
from backend.db.repos._helpers import (
    RESOURCE_KEYS,
    clamp_int64,
    is_battle_win,
    normalize_coords,
    sanitize_text,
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
    *,
    rounds: object = 0,
    reference_counts: tuple[int | float, int | float, int | float, int | float] | None = None,
) -> BattleSample:
    """Normalize raw `battle_reports` columns into a typed `BattleSample`."""
    ep, em, ek, es, sp, _used_fb = resolve_battle_loot_counts(
        rounds=max(0, to_int(rounds, 0)),
        pig_iron=clamp_int64(max(0, to_int(pig_iron, 0))),
        metal=clamp_int64(max(0, to_int(metal, 0))),
        kryptonite=clamp_int64(max(0, to_int(kryptonite, 0))),
        spice=clamp_int64(max(0, to_int(spice, 0))),
        loot_spice_eq=max(0.0, to_float(loot_spice_eq, 0.0)),
        reference_counts=reference_counts,
    )
    loot = {
        "pig_iron": clamp_int64(ep),
        "metal": clamp_int64(em),
        "kryptonite": clamp_int64(ek),
        "spice": clamp_int64(es),
    }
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
        BattleReport.rounds,
    )
    win_f = to_float(window_seconds, -1.0) if window_seconds is not None else -1.0
    if win_f >= 0.0:
        ref = to_float(now, -1.0) if now is not None else -1.0
        if ref < 0.0:
            ref = time.time()
        stmt = stmt.where(BattleReport.ts >= ref - win_f)
    rows = session.execute(stmt.order_by(BattleReport.ts.asc(), BattleReport.id.asc())).all()
    stub_coords = {
        str(r[0] or "")
        for r in rows
        if has_unsplit_battle_loot(
            rounds=to_int(r[8], 0),
            pig_iron=to_int(r[3], 0),
            metal=to_int(r[4], 0),
            kryptonite=to_int(r[5], 0),
            spice=to_int(r[6], 0),
            loot_spice_eq=to_float(r[7], 0.0),
        )
    }
    hist_map: TargetLootHistoryMap = (
        load_target_reference_loot_history(session, target_coords=stub_coords) if stub_coords else {}
    )
    out: list[BattleSample] = []
    for r in rows:
        ep, em, ek, es, sp, _fb = resolve_battle_row_with_history(
            target_coords=str(r[0] or ""),
            ts=to_float(r[1], 0.0),
            rounds=to_int(r[8], 0),
            pig_iron=to_int(r[3], 0),
            metal=to_int(r[4], 0),
            kryptonite=to_int(r[5], 0),
            spice=to_int(r[6], 0),
            loot_spice_eq=to_float(r[7], 0.0),
            target_history_map=hist_map,
        )
        out_txt = sanitize_text(r[2] or "")
        out.append(
            BattleSample(
                target_coords=normalize_coords(str(r[0] or "")),
                ts=to_float(r[1], 0.0),
                outcome=out_txt,
                loot={
                    "pig_iron": clamp_int64(ep),
                    "metal": clamp_int64(em),
                    "kryptonite": clamp_int64(ek),
                    "spice": clamp_int64(es),
                },
                loot_spice_eq=sp,
                won=is_battle_win(out_txt),
            )
        )
    return out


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


def _parse_attack_details(raw: object) -> Mapping[str, object]:
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, Mapping):
                return parsed
        except (ValueError, TypeError):
            return {}
    return {}


def attach_battle_report_origins(
    session: Session,
    battles: Sequence[BattleSample],
    *,
    max_flight_s: float = 172_800.0,
) -> list[tuple[int | None, str]]:
    """Match battle samples 1:1 against executed `ATTACK` launches in `action_history` by target and ETA."""
    if not battles:
        return []
    valid_ts = [b.ts for b in battles if b.ts > 0.0]
    if not valid_ts:
        return [(None, "") for _ in battles]
    min_ts = max(0.0, min(valid_ts) - max_flight_s)
    max_ts = max(valid_ts) + 120.0
    rows = session.execute(
        select(
            ActionHistory.id,
            ActionHistory.ts,
            ActionHistory.planet_id,
            ActionHistory.planet_coords,
            ActionHistory.target_name,
            ActionHistory.details_json,
        )
        .where(
            ActionHistory.kind == "ATTACK",
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= min_ts,
            ActionHistory.ts <= max_ts,
        )
        .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
    ).all()
    if not rows:
        return [(None, "") for _ in battles]

    dispatches_by_target: dict[str, list[tuple[int, float, int | None, str, float]]] = {}
    for row_id, raw_ts, raw_pid, raw_coords, raw_target, raw_details in rows:
        target_c = normalize_coords(extract_coords_from_text(str(raw_target or "")))
        if not target_c:
            continue
        details = _parse_attack_details(raw_details)
        pid_i = to_int(details.get("origin_planet_id"), 0) or to_int(raw_pid, 0)
        orig_c = normalize_coords(str(raw_coords or ""))
        if pid_i <= 0 and not orig_c:
            continue
        rt_s = to_float(details.get("flight_seconds_round_trip"), 0.0)
        one_way_s = rt_s / 2.0 if rt_s > 0.0 else 0.0
        dispatches_by_target.setdefault(target_c, []).append(
            (to_int(row_id, 0), to_float(raw_ts, 0.0), pid_i if pid_i > 0 else None, orig_c, one_way_s)
        )

    consumed: set[int] = set()
    origins: list[tuple[int | None, str]] = []
    for battle in battles:
        cands = dispatches_by_target.get(battle.target_coords, ())
        best_item: tuple[int, float, int | None, str, float] | None = None
        best_err = 1e18
        for disp in cands:
            aid, d_ts, _pid, _oc, one_way_s = disp
            if aid in consumed or d_ts > battle.ts + 120.0 or (battle.ts - d_ts) > max_flight_s:
                continue
            err = abs((d_ts + one_way_s) - battle.ts) if one_way_s > 0.0 else (battle.ts - d_ts)
            if err < best_err:
                best_err = err
                best_item = disp
        if best_item is not None:
            consumed.add(best_item[0])
            origins.append((best_item[2], best_item[3]))
        else:
            origins.append((None, ""))
    return origins


__all__ = [
    "BattleSample",
    "LaunchSample",
    "aggregate_raid_slice_dict",
    "aggregate_raid_slice_dto",
    "attach_battle_report_origins",
    "load_norm_battle_samples",
    "normalize_battle_sample",
]
