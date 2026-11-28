"""Per-planet hierarchical fleet-slot reservation and hold enforcement helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace

from backend.core.action_priority import is_own_planet_high_value_recycle
from backend.core.colony_escape_reserve import (
    compute_reserves_for_planets,
    is_colony_escape_reserve_station,
    station_has_unreserved_hull,
)
from backend.core.config import StrategyConfig
from backend.core.event_rules import resolve_rubblefields_event_state
from backend.core.hostile_alerts import effective_non_escape_slots, escape_hold_target_label
from backend.core.model import (
    GameState,
    PlanetState,
    PlannedAction,
    count_in_flight_fleets_for_planet,
    count_in_flight_spy_fleets_for_planet,
)
from backend.core.raid_slots import is_large_raid, keep_slots_for_large_raids
from backend.core.standing_save import allow_escape_last_slot, is_standing_save_action
from backend.core.transport_hulls import RECYCLER_TRANSPORT_RESERVE, transport_hulls_available
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._fleet_launch_telemetry import apply_yardstick_low_cap_hold
from backend.runtime.bridge._helpers import safe_api_int
from backend.runtime.bridge._hostile_slot_events import note_p0_escape_slot_hold_if_blocked

_FLEET_HOLD_KINDS: frozenset[str] = frozenset(
    {"SPY", "TRANSPORT", "COLONIZE", "STATION", "ATTACK", "RECYCLE", "ALIEN_ATTACK"}
)


def _compute_tier_reservations(
    ctx: BridgeContext,
    actions: list[PlannedAction],
    planets_by_id: Mapping[int, PlanetState],
    default_p: PlanetState,
    eff_cfg: StrategyConfig,
    spy_res_by_pid: Mapping[int, int],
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
        elif act.kind == "STATION" and eff_cfg.allow_transport:
            if station_has_unreserved_hull(p_o.ships, rsn_s, resv_s3):
                st_cnt[p_o.planet_id] = st_cnt.get(p_o.planet_id, 0) + 1

    tr_res: dict[int, int] = {}
    for pid_t, n_t in tr_cnt.items():
        p_o = planets_by_id.get(pid_t, default_p)
        tr_res[pid_t] = min(n_t, max(0, usable_slots_fn(ctx, p_o) - spy_res_by_pid.get(pid_t, 0)))

    col_res: dict[int, int] = {}
    for pid_c, n_c in col_cnt.items():
        p_o = planets_by_id.get(pid_c, default_p)
        avail = usable_slots_fn(ctx, p_o) - spy_res_by_pid.get(pid_c, 0) - tr_res.get(pid_c, 0)
        col_res[pid_c] = min(n_c, max(0, safe_api_int(p_o.ships.get("s8", 0), 0)), max(0, avail))

    st_res: dict[int, int] = {}
    for pid_st, n_st in st_cnt.items():
        p_o = planets_by_id.get(pid_st, default_p)
        avail = (
            usable_slots_fn(ctx, p_o) - spy_res_by_pid.get(pid_st, 0) - tr_res.get(pid_st, 0) - col_res.get(pid_st, 0)
        )
        st_res[pid_st] = min(n_st, max(0, avail))
    return tr_res, col_res, st_res


def _maybe_hold_reason(
    act: PlannedAction,
    *,
    used_slots: int,
    max_slots: int,
    phys_max_slots: int | None = None,
    hold_target_label: str = "starbase escape",
    eff_res: int,
    save_res: int = 0,
    tr_res: int,
    col_res: int,
    st_res: int,
    own_hi_rec: bool = False,
) -> tuple[str, str] | None:
    phys = max_slots if phys_max_slots is None else phys_max_slots
    if used_slots >= max_slots:
        if max_slots < phys and used_slots < phys:
            return (
                f"reserved for {hold_target_label.lower()}",
                f"[Hold: Fleet slot reserved for {hold_target_label} ({used_slots}/{phys} in flight)]",
            )
        return "full", f"[Hold: Fleet slots full ({used_slots}/{phys} in flight)]"
    if is_standing_save_action(act):
        return None
    if save_res > 0 and used_slots >= max_slots - save_res:
        return (
            "reserved for standing starbase save",
            f"[Hold: Fleet slot reserved for standing starbase save ({used_slots}/{max_slots} in flight, {save_res} reserved)]",
        )
    if act.kind == "ALIEN_ATTACK" or is_large_raid(act):
        eff_res = tr_res = st_res = 0  # first in line: only a colony ship keeps a slot from it
    elif own_hi_rec:
        tr_res = st_res = 0  # own-planet high-value RECYCLE yields to escape/save/spy/colony, never transport/station
    if eff_res > 0 and used_slots >= max_slots - save_res - eff_res:
        return (
            "reserved for spy",
            f"[Hold: Fleet slot reserved for Spy probes ({used_slots}/{max_slots} in flight, {eff_res} reserved)]",
        )
    if (
        (
            act.kind in ("COLONIZE", "ATTACK", "RECYCLE")
            or (act.kind == "STATION" and not is_colony_escape_reserve_station(act))
        )
        and tr_res > 0
        and used_slots >= max_slots - save_res - eff_res - tr_res
    ):
        return (
            "reserved for transport",
            f"[Hold: Fleet slot reserved for Transport ({used_slots}/{max_slots} in flight, {tr_res} reserved)]",
        )
    if (
        act.kind in ("STATION", "ATTACK", "RECYCLE", "ALIEN_ATTACK")
        and col_res > 0
        and used_slots >= max_slots - save_res - eff_res - tr_res - col_res
    ):
        return (
            "reserved for colony",
            f"[Hold: Fleet slot reserved for Colony ship ({used_slots}/{max_slots} in flight, {col_res} reserved)]",
        )
    if (
        act.kind in ("ATTACK", "RECYCLE", "ALIEN_ATTACK")
        and st_res > 0
        and used_slots >= max_slots - save_res - eff_res - tr_res - col_res - st_res
    ):
        return (
            "reserved for station",
            f"[Hold: Fleet slot reserved for Station deployment ({used_slots}/{max_slots} in flight, {st_res} reserved)]",
        )
    return None


def _hold_single_action(act: PlannedAction, *, marker: str, suffix: str) -> tuple[PlannedAction, bool]:
    cur_r = str(act.reason or "")
    cur_l = cur_r.lower()
    in_use = "in flight" in cur_l or "in transit" in cur_l or "fleet slots" in cur_l
    new_r = cur_r if (in_use if marker == "full" else marker in cur_l) else f"{cur_r} {suffix}"
    if act.executable_now or new_r != cur_r:
        return replace(act, executable_now=False, reason=new_r), True
    return act, False


def _spy_flight_allowed(act: PlannedAction, cfg: StrategyConfig) -> bool:
    """Whether the config lets this probe flight fly; a slot is reserved only for one that may."""
    if act.executable_now or cfg.allow_galaxy_scan:
        return True
    is_colony_probe = "free slot" in f"{act.target_name or ''} {act.reason or ''}".lower()
    return bool(is_colony_probe and cfg.allow_colonize)


def _apply_spy_slot_hold(
    act: PlannedAction,
    *,
    used_slots: int,
    max_slots: int,
    phys_max_slots: int,
    hold_target_label: str = "starbase escape",
    spy_only_res: bool,
    res_spy_cfg: int,
    spy_used_here: int,
) -> tuple[PlannedAction, bool, bool]:
    if used_slots >= max_slots:
        if max_slots < phys_max_slots and used_slots < phys_max_slots:
            upd, did = _hold_single_action(
                act,
                marker=f"reserved for {hold_target_label.lower()}",
                suffix=f"[Hold: Fleet slot reserved for {hold_target_label} ({used_slots}/{phys_max_slots} in flight)]",
            )
            return upd, did, False
        cur_r = str(act.reason or "")
        new_r = (
            cur_r
            if ("in flight" in cur_r.lower() or "fleet slots" in cur_r.lower())
            else f"{cur_r} [Hold: Fleet slots full ({used_slots}/{phys_max_slots} in flight)]"
        )
        if act.executable_now or new_r != cur_r:
            return replace(act, executable_now=False, reason=new_r), True, False
        return act, False, False
    if spy_only_res:
        spy_cap = min(max_slots, res_spy_cfg)
        if spy_used_here >= spy_cap:
            upd, did = _hold_single_action(
                act,
                marker="restricted to reserved",
                suffix=f"[Hold: Spy restricted to reserved slot(s) ({spy_used_here}/{spy_cap} spy slots used)]",
            )
            return upd, did, False
        return act, False, bool(act.executable_now)
    return act, False, False


def _resolve_slot_cap_for_action(
    state: GameState,
    p_obj: PlanetState,
    act: PlannedAction,
    *,
    phys_max_slots: int,
    is_standing_save: bool,
    colony_reserved: int = 1,
) -> int:
    if is_standing_save and allow_escape_last_slot(state, p_obj, act):
        return phys_max_slots
    return effective_non_escape_slots(phys_max_slots, p_obj, state=state, colony_reserved=colony_reserved)


def _compute_spy_and_save_reservations(
    ctx: BridgeContext,
    state: GameState,
    actions: list[PlannedAction],
    *,
    eff_cfg: StrategyConfig,
    spy_used_by_pid: Mapping[int, int],
    usable_slots_fn: Callable[[BridgeContext, PlanetState | None], int],
) -> tuple[dict[int, int], dict[int, int]]:
    res_spy_cfg = max(0, safe_api_int(eff_cfg.reserved_spy_slots, 1))
    spy_only_res = bool(eff_cfg.spy_reserved_slots_only)
    spy_pids = {a.planet_id for a in actions if a.kind == "SPY" and _spy_flight_allowed(a, eff_cfg)}
    spy_res_by_pid: dict[int, int] = {}
    for p_o in state.planets:
        has_dem = res_spy_cfg > 0 and safe_api_int(p_o.ships.get("s10", 0), 0) > 0 and p_o.planet_id in spy_pids
        base_res = min(res_spy_cfg, max(0, usable_slots_fn(ctx, p_o) - 1)) if has_dem else 0
        spy_res_by_pid[p_o.planet_id] = (
            max(0, base_res - spy_used_by_pid[p_o.planet_id]) if (has_dem and spy_only_res) else base_res
        )
    save_res_by_pid: dict[int, int] = {}
    if eff_cfg.allow_fleetsave:
        for act in actions:
            if is_standing_save_action(act) and act.executable_now:
                save_res_by_pid[act.planet_id] = 1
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
) -> tuple[PlannedAction, bool]:
    col_esc_res = max(0, safe_api_int(eff_cfg.colony_escape_reserved_slots, 1))
    max_slots = _resolve_slot_cap_for_action(
        state, p_obj, act, phys_max_slots=phys_max_slots, is_standing_save=is_standing_save, colony_reserved=col_esc_res
    )
    hold_lbl = escape_hold_target_label(p_obj, state=state, physical_slots=phys_max_slots)
    if act.kind == "SPY":
        upd, did, inc_spy = _apply_spy_slot_hold(
            act,
            used_slots=used_slots,
            max_slots=max_slots,
            phys_max_slots=phys_max_slots,
            hold_target_label=hold_lbl,
            spy_only_res=bool(eff_cfg.spy_reserved_slots_only),
            res_spy_cfg=max(0, safe_api_int(eff_cfg.reserved_spy_slots, 1)),
            spy_used_here=spy_used_by_pid.get(p_obj.planet_id, 0) + spy_dispatched_by_pid.get(p_obj.planet_id, 0),
        )
        if inc_spy:
            spy_dispatched_by_pid[p_obj.planet_id] = spy_dispatched_by_pid.get(p_obj.planet_id, 0) + 1
        return upd, did
    pid = p_obj.planet_id
    spy_m, save_m, tr_m, col_m, st_m = tier_maps
    hold = _maybe_hold_reason(
        act,
        used_slots=used_slots,
        max_slots=max_slots,
        phys_max_slots=phys_max_slots,
        hold_target_label=hold_lbl,
        eff_res=spy_m.get(pid, 0),
        save_res=save_m.get(pid, 0),
        tr_res=tr_m.get(pid, 0),
        col_res=col_m.get(pid, 0),
        st_res=st_m.get(pid, 0),
        own_hi_rec=is_own_planet_high_value_recycle(act, state=state),
    )
    return _hold_single_action(act, marker=hold[0], suffix=hold[1]) if hold is not None else (act, False)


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
    )
    tr_res_by_pid, col_res_by_pid, st_res_by_pid = _compute_tier_reservations(
        ctx, actions, planets_by_id, default_p, eff_cfg, spy_res_by_pid, usable_slots_fn=usable_slots_fn, state=state
    )
    tier_maps = (spy_res_by_pid, save_res_by_pid, tr_res_by_pid, col_res_by_pid, st_res_by_pid)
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
                used_slots=used_by_pid.get(p_esc.planet_id, count_in_flight_fleets_for_planet(state, p_esc)),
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
            used_slots=used_by_pid.get(p_obj.planet_id, resolve_used(ctx, state, p_obj)),
            spy_used_by_pid=spy_used_by_pid,
            spy_dispatched_by_pid=spy_dispatched_by_pid,
            tier_maps=tier_maps,
        )
        changed = changed or did
        out.append(upd)
    max_by_pid = {p.planet_id: phys_slots_fn(ctx, p) for p in state.planets}
    non_escape_by_pid = {
        p.planet_id: effective_non_escape_slots(max_by_pid[p.planet_id], p, state=state, colony_reserved=col_esc_res)
        for p in state.planets
    }
    out, yard_changed = apply_yardstick_low_cap_hold(
        state, eff_cfg, out, fleet_slot_limits=max_by_pid, reserved_spy_by_pid=spy_res_by_pid
    )
    kept = keep_slots_for_large_raids(out, used_by_pid, non_escape_by_pid, state=state)
    changed, out = changed or yard_changed or kept != out, kept
    if changed and re_sort_priority:
        sort_actions_fn(out)
    return out
