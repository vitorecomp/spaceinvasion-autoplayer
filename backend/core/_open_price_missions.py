"""Mission-specific `open_price` valuation and exemption helpers shared by planner and preflight."""

from __future__ import annotations

from collections.abc import Mapping
import re
import time

from backend.core.coercion import coerce_finite_float, coerce_int, parse_game_int
from backend.core.colony_escape_reserve import is_colony_escape_reserve_station
from backend.core.hostile_alerts import resolve_hostile_locked_planet_ids
from backend.core.hub_convoy_policy import resolve_convoy_launch_reason
from backend.core.hub_drain import is_hub_surplus_recycler_station
from backend.core.model import GameState, PlannedAction, Resources
from backend.core.open_price import (
    OpenPriceVerdict,
    append_open_price_hold,
    evaluate_value_against_open_price,
    extract_open_price_economics,
    is_night_open_price_enabled,
    is_night_open_price_hour,
    is_research_supply_action,
    is_starbase_gather_station,
    resolve_open_price_weights,
    resolve_spy_conversion_rates,
)
from backend.core.starbase_value import StarbaseValueWeights, weighted_resource_value

_RPH_RE = re.compile(r"([0-9][0-9.,']*)\s*res/h", re.IGNORECASE)

_COMMANDER_CMDS: frozenset[str] = frozenset({"execute_next", "plan", ""})


def _raw_sum(resources: Resources | Mapping[str, object] | tuple[int, int, int, int] | None) -> float:
    if resources is None:
        return 0.0
    if isinstance(resources, Resources):
        return float(
            max(0, resources.pig_iron)
            + max(0, resources.metal)
            + max(0, resources.kryptonite)
            + max(0, resources.spice)
        )
    if isinstance(resources, tuple):
        return float(sum(max(0, int(v)) for v in resources[:4]))
    if isinstance(resources, Mapping):
        return float(sum(max(0, coerce_int(resources.get(k), 0)) for k in ("pig_iron", "metal", "kryptonite", "spice")))
    return 0.0


def _exempt_verdict(now_ts: float) -> OpenPriceVerdict:
    win = "night" if (is_night_open_price_enabled() and is_night_open_price_hour(now_ts)) else "day"
    return OpenPriceVerdict(
        allowed=True,
        exempt=True,
        active=False,
        window_label=win,
        open_price_wtd=0.0,
        value_wtd=0.0,
        value_raw=0.0,
    )


def _maybe_exempt_verdict(
    state: GameState | None,
    *,
    planet_id: int,
    cmd: str,
    priority: str,
    reason: str,
    is_tutorial: bool,
    now_ts: float,
    hostile_locked_pids: frozenset[int] | None,
    extra_exempt: bool = False,
) -> OpenPriceVerdict | None:
    if extra_exempt or str(cmd or "") not in _COMMANDER_CMDS or is_tutorial:
        return _exempt_verdict(now_ts)
    if state is not None and state.tutorial is not None and not state.tutorial.can_complete:
        return _exempt_verdict(now_ts)
    if str(priority or "").upper() == "P0":
        return _exempt_verdict(now_ts)
    low = str(reason or "").lower()
    if "standing save" in low or "manual queue" in low:
        return _exempt_verdict(now_ts)
    locked = hostile_locked_pids
    if locked is None and state is not None:
        locked = resolve_hostile_locked_planet_ids(state, now_ts=now_ts)
    if locked and int(planet_id or 0) in locked:
        return _exempt_verdict(now_ts)
    return None


def evaluate_recycle_open_price(
    state: GameState | None,
    *,
    planet_id: int = 0,
    known_debris: int,
    exp_rubble: int,
    debris_resources: tuple[int, int, int, int] | None = None,
    cmd: str = "execute_next",
    reason: str = "",
    is_tutorial: bool = False,
    now_ts: float | None = None,
    hostile_locked_pids: frozenset[int] | None = None,
) -> OpenPriceVerdict:
    """Evaluate a `RECYCLE` wave's `value_plan`-weighted harvest cargo against `open_price`."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    if (
        ex := _maybe_exempt_verdict(
            state,
            planet_id=planet_id,
            cmd=cmd,
            priority="P2",
            reason=reason,
            is_tutorial=is_tutorial,
            now_ts=eff_now,
            hostile_locked_pids=hostile_locked_pids,
        )
    ) is not None:
        return ex
    weights: StarbaseValueWeights = resolve_open_price_weights(state)
    if debris_resources is not None and sum(max(0, int(v)) for v in debris_resources) > 0:
        clean_deb = (
            max(0, int(debris_resources[0])),
            max(0, int(debris_resources[1])),
            max(0, int(debris_resources[2])),
            max(0, int(debris_resources[3])),
        )
        tot_d = float(sum(clean_deb))
        take = float(min(max(0, int(exp_rubble)), int(tot_d))) if exp_rubble > 0 else tot_d
        frac = take / tot_d if tot_d > 0.0 else 0.0
        val_wtd = frac * weighted_resource_value(clean_deb, weights)
        val_raw = take
    elif known_debris > 0:
        take = float(min(max(0, int(exp_rubble)), known_debris)) if exp_rubble > 0 else float(known_debris)
        # Battle debris without per-resource split is Pig iron + Metal only.
        avg_pm = 0.5 * (weights.pig_iron + weights.metal)
        val_wtd = take * avg_pm
        val_raw = take
    else:
        val_wtd = 0.0
        val_raw = 0.0
    return evaluate_value_against_open_price(
        state, kind="RECYCLE", value_wtd=val_wtd, value_raw=val_raw, now_ts=eff_now
    )


def evaluate_attack_open_price(
    state: GameState | None,
    *,
    planet_id: int = 0,
    plunder_res: Resources | Mapping[str, object] | tuple[int, int, int, int],
    cargo_cap: int | None = None,
    cmd: str = "execute_next",
    priority: str = "P2",
    reason: str = "",
    is_tutorial: bool = False,
    now_ts: float | None = None,
    hostile_locked_pids: frozenset[int] | None = None,
) -> OpenPriceVerdict:
    """Evaluate expected `ATTACK` plunder (weighted by `value_plan`) against `open_price`."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    if (
        ex := _maybe_exempt_verdict(
            state,
            planet_id=planet_id,
            cmd=cmd,
            priority=priority,
            reason=reason,
            is_tutorial=is_tutorial,
            now_ts=eff_now,
            hostile_locked_pids=hostile_locked_pids,
        )
    ) is not None:
        return ex
    weights = resolve_open_price_weights(state)
    tot_raw = _raw_sum(plunder_res)
    base_wtd = weighted_resource_value(plunder_res, weights) if tot_raw > 0.0 else 0.0
    if cargo_cap is not None and cargo_cap > 0 and tot_raw > float(cargo_cap):
        scale = float(cargo_cap) / tot_raw
        val_wtd = base_wtd * scale
        val_raw = float(cargo_cap)
    else:
        val_wtd = base_wtd
        val_raw = tot_raw
    return evaluate_value_against_open_price(state, kind="ATTACK", value_wtd=val_wtd, value_raw=val_raw, now_ts=eff_now)


def _resolve_overall_avg_battle_loot(state: GameState | None, weights: StarbaseValueWeights) -> tuple[float, float]:
    econ = extract_open_price_economics(state)
    wtd = coerce_finite_float(econ.get("avg_battle_loot_wtd"), 0.0)
    raw = coerce_finite_float(econ.get("avg_battle_loot_raw"), 0.0)
    if wtd > 0.0:
        return wtd, raw
    rs = state.raid_stats if (state is not None and isinstance(state.raid_stats, Mapping)) else {}
    ov = rs.get("overall") if isinstance(rs, Mapping) else None
    avg_l = ov.get("avg_loot") if isinstance(ov, Mapping) else None
    if isinstance(avg_l, Mapping) and (r := _raw_sum(avg_l)) > 0.0:
        return weighted_resource_value(avg_l, weights), r
    return 0.0, 0.0


def evaluate_spy_open_price(
    state: GameState | None,
    *,
    planet_id: int = 0,
    is_respy: bool,
    target_plunder_res: Resources | Mapping[str, object] | tuple[int, int, int, int] | None = None,
    target_avg_loot: Resources | Mapping[str, object] | tuple[int, int, int, int] | None = None,
    cmd: str = "execute_next",
    reason: str = "",
    is_tutorial: bool = False,
    now_ts: float | None = None,
    hostile_locked_pids: frozenset[int] | None = None,
) -> OpenPriceVerdict:
    """Evaluate `SPY` expected conversion loot (`conv * weighted_loot`) against `open_price`."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    if (
        ex := _maybe_exempt_verdict(
            state,
            planet_id=planet_id,
            cmd=cmd,
            priority="P2",
            reason=reason,
            is_tutorial=is_tutorial,
            now_ts=eff_now,
            hostile_locked_pids=hostile_locked_pids,
        )
    ) is not None:
        return ex
    weights = resolve_open_price_weights(state)
    conv_u, conv_r = resolve_spy_conversion_rates(state)
    conv = conv_r if is_respy else conv_u

    base_wtd = 0.0
    base_raw = 0.0
    if target_plunder_res is not None and (p_raw := _raw_sum(target_plunder_res)) > 0.0:
        base_wtd = weighted_resource_value(target_plunder_res, weights)
        base_raw = p_raw
    elif target_avg_loot is not None and (a_raw := _raw_sum(target_avg_loot)) > 0.0:
        base_wtd = weighted_resource_value(target_avg_loot, weights)
        base_raw = a_raw
    elif not is_respy:
        base_wtd, base_raw = _resolve_overall_avg_battle_loot(state, weights)

    return evaluate_value_against_open_price(
        state, kind="SPY", value_wtd=conv * base_wtd, value_raw=conv * base_raw, now_ts=eff_now
    )


def evaluate_transport_open_price(
    state: GameState | None,
    *,
    planet_id: int = 0,
    cargo: Resources | Mapping[str, object] | tuple[int, int, int, int],
    relieves_capped_storage: bool = False,
    cmd: str = "execute_next",
    priority: str = "P2",
    reason: str = "",
    is_tutorial: bool = False,
    now_ts: float | None = None,
    hostile_locked_pids: frozenset[int] | None = None,
) -> OpenPriceVerdict:
    """Evaluate `TRANSPORT` cargo weighted in `value_plan` units against `open_price`."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    is_res_supply = is_research_supply_action(kind="TRANSPORT", priority=priority, reason=reason)
    if (
        ex := _maybe_exempt_verdict(
            state,
            planet_id=planet_id,
            cmd=cmd,
            priority=priority,
            reason=reason,
            is_tutorial=is_tutorial,
            now_ts=eff_now,
            hostile_locked_pids=hostile_locked_pids,
            extra_exempt=bool(relieves_capped_storage or is_res_supply),
        )
    ) is not None:
        return ex
    weights = resolve_open_price_weights(state)
    val_raw = _raw_sum(cargo)
    val_wtd = weighted_resource_value(cargo, weights) if val_raw > 0.0 else 0.0
    return evaluate_value_against_open_price(
        state, kind="TRANSPORT", value_wtd=val_wtd, value_raw=val_raw, now_ts=eff_now
    )


def evaluate_station_open_price(
    state: GameState | None,
    *,
    planet_id: int = 0,
    station_rph: float = 0.0,
    is_exempt_station: bool = False,
    has_combat_need: bool = False,
    horizon_hours: float = 2.0,
    cmd: str = "execute_next",
    priority: str = "P2",
    reason: str = "",
    is_tutorial: bool = False,
    now_ts: float | None = None,
    hostile_locked_pids: frozenset[int] | None = None,
) -> OpenPriceVerdict:
    """Evaluate non-exempt `STATION` expected harvest/yield against `open_price`."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    if (
        ex := _maybe_exempt_verdict(
            state,
            planet_id=planet_id,
            cmd=cmd,
            priority=priority,
            reason=reason,
            is_tutorial=is_tutorial,
            now_ts=eff_now,
            hostile_locked_pids=hostile_locked_pids,
            extra_exempt=is_exempt_station,
        )
    ) is not None:
        return ex
    weights = resolve_open_price_weights(state)
    h = max(0.0, coerce_finite_float(horizon_hours, 2.0))
    val_raw = max(0.0, coerce_finite_float(station_rph, 0.0)) * h
    avg_pm = 0.5 * (weights.pig_iron + weights.metal)
    val_wtd = val_raw * avg_pm
    if has_combat_need:
        bl_wtd, bl_raw = _resolve_overall_avg_battle_loot(state, weights)
        if 2.0 * bl_wtd > val_wtd:
            val_wtd = 2.0 * bl_wtd
            val_raw = 2.0 * bl_raw
    return evaluate_value_against_open_price(
        state, kind="STATION", value_wtd=val_wtd, value_raw=val_raw, now_ts=eff_now
    )


def gate_transport_action_open_price(
    state: GameState | None,
    action: PlannedAction,
    cargo: Resources,
    *,
    relieves_capped_storage: bool = False,
    now_ts: float | None = None,
) -> PlannedAction:
    """Apply `open_price` check to a non-exempt `TRANSPORT` `PlannedAction`."""
    verdict = evaluate_transport_open_price(
        state,
        planet_id=action.planet_id,
        cargo=cargo,
        relieves_capped_storage=relieves_capped_storage,
        priority=action.priority,
        reason=action.reason,
        now_ts=now_ts,
    )
    return action if verdict.allowed else append_open_price_hold(action, verdict)


def evaluate_station_action_open_price(
    state: GameState | None,
    action: PlannedAction,
    *,
    has_combat_need: bool = False,
    horizon_hours: float = 2.0,
    cmd: str = "execute_next",
    now_ts: float | None = None,
) -> OpenPriceVerdict:
    """Evaluate a `STATION` action (`escape reserve`, `Hub surplus`, `gather`, and `combat support` aware)."""
    reason = str(action.reason or "")
    low = reason.lower()
    is_exempt = (
        is_colony_escape_reserve_station(action)
        or is_hub_surplus_recycler_station(action)
        or is_starbase_gather_station(action)
    )
    eff_combat = bool(has_combat_need or "combat support" in low)
    m = _RPH_RE.search(reason)
    st_rph = float(parse_game_int(m.group(1))) if m else 0.0
    return evaluate_station_open_price(
        state,
        planet_id=action.planet_id,
        station_rph=st_rph,
        is_exempt_station=is_exempt,
        has_combat_need=eff_combat,
        horizon_hours=horizon_hours,
        cmd=cmd,
        priority=action.priority,
        reason=action.reason,
        now_ts=now_ts,
    )


def gate_station_action_open_price(
    state: GameState | None,
    action: PlannedAction,
    *,
    has_combat_need: bool = False,
    horizon_hours: float = 2.0,
    now_ts: float | None = None,
) -> PlannedAction:
    """Apply `open_price` check to an ordinary `STATION` deployment (`escape reserve` / `Hub surplus` exempt)."""
    verdict = evaluate_station_action_open_price(
        state, action, has_combat_need=has_combat_need, horizon_hours=horizon_hours, now_ts=now_ts
    )
    return action if verdict.allowed else append_open_price_hold(action, verdict)


def resolve_convoy_open_price_or_launch(
    state: GameState,
    planet_id: int,
    load_res: Resources,
    load_tot: int,
    flight_s: float,
    reason: str,
    capped_relief: bool,
    now_ts: float | None,
) -> tuple[bool, str]:
    """Enforce `open_price` on Hub convoys before falling back to `night-pad (2)` launch policy."""
    eff_now = now_ts if now_ts is not None else getattr(state, "timestamp", None)
    op_verdict = evaluate_transport_open_price(
        state,
        planet_id=planet_id,
        cargo=load_res,
        relieves_capped_storage=capped_relief,
        now_ts=eff_now,
    )
    if not op_verdict.allowed:
        return False, f"{reason} {op_verdict.hold_reason}".strip()
    return resolve_convoy_launch_reason(
        reason, now_ts, getattr(state, "timestamp", None), flight_s, load_tot, capped_relief
    )


__all__ = [
    "evaluate_attack_open_price",
    "evaluate_recycle_open_price",
    "evaluate_spy_open_price",
    "evaluate_station_action_open_price",
    "evaluate_station_open_price",
    "evaluate_transport_open_price",
    "gate_station_action_open_price",
    "gate_transport_action_open_price",
    "resolve_convoy_open_price_or_launch",
]
