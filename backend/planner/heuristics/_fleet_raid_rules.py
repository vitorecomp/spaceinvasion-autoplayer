"""Rule evaluation and empire cargo-room floor helpers for raid target pairing."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from backend.combat._loot_split import normalize_resource_weights
from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import BashTracker, estimate_fleet_flight_seconds, normalize_coords, ship_effective_speed
from backend.combat.raid_fleet import capped_target_cargo_floor, has_non_neutral_weights
from backend.combat.slot_yardstick import extract_recycle_median_rph_48h
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, Resources
from backend.core.page_cost import (
    enforcement_view_price_res,
    extract_attack_page_cost_params,
    should_hold_attack_candidate,
)
from backend.core.raid_ships import RAID_CARGO_HULL_KEYS, raid_hulls_docked
from backend.planner.heuristics._cargo_helpers import _in_flight_ship_counts
from backend.planner.heuristics._common import (
    _resources_from_dict,
    _safe_strategy_float,
    _safe_strategy_int,
)
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext
from backend.planner.heuristics._fleet_target_stock import (
    apply_target_refill,
    parse_target_buildings,
    stock_after_own_raids,
)

MAX_WAVES_PER_TARGET: int = 5


@dataclass(frozen=True)
class _RaidRules:
    min_loot: float
    min_rph: float
    safety_margin: float
    capped_floor: int
    page_cost_threshold: float = 0.0
    recycle_floor_48h: float = 0.0
    view_price_res: int = 3_500
    resource_weights: Mapping[str, float] | None = None


@dataclass(frozen=True)
class _TargetWaveMeta:
    norm_coords: str
    buildings: dict[int, int]
    spied_ts: float
    temperature: int
    cursor_ts: float
    cursor_stock: Resources
    wave: int = 1


def anchor_opp_threshold(resource_weights: Mapping[str, float] | None) -> float:
    """Return a marginal threshold strictly above max normalized resource weight."""
    if not has_non_neutral_weights(resource_weights):
        return 0.0
    return max(normalize_resource_weights(resource_weights), default=1.0) + 1.0


def _raid_cargo_room(state: GameState, ctx: _FleetContext) -> int:
    """Return the cargo room of every raid cargo hull the empire owns: docked at a raid origin or in flight."""
    hulls = dict.fromkeys(RAID_CARGO_HULL_KEYS, 0)
    for _planet, ships in ctx.pools.attack_planets:
        for key in RAID_CARGO_HULL_KEYS:
            hulls[key] += max(0, ships.get(key, 0))
    in_flight = _in_flight_ship_counts(state).get("empire_in_flight")
    if isinstance(in_flight, Mapping):
        for key in RAID_CARGO_HULL_KEYS:
            hulls[key] += max(0, _safe_strategy_int(in_flight.get(key, 0), 0))
    return fleet_cargo_capacity({key: count for key, count in hulls.items() if count > 0})


def _raid_rules(
    cfg: StrategyConfig,
    state: GameState,
    ctx: _FleetContext,
    *,
    resource_weights: Mapping[str, float] | None = None,
) -> _RaidRules:
    margin = _safe_strategy_float(getattr(cfg, "combat_safety_margin", 1.4), 1.4)
    _pc_on, _pc_price, _est_atk, pc_thresh = extract_attack_page_cost_params(state, cfg)
    return _RaidRules(
        min_loot=max(0.0, _safe_strategy_float(getattr(cfg, "raid_min_loot_spice_eq", 1500.0), 1500.0)),
        min_rph=max(0.0, _safe_strategy_float(getattr(cfg, "attack_min_res_per_hour", 0.0), 0.0)),
        safety_margin=margin if margin > 0.0 else 1.4,
        capped_floor=capped_target_cargo_floor(_raid_cargo_room(state, ctx)),
        page_cost_threshold=pc_thresh,
        recycle_floor_48h=extract_recycle_median_rph_48h(state),
        view_price_res=enforcement_view_price_res(state, cfg=cfg, now_ts=ctx.ref_now)[0],
        resource_weights=resource_weights,
    )


def _lookup_target_buildings_sources(state: GameState, ctx: _FleetContext) -> dict[str, dict[int, int]]:
    out: dict[str, dict[int, int]] = {}
    for rs_src in (getattr(state, "raid_stats", None), *(getattr(ctx, "stats_sources", ()) or ())):
        if not isinstance(rs_src, Mapping):
            continue
        raw_tb = rs_src.get("target_buildings")
        if not isinstance(raw_tb, Mapping):
            continue
        for rc, rb in raw_tb.items():
            nc = normalize_coords(str(rc or ""))
            parsed = parse_target_buildings(rb)
            if nc and parsed and nc not in out:
                out[nc] = parsed
    return out


def extract_target_wave_meta(
    state: GameState,
    ctx: _FleetContext,
    attack_entries: Sequence[_AttackEntry],
    *,
    plunder_pct: int,
    multi_wave: bool,
) -> dict[str, _TargetWaveMeta]:
    """Initialize per-target mine-refill and multi-wave cursors (`{}` when multi-wave disabled)."""
    if not multi_wave:
        return {}
    raw_by_coords: dict[str, Mapping[str, object]] = {}
    for raw in ctx.raid_targets:
        if not isinstance(raw, Mapping):
            continue
        nc = normalize_coords(str(raw.get("coords") or raw.get("target_coords") or ""))
        if nc and nc not in raw_by_coords:
            raw_by_coords[nc] = raw
    tb_map = _lookup_target_buildings_sources(state, ctx)
    out: dict[str, _TargetWaveMeta] = {}
    for entry in attack_entries:
        raw = raw_by_coords.get(entry.norm_coords, {})
        buildings = parse_target_buildings(raw.get("buildings")) or tb_map.get(entry.norm_coords, {})
        spied_ts = _safe_strategy_float(raw.get("last_spied_ts"), 0.0)
        temp = _safe_strategy_int(raw.get("temperature"), 0)
        if buildings and spied_ts > 0.0:
            res_map = raw.get("resources") if isinstance(raw.get("resources"), Mapping) else raw
            spied_res = _resources_from_dict(res_map)
            cursor_stock = stock_after_own_raids(
                spied_res,
                entry.norm_coords,
                spied_ts,
                ctx.own_raids.get(entry.norm_coords, ()),
                plunder_percent=plunder_pct,
                target_buildings=buildings,
                at_ts=ctx.ref_now,
                temperature=temp,
            )
            cursor_ts = max(spied_ts, ctx.ref_now)
        else:
            cursor_stock = entry.res
            cursor_ts = ctx.ref_now
        out[entry.norm_coords] = _TargetWaveMeta(
            norm_coords=entry.norm_coords,
            buildings=buildings,
            spied_ts=spied_ts,
            temperature=temp,
            cursor_ts=cursor_ts,
            cursor_stock=cursor_stock,
            wave=1,
        )
    return out


def est_one_way_seconds(
    state: GameState,
    origin: PlanetState,
    target_coords: str,
    docked: Mapping[str, int],
    *,
    allow_starbases: bool,
) -> float:
    """Return one-way travel time of the fastest docked raid hull for arrival-time refill estimates."""
    hulls = raid_hulls_docked(docked, allow_starbases=allow_starbases)
    if not hulls:
        return 0.0
    fastest = max(hulls, key=lambda key: ship_effective_speed(key, state.researches))
    ow = estimate_fleet_flight_seconds(
        origin.coords, target_coords, {fastest: 1}, researches=state.researches, round_trip=False
    )
    return max(0.0, float(ow))


def refill_entry_for_arrival(
    entry: _AttackEntry,
    meta: _TargetWaveMeta | None,
    *,
    arrival_ts: float,
) -> _AttackEntry:
    """Return `entry` with stock rolled forward from `meta.cursor_ts` to `arrival_ts`."""
    if meta is None or (meta.wave == 1 and not meta.buildings):
        return entry
    stock = (
        apply_target_refill(
            meta.cursor_stock,
            meta.buildings,
            max(0.0, arrival_ts - meta.cursor_ts) / 3600.0,
            temperature=meta.temperature,
        )
        if meta.buildings
        else meta.cursor_stock
    )
    if stock == entry.res:
        return entry
    return replace(entry, res=stock, report=replace(entry.report, resources=stock))


def advance_wave_meta(
    meta: _TargetWaveMeta,
    expected_loot: Resources,
    *,
    arrival_ts: float,
) -> _TargetWaveMeta:
    """Subtract Wave `meta.wave` loot at `arrival_ts` and increment to the next wave."""
    pre = (
        apply_target_refill(
            meta.cursor_stock,
            meta.buildings,
            max(0.0, arrival_ts - meta.cursor_ts) / 3600.0,
            temperature=meta.temperature,
        )
        if meta.buildings
        else meta.cursor_stock
    )
    post = Resources(
        pig_iron=max(0, pre.pig_iron - expected_loot.pig_iron),
        metal=max(0, pre.metal - expected_loot.metal),
        kryptonite=max(0, pre.kryptonite - expected_loot.kryptonite),
        spice=max(0, pre.spice - expected_loot.spice),
    )
    return replace(meta, cursor_stock=post, cursor_ts=max(meta.cursor_ts, arrival_ts), wave=meta.wave + 1)


def max_waves_for_target(entry: _AttackEntry, tracker: BashTracker) -> int:
    """Upper bound on planned waves for `entry` in one tick, respecting bash limits."""
    if entry.slot.is_spacia:
        return min(MAX_WAVES_PER_TARGET, max(1, int(tracker.spacia_max_24h)))
    if entry.slot.status_color == "yellow":
        return MAX_WAVES_PER_TARGET
    return min(MAX_WAVES_PER_TARGET, max(1, int(tracker.max_active_attacks_24h)))


def starved_competing_opp_per_cap(
    cand_full_cap: int,
    docked_cap: int,
    competing: Sequence[tuple[float, float, int]],
    *,
    free_slots_after: int | None,
) -> float:
    """Return max `weighted_loot/cap` of competing waves/targets starved if `cand_full_cap` launches full."""
    if not competing or cand_full_cap <= 0:
        return 0.0
    ordered = sorted(competing, key=lambda item: (-item[0], -item[1]))
    if free_slots_after is not None:
        ordered = ordered[: max(0, free_slots_after)]
    if not ordered:
        return 0.0
    rem = max(0, docked_cap - cand_full_cap)
    starved_effs: list[float] = []
    for _rph, eff, need_cap in ordered:
        if rem >= need_cap:
            rem -= need_cap
        else:
            starved_effs.append(eff)
            rem = 0
    return max(starved_effs, default=0.0)


def bash_allows_wave_at_arrival(
    tracker: BashTracker,
    entry: _AttackEntry,
    *,
    now_ts: float,
    flight_seconds: float,
) -> bool:
    """Check `BashTracker` at launch (`now_ts`) and arrival (`now_ts + flight_seconds / 2`)."""
    arr_ts = now_ts + max(0.0, float(flight_seconds)) * 0.5
    is_inact = entry.slot.status_color == "yellow"
    is_spac = entry.slot.is_spacia or entry.report.is_spacia
    return tracker.can_attack(
        entry.norm_coords, is_inactive=is_inact, is_spacia=is_spac, timestamp=now_ts
    ) and tracker.can_attack(entry.norm_coords, is_inactive=is_inact, is_spacia=is_spac, timestamp=arr_ts)


def hold_yield_thresholds(
    rules: _RaidRules,
    entry: _AttackEntry,
    *,
    tutorial_fight_pending: bool,
    weighted_res: float,
    rph: float,
) -> tuple[float, float]:
    """Return `(page_hold, rec_hold)` threshold holds for an occupied target."""
    if tutorial_fight_pending or entry.res.is_zero():
        return (0.0, 0.0)
    page_hold = should_hold_attack_candidate(
        expected_loot=weighted_res,
        page_threshold=rules.page_cost_threshold,
        view_price_res=rules.view_price_res,
        is_spacia=entry.slot.is_spacia,
        status_color=entry.slot.status_color,
        has_known_stock=True,
        is_tutorial=False,
    )
    rec_hold = (
        rules.recycle_floor_48h
        if (rules.recycle_floor_48h > 0.0 and float(rph) < rules.recycle_floor_48h - 1e-6)
        else 0.0
    )
    return (page_hold, rec_hold)


def build_wave_competing_tuple(
    score_next_fn: Callable[[_TargetWaveMeta], tuple[float, float, int] | None],
    meta: _TargetWaveMeta | None,
    docked_other_pairs: Sequence[tuple[float, float, int]],
    cand_full_cap: int,
    docked_cap: int,
    *,
    free_slots_after: int | None,
) -> float:
    """Evaluate `starved_competing_opp_per_cap` combining next-wave and competing open targets."""
    competing = list(docked_other_pairs)
    if meta is not None and (nxt := score_next_fn(meta)) is not None:
        competing.append(nxt)
    return starved_competing_opp_per_cap(
        cand_full_cap,
        docked_cap,
        competing,
        free_slots_after=free_slots_after,
    )
