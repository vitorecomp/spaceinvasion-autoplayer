"""Per-planet hierarchical fleet-slot reservation and hold enforcement helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from backend.core.colony_escape_reserve import (
    compute_reserves_for_planets,
    station_has_unreserved_hull,
)
from backend.core.config import StrategyConfig
from backend.core.event_rules import resolve_rubblefields_event_state
from backend.core.hostile_alerts import effective_non_escape_slots, escape_hold_target_label
from backend.core.hub_drain import (
    compute_hub_surplus_slot_reserves,
    is_hub_surplus_recycler_station,
)
from backend.core.model import (
    GameState,
    PlanetState,
    PlannedAction,
    count_in_flight_fleets_for_planet,
    count_in_flight_spy_fleets_for_planet,
)
from backend.core.raid_slots import keep_slots_for_large_raids
from backend.core.standing_save import allow_escape_last_slot, is_standing_save_action
from backend.core.standing_save_slots import (
    apply_spy_slot_hold,
    compute_standing_save_relaunch_reserves,
    hold_single_action,
    resolve_non_save_hold_reason,
    resolve_standing_save_bridge_now_ts,
    spy_flight_allowed,
)
from backend.core.transport_hulls import RECYCLER_TRANSPORT_RESERVE, transport_hulls_available
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._fleet_launch_telemetry import apply_yardstick_low_cap_hold
from backend.runtime.bridge._helpers import safe_api_int
from backend.runtime.bridge._hostile_slot_events import note_p0_escape_slot_hold_if_blocked

_FLEET_HOLD_KINDS: frozenset[str] = frozenset(
    {"SPY", "EVENT_FLIGHT", "TRANSPORT", "COLONIZE", "STATION", "ATTACK", "RECYCLE", "ALIEN_ATTACK"}
)


def _compute_tier_reservations(
    ctx: BridgeContext,
    actions: list[PlannedAction],
    planets_by_id: Mapping[int, PlanetState],
    default_p: PlanetState,
    eff_cfg: StrategyConfig,
    spy_res_by_pid: Mapping[int, int],
    save_res_by_pid: Mapping[int, int] | None = None,
    *,
    usable_slots_fn: Callable[[BridgeContext, PlanetState | None], int],
    state: GameState | None = None,
) -> tuple[dict[int, int], dict[int, int], dict[int, int]]:
    reserve_plan = compute_reserves_for_planets(
        state, {p.planet_id: p for p in (*planets_by_id.values(), default_p)}.values(), eff_cfg
    )
    tr_cnt: dict[int, int] = {}
    col_cnt: dict[int, int] = {}
    st_cnt: dict[int, int] = {}
    rubble_ev = bool(resolve_rubblefields_event_state(state, eff_cfg).get("event_active"))
    cfg_rec = max(0, safe_api_int(eff_cfg.recycler_transport_reserve, RECYCLER_TRANSPORT_RESERVE))
    for act in actions:
        if act.priority == "P3":
            continue
        p_o = planets_by_id.get(act.planet_id, default_p)
        rsn_s = str(act.reason or "")
        resv_s3 = reserve_plan.reserved_docked_on(p_o.planet_id)
        if act.kind == "TRANSPORT" and eff_cfg.allow_transport:
            eff_resv = 0 if rsn_s.startswith("Hub convoy:") else resv_s3
            eff_rec = 0 if (rubble_ev and "s11" in rsn_s.lower()) else cfg_rec
            if transport_hulls_available(p_o.ships, reserved_s3=eff_resv, recycler_reserve=eff_rec):
                tr_cnt[p_o.planet_id] = tr_cnt.get(p_o.planet_id, 0) + 1
        elif act.kind == "COLONIZE" and eff_cfg.allow_colonize:
            if safe_api_int(p_o.ships.get("s8", 0), 0) > 0:
                col_cnt[p_o.planet_id] = col_cnt.get(p_o.planet_id, 0) + 1
        elif act.kind == "STATION" and eff_cfg.allow_transport and not is_hub_surplus_recycler_station(act):
            if station_has_unreserved_hull(p_o.ships, rsn_s, resv_s3):
                st_cnt[p_o.planet_id] = st_cnt.get(p_o.planet_id, 0) + 1

    save_map = save_res_by_pid or {}
    hub_res = compute_hub_surplus_slot_reserves(
        actions,
        planets_by_id,
        default_p,
        allow_transport=eff_cfg.allow_transport,
        spy_res_by_pid=spy_res_by_pid,
        save_res_by_pid=save_map,
        usable_slots_for=lambda pl: usable_slots_fn(ctx, pl),
    )
    avail = {
        pid: max(
            0,
            usable_slots_fn(ctx, planets_by_id.get(pid, default_p))
            - save_map.get(pid, 0)
            - spy_res_by_pid.get(pid, 0)
            - hub_res.get(pid, 0),
        )
        for pid in {*tr_cnt, *col_cnt, *st_cnt}
    }
    tr_res = {pid_t: min(n_t, avail[pid_t]) for pid_t, n_t in tr_cnt.items()}
    col_res = {
        pid_c: min(
            n_c,
            max(0, safe_api_int(planets_by_id.get(pid_c, default_p).ships.get("s8", 0), 0)),
            max(0, avail[pid_c] - tr_res.get(pid_c, 0)),
        )
        for pid_c, n_c in col_cnt.items()
    }
    st_res = {
        pid_st: min(n_st, max(0, avail[pid_st] - tr_res.get(pid_st, 0) - col_res.get(pid_st, 0)))
        for pid_st, n_st in st_cnt.items()
    }
    return tr_res, col_res, st_res


def _compute_spy_and_save_reservations(
    ctx: BridgeContext,
    state: GameState,
    actions: list[PlannedAction],
    *,
    eff_cfg: StrategyConfig,
    spy_used_by_pid: Mapping[int, int],
    usable_slots_fn: Callable[[BridgeContext, PlanetState | None], int],
    phys_slots_fn: Callable[[BridgeContext, PlanetState | None], int],
    col_esc_res: int,
) -> tuple[dict[int, int], dict[int, int]]:
    save_res_by_pid = (
        compute_standing_save_relaunch_reserves(
            state,
            eff_cfg,
            now_ts=resolve_standing_save_bridge_now_ts(state),
            phys_slots_fn=lambda p: phys_slots_fn(ctx, p),
            colony_reserved=col_esc_res,
        )
        if eff_cfg.allow_fleetsave
        else {}
    )
    if eff_cfg.allow_fleetsave:
        for act in actions:
            if is_standing_save_action(act) and act.executable_now:
                save_res_by_pid[act.planet_id] = 1
    res_spy_cfg = max(0, safe_api_int(eff_cfg.reserved_spy_slots, 1))
    spy_only_res = bool(eff_cfg.spy_reserved_slots_only)
    spy_pids = {a.planet_id for a in actions if a.kind == "SPY" and spy_flight_allowed(a, eff_cfg)}
    spy_res_by_pid: dict[int, int] = {}
    for p_o in state.planets:
        has_dem = res_spy_cfg > 0 and safe_api_int(p_o.ships.get("s10", 0), 0) > 0 and p_o.planet_id in spy_pids
        avail_after_save = max(0, usable_slots_fn(ctx, p_o) - save_res_by_pid.get(p_o.planet_id, 0) - 1)
        base_res = min(res_spy_cfg, avail_after_save) if has_dem else 0
        spy_res_by_pid[p_o.planet_id] = (
            max(0, base_res - spy_used_by_pid[p_o.planet_id]) if (has_dem and spy_only_res) else base_res
        )
    return spy_res_by_pid, save_res_by_pid


def _apply_action_slot_hold(
    act: PlannedAction,
    *,
    state: GameState,
    p_obj: PlanetState,
    phys_max_slots: int,
    is_standing_save: bool,
    eff_cfg: StrategyConfig,
    used_slots: int,
    spy_used_by_pid: Mapping[int, int],
    spy_dispatched_by_pid: dict[int, int],
    tier_maps: tuple[Mapping[int, int], Mapping[int, int], Mapping[int, int], Mapping[int, int], Mapping[int, int]],
    hub_sur_res: int = 0,
) -> tuple[PlannedAction, bool]:
    col_esc_res = max(0, safe_api_int(eff_cfg.colony_escape_reserved_slots, 1))
    max_slots = (
        phys_max_slots
        if (is_standing_save and allow_escape_last_slot(state, p_obj, act))
        else effective_non_escape_slots(phys_max_slots, p_obj, state=state, colony_reserved=col_esc_res)
    )
    hold_lbl = escape_hold_target_label(p_obj, state=state, physical_slots=phys_max_slots)
    pid = p_obj.planet_id
    spy_m, save_m, tr_m, col_m, st_m = tier_maps
    save_res = save_m.get(pid, 0)
    if act.kind == "SPY":
        upd, did, inc_spy = apply_spy_slot_hold(
            act,
            used_slots=used_slots,
            max_slots=max_slots,
            phys_max_slots=phys_max_slots,
            hold_target_label=hold_lbl,
            save_res=save_res,
            spy_only_res=bool(eff_cfg.spy_reserved_slots_only),
            res_spy_cfg=max(0, safe_api_int(eff_cfg.reserved_spy_slots, 1)),
            spy_used_here=spy_used_by_pid.get(pid, 0) + spy_dispatched_by_pid.get(pid, 0),
            full_events_mode=bool(eff_cfg.full_events_mode),
            state=state,
            config=eff_cfg,
        )
        if inc_spy:
            spy_dispatched_by_pid[pid] = spy_dispatched_by_pid.get(pid, 0) + 1
        return upd, did
    hold = resolve_non_save_hold_reason(
        act,
        used_slots=used_slots,
        max_slots=max_slots,
        phys_max_slots=phys_max_slots,
        hold_target_label=hold_lbl,
        eff_res=spy_m.get(pid, 0),
        save_res=save_res,
        hub_sur_res=hub_sur_res,
        tr_res=tr_m.get(pid, 0),
        col_res=col_m.get(pid, 0),
        st_res=st_m.get(pid, 0),
        state=state,
        full_events_mode=bool(eff_cfg.full_events_mode),
        config=eff_cfg,
    )
    return hold_single_action(act, marker=hold[0], suffix=hold[1]) if hold is not None else (act, False)


def _finalize_fleet_slot_holds(
    ctx: BridgeContext,
    state: GameState,
    eff_cfg: StrategyConfig,
    out: list[PlannedAction],
    *,
    used_by_pid: Mapping[int, int],
    spy_res_by_pid: Mapping[int, int],
    save_res_by_pid: Mapping[int, int],
    col_esc_res: int,
    changed: bool,
    re_sort_priority: bool,
    phys_slots_fn: Callable[[BridgeContext, PlanetState | None], int],
    sort_actions_fn: Callable[[list[PlannedAction]], None],
) -> list[PlannedAction]:
    max_by_pid = {p.planet_id: phys_slots_fn(ctx, p) for p in state.planets}
    non_escape_by_pid = {
        p.planet_id: max(
            0,
            effective_non_escape_slots(max_by_pid[p.planet_id], p, state=state, colony_reserved=col_esc_res)
            - save_res_by_pid.get(p.planet_id, 0),
        )
        for p in state.planets
    }
    out, yard_changed = apply_yardstick_low_cap_hold(
        state, eff_cfg, out, fleet_slot_limits=max_by_pid, reserved_spy_by_pid=spy_res_by_pid
    )
    kept = keep_slots_for_large_raids(
        out,
        used_by_pid,
        non_escape_by_pid,
        state=state,
        full_events_mode=bool(eff_cfg.full_events_mode),
        config=eff_cfg,
    )
    if (changed or yard_changed or kept != out) and re_sort_priority:
        sort_actions_fn(kept)
    return kept


def _apply_per_action_slot_holds(
    ctx: BridgeContext,
    state: GameState,
    actions: list[PlannedAction],
    *,
    planets_by_id: Mapping[int, PlanetState],
    default_p: PlanetState,
    eff_cfg: StrategyConfig,
    used_by_pid: Mapping[int, int],
    spy_used_by_pid: Mapping[int, int],
    tier_maps: tuple[Mapping[int, int], Mapping[int, int], Mapping[int, int], Mapping[int, int], Mapping[int, int]],
    hub_sur_by_pid: Mapping[int, int],
    phys_slots_fn: Callable[[BridgeContext, PlanetState | None], int],
) -> tuple[list[PlannedAction], bool]:
    changed = False
    spy_dispatched_by_pid: dict[int, int] = {}
    out: list[PlannedAction] = []
    for act in actions:
        is_standing_save = is_standing_save_action(act)
        if act.kind == "ESCAPE_FLIGHT" and not is_standing_save:
            p_esc = planets_by_id.get(act.planet_id, default_p)
            note_p0_escape_slot_hold_if_blocked(
                ctx,
                state,
                act,
                p_esc,
                used_slots=used_by_pid.get(p_esc.planet_id, 0),
                phys_slots=phys_slots_fn(ctx, p_esc),
            )
            out.append(act)
            continue
        if (act.kind not in _FLEET_HOLD_KINDS and not is_standing_save) or act.priority == "P3":
            out.append(act)
            continue
        p_obj = planets_by_id.get(act.planet_id, default_p)
        upd, did = _apply_action_slot_hold(
            act,
            state=state,
            p_obj=p_obj,
            phys_max_slots=phys_slots_fn(ctx, p_obj),
            is_standing_save=is_standing_save,
            eff_cfg=eff_cfg,
            used_slots=used_by_pid.get(p_obj.planet_id, 0),
            spy_used_by_pid=spy_used_by_pid,
            spy_dispatched_by_pid=spy_dispatched_by_pid,
            tier_maps=tier_maps,
            hub_sur_res=hub_sur_by_pid.get(p_obj.planet_id, 0),
        )
        changed = changed or did
        out.append(upd)
    return out, changed


def apply_fleet_slot_holds_impl(
    ctx: BridgeContext,
    state: GameState,
    actions: list[PlannedAction],
    *,
    cfg: StrategyConfig | None = None,
    re_sort_priority: bool = False,
    phys_slots_fn: Callable[[BridgeContext, PlanetState | None], int],
    usable_slots_fn: Callable[[BridgeContext, PlanetState | None], int],
    sort_actions_fn: Callable[[list[PlannedAction]], None],
    used_slots_fn: Callable[[BridgeContext, GameState, PlanetState | None], int] | None = None,
) -> list[PlannedAction]:
    """Enforce per-planet fleet slot reservations (Colonize and large raid, Spy, Transport, Station, Raid)."""
    if not actions or not state.planets:
        return actions
    eff_cfg = cfg or ctx.strategy_config
    col_esc_res = max(0, safe_api_int(eff_cfg.colony_escape_reserved_slots, 1))
    planets_by_id = {p.planet_id: p for p in state.planets}
    default_p = state.active_planet() or state.planets[0]
    resolve_used = used_slots_fn or (lambda _c, s, p: count_in_flight_fleets_for_planet(s, p))
    used_by_pid = {p.planet_id: resolve_used(ctx, state, p) for p in state.planets}
    spy_used_by_pid = {p.planet_id: count_in_flight_spy_fleets_for_planet(state, p) for p in state.planets}
    spy_res_by_pid, save_res_by_pid = _compute_spy_and_save_reservations(
        ctx,
        state,
        actions,
        eff_cfg=eff_cfg,
        spy_used_by_pid=spy_used_by_pid,
        usable_slots_fn=usable_slots_fn,
        phys_slots_fn=phys_slots_fn,
        col_esc_res=col_esc_res,
    )
    tr_res_by_pid, col_res_by_pid, st_res_by_pid = _compute_tier_reservations(
        ctx,
        actions,
        planets_by_id,
        default_p,
        eff_cfg,
        spy_res_by_pid,
        save_res_by_pid,
        usable_slots_fn=usable_slots_fn,
        state=state,
    )
    hub_sur_by_pid = compute_hub_surplus_slot_reserves(
        actions,
        planets_by_id,
        default_p,
        allow_transport=eff_cfg.allow_transport,
        spy_res_by_pid=spy_res_by_pid,
        save_res_by_pid=save_res_by_pid,
        usable_slots_for=lambda pl: usable_slots_fn(ctx, pl),
    )
    tier_maps = (spy_res_by_pid, save_res_by_pid, tr_res_by_pid, col_res_by_pid, st_res_by_pid)
    out, changed = _apply_per_action_slot_holds(
        ctx,
        state,
        actions,
        planets_by_id=planets_by_id,
        default_p=default_p,
        eff_cfg=eff_cfg,
        used_by_pid=used_by_pid,
        spy_used_by_pid=spy_used_by_pid,
        tier_maps=tier_maps,
        hub_sur_by_pid=hub_sur_by_pid,
        phys_slots_fn=phys_slots_fn,
    )
    return _finalize_fleet_slot_holds(
        ctx,
        state,
        eff_cfg,
        out,
        used_by_pid=used_by_pid,
        spy_res_by_pid=spy_res_by_pid,
        save_res_by_pid=save_res_by_pid,
        col_esc_res=col_esc_res,
        changed=changed,
        re_sort_priority=re_sort_priority,
        phys_slots_fn=phys_slots_fn,
        sort_actions_fn=sort_actions_fn,
    )
