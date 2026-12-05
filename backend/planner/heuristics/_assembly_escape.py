"""P0 hostile-attack escape and fleet-lock isolation helpers for plan assembly."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from backend.combat.cargo import EscapeFlightPlan, fleet_cargo_capacity, plan_escape_flight
from backend.core import catalog
from backend.core.coercion import fmt_compact_int
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.coords import flight_distance as flight_distance_units
from backend.core.escape_fuel import compute_planet_escape_fuel_floor, estimate_escape_fuel_spice, is_raid_colony_planet
from backend.core.hostile_alerts import (
    alert_remaining_seconds,
    effective_now_ts,
    extract_escape_resource_weights,
    is_attack_alert_active,
    pick_escape_destination,
    plan_ready_escape_targets,
    planet_has_docked_starbases,
    resolve_alert_target_planets,
    resolve_hostile_locked_planet_ids,
    resolve_starbase_hub_planet_id,
)
from backend.core.model import FleetAlert, GameState, PlanetState, Resources
from backend.core.standing_save import format_escape_ships_note
from backend.planner._escape_recall import plan_escape_recall_actions
from backend.planner._standing_save import plan_standing_starbase_save_actions
from backend.planner.heuristics._common import _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._types import PlannedAction

_HOSTILE_LOCKED_FLEET_KINDS: frozenset[str] = frozenset(
    {"ATTACK", "ALIEN_ATTACK", "RECYCLE", "SPY", "TRANSPORT", "STATION", "COLONIZE", "EXPEDITION", "TRANSFER"}
)


_ESCAPE_SUBSET_ORDER: tuple[str, ...] = tuple("s16 s3 s2 s1 s11 s15 s14 s13 s12 s7 s6 s5 s4 s8 s10".split())


def _escape_candidate_destinations(
    state: GameState,
    target_planet: PlanetState,
    *,
    locked_pids: frozenset[int] | set[int],
    primary_dest: str,
    primary_first: bool = True,
) -> list[str]:
    orig_n = normalize_coords(str(target_planet.coords or "")) or str(target_planet.coords or "")
    others = [
        p for p in (state.planets or ()) if p.planet_id != target_planet.planet_id and str(p.coords or "").strip()
    ]
    unlocked = [p for p in others if p.planet_id not in locked_pids]
    locked = [p for p in others if p.planet_id in locked_pids]
    unlocked.sort(key=lambda p: (flight_distance_units(orig_n, str(p.coords)), p.planet_id))
    locked.sort(key=lambda p: (flight_distance_units(orig_n, str(p.coords)), p.planet_id))
    ordered = (
        (primary_dest, *(str(p.coords) for p in unlocked), *(str(p.coords) for p in locked))
        if primary_first
        else (*(str(p.coords) for p in unlocked), *(str(p.coords) for p in locked), primary_dest)
    )
    out: list[str] = []
    for cand_c in ordered:
        nc = normalize_coords(cand_c) or cand_c
        if nc and nc not in out:
            out.append(nc)
    return out or [primary_dest]


def _evaluate_escape_for_dest(
    state: GameState,
    cfg: StrategyConfig,
    target_planet: PlanetState,
    docked_mobile: dict[str, int],
    dest_coords: str,
    *,
    eff_now: float,
    weights: Mapping[str, float] | None,
    ships_override: Mapping[str, int] | None = None,
) -> tuple[EscapeFlightPlan, int, int]:
    specs = getattr(state, "specs", None)
    ships_map = dict(ships_override) if ships_override is not None else docked_mobile
    est_fuel = estimate_escape_fuel_spice(
        ships_map, origin_coords=target_planet.coords, dest_coords=dest_coords, researches=state.researches, specs=specs
    )
    pad_floor = compute_planet_escape_fuel_floor(
        state, target_planet, cfg, now_ts=eff_now, dest_coords=dest_coords, exclude_ships=ships_map
    ).floor_spice
    hold_resv = max(_safe_strategy_int(cfg.fleet_save_fuel_reserve_spice, 500), est_fuel)
    requires_full_fuel = ships_map.get("s16", 0) > 0 or is_raid_colony_planet(target_planet)
    min_launch_req = est_fuel if requires_full_fuel else min(hold_resv, 50, est_fuel if est_fuel > 0 else 50)
    escape = plan_escape_flight(
        target_planet,
        target_coords=dest_coords,
        fuel_reserve_spice=hold_resv,
        pad_fuel_floor_spice=pad_floor,
        researches=state.researches,
        min_launch_fuel_spice=min_launch_req,
        resource_weights=weights,
        specs=specs,
        ships_override=ships_override,
    )
    return escape, est_fuel, min_launch_req


def _pick_fuel_feasible_ship_subset(
    state: GameState,
    target_planet: PlanetState,
    docked_mobile: Mapping[str, int],
    dest_coords: str,
    res_spice: int,
) -> dict[str, int]:
    if res_spice <= 0 or not docked_mobile:
        return {}
    specs = getattr(state, "specs", None)
    chosen: dict[str, int] = {}
    ordered_keys = [k for k in _ESCAPE_SUBSET_ORDER if k in docked_mobile] + [
        k for k in sorted(docked_mobile) if k not in _ESCAPE_SUBSET_ORDER
    ]
    for sk in ordered_keys:
        qty = max(0, int(docked_mobile.get(sk, 0)))
        if qty <= 0:
            continue
        lo, hi, best_k = 0, qty, 0
        while lo <= hi:
            mid = (lo + hi) // 2
            if mid == 0:
                lo = 1
                continue
            cand = {**chosen, sk: mid}
            need = estimate_escape_fuel_spice(
                cand,
                origin_coords=target_planet.coords,
                dest_coords=dest_coords,
                researches=state.researches,
                specs=specs,
            )
            if need <= res_spice:
                best_k = mid
                lo = mid + 1
            else:
                hi = mid - 1
        if best_k > 0:
            chosen[sk] = best_k
    return chosen if fleet_cargo_capacity(chosen) > 0 else {}


def _resolve_escape_plan_with_fallbacks(
    state: GameState,
    cfg: StrategyConfig,
    target_planet: PlanetState,
    docked_mobile: dict[str, int],
    *,
    primary_dest: str,
    eff_now: float,
    locked_pids: frozenset[int] | set[int],
    weights: Mapping[str, float] | None,
) -> tuple[EscapeFlightPlan, int, int, int, float, str]:
    escape, est_fuel, min_launch_req = _evaluate_escape_for_dest(
        state, cfg, target_planet, docked_mobile, primary_dest, eff_now=eff_now, weights=weights
    )
    ships_note = ""
    if not escape.feasible and escape.ships and escape.total_capacity > 0:
        for cand_dest in _escape_candidate_destinations(
            state, target_planet, locked_pids=locked_pids, primary_dest=primary_dest
        ):
            if cand_dest == primary_dest:
                continue
            alt_esc, alt_fuel, alt_min = _evaluate_escape_for_dest(
                state, cfg, target_planet, docked_mobile, cand_dest, eff_now=eff_now, weights=weights
            )
            if alt_esc.feasible:
                escape, est_fuel, min_launch_req = alt_esc, alt_fuel, alt_min
                break
    res_spice = max(0, _safe_strategy_int(target_planet.resources.spice, 0))
    from backend.planner.eta import estimate_planet_hourly_economy

    spice_raw = estimate_planet_hourly_economy(state, target_planet).get("spice_per_hr", 0.0)
    spice_hr = max(0.0, float(spice_raw) if isinstance(spice_raw, (int, float)) else 0.0)
    if (
        not escape.feasible
        and escape.ships
        and escape.total_capacity > 0
        and res_spice > 0
        and (is_raid_colony_planet(target_planet) or spice_hr <= 0.0)
    ):
        for cand_dest in _escape_candidate_destinations(
            state, target_planet, locked_pids=locked_pids, primary_dest=primary_dest, primary_first=False
        ):
            if not (sub := _pick_fuel_feasible_ship_subset(state, target_planet, docked_mobile, cand_dest, res_spice)):
                continue
            sub_esc, sub_fuel, sub_min = _evaluate_escape_for_dest(
                state,
                cfg,
                target_planet,
                docked_mobile,
                cand_dest,
                eff_now=eff_now,
                weights=weights,
                ships_override=sub,
            )
            if sub_esc.feasible:
                escape, est_fuel, min_launch_req = sub_esc, sub_fuel, sub_min
                ships_note = format_escape_ships_note(sub)
                break
    return escape, est_fuel, min_launch_req, res_spice, spice_hr, ships_note


def _build_planet_hostile_escape_action(
    state: GameState,
    cfg: StrategyConfig,
    target_planet: PlanetState,
    primary_alert: FleetAlert,
    launch_now: bool,
    *,
    eff_now: float,
    locked_pids: frozenset[int] | set[int],
    weights: Mapping[str, float] | None,
    outbound_escape_origins: set[str],
) -> PlannedAction | None:
    if not launch_now:
        t_norm = normalize_coords(str(target_planet.coords or ""))
        if t_norm and t_norm in outbound_escape_origins:
            launch_now = True
    primary_dest = pick_escape_destination(state, target_planet, exclude_pids=locked_pids)
    docked_mobile = {
        k_s: qty
        for raw_k, raw_v in (target_planet.ships or {}).items()
        if (k_s := catalog.safe_key(raw_k).strip().lower()) != "s9"
        and (qty := catalog.cap_json_int(catalog.safe_int(raw_v, 0))) > 0
    }
    escape, est_fuel, min_launch_req, res_spice, spice_hr, ships_note = _resolve_escape_plan_with_fallbacks(
        state,
        cfg,
        target_planet,
        docked_mobile,
        primary_dest=primary_dest,
        eff_now=eff_now,
        locked_pids=locked_pids,
        weights=weights,
    )
    if not escape.ships or escape.total_capacity <= 0:
        return None
    if not escape.feasible:
        need_s = max(escape.needed_fuel_spice, est_fuel, min_launch_req)
        miss_s = max(1, need_s - res_spice)
        wait_s = (
            round(max(1.0, min(86_400.0 * 30.0, math.ceil(miss_s / (spice_hr / 3600.0)))), 1)
            if spice_hr > 0.0
            else None
        )
        return PlannedAction(
            priority="P0",
            kind="ESCAPE_FLIGHT",
            planet_id=target_planet.planet_id,
            planet_coords=_safe_strategy_str(target_planet.coords),
            target_name=f"Save -> {_safe_strategy_str(escape.target_coords)}",
            cost=Resources(),
            missing=Resources(spice=miss_s),
            wait_seconds=wait_s,
            reason=(
                f"P0 escape awaiting fuel: Not enough Spice — missing {fmt_compact_int(miss_s)} Spice "
                f"(need {fmt_compact_int(need_s)}, have {fmt_compact_int(res_spice)})"
            ),
            executable_now=False,
        )
    esc_rsn = f"{_safe_strategy_str(escape.reason)} {ships_note}".strip()
    rem_min = max(1, int(round((alert_remaining_seconds(primary_alert, now_ts=eff_now) or 0.0) / 60.0)))
    prefix = "Hub " if planet_has_docked_starbases(target_planet) else ""
    rsn = (
        esc_rsn
        if launch_now
        else f"{prefix}Escape scheduled at arrival minus 20 min ({rem_min} min to impact; watching): {esc_rsn}"
    )
    can_exec = bool(cfg.allow_fleetsave) if launch_now else False
    return PlannedAction(
        priority="P0",
        kind="ESCAPE_FLIGHT",
        planet_id=target_planet.planet_id,
        planet_coords=_safe_strategy_str(target_planet.coords),
        target_name=f"Save -> {_safe_strategy_str(escape.target_coords)}",
        cost=escape.cargo,
        reason=rsn,
        executable_now=can_exec,
    )


def append_hostile_escape_actions(
    state: GameState,
    active: PlanetState,
    cfg: StrategyConfig,
    actions: list[PlannedAction],
    *,
    now_ts: float | None = None,
) -> None:
    """Append P0 `ALERT_HOSTILE` + hub-first `ESCAPE_FLIGHT` actions for incoming hostile attacks."""
    eff_now = effective_now_ts(state, now_ts=now_ts)
    if not (attack_alerts := [a for a in (state.fleet_alerts or ()) if is_attack_alert_active(a, now_ts=eff_now)]):
        return
    del active
    hub_id = resolve_starbase_hub_planet_id(state)
    locked_pids = resolve_hostile_locked_planet_ids(state, now_ts=eff_now)
    weights = extract_escape_resource_weights(state)
    for alert in attack_alerts:
        targets = resolve_alert_target_planets(state, alert, hub_planet_id=hub_id)
        if (alert_planet := targets[0] if targets else state.active_planet()) is None:
            continue
        actions.append(
            PlannedAction(
                priority="P0",
                kind="ALERT_HOSTILE",
                planet_id=alert_planet.planet_id,
                planet_coords=_safe_strategy_str(alert_planet.coords),
                target_name="Escape flight / Fleet Save",
                reason=f"Hostile fleet detected: {_safe_strategy_str(alert.summary)}",
                executable_now=False,
            )
        )

    plan_targets, _ = plan_ready_escape_targets(state, now_ts=eff_now)
    outbound_escape_origins = {
        normalize_coords(str(getattr(q, "origin_coords", "") or ""))
        for q in (state.active_queues or ())
        if str(getattr(q, "category", "") or "").strip().lower() == "fleet"
        and "escape" in str(getattr(q, "name", "") or "").lower()
        and "↩" not in str(getattr(q, "name", "") or "")
        and "return" not in str(getattr(q, "detail", "") or "").lower()
    }
    for target_planet, primary_alert, launch_now in plan_targets:
        act = _build_planet_hostile_escape_action(
            state,
            cfg,
            target_planet,
            primary_alert,
            launch_now,
            eff_now=eff_now,
            locked_pids=locked_pids,
            weights=weights,
            outbound_escape_origins=outbound_escape_origins,
        )
        if act is not None:
            actions.append(act)


def hold_hostile_locked_fleet_actions(
    state: GameState,
    actions: Sequence[PlannedAction],
    *,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Drop non-escape fleet actions originating from or targeting planets under active/5m-post-impact lock."""
    if not (locked_pids := resolve_hostile_locked_planet_ids(state, now_ts=now_ts)):
        return list(actions)
    locked_coords = {
        c for p in (state.planets or ()) if p.planet_id in locked_pids and (c := normalize_coords(p.coords or ""))
    }
    kept: list[PlannedAction] = []
    for act in actions:
        if act.kind in _HOSTILE_LOCKED_FLEET_KINDS:
            if act.planet_id in locked_pids or normalize_coords(act.planet_coords or "") in locked_coords:
                continue
            dest_coords = extract_coords_from_text(str(act.target_name or ""))
            if (act.kind in ("TRANSPORT", "STATION") and act.target_id in locked_pids) or (
                dest_coords and dest_coords in locked_coords
            ):
                continue
        kept.append(act)
    return kept


def init_fleet_escape_and_save(
    state_for_plan: GameState,
    active: PlanetState,
    cfg: StrategyConfig,
    existing_plan: Sequence[PlannedAction],
    now_ts: float | None,
) -> list[PlannedAction]:
    """Build initial P0 escape, standing starbase save, and escape-recall fleet actions."""
    actions: list[PlannedAction] = []
    append_hostile_escape_actions(state_for_plan, active, cfg, actions, now_ts=now_ts)
    actions.extend(
        plan_standing_starbase_save_actions(
            state_for_plan, cfg, existing_plan=[*existing_plan, *actions], now_ts=now_ts
        )
    )
    actions.extend(plan_escape_recall_actions(state_for_plan, cfg, now_ts=now_ts))
    return actions


__all__ = [
    "_build_planet_hostile_escape_action",
    "append_hostile_escape_actions",
    "hold_hostile_locked_fleet_actions",
    "init_fleet_escape_and_save",
]
