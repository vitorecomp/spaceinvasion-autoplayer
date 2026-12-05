"""Precomputed per-ship, per-origin, per-target, and docked-pool tables for `plan_raid_pairs`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from typing import TYPE_CHECKING

from backend.combat._loot_split import available_loot_tuple, normalize_resource_weights
from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import ship_effective_speed
from backend.combat.simulator import unit_combat_score
from backend.combat.specs import fleeter_fuel_multiplier, fleeter_inactive_speed_multiplier, plunder_percent_for_specs
from backend.core.action_priority import extract_yardstick_r_hi_floor
from backend.core.catalog import (
    MERCHANT_RATES_IN_SPICE,
    SHIP_SLUG_BY_KEY,
    resolve_unit,
    safe_finite_float,
    safe_int,
    spice_equivalent,
)
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_parts, normalize_coords
from backend.core.hub_slot_pricing import (
    HUB_CONGESTED_FREE_SLOTS_MAX,
    HUB_DEFAULT_CYCLE_HOURS,
    HUB_DUAL_STANDING_SAVE_PROB,
    HUB_SLOT_CONGESTION_PROB,
    extract_yardstick_h_hi,
    is_hub_slot_pricing_active,
)
from backend.core.model import GameState, PlanetState, Resources, has_in_flight_fleet_from_planet
from backend.core.raid_ships import RAID_CARGO_HULL_KEYS, raid_hulls_docked
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext
from backend.planner.heuristics._fleet_raid_rules import _RaidRules, is_stage0_enabled, is_stage0_entry

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_slots import _SlotReservations

_MAX_SAFE_FLOAT: float = 1e300
_SQRT_3000: float = math.sqrt(3000.0)
_SPICE_RATE_P: float = float(MERCHANT_RATES_IN_SPICE["pig_iron"])
_SPICE_RATE_M: float = float(MERCHANT_RATES_IN_SPICE["metal"])
_SPICE_RATE_K: float = float(MERCHANT_RATES_IN_SPICE["kryptonite"])
_SPICE_RATE_S: float = float(MERCHANT_RATES_IN_SPICE["spice"])


def _spice_eq_tuple(vals: tuple[int, int, int, int]) -> float:
    p, m, k, s = vals
    if p < 10**290 and m < 10**290 and k < 10**290 and s < 10**290:
        total = (p / _SPICE_RATE_P) + (m / _SPICE_RATE_M) + (k / _SPICE_RATE_K) + (s / _SPICE_RATE_S)
        return total if math.isfinite(total) else 0.0
    return spice_equivalent(Resources(pig_iron=p, metal=m, kryptonite=k, spice=s))


def _weighted_tuple(vals: tuple[int, int, int, int], weights: tuple[float, float, float, float] | None) -> float:
    if weights is None:
        raw_total = vals[0] + vals[1] + vals[2] + vals[3]
        try:
            vf = float(raw_total)
        except OverflowError:
            return _MAX_SAFE_FLOAT
        return vf if (math.isfinite(vf) and vf < _MAX_SAFE_FLOAT) else _MAX_SAFE_FLOAT
    total = 0.0
    for amt, w in zip(vals, weights, strict=True):
        if amt <= 0 or w <= 0.0:
            continue
        try:
            term = float(amt) * w
        except OverflowError:
            return _MAX_SAFE_FLOAT
        if not math.isfinite(term):
            return _MAX_SAFE_FLOAT
        total += term
        if not math.isfinite(total) or total >= _MAX_SAFE_FLOAT:
            return _MAX_SAFE_FLOAT
    return total


@dataclass(frozen=True)
class _RaidShipTable:
    plunder_pct: int
    safety_margin: float
    weights: tuple[float, float, float, float] | None
    allow_starbases: bool
    cargo: dict[str, int]
    speed: dict[str, float]
    sqrt_speed: dict[str, float]
    power: dict[str, float]
    stealth: dict[str, float]
    base_fuel: dict[str, int]
    inactive_sqrt_mult: float = 1.0
    fuel_multiplier: float = 1.0


def build_raid_ship_table(state: GameState, cfg: StrategyConfig, rules: _RaidRules) -> _RaidShipTable:
    """Precompute per-ship cargo, speed, combat power, stealth, and fuel for `state.researches` & `state.specs`."""
    res = state.researches if isinstance(state.researches, Mapping) else {}
    specs = getattr(state, "specs", None)
    atk_lvl, shd_lvl, def_lvl = (max(0, safe_int(res.get(k, 0), 0)) for k in ("r8", "r9", "r10"))
    cargo: dict[str, int] = {}
    speed: dict[str, float] = {}
    sqrt_speed: dict[str, float] = {}
    power: dict[str, float] = {}
    stealth: dict[str, float] = {}
    base_fuel: dict[str, int] = {}
    for key, slug in SHIP_SLUG_BY_KEY.items():
        cargo[key] = fleet_cargo_capacity({key: 1})
        spd = ship_effective_speed(key, res, specs=specs)
        speed[key] = spd
        sqrt_speed[key] = math.sqrt(spd) if spd > 0.0 else _SQRT_3000
        pwr, stl = unit_combat_score("ships", {key: 1}, atk_lvl=atk_lvl, shd_lvl=shd_lvl, def_lvl=def_lvl)
        power[key] = pwr
        stealth[key] = stl
        info = resolve_unit("ships", slug)
        stats = info.get("stats") if isinstance(info, Mapping) else None
        base_fuel[key] = max(0, safe_int(stats.get("fuel", 0), 0)) if isinstance(stats, Mapping) else 0
    raw_m = safe_finite_float(rules.safety_margin, 1.4)
    s_margin = raw_m if (math.isfinite(raw_m) and raw_m >= 0.0) else 1.4
    weights = normalize_resource_weights(rules.resource_weights) if rules.resource_weights is not None else None
    return _RaidShipTable(
        plunder_pct=plunder_percent_for_specs(specs),
        safety_margin=s_margin,
        weights=weights,
        allow_starbases=bool(getattr(cfg, "starbases_fly_missions", False)),
        cargo=cargo,
        speed=speed,
        sqrt_speed=sqrt_speed,
        power=power,
        stealth=stealth,
        base_fuel=base_fuel,
        inactive_sqrt_mult=math.sqrt(fleeter_inactive_speed_multiplier(specs)),
        fuel_multiplier=fleeter_fuel_multiplier(specs),
    )


@dataclass(frozen=True)
class _OriginFastMeta:
    planet: PlanetState
    planet_id: int
    coords_parts: tuple[int, int, int] | None
    norm_coords_parts: tuple[int, int, int] | None
    norm_ok: bool
    hold_tut: bool
    hub_pricing_active: bool
    r_hi: float | None
    hub_h_ref: float
    hub_shadow: float
    max_slots: int
    used_slots: int
    save_res: int


def build_origin_meta(state: GameState, ctx: _FleetContext, origin: PlanetState) -> _OriginFastMeta:
    """Precompute origin-only coords, slot counts, and Hub slot-hour pricing parameters once."""
    pid = origin.planet_id
    norm_c = normalize_coords(origin.coords)
    pricing_active = is_hub_slot_pricing_active(state, pid)
    r_hi = extract_yardstick_r_hi_floor(state, pid)
    if pricing_active:
        h_hi = extract_yardstick_h_hi(state, pid)
        h_ref = max(HUB_DEFAULT_CYCLE_HOURS, h_hi if h_hi is not None else HUB_DEFAULT_CYCLE_HOURS)
        shadow = (
            HUB_SLOT_CONGESTION_PROB * float(r_hi) if (r_hi is not None and math.isfinite(r_hi) and r_hi > 0.0) else 0.0
        )
    else:
        h_ref = HUB_DEFAULT_CYCLE_HOURS
        shadow = 0.0
    return _OriginFastMeta(
        planet=origin,
        planet_id=pid,
        coords_parts=extract_coords_parts(origin.coords),
        norm_coords_parts=extract_coords_parts(norm_c) if norm_c else None,
        norm_ok=bool(norm_c),
        hold_tut=bool(ctx.tutorial_fight_pending and has_in_flight_fleet_from_planet(state, origin)),
        hub_pricing_active=pricing_active,
        r_hi=r_hi,
        hub_h_ref=h_ref,
        hub_shadow=shadow,
        max_slots=ctx.max_slots_for(origin),
        used_slots=ctx.used_slots_for(origin),
        save_res=ctx.save_res_for(origin),
    )


@dataclass(frozen=True)
class _TargetFastMeta:
    entry: _AttackEntry
    norm_coords: str
    is_inactive: bool
    is_spacia: bool
    avail: tuple[int, int, int, int]
    loot: int
    min_loot_req: float
    max_weighted_res: float
    def_ship_power: float
    def_turret_power: float
    has_defense: bool
    attacks_24h: int
    capped: bool
    capped_need: int
    slot_parts: tuple[int, int, int] | None
    norm_parts: tuple[int, int, int] | None
    dest_norm_ok: bool
    target_owner: str
    res_is_zero: bool
    undefended_base: bool
    stage0_target: bool = False


def build_eligible_targets(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    rules: _RaidRules,
    tbl: _RaidShipTable,
    attack_entries: Sequence[_AttackEntry],
) -> dict[str, _TargetFastMeta]:
    """Precompute origin-independent target metadata and drop ineligible/bashed/below-min-loot targets."""
    out: dict[str, _TargetFastMeta] = {}
    stage0_on = is_stage0_enabled(cfg)
    for entry in attack_entries:
        slot = entry.slot
        report = entry.report
        stage0_target = is_stage0_entry(
            entry,
            cfg,
            home_galaxy=rules.home_galaxy,
            tutorial_fight_pending=ctx.tutorial_fight_pending,
        )
        if stage0_on and not ctx.tutorial_fight_pending and not slot.is_spacia and slot.status_color == "yellow":
            if not stage0_target or entry.defence_hidden or report.fleet or report.defense:
                continue
        is_inactive = slot.status_color == "yellow"
        is_spacia = bool(slot.is_spacia or report.is_spacia)
        if not (is_inactive or is_spacia):
            if not (cfg.allow_pvp_in_az and slot.status_color == "light_red"):
                continue
        if not ctx.bash_tracker.can_attack(
            slot.coords, is_inactive=is_inactive, is_spacia=is_spacia, timestamp=ctx.ref_now
        ):
            continue
        avail = available_loot_tuple(report.resources, plunder_percent=tbl.plunder_pct)
        loot = avail[0] + avail[1] + avail[2] + avail[3]
        res_zero = entry.res.is_zero()
        min_loot_req = 0.0 if (res_zero or ctx.tutorial_fight_pending) else rules.min_loot
        if min_loot_req > 0.0 and all(v < 10**290 for v in avail) and _spice_eq_tuple(avail) < min_loot_req:
            continue
        def_ship = unit_combat_score("ships", report.fleet)[0] if report.fleet else 0.0
        def_turret = 0.0 if (report.dug_in or not report.defense) else unit_combat_score("defense", report.defense)[0]
        dest_norm = normalize_coords(entry.norm_coords)
        out[entry.norm_coords] = _TargetFastMeta(
            entry=entry,
            norm_coords=entry.norm_coords,
            is_inactive=is_inactive,
            is_spacia=is_spacia,
            avail=avail,
            loot=loot,
            min_loot_req=min_loot_req,
            max_weighted_res=_weighted_tuple(avail, tbl.weights),
            def_ship_power=def_ship,
            def_turret_power=def_turret,
            has_defense=bool(def_ship > 0.0 or def_turret > 0.0),
            attacks_24h=ctx.bash_tracker.attacks_last_24h(entry.norm_coords, timestamp=ctx.ref_now),
            capped=bool(is_spacia or not is_inactive),
            capped_need=min(loot, max(0, rules.capped_floor)),
            slot_parts=extract_coords_parts(slot.coords),
            norm_parts=extract_coords_parts(dest_norm) if dest_norm else None,
            dest_norm_ok=bool(dest_norm),
            target_owner=slot.owner or report.owner,
            res_is_zero=res_zero,
            undefended_base=bool(not report.fleet and not report.defense),
            stage0_target=stage0_target,
        )
    return out


@dataclass(frozen=True)
class _DockedPoolMeta:
    hulls: dict[str, int]
    hulls_atk_power: float
    hulls_stealth: float
    hulls_cap: int
    hulls_sqrt_speed: float
    cargo: dict[str, int]
    cargo_items: tuple[tuple[str, int, int], ...]
    fastest_cargo_keys: tuple[str, ...]
    fastest_cargo_sqrt: float
    docked_s11: int
    full_sig: tuple[tuple[str, int], ...]
    hulls_fuel_factors: tuple[tuple[float, float], ...] = ()


def build_docked_pool(docked: Mapping[str, int], tbl: _RaidShipTable) -> _DockedPoolMeta:
    """Precompute docked raid-hull stats and fastest-first cargo ordering for one origin pool."""
    hulls = raid_hulls_docked(docked, allow_starbases=tbl.allow_starbases)
    atk_p, stl_p, cap, slowest_spd, slowest_sqrt, v_fuel = 0.0, 0.0, 0, 0.0, _SQRT_3000, 0.0
    for k, n in hulls.items():
        atk_p += n * tbl.power[k]
        stl_p += n * tbl.stealth[k]
        cap += n * tbl.cargo[k]
        spd = tbl.speed[k]
        if spd > 0.0 and (slowest_spd == 0.0 or spd < slowest_spd):
            slowest_spd, slowest_sqrt = spd, tbl.sqrt_speed[k]
        if n > 0 and k != "s9":
            eff = spd if spd > 0.0 else 1.0
            if v_fuel == 0.0 or eff < v_fuel:
                v_fuel = eff
    hulls_fuel = (
        tuple(
            (float(n) * float(bf), v_fuel / (spd if (spd := tbl.speed.get(k, 0.0)) > 0.0 else 1.0))
            for k, n in hulls.items()
            if n > 0 and k != "s9" and (bf := tbl.base_fuel.get(k, 0)) > 0
        )
        if v_fuel > 0.0
        else ()
    )
    cargo = {k: hulls[k] for k in RAID_CARGO_HULL_KEYS if k in hulls}
    cargo_items = tuple((k, c, tbl.cargo[k]) for k, c in cargo.items() if tbl.cargo[k] > 0)
    fastest_keys = tuple(sorted(cargo, key=lambda key: (-tbl.speed[key], key)))
    fastest_sqrt = tbl.sqrt_speed[fastest_keys[0]] if fastest_keys else _SQRT_3000
    return _DockedPoolMeta(
        hulls=hulls,
        hulls_atk_power=atk_p,
        hulls_stealth=stl_p,
        hulls_cap=cap,
        hulls_sqrt_speed=slowest_sqrt,
        cargo=cargo,
        cargo_items=cargo_items,
        fastest_cargo_keys=fastest_keys,
        fastest_cargo_sqrt=fastest_sqrt,
        docked_s11=max(0, int(docked.get("s11", 0))),
        full_sig=tuple(hulls.items()),
        hulls_fuel_factors=hulls_fuel,
    )


def hub_can_hold_for_origin(ctx: _FleetContext, origin: _OriginFastMeta, slots: _SlotReservations | None) -> bool:
    """Return True when `origin` has Hub slot-hour shadow pricing active and congested free slots."""
    if origin.hub_shadow <= 0.0:
        return False
    spy_r = slots.spy_res_for(ctx, origin.planet) if slots is not None else 0
    free_u = max(0, origin.max_slots - origin.used_slots - origin.save_res - spy_r)
    return free_u <= HUB_CONGESTED_FREE_SLOTS_MAX


_HUB_LOCK_FACTOR: float = HUB_SLOT_CONGESTION_PROB * HUB_DUAL_STANDING_SAVE_PROB


def precompute_hub_pricing_refs(state: GameState, planets: Sequence[PlanetState]) -> dict[int, float]:
    """Return `{planet_id: h_ref}` for planets with active Hub slot-hour pricing (absent if inactive)."""
    refs: dict[int, float] = {}
    for p in planets:
        pid = p.planet_id
        if is_hub_slot_pricing_active(state, pid):
            h_hi = extract_yardstick_h_hi(state, pid)
            refs[pid] = max(HUB_DEFAULT_CYCLE_HOURS, h_hi if h_hi is not None else HUB_DEFAULT_CYCLE_HOURS)
    return refs


def hub_pricing_refs_for_ctx(ctx: _FleetContext, state: GameState) -> dict[int, float]:
    """Return cached `{planet_id: h_ref}` for `state.planets` on `ctx`."""
    cached = ctx.raid_plan_cache.get("hub_refs")
    if isinstance(cached, dict) and ctx.raid_plan_cache.get("hub_refs_state") is state:
        return cached
    refs = precompute_hub_pricing_refs(state, state.planets)
    ctx.raid_plan_cache["hub_refs"] = refs
    ctx.raid_plan_cache["hub_refs_state"] = state
    return refs


def priced_slot_rph_fast(gross_rph: float, duration_h: float, h_ref: float | None) -> float:
    """Exact fast-path equivalent of `priced_slot_rph` using precomputed `h_ref` (`None` if inactive)."""
    if gross_rph <= 0.0 or not math.isfinite(gross_rph):
        return 0.0
    if h_ref is None or not math.isfinite(duration_h) or duration_h <= h_ref:
        return gross_rph
    return gross_rph / max(1.0, 1.0 + _HUB_LOCK_FACTOR * ((duration_h - h_ref) / h_ref))


def build_docked_origin_pools(
    ctx: _FleetContext,
    has_fleet: bool,
    docked_s3_used_by_pid: Mapping[int, int] | None,
) -> tuple[dict[int, PlanetState], dict[int, dict[str, int]]]:
    """Build `(planet_of, docked)` origin maps subtracting Stage-0 reserved `s3` hulls."""
    origins = ctx.pools.attack_planets if has_fleet else [(ctx.pools.origin, {"s1": 1})]
    planet_of = {planet.planet_id: planet for planet, _ships in origins}
    docked = {planet.planet_id: dict(ships) for planet, ships in origins}
    if docked_s3_used_by_pid:
        for pid, used_s3 in docked_s3_used_by_pid.items():
            if pid in docked and used_s3 > 0:
                left_s3 = max(0, docked[pid].get("s3", 0) - int(used_s3))
                if left_s3 > 0:
                    docked[pid]["s3"] = left_s3
                else:
                    docked[pid].pop("s3", None)
    return planet_of, docked
