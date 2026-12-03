"""In-memory batch delta application and action deduction for fast Commander loops."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace

from backend.core.coercion import coerce_int
from backend.core.model import (
    FLEET_SLOTS_FILLED_KEY,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    count_in_flight_fleets_for_planet,
    count_parsed_in_flight_fleets_for_planet,
    game_state_from_dict,
)
from backend.core.raid_ships import parse_raid_fleet_note
from backend.core.standing_save_priority import extract_standing_save_queue_eta
from backend.parsing import parse_station_ships_spec
from backend.planner.heuristics._fleet_slot_limits import FLEET_SLOT_LIMITS_KEY, fleet_slot_limit
from backend.runtime.commander._types import GameStateCmdLike, PlannedActionCmdLike
from backend.runtime.commander.errors import safe_cmd_int, safe_cmd_opt_int, safe_cmd_str, safe_finite_float

ActionDedupKey = tuple[str, int, int | None, int | None, str]


def action_dedup_key(act: PlannedActionCmdLike) -> ActionDedupKey:
    """Return stable deduplication identity for a planned action within one tick."""
    return (
        act.kind,
        safe_cmd_int(act.planet_id, 0),
        safe_cmd_opt_int(act.target_id),
        safe_cmd_opt_int(act.target_level),
        safe_cmd_str(act.target_name),
    )


_RECOMPUTE_AFTER_EXEC_KINDS: frozenset[str] = frozenset(
    {
        "BUILD",
        "DEMOLISH_BUILDING",
        "BUILD_SHIP",
        "RESEARCH",
        "CANCEL_RESEARCH",
        "CLAIM_TUTORIAL",
        "SCAN_GALAXY",
        "EXPAND_SPY_MESSAGES",
        "ALIEN_WAVE_SETUP",
        "ALIEN_PROBE",
        "ALIEN_ATTACK",
        "MERCHANT_TRADE",
        "SPACE_PASS_CLAIM",
        "SPECIALIZATION_SPEND",
        "SYNTH_PLACE_NODES",
        "TELEPORTER_JUMP",
        "COLONIZE",
        "ABANDON_COLONY",
    }
)
_STATUS_RECOMPUTE_KEYS: tuple[str, ...] = (
    "building_upgrades",
    "transmitter_status",
    "alien_status",
    "merchant_status",
    "space_pass_status",
    "specialization",
)


def _merge_delta_planet(existing: PlanetState, raw_p: Mapping[str, object]) -> PlanetState:
    parsed_p = game_state_from_dict({"planets": [dict(raw_p)]}).planets[0]
    next_rates = (
        parsed_p.economy_rates if "economy_rates" in raw_p and parsed_p.economy_rates else existing.economy_rates
    )
    next_bld = parsed_p.buildings if "buildings" in raw_p else existing.buildings
    next_bo = parsed_p.building_offers if "building_offers" in raw_p else existing.building_offers
    next_so = parsed_p.ship_offers if "ship_offers" in raw_p else existing.ship_offers
    return replace(
        existing,
        resources=parsed_p.resources if "resources" in raw_p else existing.resources,
        ships=parsed_p.ships if "ships" in raw_p else existing.ships,
        economy_rates=next_rates,
        buildings=next_bld,
        building_offers=next_bo,
        ship_offers=next_so,
    )


def apply_compact_state_delta(state: GameStateCmdLike, delta: Mapping[str, object]) -> GameStateCmdLike:
    """Apply compact server `state_delta` onto Commander's in-memory `GameState`."""
    if not isinstance(state, GameState):
        return state
    partial = game_state_from_dict(
        {
            "active_queues": delta.get("active_queues") if "active_queues" in delta else (),
            "fleet_alerts": delta.get("fleet_alerts") if "fleet_alerts" in delta else (),
        }
    )
    next_queues = partial.active_queues if "active_queues" in delta else state.active_queues
    next_alerts = partial.fleet_alerts if "fleet_alerts" in delta else state.fleet_alerts
    next_pid = state.active_planet_id
    if (obs_pid := safe_cmd_int(delta.get("active_planet_id"), 0)) > 0:
        next_pid = obs_pid
    next_ts = state.timestamp
    if (obs_ts := safe_finite_float(delta.get("timestamp"))) is not None and obs_ts > 0.0:
        next_ts = obs_ts

    planet_deltas: dict[int, Mapping[str, object]] = {}
    if isinstance(raw_planets := delta.get("planets"), Sequence) and not isinstance(raw_planets, (str, bytes)):
        for item in raw_planets:
            if isinstance(item, Mapping) and (dpid := safe_cmd_int(item.get("planet_id"), 0)) > 0:
                planet_deltas[dpid] = item
    next_planets = tuple(
        _merge_delta_planet(p, planet_deltas[p.planet_id]) if p.planet_id in planet_deltas else p for p in state.planets
    )

    next_rs = dict(state.raid_stats or {})
    if isinstance(raw_filled := delta.get(FLEET_SLOTS_FILLED_KEY), Mapping):
        next_rs[FLEET_SLOTS_FILLED_KEY] = {str(k): max(0, coerce_int(v, 0)) for k, v in raw_filled.items()}
    if isinstance(raw_limits := delta.get(FLEET_SLOT_LIMITS_KEY), Mapping):
        next_rs[FLEET_SLOT_LIMITS_KEY] = {str(k): max(1, coerce_int(v, 1)) for k, v in raw_limits.items()}

    return replace(
        state,
        active_planet_id=next_pid,
        timestamp=next_ts,
        active_queues=next_queues,
        fleet_alerts=next_alerts,
        planets=next_planets,
        raid_stats=next_rs,
    )


_DISPATCH_FLEET_KINDS: frozenset[str] = frozenset(
    {"TRANSPORT", "STATION", "ATTACK", "RECYCLE", "COLONIZE", "EVENT_FLIGHT"}
)


def _alert_sigs(state: GameStateCmdLike) -> tuple[tuple[str, bool, str, str, str], ...]:
    return tuple(
        sorted(
            (
                (
                    str(a.mission or ""),
                    bool(a.hostile),
                    str(a.origin_coords or ""),
                    str(a.target_coords or ""),
                    str(a.summary or ""),
                )
                if isinstance(a, FleetAlert)
                else ("", bool(a.hostile), "", "", "")
            )
            for a in (state.fleet_alerts or ())
        )
    )


def _standing_save_landed_or_cleared(pre_state: GameStateCmdLike, post_state: GameStateCmdLike) -> bool:
    if not isinstance(pre_state, GameState) or not isinstance(post_state, GameState):
        return False
    pre_s16 = {int(p.planet_id): coerce_int((p.ships or {}).get("s16", 0), 0) for p in pre_state.planets}
    for p in post_state.planets:
        if coerce_int((p.ships or {}).get("s16", 0), 0) > pre_s16.get(int(p.planet_id), 0):
            return True
    pre_sv = any(
        extract_standing_save_queue_eta(j, state_ts=float(pre_state.timestamp or 0.0))[0]
        for j in (pre_state.active_queues or ())
    )
    if not pre_sv:
        return False
    post_sv = any(
        extract_standing_save_queue_eta(j, state_ts=float(post_state.timestamp or 0.0))[0]
        for j in (post_state.active_queues or ())
    )
    return not post_sv


def should_recompute_after_execution(
    ready: PlannedAction,
    pre_state: GameStateCmdLike,
    post_state: GameStateCmdLike,
    res_dict: Mapping[str, object],
) -> bool:
    """Return True only when build/shipyard/research/intel/alert/s16-arrival updates require a real `plan` RPC."""
    if ready.kind in _RECOMPUTE_AFTER_EXEC_KINDS:
        return True
    if _standing_save_landed_or_cleared(pre_state, post_state):
        return True
    pre_alerts = set(_alert_sigs(pre_state))
    post_alerts = set(_alert_sigs(post_state))
    if post_alerts - pre_alerts:
        return True
    if {s for s in post_alerts if s[1]} != {s for s in pre_alerts if s[1]}:
        return True
    return any(isinstance(res_dict.get(k), Mapping) for k in _STATUS_RECOMPUTE_KEYS)


def _action_required_ships(act: PlannedAction) -> dict[str, int]:
    if act.kind in ("SPY", "EVENT_FLIGHT"):
        return {"s10": max(1, safe_cmd_int(act.target_level, 1))}
    if act.kind == "RECYCLE":
        qty = safe_cmd_int(act.target_level, 0)
        return {"s11": qty} if qty > 0 else {"s11": 1}
    if act.kind == "ATTACK":
        return parse_raid_fleet_note(act.reason or "")
    if act.kind == "STATION":
        parsed = parse_station_ships_spec(act.target_name or "")
        return parsed if parsed else parse_station_ships_spec(act.reason or "")
    return {}


def _sync_local_fleet_and_throttle_state(
    pre_state: GameState,
    post_state: GameState,
    ready: PlannedAction,
    res_dict: Mapping[str, object],
) -> GameState:
    pid = safe_cmd_int(ready.planet_id, 0)
    if pid <= 0:
        return post_state
    post_p = next((p for p in post_state.planets if p.planet_id == pid), None)
    pre_p = next((p for p in pre_state.planets if p.planet_id == pid), None)
    if post_p is None:
        return post_state

    if ready.kind == "THROTTLE_BUILDING" and ready.target_id in (1, 2, 3, 4, 5, 6):
        pct = max(0, min(100, (safe_cmd_int(ready.target_level, 0) // 10) * 10))
        rkey = f"resource{int(ready.target_id)}"
        if post_p.economy_rates.get(rkey) != pct:
            rates = {**dict(post_p.economy_rates), rkey: pct}
            planets = tuple(replace(p, economy_rates=rates) if p.planet_id == pid else p for p in post_state.planets)
            return replace(post_state, planets=planets)
        return post_state

    if ready.kind not in _DISPATCH_FLEET_KINDS:
        return post_state

    pre_q = count_parsed_in_flight_fleets_for_planet(pre_state, pre_p) if pre_p is not None else 0
    post_q = count_parsed_in_flight_fleets_for_planet(post_state, post_p)
    if post_q > pre_q:
        return post_state
    if (
        "state_delta" not in res_dict
        and isinstance(res_dict.get("state"), Mapping)
        and pre_p is not None
        and post_p.ships == pre_p.ships
        and post_p.resources == pre_p.resources
        and post_state.raid_stats == pre_state.raid_stats
    ):
        return post_state

    req_ships = _action_required_ships(ready)
    new_ships = dict(post_p.ships)
    if req_ships and pre_p is not None and post_p.ships == pre_p.ships:
        for sk, qty in req_ships.items():
            if qty > 0 and sk in new_ships:
                new_ships[sk] = max(0, coerce_int(new_ships[sk], 0) - qty)
    new_res = post_p.resources
    if not ready.cost.is_zero() and pre_p is not None and post_p.resources == pre_p.resources:
        new_res = type(post_p.resources)(
            pig_iron=max(0, post_p.resources.pig_iron - ready.cost.pig_iron),
            metal=max(0, post_p.resources.metal - ready.cost.metal),
            kryptonite=max(0, post_p.resources.kryptonite - ready.cost.kryptonite),
            spice=max(0, post_p.resources.spice - ready.cost.spice),
        )
    planets = tuple(
        replace(p, ships=new_ships, resources=new_res) if p.planet_id == pid else p for p in post_state.planets
    )
    synth_job = QueueJob(
        category="fleet",
        name=f"{ready.kind.title()} → {ready.target_name or 'target'}",
        remaining_text="in transit",
        remaining_seconds=120.0,
        origin_coords=post_p.coords,
    )
    next_queues = tuple([*(post_state.active_queues or ()), synth_job])
    next_rs = dict(post_state.raid_stats or {})
    if isinstance(raw_f := next_rs.get(FLEET_SLOTS_FILLED_KEY), Mapping):
        prev_val = coerce_int(raw_f.get(str(pid)), post_q)
        max_s = fleet_slot_limit(post_state, post_p)
        next_rs[FLEET_SLOTS_FILLED_KEY] = {**{str(k): v for k, v in raw_f.items()}, str(pid): min(max_s, prev_val + 1)}
    return replace(post_state, planets=planets, active_queues=next_queues, raid_stats=next_rs)


def _is_action_still_payable(pre_state: GameState, state: GameState, act: PlannedAction) -> bool:
    if not act.executable_now:
        return False
    origin_p = next((p for p in state.planets if p.planet_id == act.planet_id), None)
    if origin_p is None:
        return True
    pre_p = next((p for p in pre_state.planets if p.planet_id == act.planet_id), None)
    if act.kind in _DISPATCH_FLEET_KINDS:
        now_slots = count_in_flight_fleets_for_planet(state, origin_p)
        pre_slots = count_in_flight_fleets_for_planet(pre_state, pre_p) if pre_p is not None else now_slots
        if now_slots > pre_slots and now_slots >= fleet_slot_limit(state, origin_p):
            return False
        for sk, need_cnt in _action_required_ships(act).items():
            now_cnt = coerce_int(origin_p.ships.get(sk, 0), 0)
            pre_cnt = coerce_int(pre_p.ships.get(sk, 0), 0) if pre_p is not None else now_cnt
            if now_cnt < pre_cnt and now_cnt < need_cnt:
                return False
    if not act.cost.is_zero() and pre_p is not None and origin_p.resources != pre_p.resources:
        res = origin_p.resources
        if (
            res.pig_iron < act.cost.pig_iron
            or res.metal < act.cost.metal
            or res.kryptonite < act.cost.kryptonite
            or res.spice < act.cost.spice
        ):
            return False
    return True


def deduct_and_prune_batch_state(
    pre_state: GameStateCmdLike,
    post_state: GameStateCmdLike,
    actions: Sequence[PlannedAction],
    ready: PlannedAction,
    res_dict: Mapping[str, object],
) -> tuple[GameStateCmdLike, list[PlannedAction]]:
    """Sync in-memory fleets/ships/rates after execution and hold depleted follow-up actions."""
    eff_state = (
        _sync_local_fleet_and_throttle_state(pre_state, post_state, ready, res_dict)
        if isinstance(pre_state, GameState) and isinstance(post_state, GameState)
        else post_state
    )
    done_key = action_dedup_key(ready)
    updated_actions: list[PlannedAction] = []
    for act in actions:
        if action_dedup_key(act) == done_key:
            continue
        if (
            ready.kind == "THROTTLE_BUILDING"
            and act.kind == "THROTTLE_BUILDING"
            and act.planet_id == ready.planet_id
            and act.target_id == ready.target_id
        ):
            continue
        if (
            isinstance(pre_state, GameState)
            and isinstance(eff_state, GameState)
            and act.executable_now
            and not _is_action_still_payable(pre_state, eff_state, act)
        ):
            updated_actions.append(
                replace(act, executable_now=False, reason=f"{act.reason} [Hold: batch local]".strip())
            )
        else:
            updated_actions.append(act)
    return eff_state, updated_actions


def home_check_changed(
    prev_state: GameStateCmdLike,
    refreshed: GameStateCmdLike,
    home_res: Mapping[str, object] | None = None,
) -> bool:
    """Return True when a mid-batch `home_check` revealed an alert or queue change needing replan."""
    if home_res is not None and bool(home_res.get("hostile_attack")):
        return True
    if any(bool(a.hostile) for a in (refreshed.fleet_alerts or ())):
        return True
    if _alert_sigs(refreshed) != _alert_sigs(prev_state):
        return True

    def _sigs(st: GameStateCmdLike) -> tuple[tuple[str, str, str], ...]:
        if not isinstance(st, GameState):
            return ()
        return tuple(
            (str(q.category), str(q.name), str(q.origin_coords or ""))
            for q in (st.active_queues or ())
            if str(q.remaining_text or "") != "in transit"
        )

    return _sigs(refreshed) != _sigs(prev_state)


__all__ = [
    "ActionDedupKey",
    "action_dedup_key",
    "apply_compact_state_delta",
    "deduct_and_prune_batch_state",
    "home_check_changed",
    "should_recompute_after_execution",
]
