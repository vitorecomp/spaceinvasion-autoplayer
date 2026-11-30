"""Per-planet fleet slot reservation and gating: SPY, TRANSPORT, COLONIZE, STATION, HARVEST; a large raid first."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TypeVar

import backend.combat.slot_yardstick as _sy
from backend.combat.slot_yardstick import SlotYardstickSnapshot
from backend.core.action_priority import is_own_planet_high_value_recycle
from backend.core.colony_escape_reserve import is_p1_colony_escape_reserve_station
from backend.core.config import StrategyConfig
from backend.core.event_rules import is_rubble_event_action
from backend.core.hostile_alerts import escape_hold_target_label
from backend.core.hub_drain import is_hub_surplus_recycler_station
from backend.core.model import GameState, PlanetState
from backend.core.open_price import has_open_price_hold_marker
from backend.core.raid_slots import is_large_raid, is_priority_raid_slot_action
from backend.core.standing_save_slots import append_standing_save_relaunch_hold
from backend.planner.heuristics._common import _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._fleet_context import _FleetContext, _S8PoolEntry
from backend.planner.heuristics._fleet_helper_builds import _ColonizeSortKey, _ColonySpySortKey
from backend.planner.heuristics._fleet_spy_policy import _spy_demand_planet_ids as _spy_demand_planet_ids
from backend.planner.heuristics._fleet_spy_policy import _SpySortKey
from backend.planner.heuristics._types import PlannedAction
from backend.planner.heuristics.transport_station import plan_interplanet_stationing, plan_interplanet_transports


def _replace_if_changed(act: PlannedAction, *, new_reason: str) -> PlannedAction:
    return (
        replace(act, executable_now=False, reason=new_reason)
        if (act.executable_now or new_reason != act.reason)
        else act
    )


_KT = TypeVar("_KT", _SpySortKey, _ColonySpySortKey)


def _append_slot_full_or_escape_hold(rsn: str, ctx: _FleetContext, p_obj: PlanetState, used_slots: int) -> str:
    phys_max = ctx.physical_max_slots_for(p_obj)
    if ctx.max_slots_for(p_obj) < phys_max and used_slots < phys_max:
        lbl = escape_hold_target_label(p_obj, state=ctx.state, physical_slots=phys_max)
        if f"reserved for {lbl.lower()}" in rsn.lower():
            return rsn
        return f"{rsn} [Hold: Fleet slot reserved for {lbl} ({used_slots}/{phys_max} in flight, 1 reserved)]"
    if "in flight" not in rsn.lower() and "in transit" not in rsn.lower():
        return f"{rsn} [Hold: Fleet slots full ({used_slots}/{phys_max} in flight)]"
    return rsn


def _apply_tier_slot_holds(
    can_go: bool,
    rsn: str,
    ctx: _FleetContext,
    p_obj: PlanetState,
    dispatched_here: int,
    tiers: Sequence[tuple[str, str, int]],
) -> tuple[bool, str]:
    if not can_go:
        return False, rsn
    slot_idx = ctx.used_slots_for(p_obj) + dispatched_here
    max_c = ctx.max_slots_for(p_obj)
    if slot_idx >= max_c:
        return False, _append_slot_full_or_escape_hold(rsn, ctx, p_obj, slot_idx)
    save_res = ctx.save_res_for(p_obj)
    if save_res > 0 and slot_idx >= max_c - save_res:
        return False, append_standing_save_relaunch_hold(rsn, slot_idx, max_c, save_res)
    cum = max(0, save_res)
    for marker, label, res_n in tiers:
        cum += max(0, res_n)
        if res_n > 0 and slot_idx >= max_c - cum:
            if marker not in rsn.lower():
                rsn += f" [Hold: Fleet slot reserved for {label} ({slot_idx}/{max_c} in flight, {res_n} reserved)]"
            return False, rsn
    return True, rsn


@dataclass(frozen=True)
class _SlotReservations:
    res_spy_cfg: int
    spy_only_res: bool
    all_spy_planet_ids: set[int]
    tr_res_by_planet: dict[int, int]
    col_res_by_planet: dict[int, int]
    st_res_by_planet: dict[int, int]
    yardstick: SlotYardstickSnapshot | None = None
    rubble_bypass_low_cap: bool = False

    def spy_res_for(self, ctx: _FleetContext, p_obj: PlanetState) -> int:
        if (
            self.res_spy_cfg <= 0
            or _safe_strategy_int(p_obj.ships.get("s10", 0), 0) <= 0
            or p_obj.planet_id not in self.all_spy_planet_ids
        ):
            return 0
        eff_usable = max(0, ctx.max_slots_for(p_obj) - ctx.save_res_for(p_obj))
        base_res = min(self.res_spy_cfg, max(0, eff_usable - 1))
        return max(0, base_res - ctx.used_spy_slots_for(p_obj)) if self.spy_only_res else base_res

    def free_harvest_slots(self, ctx: _FleetContext, p_obj: PlanetState) -> int:
        return max(
            0,
            ctx.max_slots_for(p_obj)
            - ctx.used_slots_for(p_obj)
            - ctx.save_res_for(p_obj)
            - self.spy_res_for(ctx, p_obj)
            - self.tr_res_by_planet.get(p_obj.planet_id, 0)
            - self.col_res_by_planet.get(p_obj.planet_id, 0)
            - self.st_res_by_planet.get(p_obj.planet_id, 0),
        )

    def free_low_slots(self, ctx: _FleetContext, p_obj: PlanetState, *, dispatched_low: int = 0) -> int | None:
        del ctx
        if self.yardstick is None or not self.yardstick.enabled:
            return None
        col = self.yardstick.colony_for(p_obj.planet_id)
        if col is None or not col.cap_active:
            return None
        return max(0, col.low_cap - col.in_flight_low - max(0, int(dispatched_low)))

    def is_low_value_for(
        self, p_obj: PlanetState, *, kind: str, priority: str, rph: float, is_priority: bool = False, reason: str = ""
    ) -> bool:
        if self.yardstick is None or not self.yardstick.enabled:
            return False
        if self.rubble_bypass_low_cap and reason.startswith("Rubblefields event:"):
            return False
        col = self.yardstick.colony_for(p_obj.planet_id)
        if col is None or not col.cap_active:
            return False
        return _sy.is_low_value_flight(kind=kind, priority=priority, rph=rph, r_hi=col.R_hi, is_priority=is_priority)

    def gate_non_spy_slot(
        self,
        ctx: _FleetContext,
        act: PlannedAction,
        *,
        rph: float | None = None,
        low_dispatched: int = 0,
    ) -> PlannedAction:
        p_obj = ctx.planet_by_id.get(act.planet_id, ctx.pools.origin)
        eff_res = self.spy_res_for(ctx, p_obj)
        tr_res = self.tr_res_by_planet.get(p_obj.planet_id, 0)
        col_res = self.col_res_by_planet.get(p_obj.planet_id, 0)
        st_res = self.st_res_by_planet.get(p_obj.planet_id, 0)
        if is_large_raid(act):
            eff_res = tr_res = st_res = 0  # first in line: only a colony ship keeps a slot from it
        elif is_own_planet_high_value_recycle(act, state=ctx.state):
            tr_res = st_res = 0
        tiers = (
            ("reserved for spy", "Spy probes", eff_res),
            ("reserved for transport", "Transport", tr_res),
            ("reserved for colony", "Colony ship", col_res),
            ("reserved for station", "Station deployment", st_res),
        )
        slot_ok, rsn_slot = _apply_tier_slot_holds(True, act.reason, ctx, p_obj, 0, tiers)
        if not slot_ok:
            return _replace_if_changed(act, new_reason=rsn_slot)
        eff_rph = rph if rph is not None else (_sy.parse_reason_rph(act.reason) or 0.0)
        is_pri = is_priority_raid_slot_action(act) or (self.rubble_bypass_low_cap and is_rubble_event_action(act))
        if self.is_low_value_for(
            p_obj, kind=act.kind, priority=act.priority, rph=eff_rph, is_priority=is_pri, reason=act.reason
        ):
            rem_low = self.free_low_slots(ctx, p_obj, dispatched_low=low_dispatched)
            if rem_low is not None and rem_low <= 0 and self.yardstick is not None:
                col_m = self.yardstick.colony_for(p_obj.planet_id)
                rsn_low = act.reason
                if _sy.SLOT_RESERVE_HOLD_NEEDLE not in rsn_low.lower():
                    tag = _sy.format_slot_yardstick_hold_tag(col_m.low_cap if col_m else 0, ctx.max_slots_for(p_obj))
                    rsn_low = f"{rsn_low} {tag}".strip()
                return _replace_if_changed(act, new_reason=rsn_low)
        return act


def _gate_strict_spy_list(
    entries: list[tuple[_KT, PlannedAction]],
    ctx: _FleetContext,
    res_spy_cfg: int,
    spy_dispatch_by_pid: dict[int, int],
) -> list[tuple[_KT, PlannedAction]]:
    gated_out: list[tuple[_KT, PlannedAction]] = []
    for sk_s, act_s in entries:
        p_sp = ctx.planet_by_id.get(act_s.planet_id, ctx.pools.origin)
        max_c, save_r = ctx.max_slots_for(p_sp), ctx.save_res_for(p_sp)
        spy_cap = min(max(0, max_c - save_r), res_spy_cfg)
        used_all = ctx.used_slots_for(p_sp) + spy_dispatch_by_pid.get(p_sp.planet_id, 0)
        spy_used = ctx.used_spy_slots_for(p_sp) + spy_dispatch_by_pid.get(p_sp.planet_id, 0)
        if act_s.executable_now:
            if save_r > 0 and used_all >= max_c - save_r:
                rsn_s = append_standing_save_relaunch_hold(act_s.reason, used_all, max_c, save_r)
                gated_out.append(((1, sk_s[1], sk_s[2], sk_s[3]), replace(act_s, executable_now=False, reason=rsn_s)))
                continue
            if spy_used >= spy_cap:
                rsn_s = act_s.reason
                if "restricted to reserved" not in rsn_s.lower():
                    rsn_s += f" [Hold: Spy restricted to reserved slot(s) ({spy_used}/{spy_cap} spy slots used)]"
                gated_out.append(((1, sk_s[1], sk_s[2], sk_s[3]), replace(act_s, executable_now=False, reason=rsn_s)))
                continue
            spy_dispatch_by_pid[p_sp.planet_id] = spy_dispatch_by_pid.get(p_sp.planet_id, 0) + 1
        gated_out.append((sk_s, act_s))
    return gated_out


def _apply_strict_spy_slot_gating(
    ctx: _FleetContext,
    res_spy_cfg: int,
    spy_only_res: bool,
    colony_spy_actions: list[tuple[_ColonySpySortKey, PlannedAction]],
    spy_actions: list[tuple[_SpySortKey, PlannedAction]],
) -> tuple[list[tuple[_ColonySpySortKey, PlannedAction]], list[tuple[_SpySortKey, PlannedAction]]]:
    if not spy_only_res:
        return colony_spy_actions, spy_actions
    colony_spy_actions.sort(key=lambda item: item[0])
    spy_actions.sort(key=lambda item: item[0])
    spy_dispatch_by_pid: dict[int, int] = {}
    return (
        _gate_strict_spy_list(colony_spy_actions, ctx, res_spy_cfg, spy_dispatch_by_pid),
        _gate_strict_spy_list(spy_actions, ctx, res_spy_cfg, spy_dispatch_by_pid),
    )


def _gate_transfer_tier(
    raw_actions: Sequence[PlannedAction],
    cfg: StrategyConfig,
    ctx: _FleetContext,
    tiers_fn: Callable[[PlanetState, PlannedAction], tuple[tuple[str, str, int], ...]],
    prior_reserved_fn: Callable[[PlanetState], int],
) -> tuple[list[PlannedAction], dict[int, int]]:
    allow_tr = bool(getattr(cfg, "allow_transport", False))
    gated: list[PlannedAction] = []
    dispatch_by_pid: dict[int, int] = {}
    count_by_planet: dict[int, int] = {}
    for act in raw_actions:
        exec_p = ctx.planet_by_id.get(act.planet_id, ctx.pools.origin)
        pid = exec_p.planet_id
        can_go, rsn = _apply_tier_slot_holds(
            bool(act.executable_now and allow_tr),
            act.reason,
            ctx,
            exec_p,
            dispatch_by_pid.get(pid, 0),
            tiers_fn(exec_p, act),
        )
        if can_go:
            dispatch_by_pid[pid] = dispatch_by_pid.get(pid, 0) + 1
        if allow_tr and not has_open_price_hold_marker(act.reason):
            count_by_planet[pid] = count_by_planet.get(pid, 0) + 1
        gated.append(replace(act, executable_now=can_go, reason=rsn))
    return gated, {
        pid: min(n_cnt, max(0, ctx.max_slots_for(p_o) - prior_reserved_fn(p_o)))
        for pid, n_cnt in count_by_planet.items()
        if (p_o := ctx.planet_by_id.get(pid)) is not None
    }


def _gate_transport_tier(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    slots: _SlotReservations,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
    planned_research_rows: Sequence[Mapping[str, object]] | None = None,
    raid_s3_by_pid: Mapping[int, int] | None = None,
) -> tuple[list[PlannedAction], dict[int, int]]:
    raw_transports = plan_interplanet_transports(
        state,
        cfg,
        existing_plan,
        now_ts=ctx.ref_now,
        priority_resource_need=priority_resource_need,
        planned_research_rows=planned_research_rows,
        raid_s3_by_pid=raid_s3_by_pid,
        yardstick=slots.yardstick,
    )
    return _gate_transfer_tier(
        raw_transports,
        cfg,
        ctx,
        lambda p_o, _act: (("reserved for spy", "Spy probes", slots.spy_res_for(ctx, p_o)),),
        lambda p_o: ctx.save_res_for(p_o) + slots.spy_res_for(ctx, p_o),
    )


def _gate_colonize_tier(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    slots: _SlotReservations,
    tr_res_by_planet: Mapping[int, int],
    colonize_actions: list[tuple[_ColonizeSortKey, PlannedAction]],
) -> tuple[list[tuple[_ColonizeSortKey, PlannedAction]], dict[int, int]]:
    colonize_actions.sort(key=lambda item: item[0])
    n_col_dispatch = min(ctx.open_colony_slots, max(1, ctx.pools.total_stationed_s8))
    pool_left = [_S8PoolEntry(p, cnt) for p, cnt in ctx.pools.s8_pool]
    col_dispatch_by_pid: dict[int, int] = {}
    col_count_by_planet: dict[int, int] = {}
    selected: list[tuple[_ColonizeSortKey, PlannedAction]] = []

    def _avail(pl: PlanetState) -> int:
        return max(
            0,
            ctx.max_slots_for(pl)
            - ctx.save_res_for(pl)
            - slots.spy_res_for(ctx, pl)
            - tr_res_by_planet.get(pl.planet_id, 0),
        )

    for sk_c, act_c in colonize_actions:
        if len(selected) >= n_col_dispatch:
            break
        assign = next(
            (
                e
                for e in pool_left
                if e.count > 0
                and ctx.used_slots_for(e.planet) + col_dispatch_by_pid.get(e.planet.planet_id, 0) < _avail(e.planet)
            ),
            None,
        ) or next((e for e in pool_left if e.count > 0), None)
        if assign is not None:
            assign.count -= 1
            exec_p = assign.planet
            act_c = replace(act_c, planet_id=exec_p.planet_id, planet_coords=_safe_strategy_str(exec_p.coords))
        else:
            exec_p = ctx.planet_by_id.get(act_c.planet_id, ctx.pools.origin)
        can_c, rsn_c = _apply_tier_slot_holds(
            bool(act_c.executable_now and assign is not None),
            act_c.reason,
            ctx,
            exec_p,
            col_dispatch_by_pid.get(exec_p.planet_id, 0),
            (
                ("reserved for spy", "Spy probes", slots.spy_res_for(ctx, exec_p)),
                ("reserved for transport", "Transport", tr_res_by_planet.get(exec_p.planet_id, 0)),
            ),
        )
        if n_col_dispatch > 1:
            rsn_c += f" [Parallel colony {len(selected) + 1}/{n_col_dispatch}]"
        pid_c = exec_p.planet_id
        if can_c:
            col_dispatch_by_pid[pid_c] = col_dispatch_by_pid.get(pid_c, 0) + 1
        if cfg.allow_colonize and assign is not None:
            col_count_by_planet[pid_c] = col_count_by_planet.get(pid_c, 0) + 1
        key_c = (0 if can_c else 1, sk_c[1], sk_c[2], sk_c[3], sk_c[4])
        selected.append((key_c, replace(act_c, executable_now=can_c, reason=rsn_c)))

    col_res_by_planet = {
        pid_c: min(n_c, ctx.open_colony_slots, max(0, _safe_strategy_int(p_c.ships.get("s8", 0), 0)), _avail(p_c))
        for pid_c, n_c in col_count_by_planet.items()
        if (p_c := ctx.planet_by_id.get(pid_c)) is not None
    }
    return selected, col_res_by_planet


def _gate_station_tier(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    slots: _SlotReservations,
    tr_res_by_planet: Mapping[int, int],
    col_res_by_planet: Mapping[int, int],
    existing_plan: Sequence[PlannedAction],
    *,
    priority_resource_need: Mapping[int, object] | None = None,
    p1_transports: Sequence[PlannedAction] = (),
    raid_s3_by_pid: Mapping[int, int] | None = None,
) -> tuple[list[PlannedAction], dict[int, int]]:
    raw_stations = plan_interplanet_stationing(
        state,
        cfg,
        existing_plan,
        priority_resource_need=priority_resource_need,
        p1_transports=p1_transports,
        raid_s3_by_pid=raid_s3_by_pid,
        yardstick=slots.yardstick,
        now_ts=ctx.ref_now,
    )

    def _st_tiers(p_o: PlanetState, act_st: PlannedAction) -> tuple[tuple[str, str, int], ...]:
        pid, is_hub = p_o.planet_id, is_hub_surplus_recycler_station(act_st)
        tr_r = 0 if (is_p1_colony_escape_reserve_station(act_st) or is_hub) else tr_res_by_planet.get(pid, 0)
        col_r = 0 if is_hub else col_res_by_planet.get(pid, 0)
        return (
            ("reserved for spy", "Spy probes", slots.spy_res_for(ctx, p_o)),
            ("reserved for transport", "Transport", tr_r),
            ("reserved for colony", "Colony ship", col_r),
        )

    def _st_prior(p_o: PlanetState) -> int:
        pid = p_o.planet_id
        return (
            ctx.save_res_for(p_o)
            + slots.spy_res_for(ctx, p_o)
            + tr_res_by_planet.get(pid, 0)
            + col_res_by_planet.get(pid, 0)
        )

    return _gate_transfer_tier(raw_stations, cfg, ctx, _st_tiers, _st_prior)
