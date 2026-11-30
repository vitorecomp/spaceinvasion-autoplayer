"""Stock a raid target is left with after the player's own raids since its last spy report."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re
from typing import TYPE_CHECKING

from backend.combat.flight import normalize_coords
from backend.combat.raid_risk import is_raid_risk_reason, raid_risk_reason, spy_cooldown_until_from_raid_risk
from backend.combat.simulator import CombatReport, simulate_raid_outcome
from backend.combat.specs import BASE_PLUNDER_PERCENT
from backend.core import catalog
from backend.core.model import Resources
from backend.planner.heuristics._common import (
    _resources_from_dict,
    _safe_strategy_float,
    _safe_strategy_int,
    _safe_strategy_str,
)

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_context import _FleetContext
    from backend.planner.heuristics._fleet_spy_policy import _SpyContextMeta

_HULL_TOKEN_RE = re.compile(r"\b(\d{1,9})x (s\d{1,3})\b", re.ASCII)


@dataclass(frozen=True)
class _OwnRaid:
    launched_ts: float
    loot: Resources
    hulls: dict[str, int]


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
            raid = _OwnRaid(launched_ts, _resources_from_dict(loot if isinstance(loot, Mapping) else {}), hulls)
            grouped.setdefault(target, {})[round(launched_ts, 3)] = raid
    return {target: [raids[ts] for ts in sorted(raids)] for target, raids in grouped.items()}


_AGE_OUT_OWN_RAID_SECONDS: float = 86_400.0


def stock_after_own_raids(
    stock: Resources,
    target: str,
    spied_ts: float,
    raids: Sequence[_OwnRaid],
    *,
    plunder_percent: int = BASE_PLUNDER_PERCENT,
    now_ts: float = 0.0,
    age_out_after_24h: bool = False,
) -> Resources:
    """Return what `target` is left with after the player's own raids since its last spy report.

    A spy report can be a day old, and every raid takes up to `plunder_percent`% of the stock.
    A raid whose battle report gave the loot takes that loot. A raid still in flight, or one no
    report was matched to, takes what its hulls can carry. Until 2026-11-21 the planner priced the
    second and third raid of a day on stock the first had already carried off. When
    `age_out_after_24h` is True (non-hidden targets with known mines), raids launched `>= 24h`
    before `now_ts` age out so mined-back targets re-enter re-spy candidacy.
    """
    if spied_ts <= 0.0 or stock.is_zero():
        return stock
    left = stock
    for raid in raids:
        if raid.launched_ts <= spied_ts:
            continue
        if age_out_after_24h and now_ts > 0.0 and (now_ts - raid.launched_ts) >= _AGE_OUT_OWN_RAID_SECONDS:
            continue
        loot = raid.loot
        if loot.is_zero() and raid.hulls:
            loot = simulate_raid_outcome(
                raid.hulls,
                CombatReport(target_coords=target, resources=left),
                plunder_percent=plunder_percent,
            ).expected_loot
        left = Resources(
            pig_iron=max(0, left.pig_iron - loot.pig_iron),
            metal=max(0, left.metal - loot.metal),
            kryptonite=max(0, left.kryptonite - loot.kryptonite),
            spice=max(0, left.spice - loot.spice),
        )
    return left


def _buildings_has_known_mines(raw_buildings: object) -> bool:
    if not isinstance(raw_buildings, Mapping):
        return False
    for bkey in ("b1", "b2", "b3", "b4"):
        raw_val = raw_buildings.get(bkey)
        lvl = (
            _safe_strategy_int(raw_val.get("level"), 0)
            if isinstance(raw_val, Mapping)
            else _safe_strategy_int(raw_val, 0)
        )
        if lvl > 0:
            return True
    return False


def _parse_clean_units(raw_obj: object) -> dict[str, int]:
    raw_map: Mapping[object, object] = raw_obj if isinstance(raw_obj, Mapping) else {}
    return {catalog.safe_key(k): cnt for k, v in raw_map.items() if (cnt := max(0, _safe_strategy_int(v, 0))) > 0}


@dataclass(frozen=True)
class _TargetIntelRisk:
    spied_ts: float
    spied_res: Resources
    unaged_res: Resources
    res: Resources
    defence_hidden: bool
    has_known_mines: bool
    aged_out_restored: bool
    has_raid_risk: bool
    can_spy_now: bool
    can_attack_now: bool
    has_intel: bool
    stale_intel: bool
    need_clean_spy_after_loss: bool


def resolve_target_stock_and_risk(
    raw: Mapping[str, object],
    norm_coords: str,
    status_color: str,
    is_spacia: bool,
    raw_blocked_until: float,
    clean_fleet: dict[str, int],
    clean_defense: dict[str, int],
    ctx: _FleetContext,
    meta: _SpyContextMeta,
) -> _TargetIntelRisk:
    """Resolve raidable stock (with 24h age-out on mined-back targets), raid-risk ATTACK blocks, and SPY cooldowns."""
    res_map = raw.get("resources") if isinstance(raw.get("resources"), Mapping) else raw
    spied_ts = _safe_strategy_float(raw.get("last_spied_ts"), 0.0)
    spied_res = _resources_from_dict(res_map)
    defence_hidden = (
        bool(raw.get("defence_hidden", False))
        or raw.get("ships") is False
        or raw.get("report_ships") is False
        or bool(raw.get("probe_shot_down", False))
    )
    has_known_mines = bool(raw.get("has_known_mines", False)) or _buildings_has_known_mines(raw.get("buildings"))
    raids_for_target = ctx.own_raids.get(norm_coords, ())
    unaged_res = stock_after_own_raids(
        spied_res, norm_coords, spied_ts, raids_for_target, plunder_percent=meta.plunder_pct
    )
    age_out_24h = bool(not defence_hidden and has_known_mines)
    res = (
        stock_after_own_raids(
            spied_res,
            norm_coords,
            spied_ts,
            raids_for_target,
            plunder_percent=meta.plunder_pct,
            now_ts=ctx.ref_now,
            age_out_after_24h=True,
        )
        if age_out_24h
        else unaged_res
    )
    aged_out_restored = bool(age_out_24h and unaged_res.is_zero() and not res.is_zero())
    raw_blk_rsn = _safe_strategy_str(raw.get("block_reason"))
    local_rr_rsn = raid_risk_reason(
        last_battle_lost=bool(raw.get("last_battle_lost", False)),
        last_battle_ts=_safe_strategy_float(raw.get("last_battle_ts"), 0.0),
        last_battle_date=_safe_strategy_str(raw.get("last_battle_date")),
        last_battle_met_defence=bool(raw.get("last_battle_met_defence", False)),
        defence_hidden=defence_hidden,
        last_spy_ts=spied_ts,
        shows_defence=bool(clean_fleet or clean_defense),
    )
    has_raid_risk = bool(raw.get("raid_risk_reason")) or is_raid_risk_reason(raw_blk_rsn) or bool(local_rr_rsn)
    srv_blocked_until = (
        _safe_strategy_float(raw.get("server_blocked_until_ts"), 0.0)
        if "server_blocked_until_ts" in raw
        else (0.0 if is_raid_risk_reason(raw_blk_rsn) else raw_blocked_until)
    )
    spy_blocked_until = max(
        srv_blocked_until,
        _safe_strategy_float(raw.get("spy_blocked_until_ts"), 0.0),
        spy_cooldown_until_from_raid_risk(defence_hidden=defence_hidden, last_spy_ts=spied_ts),
    )
    bash_ok = ctx.bash_tracker.can_attack(
        norm_coords, is_inactive=(status_color == "yellow"), is_spacia=is_spacia, timestamp=ctx.ref_now
    )
    has_intel = (
        bool(raw.get("has_spy_intel"))
        or spied_ts > 0.0
        or (not res.is_zero())
        or bool(clean_fleet)
        or bool(clean_defense)
    )
    stale_intel = spied_ts > 0.0 and (ctx.ref_now - spied_ts) > (4 * 3600.0)
    need_clean_spy_after_loss = (
        bool(raw.get("last_battle_lost", False))
        and not defence_hidden
        and _safe_strategy_float(raw.get("last_battle_ts"), 0.0) >= spied_ts
    )
    return _TargetIntelRisk(
        spied_ts=spied_ts,
        spied_res=spied_res,
        unaged_res=unaged_res,
        res=res,
        defence_hidden=defence_hidden,
        has_known_mines=has_known_mines,
        aged_out_restored=aged_out_restored,
        has_raid_risk=has_raid_risk,
        can_spy_now=spy_blocked_until <= ctx.ref_now and bash_ok,
        can_attack_now=(not has_raid_risk) and raw_blocked_until <= ctx.ref_now and bash_ok,
        has_intel=has_intel,
        stale_intel=stale_intel,
        need_clean_spy_after_loss=need_clean_spy_after_loss,
    )
