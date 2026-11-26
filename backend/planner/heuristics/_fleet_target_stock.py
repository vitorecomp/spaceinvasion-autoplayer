"""Stock a raid target is left with after the player's own raids and mine refill since its last spy report."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import re

from backend.combat.flight import normalize_coords
from backend.combat.simulator import CombatReport, simulate_raid_outcome
from backend.combat.specs import BASE_PLUNDER_PERCENT
from backend.core import catalog
from backend.core.catalog.formulas import (
    blast_furnace_pig_iron_used,
    building_level_stats,
    mine_production_per_hour,
)
from backend.core.model import Resources
from backend.planner.heuristics._common import _resources_from_dict, _safe_strategy_float, _safe_strategy_str

_HULL_TOKEN_RE = re.compile(r"\b(\d{1,9})x (s\d{1,3})\b", re.ASCII)
_MAX_REFILL_HOURS: float = 24.0


@dataclass(frozen=True)
class _OwnRaid:
    launched_ts: float
    loot: Resources
    hulls: dict[str, int]
    arrival_ts: float = 0.0


def _parse_building_id(raw_key: object) -> int:
    if isinstance(raw_key, int) and not isinstance(raw_key, bool):
        return raw_key if raw_key > 0 else 0
    txt = catalog.safe_key(raw_key).strip().lower()
    if txt.startswith("b") and txt[1:].isdigit():
        return int(txt[1:])
    if txt.isdigit():
        return int(txt)
    if txt:
        info = catalog.resolve_unit("buildings", txt)
        if isinstance(info, Mapping):
            return max(0, catalog.safe_int(info.get("id"), 0))
    return 0


def parse_target_buildings(raw_buildings: object) -> dict[int, int]:
    """Normalize a target buildings mapping (`1`/`\"1\"`/`\"b1\"`/slug -> positive level)."""
    if not isinstance(raw_buildings, Mapping):
        return {}
    out: dict[int, int] = {}
    for raw_k, raw_v in raw_buildings.items():
        lvl = catalog.safe_int(raw_v, 0)
        if lvl <= 0:
            continue
        bid = _parse_building_id(raw_k)
        if bid > 0:
            out[bid] = max(out.get(bid, 0), lvl)
    return out


def _cap_by_warehouse(raw_amt: int, orig_amt: int, warehouse_lvl: int, warehouse_bid: int) -> int:
    val = max(0, raw_amt)
    if warehouse_lvl <= 0:
        return val
    cap = catalog.safe_int(building_level_stats(warehouse_bid, warehouse_lvl).get("storage_capacity", 0), 0)
    return min(val, max(max(0, orig_amt), cap)) if cap > 0 else val


def apply_target_refill(
    stock: Resources,
    buildings: Mapping[int, int],
    elapsed_hours: float,
    *,
    temperature: int = 0,
    mining_tech_level: int = 0,
) -> Resources:
    """Advance `stock` forward by `elapsed_hours` using target mine/Blast furnace rates and warehouses."""
    if not buildings or not math.isfinite(elapsed_hours):
        return stock
    dt_h = max(0.0, min(_MAX_REFILL_HOURS, float(elapsed_hours)))
    if dt_h <= 0.0:
        return stock
    p_prod = (
        mine_production_per_hour(1, buildings.get(1, 0), temperature=temperature, mining_tech_level=mining_tech_level)
        * dt_h
    )
    k_prod = (
        mine_production_per_hour(3, buildings.get(3, 0), temperature=temperature, mining_tech_level=mining_tech_level)
        * dt_h
    )
    s_prod = (
        mine_production_per_hour(4, buildings.get(4, 0), temperature=temperature, mining_tech_level=mining_tech_level)
        * dt_h
    )
    bf_lvl = buildings.get(2, 0)
    bf_need = blast_furnace_pig_iron_used(bf_lvl) * dt_h
    bf_metal = mine_production_per_hour(2, bf_lvl) * dt_h
    avail_p = float(max(0, stock.pig_iron)) + p_prod
    if bf_need > 0.0 and bf_metal > 0.0:
        smelt_ratio = min(1.0, max(0.0, avail_p / bf_need))
        new_p = max(0, round(avail_p - bf_need * smelt_ratio))
        new_m = max(0, stock.metal) + round(bf_metal * smelt_ratio)
    else:
        new_p = max(0, stock.pig_iron) + round(p_prod)
        new_m = max(0, stock.metal)
    new_k = max(0, stock.kryptonite) + round(k_prod)
    new_s = max(0, stock.spice) + round(s_prod)
    return Resources(
        pig_iron=_cap_by_warehouse(new_p, stock.pig_iron, buildings.get(11, 0), 11),
        metal=_cap_by_warehouse(new_m, stock.metal, buildings.get(12, 0), 12),
        kryptonite=_cap_by_warehouse(new_k, stock.kryptonite, buildings.get(13, 0), 13),
        spice=_cap_by_warehouse(new_s, stock.spice, buildings.get(14, 0), 14),
    )


def own_raids_by_target(stats_sources: Sequence[Mapping[str, object]]) -> dict[str, list[_OwnRaid]]:
    """Group the raid history of `stats_sources` by target, oldest raid first.

    A history row carries the launch time, the loot once a battle report was matched to it, and the
    hulls sent in its outcome text ("Dispatched attack (24x s2, 2x s3) to ...").
    """
    grouped: dict[str, dict[float, _OwnRaid]] = {}
    for source in stats_sources:
        history = source.get("history")
        if not isinstance(history, Sequence) or isinstance(history, (str, bytes)):
            continue
        for row in history:
            if not isinstance(row, Mapping):
                continue
            target = normalize_coords(_safe_strategy_str(row.get("target_coords") or row.get("coords")))
            launched_ts = _safe_strategy_float(row.get("attacked_ts"), 0.0)
            if not target or launched_ts <= 0.0:
                continue
            loot = row.get("loot")
            hulls = {key: int(count) for count, key in _HULL_TOKEN_RE.findall(_safe_strategy_str(row.get("outcome")))}
            raw_arr = row.get("arrival_ts") if row.get("arrival_ts") is not None else row.get("expected_arrival_ts")
            arr_ts = _safe_strategy_float(raw_arr, 0.0)
            raid = _OwnRaid(
                launched_ts,
                _resources_from_dict(loot if isinstance(loot, Mapping) else {}),
                hulls,
                arrival_ts=arr_ts if arr_ts > launched_ts else 0.0,
            )
            grouped.setdefault(target, {})[round(launched_ts, 3)] = raid
    return {target: [raids[ts] for ts in sorted(raids)] for target, raids in grouped.items()}


def _subtract_raid(left: Resources, target: str, raid: _OwnRaid, *, plunder_percent: int) -> Resources:
    loot = raid.loot
    if loot.is_zero() and raid.hulls:
        loot = simulate_raid_outcome(
            raid.hulls,
            CombatReport(target_coords=target, resources=left),
            plunder_percent=plunder_percent,
        ).expected_loot
    return Resources(
        pig_iron=max(0, left.pig_iron - loot.pig_iron),
        metal=max(0, left.metal - loot.metal),
        kryptonite=max(0, left.kryptonite - loot.kryptonite),
        spice=max(0, left.spice - loot.spice),
    )


def stock_after_own_raids(
    stock: Resources,
    target: str,
    spied_ts: float,
    raids: Sequence[_OwnRaid],
    *,
    plunder_percent: int = BASE_PLUNDER_PERCENT,
    target_buildings: object = None,
    at_ts: float | None = None,
    temperature: int = 0,
    mining_tech_level: int = 0,
) -> Resources:
    """Return what `target` is left with after own raids and optional mine refill since `spied_ts`."""
    if spied_ts <= 0.0:
        return stock
    buildings = parse_target_buildings(target_buildings) if target_buildings else {}
    if not buildings or at_ts is None or at_ts <= spied_ts:
        if stock.is_zero():
            return stock
        left = stock
        for raid in raids:
            if raid.launched_ts > spied_ts:
                left = _subtract_raid(left, target, raid, plunder_percent=plunder_percent)
        return left

    events = sorted(
        (
            (min(at_ts, r.arrival_ts if r.arrival_ts > r.launched_ts else r.launched_ts), idx, r)
            for idx, r in enumerate(raids)
            if r.launched_ts > spied_ts
        ),
        key=lambda item: (item[0], item[1]),
    )
    cur_ts = spied_ts
    left = stock
    for ev_ts, _idx, raid in events:
        if ev_ts > cur_ts:
            left = apply_target_refill(
                left, buildings, (ev_ts - cur_ts) / 3600.0, temperature=temperature, mining_tech_level=mining_tech_level
            )
            cur_ts = ev_ts
        left = _subtract_raid(left, target, raid, plunder_percent=plunder_percent)
    if at_ts > cur_ts:
        left = apply_target_refill(
            left, buildings, (at_ts - cur_ts) / 3600.0, temperature=temperature, mining_tech_level=mining_tech_level
        )
    return left
