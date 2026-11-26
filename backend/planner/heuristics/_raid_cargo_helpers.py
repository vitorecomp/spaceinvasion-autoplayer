"""Internal loot, cargo-capacity, and shipyard-queue helpers for raid cargo targeting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from fractions import Fraction
import math
import time

from backend.combat._loot_split import weighted_resource_value
from backend.combat.flight import normalize_coords
from backend.combat.points import estimate_planet_hourly_economy
from backend.combat.raid_fleet import lootable_resources
from backend.combat.simulator import CombatReport
from backend.combat.specs import plunder_percent_for_specs
from backend.core import catalog
from backend.core.colony_escape_reserve import compute_colony_escape_reserves
from backend.core.config import StrategyConfig
from backend.core.model import (
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
    count_in_flight_ships_by_planet,
    normalize_planet_type,
)
from backend.core.ship_timing import ship_unit_build_seconds
from backend.core.shipyard_ledger import (
    queue_job_ship_id_and_count,
    simulate_planet_shipyard_queue,
    starbases_ordered_in_ledger,
)
from backend.planner import starbase_program
from backend.planner.heuristics._common import (
    _resources_from_dict,
    _safe_strategy_float,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._fleet_bash import _hydrate_bash_tracker
from backend.planner.heuristics._fleet_target_stock import own_raids_by_target, stock_after_own_raids
from backend.planner.heuristics._types import _TRANSPORT_HULL_KEYS, AI_RAID_CARGO_TAG, WEAPONS_FACTORY

_S3_ID: int = 3


def _resolve_now_ts(state: GameState, now_ts: float | None) -> float:
    if now_ts is not None:
        return _safe_strategy_float(now_ts, time.time())
    st_ts = _safe_strategy_float(getattr(state, "timestamp", 0.0), 0.0)
    return st_ts if st_ts > 0.0 else time.time()


def _eligible_raid_target_entries(
    state: GameState,
    cfg: StrategyConfig,
    *,
    now_ts: float | None = None,
) -> list[tuple[str, int]]:
    ref_now = _resolve_now_ts(state, now_ts)
    bash_tracker, _latest_sys, stats_sources = _hydrate_bash_tracker(state, getattr(state, "raid_stats", None), ref_now)
    own_raids = own_raids_by_target(stats_sources)
    own_coords = {normalize_coords(p.coords) for p in (getattr(state, "planets", ()) or ()) if p.coords}
    plunder_pct = plunder_percent_for_specs(getattr(state, "specs", None))
    min_loot = max(0.0, _safe_strategy_float(getattr(cfg, "raid_min_loot_spice_eq", 1500.0), 1500.0))

    seen: set[str] = set()
    entries: list[tuple[str, int]] = []
    for raw in getattr(state, "raid_targets", ()) or ():
        if not isinstance(raw, Mapping):
            continue
        norm_c = normalize_coords(catalog.safe_key(raw.get("coords") or raw.get("target_coords") or ""))
        if not norm_c or norm_c in own_coords or norm_c in seen:
            continue
        blocked_until = _safe_strategy_float(raw.get("blocked_until_ts"), 0.0)
        if blocked_until > ref_now:
            bash_tracker.record_block(norm_c, blocked_until, reason=_safe_strategy_str(raw.get("block_reason")))
            continue

        is_spacia = bool(raw.get("is_spacia", False))
        owner = catalog.safe_key(raw.get("owner") or "")
        pname = catalog.safe_key(raw.get("planet_name") or "")
        alt_name = catalog.safe_key(raw.get("name") or "")
        explicit_color = catalog.safe_key(raw.get("status_color") or "").strip().lower()
        status_color = (
            explicit_color
            if explicit_color
            else ("purple" if is_spacia else ("light_red" if raw.get("is_inactive") is False else "yellow"))
        )
        is_free = status_color == "free" or (
            not owner and (raw.get("uninhabited_fields") is not None or raw.get("colonize_max_fields") is not None)
        )
        if is_free or (not is_spacia and status_color in ("free", "blue", "green", "white", "purple", "dark_red")):
            continue
        is_inactive = status_color == "yellow"
        if not (is_spacia or is_inactive or (cfg.allow_pvp_in_az and status_color == "light_red")):
            continue
        if not is_spacia and not owner and not pname and not alt_name:
            continue
        if not bash_tracker.can_attack(norm_c, is_inactive=is_inactive, is_spacia=is_spacia, timestamp=ref_now):
            continue

        raw_fleet, raw_defense = raw.get("fleet"), raw.get("defense")
        if isinstance(raw_fleet, Mapping) and any(_safe_strategy_int(v, 0) > 0 for v in raw_fleet.values()):
            continue
        if isinstance(raw_defense, Mapping) and any(_safe_strategy_int(v, 0) > 0 for v in raw_defense.values()):
            continue

        res_map = raw.get("resources") if isinstance(raw.get("resources"), Mapping) else raw
        spied_res = _resources_from_dict(res_map)
        if spied_res.is_zero():
            continue
        spied_ts = _safe_strategy_float(raw.get("last_spied_ts"), 0.0)
        left = stock_after_own_raids(
            spied_res, norm_c, spied_ts, own_raids.get(norm_c, ()), plunder_percent=plunder_pct
        )
        if left.is_zero():
            continue

        loot_res = Resources(
            pig_iron=(max(0, left.pig_iron) * plunder_pct) // 100,
            metal=(max(0, left.metal) * plunder_pct) // 100,
            kryptonite=(max(0, left.kryptonite) * plunder_pct) // 100,
            spice=(max(0, left.spice) * plunder_pct) // 100,
        )
        if catalog.spice_equivalent(loot_res) < min_loot:
            continue
        report = CombatReport(target_coords=norm_c, owner=owner, resources=left, is_spacia=is_spacia)
        seen.add(norm_c)
        entries.append((norm_c, lootable_resources(report, plunder_percent=plunder_pct)))
    return entries


def _lootable_now_for_state(state: GameState, cfg: StrategyConfig, *, now_ts: float | None = None) -> int:
    return sum(amt for _c, amt in _eligible_raid_target_entries(state, cfg, now_ts=now_ts))


def _empire_cargo_hull_counts(
    state: GameState, *, config: StrategyConfig | None = None, now_ts: float | None = None
) -> dict[str, int]:
    counts: dict[str, int] = dict.fromkeys(_TRANSPORT_HULL_KEYS, 0)
    for planet in getattr(state, "planets", ()) or ():
        ships_m = getattr(planet, "ships", None) or {}
        if isinstance(ships_m, Mapping):
            for key in _TRANSPORT_HULL_KEYS:
                counts[key] += max(0, _safe_strategy_int(ships_m.get(key, 0), 0))
    raw_flight = count_in_flight_ships_by_planet(state)
    emp_flight = raw_flight.get("empire_in_flight") if isinstance(raw_flight, Mapping) else None
    if isinstance(emp_flight, Mapping):
        for key in _TRANSPORT_HULL_KEYS:
            counts[key] += max(0, _safe_strategy_int(emp_flight.get(key, 0), 0))
    non_raid_s3 = compute_colony_escape_reserves(state, config, now_ts=now_ts).total_non_raid_s3
    counts["s3"] = max(0, counts["s3"] - non_raid_s3)
    return counts


def _parse_queued_s3_count(job: object) -> int | None:
    return queue_job_ship_id_and_count(job)[1]


def _scan_shipyard_queues(
    state: GameState,
    target_planet: PlanetState | None,
    *,
    config: StrategyConfig | None = None,
    now_ts: float | None = None,
) -> tuple[int | None, bool, float | None]:
    ref_now = _resolve_now_ts(state, now_ts)
    s3_total = 0
    s3_unknown = False
    factory_busy = False
    queue_wait_hours: float | None = 0.0
    chosen_pid = target_planet.planet_id if target_planet is not None else None
    for planet in getattr(state, "planets", ()) or ():
        if normalize_planet_type(planet) == "raid":
            continue
        model = simulate_planet_shipyard_queue(state, planet, now_ts=ref_now)
        s3_total += int(model.unfinished_by_ship.get(_S3_ID, 0))
        if _S3_ID in model.unknown_count_ship_ids:
            s3_unknown = True
        if chosen_pid is not None and planet.planet_id == chosen_pid:
            factory_busy = bool(model.is_busy)
            if factory_busy:
                queue_wait_hours = None if model.has_unknown_end else max(0.0, float(model.queued_hours))
    if not s3_unknown:
        resv_queued = compute_colony_escape_reserves(state, config, now_ts=ref_now).total_non_raid_queued_s3
        s3_total = max(0, s3_total - resv_queued)
    return (None if s3_unknown else s3_total), factory_busy, queue_wait_hours


def _resolve_s3_unit_build_hours(state: GameState, planet: PlanetState) -> float:
    wf_lvl = min(max(1, planet.building_level(9)), 1_000_000)
    micro_lvl = max(0, min(60, planet.building_level(17)))
    raw_sp = _safe_strategy_float(getattr(state, "speedup_factor", 1.0), 1.0)
    speedup = raw_sp if raw_sp > 0.0 else 1.0
    unit_s = ship_unit_build_seconds("transmitter", wf_level=wf_lvl, micro_level=micro_lvl, speedup=speedup)
    return (float(unit_s) / 3600.0) if (unit_s is not None and unit_s > 0.0) else 0.0


def _report_field(row: object, key: str, default: object = None) -> object:
    if isinstance(row, Mapping):
        return row.get(key, default)
    return getattr(row, key, default)


def _safe_fraction_float(num: int, den: int) -> float:
    if num <= 0 or den <= 0:
        return 0.0
    max_bits = max(num.bit_length(), den.bit_length())
    if max_bits > 256:
        shift = max_bits - 256
        num >>= shift
        den >>= shift
        if den <= 0:
            return 1e300 if num > 0 else 0.0
        if num <= 0:
            return 0.0
    try:
        val = float(Fraction(num, den))
    except OverflowError:
        return 1e300
    return val if (math.isfinite(val) and val >= 0.0) else 0.0


def _won_raid_loot_24h(
    state: GameState,
    ref_now: float,
    *,
    resource_weights: Mapping[str, float] | None = None,
) -> tuple[bool, int]:
    """Return `(has_24h_battle_history, total_won_loot_weighted)` from `state.raid_stats['battle_reports']`."""
    rs = getattr(state, "raid_stats", None)
    if not isinstance(rs, Mapping):
        return False, 0
    raw_reports = rs.get("battle_reports")
    if not isinstance(raw_reports, Sequence) or isinstance(raw_reports, (str, bytes)):
        return False, 0

    cutoff = ref_now - 86_400.0
    skew_max = ref_now + 60.0
    has_history = False
    won_loot_f = 0.0
    for row in raw_reports:
        if not isinstance(row, Mapping) and not hasattr(row, "ts"):
            continue
        ts = _safe_strategy_float(_report_field(row, "ts", 0.0), 0.0)
        if ts <= 0.0 or ts < cutoff or ts > skew_max:
            continue
        has_history = True
        won_val = _report_field(row, "won", None)
        is_win = (
            bool(won_val)
            if won_val is not None
            else (_safe_strategy_str(_report_field(row, "outcome", "")).strip().lower() == "win")
        )
        if not is_win:
            continue
        loot_obj = _report_field(row, "loot", None)
        if isinstance(loot_obj, Mapping):
            won_loot_f += weighted_resource_value(loot_obj, resource_weights)
        else:
            won_loot_f += weighted_resource_value(
                (
                    max(0, _safe_strategy_int(_report_field(row, "pig_iron", 0), 0)),
                    max(0, _safe_strategy_int(_report_field(row, "metal", 0), 0)),
                    max(0, _safe_strategy_int(_report_field(row, "kryptonite", 0), 0)),
                    max(0, _safe_strategy_int(_report_field(row, "spice", 0), 0)),
                ),
                resource_weights,
            )
    return has_history, int(round(won_loot_f))


def _max_units_in_48h(state: GameState, planet: PlanetState, slug: str) -> int:
    info = catalog.resolve_unit("ships", slug) or {}
    base_s = _safe_strategy_float(info.get("base_build_time_s", 0.0), 0.0)
    if base_s <= 0.0:
        return 1_000_000_000
    wf_lvl = min(max(1, planet.building_level(WEAPONS_FACTORY)), 1_000_000)
    micro_lvl = max(0, min(60, planet.building_level(17)))
    speedup = max(1.0, _safe_strategy_float(estimate_planet_hourly_economy(state, planet).get("speedup_factor"), 1.0))
    per_ship_s = base_s / max(1.0, float(wf_lvl) * float(2**micro_lvl) * speedup)
    return 1_000_000_000 if per_ship_s <= 0.0 else max(0, int((48.0 * 3600.0 + 1e-9) // per_ship_s))


def _resolve_unit_offer_cost(
    planet: PlanetState | None, ship_id: int, slug: str, fallback_name: str
) -> tuple[str, Resources]:
    offers = (planet.ship_offers or ()) if planet is not None else ()
    offer = next((o for o in offers if o.unit_id == ship_id), None)
    info = catalog.resolve_unit("ships", slug) or {}
    unit_cost = (
        offer.cost
        if (offer is not None and not offer.cost.is_zero())
        else _resources_from_dict(info.get("base_cost", {}))
    )
    return ((_safe_strategy_str(offer.name) if offer is not None else "") or fallback_name), unit_cost


def _hub_starbase_metal_reserve(
    state: GameState,
    cfg: StrategyConfig,
    hub: PlanetState,
    existing_plan: Sequence[PlannedAction],
    base_reserve: Resources,
    *,
    now_ts: float,
) -> int:
    if not starbase_program.program_unlock_active(state, cfg):
        return 0
    _sb_name, sb_cost = _resolve_unit_offer_cost(hub, 16, "imperial-starbase", "Imperial starbase")
    sb_metal = max(0, _safe_strategy_int(sb_cost.metal, 0))
    if sb_metal <= 0:
        return 0
    listed_metal = sum(
        (max(0, _safe_strategy_int(a.cost.metal, 0)) or sb_metal) * max(1, _safe_strategy_int(a.target_level, 1))
        for a in existing_plan
        if a.planet_id == hub.planet_id and a.kind == "BUILD_SHIP" and a.target_id == 16
    )
    min_wf = max(1, _safe_strategy_int(getattr(cfg, "starbase_min_weapons_factory_level", 13), 13))
    r15 = max(0, _safe_strategy_int((state.researches or {}).get("r15", 0), 0))
    if hub.building_level(WEAPONS_FACTORY) < min_wf or r15 < 2 or not cfg.allow_shipyard:
        return listed_metal
    docked, in_flight, queued = starbase_program.starbase_counts(state, now_ts=now_ts)
    total = max(docked + in_flight + queued, starbases_ordered_in_ledger(state, now_ts=now_ts))
    first_sq = max(0, _safe_strategy_int(getattr(cfg, "starbase_first_squadron", 3), 3))
    if total >= first_sq and not bool(getattr(cfg, "starbase_sink_enabled", True)):
        return listed_metal
    protected = 0
    if sb_cost.kryptonite > 0 and sb_cost.spice > 0:
        above_k = max(0, hub.resources.kryptonite - base_reserve.kryptonite)
        above_s = max(0, hub.resources.spice - base_reserve.spice)
        protected = min(above_k // sb_cost.kryptonite, above_s // sb_cost.spice)
    return max(listed_metal, protected * sb_metal)


def _pos_scaled_cost(cost: Resources, mult: int) -> Resources:
    return Resources(
        max(0, cost.pig_iron) * mult,
        max(0, cost.metal) * mult,
        max(0, cost.kryptonite) * mult,
        max(0, cost.spice) * mult,
    )


def hold_program_steps_for_p1_raid_cargo(
    state: GameState,
    actions: list[PlannedAction],
    raid_cargo_acts: Sequence[PlannedAction],
) -> None:
    """Hold lower-ranked P1 Research/Starbase steps on the same planet while P1 raid cargo awaits resources."""
    planets_by_id = {p.planet_id: p for p in (getattr(state, "planets", ()) or ())}
    for rc_act in raid_cargo_acts:
        if rc_act.priority != "P1" or rc_act.kind != "BUILD_SHIP" or rc_act.executable_now:
            continue
        if AI_RAID_CARGO_TAG not in _safe_strategy_str(rc_act.reason):
            continue
        planet = planets_by_id.get(rc_act.planet_id)
        qty = max(1, _safe_strategy_int(rc_act.target_level, 1))
        rc_total = _pos_scaled_cost(rc_act.cost, qty)
        for idx, act in enumerate(actions):
            if act.priority != "P1" or act.manual_queue_id is not None or not act.executable_now:
                continue
            if act.planet_id != rc_act.planet_id:
                continue
            rsn_s = _safe_strategy_str(act.reason)
            rsn_low = rsn_s.lower()
            is_prog_step = (
                act.kind == "RESEARCH"
                or rsn_s.startswith(("Starbase program:", "Starbase sink:"))
                or (
                    act.kind == "BUILD_SHIP"
                    and AI_RAID_CARGO_TAG not in rsn_s
                    and (catalog.safe_optional_int(act.target_id, None) == 16 or "starbase" in rsn_low)
                )
            )
            if not is_prog_step:
                continue
            mult = max(1, _safe_strategy_int(act.target_level, 1)) if act.kind == "BUILD_SHIP" else 1
            step_cost = _pos_scaled_cost(act.cost, mult)
            overlaps = any(
                getattr(rc_total, rk) > 0 and getattr(step_cost, rk) > 0
                for rk in ("pig_iron", "metal", "kryptonite", "spice")
            )
            if not overlaps or planet is None:
                continue
            combined = Resources(
                rc_total.pig_iron + step_cost.pig_iron,
                rc_total.metal + step_cost.metal,
                rc_total.kryptonite + step_cost.kryptonite,
                rc_total.spice + step_cost.spice,
            )
            if not planet.resources.can_afford(combined):
                actions[idx] = replace(
                    act,
                    executable_now=False,
                    reason=f"{act.reason} [Hold: saving resources for P1 Raid cargo target]",
                    action_href=None,
                )
