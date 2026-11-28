"""Shared helpers for plan serialization, demolition safety, hybrid sorting, and P0 escape checks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict
import logging
import math
import time

from backend.core import catalog as game_data
from backend.core.action_priority import (
    extract_attack_rph,
    extract_yardstick_r_hi_floor,
    is_high_value_recycle,
    is_p1_promoted_recycle,
    is_rubble_event_week_active,
)
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import pick_escape_destination, plan_ready_escape_targets
from backend.core.model import GameState, PlanetState, PlannedAction, Resources, normalize_planet_type
from backend.core.raid_slots import is_large_raid
from backend.planner import ai as ai_mod
from backend.planner.heuristics import (
    AI_ALIEN_FLEET_TAG,
    AI_INFRA_CARGO_TAG,
    AI_RAID_CARGO_TAG,
    COLONY_ESCAPE_RESERVE_TAG,
    attach_action_etas,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._escape_fuel_runtime import plan_hostile_escape_preview
from backend.runtime.bridge._helpers import (
    BRIDGE_RUNTIME_ERRORS,
    safe_api_float,
    safe_api_int,
    sanitize_json_dict,
)

_LOGGER = logging.getLogger(__name__)
_PRIO_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


def _is_target_resource_action(act: PlannedAction) -> bool:
    if act.kind in ("BUILD", "WAIT_RESOURCES", "RESEARCH"):
        return True
    return act.kind == "BUILD_SHIP" and act.priority == "P1"


def _scaled_action_cost(act: PlannedAction) -> Resources:
    if act.kind == "BUILD_SHIP":
        qty = max(1, safe_api_int(act.target_level, 1))
        return Resources(
            act.cost.pig_iron * qty,
            act.cost.metal * qty,
            act.cost.kryptonite * qty,
            act.cost.spice * qty,
        )
    return act.cost


def extract_ai_resource_targets(
    ai_actions: Sequence[PlannedAction],
) -> tuple[Resources, dict[int, Resources]]:
    """Derive `(reserved_cost, priority_resource_need_by_planet)` from live AI-Planner steps."""
    reserved = Resources()
    first_waiting = next(
        (
            a
            for a in ai_actions
            if _is_target_resource_action(a) and not a.executable_now and not _scaled_action_cost(a).is_zero()
        ),
        None,
    )
    if first_waiting is None:
        first_waiting = next(
            (a for a in ai_actions if _is_target_resource_action(a) and not _scaled_action_cost(a).is_zero()),
            None,
        )
    if first_waiting is not None:
        reserved = _scaled_action_cost(first_waiting)

    needs_by_pid: dict[int, list[int]] = {}
    for act in ai_actions:
        if not _is_target_resource_action(act):
            continue
        if act.planet_id <= 0 or act.missing.is_zero():
            continue
        buf = needs_by_pid.setdefault(act.planet_id, [0, 0, 0, 0])
        buf[0] = max(buf[0], max(0, safe_api_int(act.missing.pig_iron, 0)))
        buf[1] = max(buf[1], max(0, safe_api_int(act.missing.metal, 0)))
        buf[2] = max(buf[2], max(0, safe_api_int(act.missing.kryptonite, 0)))
        buf[3] = max(buf[3], max(0, safe_api_int(act.missing.spice, 0)))
    prio_needs = {
        pid: Resources(vals[0], vals[1], vals[2], vals[3]) for pid, vals in needs_by_pid.items() if sum(vals) > 0
    }
    return reserved, prio_needs


def merge_priority_and_early_need(entry: Mapping[str, object], prev_need: object) -> dict[str, object]:
    """Combine a pre-existing `Resources` priority need with an early-transport dict entry."""
    clean_entry: dict[str, object] = dict(entry)
    if isinstance(prev_need, Resources):
        prev_vals = (
            ("pig_iron", prev_need.pig_iron),
            ("metal", prev_need.metal),
            ("kryptonite", prev_need.kryptonite),
            ("spice", prev_need.spice),
        )
        for rk, raw_v in prev_vals:
            cur_v = max(0, safe_api_int(clean_entry.get(rk), 0))
            clean_entry[rk] = max(cur_v, max(0, safe_api_int(raw_v, 0)))
    return clean_entry


def filter_demolish_actions(
    enriched_state: GameState,
    raw_ai_actions: Sequence[PlannedAction],
    active_plan_result: Mapping[str, object],
) -> list[PlannedAction]:
    """Keep DEMOLISH_BUILDING actions only when permitted and energy-safe."""
    summary_m = active_plan_result.get("summary")
    meta_m = active_plan_result.get("meta_parameters")
    plan_allows_demolition = bool(
        active_plan_result.get("allow_demolition", False)
        or (isinstance(summary_m, Mapping) and summary_m.get("allow_demolition", False))
        or (isinstance(meta_m, Mapping) and meta_m.get("allow_demolition", False))
    )
    if not plan_allows_demolition:
        return [a for a in raw_ai_actions if a.kind != "DEMOLISH_BUILDING"]
    planets_by_pid = {int(p.planet_id): p for p in enriched_state.planets}
    out: list[PlannedAction] = []
    for act in raw_ai_actions:
        if act.kind != "DEMOLISH_BUILDING":
            out.append(act)
            continue
        p_obj = planets_by_pid.get(safe_api_int(act.planet_id, 0))
        if (
            p_obj is not None
            and p_obj.fields_max > 0
            and p_obj.fields_used >= p_obj.fields_max
            and act.target_id is not None
            and check_demolish_energy_safety(enriched_state, p_obj, int(act.target_id))[0]
        ):
            out.append(act)
    return out


def collect_early_transport_needs(
    ctx: BridgeContext,
    enriched_state: GameState,
    active_plan_result: Mapping[str, object],
    ai_actions: Sequence[PlannedAction],
    cfg: StrategyConfig,
    reserved_cost: Resources,
    priority_resource_need: Mapping[int, Resources],
) -> tuple[Resources, dict[int, object]]:
    """Merge live AI priority needs with early transport targets and update cached bridge snapshot."""
    merged_needs: dict[int, object] = dict(priority_resource_need)
    raw_early = ai_mod.compute_early_transport_needs(enriched_state, active_plan_result, ai_actions, config=cfg)
    early_needs_map: dict[int, dict[str, object]] = {}
    if isinstance(raw_early, Mapping):
        for pid_k, entry in raw_early.items():
            if not isinstance(entry, Mapping):
                continue
            pid_int = safe_api_int(pid_k, 0)
            if pid_int <= 0:
                continue
            clean_entry = merge_priority_and_early_need(entry, merged_needs.get(pid_int))
            early_needs_map[pid_int] = clean_entry
            merged_needs[pid_int] = clean_entry
    ctx.last_early_transport_needs = {int(k): dict(v) for k, v in early_needs_map.items()}
    ctx.last_early_transport_needs_sig = id(enriched_state)
    if reserved_cost.is_zero() and early_needs_map:
        first_early = min(
            early_needs_map.values(),
            key=lambda item: safe_api_float(item.get("need_by_sec"), 0.0),
        )
        reserved_cost = Resources(
            pig_iron=max(0, safe_api_int(first_early.get("pig_iron"), 0)),
            metal=max(0, safe_api_int(first_early.get("metal"), 0)),
            kryptonite=max(0, safe_api_int(first_early.get("kryptonite"), 0)),
            spice=max(0, safe_api_int(first_early.get("spice"), 0)),
        )
    return reserved_cost, merged_needs


def extract_spare_pct(active_plan_result: Mapping[str, object], cfg: StrategyConfig) -> Mapping[str, float] | float:
    """Resolve spare resource reserve percentage override from an active AI plan result."""
    meta_p = active_plan_result.get("meta_parameters")
    raw_val = meta_p.get("resource_spare_percent") if isinstance(meta_p, Mapping) else None
    if isinstance(raw_val, Mapping):
        return {str(k): safe_api_float(v, float(cfg.ai_resource_spare_pct)) for k, v in raw_val.items()}
    if raw_val is not None:
        return safe_api_float(raw_val, float(cfg.ai_resource_spare_pct))
    return float(cfg.ai_resource_spare_pct)


def check_demolish_energy_safety(
    state: GameState | None,
    planet: PlanetState | None,
    bid: int,
) -> tuple[bool, str, int]:
    """Validate whether demolishing 1 level of `bid` on `planet` preserves non-negative net energy."""
    binfo = game_data.BUILDING_BY_ID.get(bid)
    bname = str(binfo.get("name") or f"Building b{bid}") if isinstance(binfo, Mapping) else f"Building b{bid}"
    if planet is None:
        return True, f"Demolish {bname} (no live planet snapshot for energy check)", 1
    cur_lvl = planet.building_level(bid)
    if cur_lvl < 1:
        return False, f"{bname} is already at Level 0 on {planet.coords}", 0
    ptype_norm = normalize_planet_type(planet)
    if ptype_norm in ("asteroid", "raid"):
        return False, f"Building demolition unavailable on {ptype_norm}", cur_lvl
    raw_loss = max(0, game_data.building_energy_delta(bid, cur_lvl))
    if raw_loss > 0:
        res_map: Mapping[str, int] = state.researches if state is not None else {}
        r2 = max(0, min(200, safe_api_int(res_map.get("r2", 0), 0)))
        safe_loss = int(math.ceil(raw_loss * (1.0 + 0.01 * r2)))
        throttled_res = 0
        econ_map = planet.economy_rates
        for mbid, rkey in ((1, "resource1"), (2, "resource2"), (3, "resource3"), (4, "resource4")):
            mlvl = planet.building_level(mbid)
            if mlvl <= 0:
                continue
            mpct = max(0, min(100, safe_api_int(econ_map.get(rkey, 100), 100)))
            if mpct < 100:
                full_e = game_data.mine_energy_needed(mbid, mlvl)
                throttled_res += max(0, int(math.ceil(full_e * (100 - mpct) / 100.0)))
        if safe_api_int(planet.energy.net, 0) - throttled_res - safe_loss < 0:
            return (
                False,
                f"Insufficient spare energy to demolish {bname} safely (upgrade Fusion plant first)",
                cur_lvl,
            )
    return True, f"Demolish {bname} L{cur_lvl} -> L{cur_lvl - 1} to reclaim 1 field", cur_lvl


def serialize_planned_action(
    ctx: BridgeContext,
    action: PlannedAction,
    state: GameState | None = None,
) -> dict[str, object]:
    """Attach ETA fields, resolve display `planet_name`, and sanitize a `PlannedAction` for JSON."""
    enriched = attach_action_etas(state, [action])[0] if state is not None else action
    raw: dict[str, object] = asdict(enriched)
    for key in ("wait_hours", "wait_seconds", "duration_seconds", "total_hours", "total_seconds"):
        val = raw.get(key)
        if isinstance(val, float) and not math.isfinite(val):
            raw[key] = None if key.startswith(("wait_", "total_")) else 0.0
    pid = safe_api_int(raw.get("planet_id"), 0)
    p_name = ctx.custom_planet_names.get(str(pid), "") if pid > 0 else ""
    if not p_name:
        ref_st = state if state is not None else ctx.last_state
        if ref_st is not None:
            nc_act = normalize_coords(str(raw.get("planet_coords") or ""))
            for p_it in ref_st.planets:
                if (pid > 0 and int(p_it.planet_id) == pid) or (nc_act and normalize_coords(p_it.coords) == nc_act):
                    p_name = ctx.custom_planet_names.get(str(p_it.planet_id)) or str(p_it.name or "")
                    break
    if p_name:
        raw["planet_name"] = p_name
    return sanitize_json_dict(raw)


def hybrid_action_subrank(act: PlannedAction, *, recycle_floor_rph: float | None = None) -> tuple[int, int]:
    """Return intra-priority ordering tuple for hybrid AI-Planner + fleet/throttle plans."""
    if act.priority == "P0":
        return (0 if act.kind == "ALERT_HOSTILE" else (1 if act.kind == "ESCAPE_FLIGHT" else 2), 0)
    if act.priority == "P1":
        if act.kind == "ESCAPE_FLIGHT":
            return (0, -1)
        if act.kind == "THROTTLE_BUILDING":
            rsn_l = str(act.reason or "").lower()
            if "negative energy" in rsn_l or "metal storage full" in rsn_l or "metal overflow cleared" in rsn_l:
                return (0, 0)
            return (1, 0)
        if act.kind == "ABANDON_COLONY":
            return (0, 1)
        if act.kind == "SPECIALIZATION_SPEND":
            return (0, 1)
        rsn_str = str(act.reason or "")
        if act.kind == "BUILD_SHIP" and AI_RAID_CARGO_TAG in rsn_str:
            return (0, 2)
        if act.kind == "RESEARCH" and rsn_str.startswith(("Research program:", "Urplasma-extraction:")):
            return (0, 3)
        if rsn_str.startswith(("Starbase program:", "Starbase capacity:")):
            return (0, 4) if act.executable_now else (1, 2)
        if act.kind in ("BUILD", "DEMOLISH_BUILDING", "RESEARCH", "BUILD_SHIP"):
            return (0, 5)
        if act.kind == "ALIEN_ATTACK":
            return (0, 6)
        if act.kind == "MERCHANT_TRADE":
            return (0, 7)
        if act.kind == "TRANSPORT":
            return (0, 8)
        if act.kind == "SPY":
            return (0, 9)
        if act.kind == "WAIT_RESOURCES":
            return (1, 1)
        return (2, 0)
    if act.priority == "P2":
        if act.kind == "MERCHANT_TRADE":
            return (-1, 0)
        if act.kind in ("BUILD", "RESEARCH", "WAIT_RESOURCES"):
            return (0, 0)
        if act.kind == "THROTTLE_BUILDING":
            return (0, 5)
        if act.kind == "BUILD_SHIP" and (
            AI_INFRA_CARGO_TAG in str(act.reason or "")
            or AI_RAID_CARGO_TAG in str(act.reason or "")
            or COLONY_ESCAPE_RESERVE_TAG in str(act.reason or "")
        ):
            return (0, 6)
        if act.kind == "BUILD_SHIP" and AI_ALIEN_FLEET_TAG in str(act.reason or ""):
            return (0, 7)
        if act.kind == "SPACE_PASS_CLAIM":
            return (0, 8)
        if is_high_value_recycle(act, rph_floor=recycle_floor_rph):
            return (1, -max(1, round(extract_attack_rph(act))))
        if act.kind == "SPY":
            return (1, 0)
        if act.kind == "ATTACK" and is_large_raid(act):
            return (1, 5)
        if act.kind == "COLONIZE":
            return (1, 8)
        if act.kind == "ALIEN_PROBE":
            return (1, 10)
        if act.kind == "TRANSPORT":
            return (2, 0)
        if act.kind == "STATION":
            return (3, 0)
        if act.kind in ("ATTACK", "RECYCLE"):
            return (4, 0)
        if act.kind == "BUILD_SHIP" and str(act.reason or "").startswith(("Starbase program:", "Starbase sink:")):
            return (5, 1)
        return (5, 0)
    return (0, 0)


def _hybrid_sort_key(
    act: PlannedAction, floors: Mapping[int, float | None], *, ev_on: bool
) -> tuple[int, int, tuple[int, int], int]:
    fl = floors.get(act.planet_id) if act.kind == "RECYCLE" else None
    promo = ev_on and is_p1_promoted_recycle(act, recycle_floor_rph=fl, event_active=True)
    prio = 1 if promo else _PRIO_RANK.get(act.priority, 9)
    ready = -1 if act.kind == "ALERT_HOSTILE" else (0 if act.executable_now else 1)
    sub = (0, 8) if promo else hybrid_action_subrank(act, recycle_floor_rph=fl)
    rph = -round(extract_attack_rph(act)) * 2 + (0 if act.kind == "TRANSPORT" else 1)
    tie = rph if (promo or (ev_on and act.priority == "P1" and act.kind == "TRANSPORT")) else 0
    return (prio, ready, sub, tie)


def dedupe_and_sort_hybrid_actions(state: GameState, combined: list[PlannedAction]) -> list[PlannedAction]:
    """Sort combined hybrid AI/fleet/throttle actions, deduplicate, and attach ETAs."""
    rs = state.raid_stats
    ev_on = is_rubble_event_week_active(rs)
    floors = {a.planet_id: extract_yardstick_r_hi_floor(rs, a.planet_id) for a in combined if a.kind == "RECYCLE"}
    combined.sort(key=lambda a: _hybrid_sort_key(a, floors, ev_on=ev_on))
    deduped: list[PlannedAction] = []
    seen: set[tuple[str, int, int | None, str]] = set()
    for act in combined:
        key = (act.kind, act.planet_id, act.target_id, act.target_name)
        if key not in seen:
            seen.add(key)
            deduped.append(act)
    return list(attach_action_etas(state, deduped))


def has_urgent_p0_escape_flight(ctx: BridgeContext) -> tuple[bool, str]:
    """Return `(True, reason)` if an urgent P0 escape flight should preempt background galaxy sweeps."""
    if not ctx.strategy_config.allow_fleetsave:
        return False, ""
    if (st := ctx.last_state) is not None:
        now_t = time.time()
        targets, _ = plan_ready_escape_targets(st, now_ts=now_t, first_seen_map=ctx.hostile_watch_first_rem)
        for planet, _alert, launch_now in targets:
            if not launch_now:
                continue
            dest_c = pick_escape_destination(st, planet, prefer_hub=False)
            esc = plan_hostile_escape_preview(st, planet, ctx.strategy_config, now_ts=now_t, dest_coords=dest_c)
            if esc.feasible:
                return True, f"Preempted galaxy scan for P0 hostile Escape Flight on [{planet.coords}]."
    if ctx.db is not None:
        try:
            pending = ctx.db.get_manual_queue(status="pending", limit=50)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to inspect manual queue for P0 escape flight", exc_info=True)
            pending = []
        for item in pending:
            if (
                isinstance(item, Mapping)
                and str(item.get("priority") or "").strip().upper() == "P0"
                and str(item.get("kind") or "").strip().upper() == "ESCAPE_FLIGHT"
            ):
                return True, "Preempted galaxy scan for pinned P0 Escape Flight."
    return False, ""
