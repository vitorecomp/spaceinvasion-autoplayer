"""Shared `account_end_utc` guards, payback filters, and batch clamps for heuristic planners."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import re

from backend.combat.cargo import fleet_cargo_capacity
from backend.core import catalog
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.boost_prep import BOOST_PREP_REASON_PREFIX
from backend.core.config import StrategyConfig
from backend.core.economy_focus import effective_payback_window_days
from backend.core.event_rules import resolve_rubblefields_event_state
from backend.core.model import GameState, PlanetState, PlannedAction
from backend.core.ship_timing import (
    clamp_ship_quantity_for_end_date,
    max_ship_order_quantity_before_end,
    ship_unit_build_seconds,
)
from backend.core.shipyard_ledger import simulate_planet_shipyard_queue
from backend.planner import research_program
from backend.planner._spy_safety_research import SPY_SAFETY_REASON_PREFIX
from backend.planner._starbase_capacity import STARBASE_CAPACITY_PREFIX
from backend.planner._starbase_counts import STARBASE_SHIP_ID
from backend.planner.heuristics._common import (
    _norm_planet_type,
    _resolve_shipyard_targets,
    _safe_strategy_float,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._raid_cargo_payback import MARGINAL_PAYBACK_HOURS
from backend.planner.heuristics._types import WEAPONS_FACTORY

_PAYBACK_DAYS_BEFORE_RE = re.compile(r"\(payback\s+([0-9]+(?:\.[0-9]+)?)d\b", re.IGNORECASE | re.ASCII)
_PAYBACK_DAYS_AFTER_RE = re.compile(r"\(([0-9]+(?:\.[0-9]+)?)d\s+payback\b", re.IGNORECASE | re.ASCII)
_PAYBACK_HOURS_RE = re.compile(r"\(([0-9]+(?:\.[0-9]+)?)h(?:\s+Spice)?\s+payback\b", re.IGNORECASE | re.ASCII)
_RUBBLE_RECYCLER_ASSUMED_CYCLE_H: float = 4.0
_RUBBLE_RECYCLER_LOAD_FRACTION: float = 0.5


def extract_action_payback_days(reason: str) -> float | None:
    """Parse payback duration in days from AI-Planner or heuristic action reason text."""
    txt = str(reason or "")
    for pat in (_PAYBACK_DAYS_BEFORE_RE, _PAYBACK_DAYS_AFTER_RE):
        if (m_d := pat.search(txt)) is not None:
            return float(m_d.group(1))
    if (m_h := _PAYBACK_HOURS_RE.search(txt)) is not None:
        return float(m_h.group(1)) / 24.0
    return None


def is_action_blocked_by_end_date(
    act: PlannedAction,
    *,
    rem_end_h: float | None,
    teleporter_auto: bool = True,
) -> bool:
    """Return True when a waiting step fails ``rem_end_h`` while keeping Teleporter & capacity steps exempt."""
    if rem_end_h is None:
        return False
    if rem_end_h <= 0.0:
        return True
    rsn = _safe_strategy_str(act.reason)
    if act.kind in ("BUILD", "WAIT_RESOURCES") and (
        act.target_id == 18 or (act.target_id == 17 and (act.target_level or 0) <= 2 and teleporter_auto)
    ):
        return False
    if act.kind == "RESEARCH" and act.target_id == 14:
        return False
    if act.kind == "RESEARCH" and act.target_id == 7 and rsn.startswith(SPY_SAFETY_REASON_PREFIX):
        return False
    if rsn.startswith(STARBASE_CAPACITY_PREFIX):
        return False
    pb_days = extract_action_payback_days(rsn)
    return pb_days is not None and (pb_days * 24.0) > rem_end_h


def filter_plan_for_end_date(
    existing_plan: Sequence[PlannedAction],
    *,
    rem_end_h: float | None,
    teleporter_auto: bool = True,
) -> list[PlannedAction] | Sequence[PlannedAction]:
    """Filter ``existing_plan`` to omit non-exempt waiting steps dropped by ``rem_end_h``."""
    if rem_end_h is None:
        return existing_plan
    return [
        act
        for act in existing_plan
        if not is_action_blocked_by_end_date(act, rem_end_h=rem_end_h, teleporter_auto=teleporter_auto)
    ]


def arrives_before_end(flight_s: float, rem_end_h: float | None, *, round_trip: bool = True) -> bool:
    """Return True when one-way flight arrival clears before ``rem_end_h``."""
    if rem_end_h is None:
        return True
    div = 7200.0 if round_trip else 3600.0
    return (float(flight_s) / div) < rem_end_h - 1e-6


def rubble_recycler_payback_clears_before_end(
    state: GameState,
    config: StrategyConfig,
    rem_end_h: float,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True when active Rubblefields event Recyclers (`s11`) build and pay back inside ``rem_end_h``."""
    if rem_end_h <= 0.0 or not bool(resolve_rubblefields_event_state(state, config, now_ts=now_ts).get("active")):
        return False
    info = catalog.SHIPS.get("recycler") or catalog.resolve_unit("ships", "recycler") or {}
    base_cost = info.get("base_cost", {}) if isinstance(info, Mapping) else {}
    cost_sp = float(catalog.spice_equivalent(base_cost if isinstance(base_cost, Mapping) else {}))
    if cost_sp <= 0.0:
        return True
    miner_spec = max(0, _safe_strategy_int(getattr(getattr(state, "specializations", None), "miner", 0), 0))
    cap = max(1, _safe_strategy_int(fleet_cargo_capacity({"s11": 1}, miner_spec_level=miner_spec), 20_000))
    rate_sp_per_h = (float(cap) * _RUBBLE_RECYCLER_LOAD_FRACTION) / _RUBBLE_RECYCLER_ASSUMED_CYCLE_H
    payback_h = cost_sp / max(1.0, rate_sp_per_h)
    normal_yards = [p for p in (state.planets or ()) if _norm_planet_type(p) != "raid"]
    best_wf = max((p.building_level(WEAPONS_FACTORY) for p in normal_yards), default=1)
    best_b17 = max((p.building_level(17) for p in normal_yards), default=0)
    speedup = max(1.0, float(state.speedup_factor or 1.0))
    unit_s = ship_unit_build_seconds(11, wf_level=max(1, best_wf), micro_level=max(0, best_b17), speedup=speedup)
    build_h = (unit_s / 3600.0) if (unit_s is not None and unit_s > 0.0) else 0.0
    return (build_h + payback_h) <= rem_end_h + 1e-6


def resolve_end_date_shipyard_targets(
    state: GameState,
    config: StrategyConfig,
    *,
    now_ts: float | None = None,
    rem_end_h: float | None = None,
) -> dict[str, int]:
    """Stop static ``shipyard_targets`` quotas under ``account_end_utc`` except payback-clearing event hulls."""
    base = _resolve_shipyard_targets(config.shipyard_targets)
    eff_rem = rem_end_h if rem_end_h is not None else resolve_remaining_end_hours(state, config, now_ts=now_ts)
    if eff_rem is None:
        return base
    if eff_rem <= 0.0:
        return {}
    kept: dict[str, int] = {}
    rec_target = _safe_strategy_int(base.get("recycler", 0), 0)
    if rec_target > 0 and rubble_recycler_payback_clears_before_end(state, config, eff_rem, now_ts=now_ts):
        kept["recycler"] = rec_target
    return kept


def clamp_shipyard_target_for_end_date(
    order_qty: int,
    sid_num: int,
    planet: PlanetState,
    state: GameState,
    queued_hours: float,
    rem_end_h: float | None,
) -> int:
    """Clamp non-starbase shipyard batch quantity to finish strictly before ``rem_end_h``."""
    if rem_end_h is None:
        return order_qty
    return clamp_ship_quantity_for_end_date(
        order_qty,
        sid_num,
        wf_level=max(1, planet.building_level(WEAPONS_FACTORY)),
        micro_level=max(0, planet.building_level(17)),
        speedup=max(1.0, float(state.speedup_factor or 1.0)),
        queued_hours=queued_hours,
        rem_end_hours=rem_end_h,
    )


def fleet_research_fits_end_date(
    state: GameState,
    rk: str,
    target_lvl: int,
    active_res_inc: Mapping[str, int],
    *,
    lab_b8: int,
    rem_end_h: float | None,
    exempt_rkeys: set[str] | frozenset[str] = research_program.TELEPORTER_EXPERIMENT_EXEMPT_RESEARCH_KEYS,
) -> bool:
    """Return True when research ``rk`` is Teleporter-exempt or completes next level before ``rem_end_h``."""
    if rem_end_h is None or rk in exempt_rkeys:
        return True
    if rem_end_h <= 0.0:
        return False
    live = max(0, _safe_strategy_int((state.researches or {}).get(rk, 0), 0))
    next_lvl = live + active_res_inc.get(rk, 0) + 1
    if next_lvl > target_lvl:
        return False
    speedup = max(1.0, float(getattr(state, "speedup_factor", 1.0) or 1.0))
    return research_program.research_level_hours(lab_b8, speedup, rk, next_lvl) <= rem_end_h + 1e-6


def filter_desired_research_for_end_date(
    state: GameState,
    desired: dict[str, int],
    active_res_inc: Mapping[str, int],
    *,
    exempt_rkeys: set[str] | frozenset[str],
    rem_end_h: float | None,
    lab_b8: int,
) -> dict[str, int]:
    """Keep exempt research keys plus fleet targets finishing before ``rem_end_h``."""
    if rem_end_h is None:
        return desired
    return {
        rk: goal_lvl
        for rk, goal_lvl in desired.items()
        if fleet_research_fits_end_date(
            state, rk, goal_lvl, active_res_inc, lab_b8=lab_b8, rem_end_h=rem_end_h, exempt_rkeys=exempt_rkeys
        )
    }


def cap_hub_starbases_before_end(
    state: GameState,
    hub: PlanetState,
    *,
    cap_n: int,
    built_b9: int,
    built_b17: int,
    rem_end_h: float | None,
    ref_now: float,
) -> int:
    """Cap reserved hub starbases by the maximum quantity that can finish before ``rem_end_h``."""
    if rem_end_h is None:
        return cap_n
    hub_q = simulate_planet_shipyard_queue(state, hub, now_ts=ref_now)
    sp_raw = _safe_strategy_float(getattr(state, "speedup_factor", 1.0), 1.0)
    fit_end = max_ship_order_quantity_before_end(
        STARBASE_SHIP_ID,
        wf_level=built_b9,
        micro_level=built_b17,
        speedup=sp_raw if sp_raw > 0.0 else 1.0,
        queued_hours=hub_q.queued_hours,
        rem_end_hours=rem_end_h,
    )
    return min(cap_n, fit_end) if fit_end is not None else cap_n


def lender_end_date_limits(
    state: GameState,
    cfg: StrategyConfig,
    ref_now: float,
) -> tuple[float | None, float]:
    """Return ``(rem_end_h, max_payback_days)`` capped to ``account_end_utc``."""
    max_pb = max(0.0, effective_payback_window_days(cfg, default=14.0))
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=ref_now)
    if rem_end_h is not None and rem_end_h > 0.0:
        max_pb = min(max_pb, rem_end_h / 24.0) if max_pb > 0.0 else (rem_end_h / 24.0)
    return rem_end_h, max_pb


def resolve_hub_reserve_end_horizon(
    state: GameState,
    cfg: StrategyConfig,
    *,
    base_horizon_h: float,
    ref_now: float,
) -> tuple[float | None, float]:
    """Return ``(rem_end_h, capped_reserve_horizon_h)`` bounded by ``account_end_utc``."""
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=ref_now)
    horizon_h = min(base_horizon_h, rem_end_h) if rem_end_h is not None else base_horizon_h
    return rem_end_h, horizon_h


def pick_eligible_lender_step(
    dest: PlanetState,
    existing_plan: Sequence[PlannedAction],
    *,
    max_payback_days: float,
    teleporter_auto: bool = True,
) -> tuple[PlannedAction, bool, float | None, str] | None:
    """Pick the highest-priority eligible colony P1 step respecting ``max_payback_days`` and Teleporter exemptions."""
    best: tuple[PlannedAction, bool, float | None, str] | None = None
    for act in existing_plan:
        if act.planet_id != dest.planet_id or act.priority != "P1":
            continue
        if act.kind not in ("BUILD", "WAIT_RESOURCES") or act.executable_now or act.missing.is_zero():
            continue
        rsn = _safe_strategy_str(act.reason)
        if rsn.startswith(BOOST_PREP_REASON_PREFIX):
            continue
        is_cap = rsn.startswith(STARBASE_CAPACITY_PREFIX)
        tele_exempt = act.target_id == 18 or (act.target_id == 17 and (act.target_level or 0) <= 2 and teleporter_auto)
        pb_days = extract_action_payback_days(rsn)
        # Teleporter experiment exemption: keep Teleporter pair (`b18`, `b17<=2`) exempt from end-date payback cap.
        if (
            not is_cap
            and not tele_exempt
            and max_payback_days > 0.0
            and pb_days is not None
            and pb_days > max_payback_days
        ):
            continue
        base_name = _safe_strategy_str(act.target_name).strip() or "Upgrade"
        label = f"{base_name} {int(act.target_level)}" if act.target_level else base_name
        cand = (act, is_cap, pb_days, label)
        if is_cap:
            return cand
        if best is None:
            best = cand
    return best


def raid_cargo_end_date_budget(
    state: GameState,
    cfg: StrategyConfig,
    ref_now: float,
) -> tuple[float | None, float]:
    """Return ``(rem_end_h, effective_payback_horizon_h)`` for raid cargo ``s3`` expansion."""
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=ref_now)
    eff_pb_h = min(MARGINAL_PAYBACK_HOURS, rem_end_h) if rem_end_h is not None else MARGINAL_PAYBACK_HOURS
    return rem_end_h, eff_pb_h


def max_s3_before_end(
    yard: PlanetState,
    state: GameState,
    rem_end_h: float | None,
    *,
    micro_id: int,
) -> int | None:
    """Return max ``s3`` quantity that fits before ``rem_end_h`` on an idle yard, or ``None``."""
    if rem_end_h is None:
        return None
    sp = max(1.0, _safe_strategy_float(getattr(state, "speedup_factor", 1.0), 1.0))
    return max_ship_order_quantity_before_end(
        3,
        wf_level=max(1, yard.building_level(WEAPONS_FACTORY)),
        micro_level=max(0, min(60, yard.building_level(micro_id))),
        speedup=sp,
        queued_hours=0.0,
        rem_end_hours=rem_end_h,
    )


def raid_cargo_payback_clears(
    payback_hours: float | None,
    rem_end_h: float | None,
) -> bool:
    """Return True when raid cargo ``s3`` payback clears inside ``min(12h, rem_end_h)``."""
    eff_max_pb = min(MARGINAL_PAYBACK_HOURS, rem_end_h) if rem_end_h is not None else MARGINAL_PAYBACK_HOURS
    if rem_end_h is not None and rem_end_h <= 0.0:
        return False
    return payback_hours is not None and math.isfinite(payback_hours) and payback_hours <= eff_max_pb


__all__ = [
    "arrives_before_end",
    "cap_hub_starbases_before_end",
    "clamp_shipyard_target_for_end_date",
    "extract_action_payback_days",
    "filter_desired_research_for_end_date",
    "filter_plan_for_end_date",
    "fleet_research_fits_end_date",
    "is_action_blocked_by_end_date",
    "lender_end_date_limits",
    "max_s3_before_end",
    "pick_eligible_lender_step",
    "raid_cargo_end_date_budget",
    "raid_cargo_payback_clears",
    "resolve_end_date_shipyard_targets",
    "resolve_hub_reserve_end_horizon",
    "rubble_recycler_payback_clears_before_end",
]
