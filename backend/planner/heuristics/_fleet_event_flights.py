"""Planner for Christmas Gift / Treasure Hunt Event Planet (`EVENT_FLIGHT`) missions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.combat.flight import estimate_fleet_flight_seconds, format_flight_duration
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text
from backend.core.hostile_alerts import escape_hold_target_label
from backend.core.model import (
    GameState,
    PlanetState,
    classify_queue_mission,
    is_in_flight_fleet_job,
    normalize_planet_type,
)
from backend.core.standing_save_slots import append_standing_save_relaunch_hold
from backend.core.treasure_chests_rules import resolve_treasure_chests_event_state
from backend.parsing import parse_station_ships_spec
from backend.planner.heuristics._common import _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._fleet_context import _EventPlanetEntry, _FleetContext
from backend.planner.heuristics._fleet_slots import _SlotReservations
from backend.planner.heuristics._types import PlannedAction

_EVENT_QUEUE_TOKENS: tuple[str, ...] = ("event", "santa", "treasure", "geschenk", "weihnacht", "schatztruhe")
_RETURN_QUEUE_TOKENS: tuple[str, ...] = ("return", "rück", "rueck", "↩")
_STALE_EVENT_AGE_SECONDS: float = 3.0 * 3600.0
_STICKY_ORIGIN_MAX_RT_RATIO: float = 2.0


def _parse_gsp(norm_coords: str) -> tuple[int, int, int]:
    parts = norm_coords.split(":")
    if len(parts) == 3 and all(p.isascii() and p.isdigit() for p in parts):
        return int(parts[0]), int(parts[1]), int(parts[2])
    return (99, 999, 99)


def _cluster_and_sort_event_entries(
    state: GameState,
    origins: Sequence[PlanetState],
    ctx: _FleetContext,
    entries: Sequence[_EventPlanetEntry],
    in_flight: set[str],
) -> list[tuple[int, int, int, _EventPlanetEntry, list[tuple[float, PlanetState]]]]:
    """Order active event planets by `(stale_bucket, sys_min_rt, galaxy, system, position)`."""
    raw_scored: list[tuple[int, int, int, int, float, _EventPlanetEntry, list[tuple[float, PlanetState]]]] = []
    sys_min_rt: dict[tuple[int, int, int], float] = {}
    for entry in entries:
        if entry.norm_coords in in_flight or entry.cooldown_until_ts > ctx.ref_now:
            continue
        by_origin = [
            (
                estimate_fleet_flight_seconds(
                    p.coords, entry.norm_coords, {"s10": 1}, researches=state.researches, round_trip=True
                ),
                p,
            )
            for p in origins
        ]
        by_origin.sort(key=lambda item: (item[0], item[1].planet_id))
        gal, sys_n, pos = _parse_gsp(entry.norm_coords)
        stale_bucket = (
            1 if (entry.last_seen_ts > 0.0 and (ctx.ref_now - entry.last_seen_ts) > _STALE_EVENT_AGE_SECONDS) else 0
        )
        min_rt = by_origin[0][0]
        skey = (stale_bucket, gal, sys_n)
        if skey not in sys_min_rt or min_rt < sys_min_rt[skey]:
            sys_min_rt[skey] = min_rt
        raw_scored.append((stale_bucket, gal, sys_n, pos, min_rt, entry, by_origin))
    raw_scored.sort(key=lambda it: (it[0], sys_min_rt[(it[0], it[1], it[2])], it[1], it[2], it[3]))
    return [(gal, sys_n, pos, entry, by_origin) for _sb, gal, sys_n, pos, _rt, entry, by_origin in raw_scored]


def _pick_sticky_origin(
    by_origin: Sequence[tuple[float, PlanetState]],
    soft_s10: dict[int, int],
    soft_free: dict[int, int],
    preferred_pid: int | None,
) -> tuple[float, PlanetState] | None:
    best = next(
        (
            (rt_s, p)
            for rt_s, p in by_origin
            if soft_s10.get(p.planet_id, 0) >= 1 and soft_free.get(p.planet_id, 0) >= 1
        ),
        None,
    )
    if best is None or preferred_pid is None:
        return best
    sticky = next(
        (
            (rt_s, p)
            for rt_s, p in by_origin
            if p.planet_id == preferred_pid and soft_s10.get(p.planet_id, 0) >= 1 and soft_free.get(p.planet_id, 0) >= 1
        ),
        None,
    )
    if sticky is not None and sticky[0] <= best[0] * _STICKY_ORIGIN_MAX_RT_RATIO:
        return sticky
    return best


def extract_in_flight_event_flight_coords(state: GameState) -> set[str]:
    """Return normalized coordinates of event planets with an active event/Santa or outbound s10-only flight."""
    out: set[str] = set()
    for q in state.active_queues:
        if not is_in_flight_fleet_job(q):
            continue
        blob = f"{q.name or ''} {q.detail or ''}"
        target_c = extract_coords_from_text(str(q.detail or "")) or extract_coords_from_text(str(q.name or ""))
        if not target_c:
            continue
        low = blob.lower()
        if any(tok in low for tok in _EVENT_QUEUE_TOKENS):
            out.add(target_c)
            continue
        is_returning = any(tok in low for tok in _RETURN_QUEUE_TOKENS)
        if is_returning:
            continue
        ships = parse_station_ships_spec(blob)
        if ships and set(ships.keys()) == {"s10"}:
            out.add(target_c)
            continue
        if classify_queue_mission(q) == "SPY":
            out.add(target_c)
    return out


def _eligible_event_origins(state: GameState, cfg: StrategyConfig, ctx: _FleetContext) -> list[PlanetState]:
    allow_starbases = bool(getattr(cfg, "starbases_fly_missions", False))
    origins: list[PlanetState] = []
    for p in state.planets:
        if p.planet_id in ctx.hostile_locked_pids:
            continue
        ptype = normalize_planet_type(p.planet_type)
        if ptype == "asteroid" and not allow_starbases:
            continue
        if _safe_strategy_int(p.ships.get("s10", 0), 0) >= 1:
            origins.append(p)
    return origins


def _build_slot_hold_suffix(ctx: _FleetContext, p_obj: PlanetState, used_slots: int, *, spy_res: int = 0) -> str:
    phys_max = ctx.physical_max_slots_for(p_obj)
    max_c = ctx.max_slots_for(p_obj)
    save_r = ctx.save_res_for(p_obj)
    eff_used = min(used_slots, max(ctx.used_slots_for(p_obj), max_c))
    if eff_used >= max_c:
        if max_c < phys_max and eff_used < phys_max:
            lbl = escape_hold_target_label(p_obj, state=ctx.state, physical_slots=phys_max)
            return f" [Hold: Fleet slot reserved for {lbl} ({eff_used}/{phys_max} in flight, 1 reserved)]"
        return f" [Hold: Fleet slots full ({eff_used}/{phys_max} in flight)]"
    if save_r > 0 and eff_used >= max_c - save_r:
        return append_standing_save_relaunch_hold("", eff_used, max_c, save_r)
    if spy_res > 0 and eff_used >= max_c - save_r - spy_res:
        return f" [Hold: Fleet slot reserved for Spy probes ({eff_used}/{max_c} in flight, {spy_res} reserved)]"
    return ""


def is_event_flight_p1(state: GameState, cfg: StrategyConfig, *, now_ts: float) -> bool:
    """Return True when `EVENT_FLIGHT` runs at P1 (`full_events_mode` or Treasure Chests space-pass active)."""
    if bool(getattr(cfg, "full_events_mode", False)):
        return True
    return bool(resolve_treasure_chests_event_state(state, cfg, now_ts=now_ts).get("needs_space_pass_chests", False))


def _init_event_slot_pools(
    origins: Sequence[PlanetState],
    ctx: _FleetContext,
    slots: _SlotReservations,
    *,
    is_p1: bool,
    extra_map: Mapping[int, int],
    spy_exec_map: Mapping[int, int],
) -> tuple[dict[int, int], dict[int, int], dict[int, int], dict[int, int]]:
    soft_s10: dict[int, int] = {p.planet_id: max(0, _safe_strategy_int(p.ships.get("s10", 0), 0)) for p in origins}
    spy_res_by_pid: dict[int, int] = {p.planet_id: (0 if is_p1 else slots.spy_res_for(ctx, p)) for p in origins}
    soft_used: dict[int, int] = {}
    soft_free: dict[int, int] = {}
    for p in origins:
        pid_o = p.planet_id
        non_spy_used = max(0, int(extra_map.get(pid_o, 0)))
        spy_used = 0 if is_p1 else max(max(0, int(spy_exec_map.get(pid_o, 0))), spy_res_by_pid[pid_o])
        used_no_spy = ctx.used_slots_for(p) + non_spy_used
        soft_used[pid_o] = used_no_spy
        soft_free[pid_o] = max(0, ctx.max_slots_for(p) - ctx.save_res_for(p) - used_no_spy - spy_used)
    return soft_s10, spy_res_by_pid, soft_used, soft_free


def _build_event_action(
    priority: str, origin: PlanetState, norm_coords: str, reason: str, *, executable_now: bool
) -> PlannedAction:
    return PlannedAction(
        priority=priority,
        kind="EVENT_FLIGHT",
        planet_id=origin.planet_id,
        planet_coords=_safe_strategy_str(origin.coords),
        target_id=10,
        target_level=1,
        target_name=f"{norm_coords} (Event Planet)",
        reason=reason,
        executable_now=executable_now,
    )


def plan_event_planet_flights(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    entries: Sequence[_EventPlanetEntry],
    slots: _SlotReservations,
    *,
    extra_used_slots: Mapping[int, int] | None = None,
    committed_spy_slots: Mapping[int, int] | None = None,
) -> tuple[list[PlannedAction], dict[int, int]]:
    """Plan `EVENT_FLIGHT` missions (1x `s10` Spy probe) to active event planets, tracking soft slots and `s10`."""
    if not entries:
        return [], {}
    in_flight = extract_in_flight_event_flight_coords(state)
    origins = _eligible_event_origins(state, cfg, ctx)
    if not origins:
        return [], {}

    allow_dispatch = bool(cfg.allow_galaxy_scan or cfg.allow_raids)
    full_ev = bool(getattr(cfg, "full_events_mode", False))
    tc_state = resolve_treasure_chests_event_state(state, cfg, now_ts=ctx.ref_now)
    needs_tc = bool(tc_state.get("needs_space_pass_chests", False))
    is_p1 = full_ev or needs_tc
    priority = "P1" if is_p1 else "P2"
    spy_exec_map = committed_spy_slots or {}
    soft_s10, spy_res_by_pid, soft_used, soft_free = _init_event_slot_pools(
        origins,
        ctx,
        slots,
        is_p1=is_p1,
        extra_map=extra_used_slots or {},
        spy_exec_map=spy_exec_map,
    )
    tc_done = _safe_strategy_int(tc_state.get("space_pass_done"), 0)
    tc_goal = _safe_strategy_int(tc_state.get("goal"), 400)
    tc_suffix = f" [Treasure Chests {tc_done}/{tc_goal}]" if needs_tc else ""

    clustered = _cluster_and_sort_event_entries(state, origins, ctx, entries, in_flight)
    planned: list[PlannedAction] = []
    reserved_by_pid: dict[int, int] = {}
    last_origin_by_sys: dict[tuple[int, int], int] = {}
    for gal, sys_n, _pos, entry, by_origin in clustered:
        chosen_exec = _pick_sticky_origin(by_origin, soft_s10, soft_free, last_origin_by_sys.get((gal, sys_n)))
        if chosen_exec is not None and allow_dispatch:
            rt_s, origin = chosen_exec
            pid = origin.planet_id
            soft_s10[pid] -= 1
            soft_free[pid] -= 1
            soft_used[pid] += 1
            reserved_by_pid[pid] = reserved_by_pid.get(pid, 0) + 1
            last_origin_by_sys[(gal, sys_n)] = pid
            rt_txt = format_flight_duration(rt_s)
            base_reason = (
                f"Santa/Event flight: Send 1x Spy probe (s10) to event planet {entry.norm_coords}"
                f" ({rt_txt} RT){tc_suffix}"
            )
            planned.append(_build_event_action(priority, origin, entry.norm_coords, base_reason, executable_now=True))
            continue

        rt_s, origin = chosen_exec if chosen_exec is not None else by_origin[0]
        pid = origin.planet_id
        rt_txt = format_flight_duration(rt_s)
        rsn = (
            f"Santa/Event flight: Send 1x Spy probe (s10) to event planet {entry.norm_coords} ({rt_txt} RT){tc_suffix}"
        )
        if not allow_dispatch:
            rsn += " [Hold: allow_galaxy_scan/allow_raids disabled in Config]"
        elif soft_s10.get(pid, 0) < 1:
            rsn += " [Hold: No Spy probes (s10) available]"
        else:
            rsn += _build_slot_hold_suffix(
                ctx,
                origin,
                soft_used.get(pid, ctx.used_slots_for(origin)),
                spy_res=max(max(0, int(spy_exec_map.get(pid, 0))), spy_res_by_pid.get(pid, 0)) if not is_p1 else 0,
            )
        planned.append(_build_event_action(priority, origin, entry.norm_coords, rsn, executable_now=False))
    return planned, reserved_by_pid


__all__ = ["extract_in_flight_event_flight_coords", "is_event_flight_p1", "plan_event_planet_flights"]
