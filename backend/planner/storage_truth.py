"""Payback-gated warehouse sizing from landing stock and structural Starbase weights (`storage-truth`).

Shared by AI-planner reconciliation (`backend.planner.ai.live_reconcile`) and the heuristic overflow
guard (`backend.planner.heuristics._assembly_pre`) so both planner modes apply one rule:

1. **Landing stock (`pad + cargo unloading here`)**: returning friendly flights, own outbound
   `ESCAPE_FLIGHT`/standing saves (bouncing home), and outbound `TRANSPORT`/`STATION` headed here.
   Another planet's `ESCAPE_FLIGHT` targeted at this planet never unloads here and is excluded.
2. **Triggers**: landing stock >= capacity, OR pad >= `storage_warn_ratio * capacity`, OR <= 4 h
   until capacity with an active mine and no imminent spend of that resource due.
3. **Payback gate on full clearance cost**: sums warehouse upgrade costs from `cur + 1 .. L_need`
   against daily saved mine output valued with structural weights (max of live & trailing hub-truth,
   `0.05` floor while supply is short, Spice `~0` while hub Spice incl. holds > 20 SB-units), with a
   `2 h/day` floor so a fresh cap acts immediately.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
import math

from backend.core import catalog
from backend.core.coercion import coerce_finite_float, coerce_int, coerce_optional_int
from backend.core.config import StrategyConfig
from backend.core.model import (
    BuildingOffer,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
    is_building_allowed_on_planet_type,
    normalize_planet_type,
)
from backend.planner._boost_prep_plan import merge_boost_prep_warehouse_actions
from backend.planner._storage_truth_weights import (
    MAX_FLOAT_DIFF,
    RATE_KEY_BY_RESOURCE,
    RESOURCE_KEYS,
    STORAGE_DEFAULT_PAYBACK_DAYS,
    STORAGE_FRESH_CAP_FLOOR_HOURS_PER_DAY,
    STORAGE_HUB_SPICE_SURPLUS_SB_UNITS,
    STORAGE_HUB_SPICE_SURPLUS_WEIGHT_CAP,
    STORAGE_IMMINENT_CAP_HOURS,
    STORAGE_SHORT_SUPPLY_SB_UNITS,
    STORAGE_SHORT_SUPPLY_WEIGHT_FLOOR,
    STORAGE_TRAILING_HORIZON_HOURS,
    STORAGE_TRUTH_REASON_PREFIX,
    WAREHOUSE_BY_RESOURCE,
    compute_landing_cargo_by_planet,
    compute_structural_storage_weights,
    has_imminent_spend,
    res_amount,
    resolve_payback_days,
    resolve_warn_ratio,
    warehouse_clearance_cost_meq,
)
from backend.planner.eta import estimate_planet_hourly_economy

_MAX_WAREHOUSE_LEVEL: int = 20
_MAX_EXP_SHIFT: int = 40
_BASE_NATURAL_RATE_PER_HR: dict[str, float] = {"pig_iron": 20.0, "metal": 10.0}


@dataclass(frozen=True)
class StorageTruthDecision:
    """Payback-evaluated warehouse expansion candidate for one `(planet, resource)` pair."""

    planet_id: int
    resource: str
    warehouse_id: int
    warehouse_name: str
    current_level: int
    target_level: int
    clearance_level: int
    trigger: str
    pad_amount: int
    landing_amount: int
    effective_cap: int
    mine_rate_per_hour: float
    clearance_cost_meq: float
    daily_saved_meq: float
    payback_days: float
    approved: bool


def evaluate_planet_storage_truth(
    state: GameState,
    planet: PlanetState,
    cfg: StrategyConfig,
    *,
    weights: Mapping[str, float],
    starbase_active: bool,
    landing_for_planet: Resources | None = None,
    existing_plan: Sequence[PlannedAction] = (),
    in_flight_levels: Mapping[str, int] | None = None,
    capped_hours_per_day: Mapping[str, float] | None = None,
    storage_warn_ratio: float | None = None,
    allow_imminent_4h: bool = True,
) -> list[StorageTruthDecision]:
    """Evaluate all four resources on `planet` and return payback decisions for triggered warehouses."""
    if normalize_planet_type(planet) in ("asteroid", "raid"):
        return []
    fmax = coerce_int(planet.fields_max, 0)
    free_fields = max(0, fmax - coerce_int(planet.fields_used, 0)) if fmax > 0 else _MAX_WAREHOUSE_LEVEL
    if free_fields <= 0:
        return []

    warn_ratio = resolve_warn_ratio(cfg, storage_warn_ratio)
    warn_milli = int(round(warn_ratio * 1000))
    speedup = max(1.0, coerce_finite_float(getattr(state, "speedup_factor", 1.0), 1.0))
    max_pb_days = resolve_payback_days(cfg, starbase_active=starbase_active, speedup=speedup)
    econ = estimate_planet_hourly_economy(state, planet)
    in_fl = in_flight_levels or {}
    obs_cap_h = capped_hours_per_day or {}
    out: list[StorageTruthDecision] = []

    for rk in RESOURCE_KEYS:
        wh_id, wh_name = WAREHOUSE_BY_RESOURCE[rk]
        if not is_building_allowed_on_planet_type(planet, wh_id):
            continue
        cap_now = res_amount(planet.storage, rk)
        built_lvl = max(0, planet.building_level(wh_id))
        eff_lvl = max(built_lvl, coerce_int(in_fl.get(f"b{wh_id}"), 0))
        if cap_now <= 0 or eff_lvl >= _MAX_WAREHOUSE_LEVEL:
            continue
        eff_cap = cap_now << min(_MAX_EXP_SHIFT, max(0, eff_lvl - built_lvl))
        pad = res_amount(planet.resources, rk)
        land = pad + res_amount(landing_for_planet, rk)
        rate_hr = max(0.0, coerce_finite_float(econ.get(RATE_KEY_BY_RESOURCE[rk]), 0.0))

        trig_land = land >= eff_cap
        trig_pad = pad * 1000 >= eff_cap * warn_milli
        trig_soon = False
        if allow_imminent_4h and rate_hr > 0.0 and land < eff_cap and (eff_cap - land) <= MAX_FLOAT_DIFF:
            hours_to_cap = float(eff_cap - land) / rate_hr
            if hours_to_cap <= STORAGE_IMMINENT_CAP_HOURS and not has_imminent_spend(
                planet, rk, eff_cap, land, hours_to_cap, existing_plan, warn_ratio, landing_for_planet
            ):
                trig_soon = True
        if not (trig_land or trig_pad or trig_soon):
            continue

        trigger = "landing_cap" if trig_land else ("pad_warn" if trig_pad else "imminent_4h")
        lvl_need = eff_lvl + 1
        max_cap_l20 = cap_now << min(_MAX_EXP_SHIFT, max(0, _MAX_WAREHOUSE_LEVEL - built_lvl))
        if trig_land and (starbase_active or land < max_cap_l20):
            while lvl_need < _MAX_WAREHOUSE_LEVEL and (cap_now << min(_MAX_EXP_SHIFT, lvl_need - built_lvl)) <= land:
                lvl_need += 1
        eff_rate_hr = rate_hr
        if eff_rate_hr <= 0.0 and not starbase_active and (trig_land or trig_pad):
            eff_rate_hr = _BASE_NATURAL_RATE_PER_HR.get(rk, 0.0) * speedup
        cost_meq = warehouse_clearance_cost_meq(wh_id, eff_lvl, lvl_need, weights)
        capped_h_d = max(STORAGE_FRESH_CAP_FLOOR_HOURS_PER_DAY, max(0.0, coerce_finite_float(obs_cap_h.get(rk), 0.0)))
        daily_saved_meq = eff_rate_hr * capped_h_d * max(0.0, float(weights.get(rk, 0.0)))
        payback_d = (cost_meq / daily_saved_meq) if daily_saved_meq > 0.0 else float("inf")
        approved = (
            (lvl_need - eff_lvl) <= free_fields
            and eff_rate_hr > 0.0
            and math.isfinite(payback_d)
            and payback_d <= max_pb_days
        )
        out.append(
            StorageTruthDecision(
                planet_id=int(planet.planet_id),
                resource=rk,
                warehouse_id=wh_id,
                warehouse_name=wh_name,
                current_level=eff_lvl,
                target_level=eff_lvl + 1,
                clearance_level=lvl_need,
                trigger=trigger,
                pad_amount=pad,
                landing_amount=land,
                effective_cap=eff_cap,
                mine_rate_per_hour=rate_hr,
                clearance_cost_meq=cost_meq,
                daily_saved_meq=daily_saved_meq,
                payback_days=payback_d,
                approved=approved,
            )
        )
    return out


def format_storage_truth_reason(dec: StorageTruthDecision) -> str:
    """Format the human-readable `Storage truth:` action reason for `dec`."""
    label = dec.resource.replace("_", " ").title()
    safe_ratio = dec.effective_cap > 0 and dec.landing_amount <= MAX_FLOAT_DIFF and dec.effective_cap <= MAX_FLOAT_DIFF
    if dec.trigger == "landing_cap":
        pct = int(round(100.0 * dec.landing_amount / dec.effective_cap)) if safe_ratio else 100
        trig_txt = f"landing {catalog.fmt_compact_int(dec.landing_amount)} / {catalog.fmt_compact_int(dec.effective_cap)} ({pct}%)"
    elif dec.trigger == "pad_warn":
        pad_ok = dec.effective_cap > 0 and dec.pad_amount <= MAX_FLOAT_DIFF and dec.effective_cap <= MAX_FLOAT_DIFF
        pad_pct = int(round(100.0 * dec.pad_amount / dec.effective_cap)) if pad_ok else 100
        trig_txt = f"pad at {pad_pct}% of {catalog.fmt_compact_int(dec.effective_cap)}"
    else:
        hrs = max(0.0, float(dec.effective_cap - dec.landing_amount) / max(1.0, dec.mine_rate_per_hour))
        trig_txt = f"hits cap in {hrs:.1f}h (no spend due)"
    clr_txt = f" (clears to L{dec.clearance_level})" if dec.clearance_level > dec.target_level else ""
    return f"{STORAGE_TRUTH_REASON_PREFIX} {label} {trig_txt}{clr_txt} — payback {dec.payback_days:.2f}d"


def build_storage_truth_action(
    state: GameState,
    planet: PlanetState,
    dec: StorageTruthDecision,
    *,
    offers_by_id: Mapping[int, BuildingOffer],
    queue_full: bool,
    allow_multi_planet: bool,
    allow_build: bool = True,
) -> PlannedAction:
    """Materialize an approved `StorageTruthDecision` into a `P1` `BUILD` or `WAIT_RESOURCES` action."""
    is_remote = state.active_planet_id is not None and int(planet.planet_id) != int(state.active_planet_id)
    allow_planet = (not is_remote) or allow_multi_planet
    offer = offers_by_id.get(dec.warehouse_id)
    wiki_raw = catalog.building_cost(dec.warehouse_id, dec.target_level)
    wiki_cost = Resources(*(max(0, coerce_int(wiki_raw.get(rk), 0)) for rk in RESOURCE_KEYS))
    if offer is not None and coerce_optional_int(offer.target_level, dec.target_level) == dec.target_level:
        cost = offer.cost if not offer.cost.is_zero() else wiki_cost
        stale_ok = (not offer.can_build) and ("resource" in str(offer.status_text or "").lower()) and not cost.is_zero()
        can_exec = (
            allow_build
            and allow_planet
            and (not queue_full)
            and (bool(offer.can_build) or stale_ok)
            and planet.resources.can_afford(cost)
        )
        href = (str(offer.build_href) or None) if (can_exec and offer.can_build and offer.build_href) else None
    else:
        cost = wiki_cost
        can_live_verify = (
            is_remote
            or (not offers_by_id)
            or (offer is not None and coerce_int(offer.target_level, 0) < dec.target_level)
        )
        can_exec = (
            allow_build
            and allow_planet
            and (not queue_full)
            and can_live_verify
            and (not cost.is_zero())
            and planet.resources.can_afford(cost)
        )
        href = None
    reason = format_storage_truth_reason(dec)
    if not allow_build:
        reason += " (allow_build=false in Config)"
    elif not allow_planet:
        reason += " (multi-planet disabled)"
    elif queue_full:
        reason += " (build queue full)"
    return PlannedAction(
        priority="P1",
        kind="BUILD" if can_exec else "WAIT_RESOURCES",
        planet_id=int(planet.planet_id),
        planet_coords=str(planet.coords or ""),
        target_id=dec.warehouse_id,
        target_name=dec.warehouse_name,
        target_level=dec.target_level,
        cost=cost,
        missing=planet.resources.missing(cost),
        reason=reason,
        executable_now=can_exec,
        action_href=href,
    )


def plan_storage_truth_actions(
    state: GameState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    in_flight_buildings: Mapping[int, Mapping[str, int]] | None = None,
    planet_queue_counts: Mapping[int, int] | None = None,
    max_build_slots: int = 1,
    storage_warn_ratio: float | None = None,
    capped_hours_by_planet: Mapping[int, Mapping[str, float]] | None = None,
    exclude_planet_ids: Collection[int] = (),
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Emit payback-gated `P1` warehouse actions across all normal planets (AI & heuristic parity)."""
    landing = compute_landing_cargo_by_planet(state)
    weights, sb_active = compute_structural_storage_weights(
        state, cfg, existing_plan=existing_plan, landing_cargo=landing, now_ts=now_ts
    )
    existing_wh = {
        (int(a.planet_id), int(a.target_id))
        for a in existing_plan
        if a.kind in ("BUILD", "WAIT_RESOURCES") and a.target_id in (11, 12, 13, 14)
    }
    excluded = frozenset(int(p) for p in exclude_planet_ids)
    in_fl_map = in_flight_buildings or {}
    q_counts = planet_queue_counts or {}
    cap_h_map = capped_hours_by_planet or {}
    allow_multi = bool(getattr(cfg, "allow_multi_planet", True))
    allow_build = bool(getattr(cfg, "allow_build", True))
    actions: list[PlannedAction] = []

    for planet in state.planets or ():
        pid = int(planet.planet_id)
        if normalize_planet_type(planet) != "normal" or pid in excluded:
            continue
        if not allow_multi and state.active_planet_id is not None and pid != int(state.active_planet_id):
            continue
        decisions = evaluate_planet_storage_truth(
            state,
            planet,
            cfg,
            weights=weights,
            starbase_active=sb_active,
            landing_for_planet=landing.get(pid),
            existing_plan=existing_plan,
            in_flight_levels=in_fl_map.get(pid),
            capped_hours_per_day=cap_h_map.get(pid),
            storage_warn_ratio=storage_warn_ratio,
        )
        approved = [d for d in decisions if d.approved and (pid, d.warehouse_id) not in existing_wh]
        if not approved:
            continue
        approved.sort(
            key=lambda d: (0 if d.trigger == "landing_cap" else (1 if d.trigger == "pad_warn" else 2), d.payback_days)
        )
        offers = {int(o.building_id): o for o in (planet.building_offers or ()) if o.building_id is not None}
        q_full = coerce_int(q_counts.get(pid, 0), 0) >= max(1, int(max_build_slots))
        for dec in approved:
            actions.append(
                build_storage_truth_action(
                    state,
                    planet,
                    dec,
                    offers_by_id=offers,
                    queue_full=q_full,
                    allow_multi_planet=allow_multi,
                    allow_build=allow_build,
                )
            )
    return actions


def merge_storage_truth_actions(
    state: GameState,
    cfg: StrategyConfig,
    actions: list[PlannedAction],
    *,
    in_flight_buildings: Mapping[int, Mapping[str, int]] | None = None,
    planet_queue_counts: Mapping[int, int] | None = None,
    max_build_slots: int = 1,
    exclude_planet_ids: Collection[int] = (),
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Prepend approved `storage-truth` warehouse actions ahead of reconciled AI steps."""
    wh_acts = plan_storage_truth_actions(
        state,
        cfg,
        existing_plan=actions,
        in_flight_buildings=in_flight_buildings,
        planet_queue_counts=planet_queue_counts,
        max_build_slots=max_build_slots,
        exclude_planet_ids=exclude_planet_ids,
        now_ts=now_ts,
    )
    merged = [*wh_acts, *actions] if wh_acts else actions
    return merge_boost_prep_warehouse_actions(
        state,
        cfg,
        merged,
        in_flight_buildings=in_flight_buildings,
        planet_queue_counts=planet_queue_counts,
        max_build_slots=max_build_slots,
        exclude_planet_ids=exclude_planet_ids,
        now_ts=now_ts,
    )


__all__ = [
    "STORAGE_DEFAULT_PAYBACK_DAYS",
    "STORAGE_FRESH_CAP_FLOOR_HOURS_PER_DAY",
    "STORAGE_HUB_SPICE_SURPLUS_SB_UNITS",
    "STORAGE_HUB_SPICE_SURPLUS_WEIGHT_CAP",
    "STORAGE_IMMINENT_CAP_HOURS",
    "STORAGE_SHORT_SUPPLY_SB_UNITS",
    "STORAGE_SHORT_SUPPLY_WEIGHT_FLOOR",
    "STORAGE_TRAILING_HORIZON_HOURS",
    "STORAGE_TRUTH_REASON_PREFIX",
    "StorageTruthDecision",
    "build_storage_truth_action",
    "compute_landing_cargo_by_planet",
    "compute_structural_storage_weights",
    "evaluate_planet_storage_truth",
    "format_storage_truth_reason",
    "merge_storage_truth_actions",
    "plan_storage_truth_actions",
]
