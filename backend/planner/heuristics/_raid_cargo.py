"""Pure raid cargo sizing (12h marginal payback) and multi-yard Transmitter (`s3`) planner."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
import math

from backend.combat._loot_split import s3_unit_cost_value
from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.specs import plunder_percent_for_specs
from backend.core.coercion import coerce_finite_float
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.planner._late_game_policy import skip_priority_need_for_wait
from backend.planner.eta import compute_action_eta
from backend.planner.heuristics._common import (
    _resources_from_dict,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._end_date import (
    max_s3_before_end,
    raid_cargo_end_date_budget,
    raid_cargo_payback_clears,
)
from backend.planner.heuristics._raid_cargo_helpers import (
    _empire_cargo_hull_counts,
    _hub_starbase_metal_reserve,
    _lootable_now_for_state,
    _resolve_now_ts,
    _resolve_unit_offer_cost,
    _scan_shipyard_queues,
    hold_program_steps_for_p1_raid_cargo,
)
from backend.planner.heuristics._raid_cargo_helpers import (
    _max_units_in_48h as _max_units_in_48h,
)
from backend.planner.heuristics._raid_cargo_orders import (
    _eligible_cargo_yards,
    _fmt_compact_amount,
    empire_idle_docked_s3,
    idle_s3_exceeds_order,
    is_hub_slots_saturated,
)
from backend.planner.heuristics._raid_cargo_payback import evaluate_marginal_s3_need
from backend.planner.heuristics._types import AI_RAID_CARGO_TAG

_S3_ID, _S3_KEY, _S3_SLUG, _S3_NAME = 3, "s3", "transmitter", "Transmitter"
_MICRO_SYSTEM_ID, _SMALL_ORDER_MAX_QTY, _MIN_ORDER_QTY = 17, 10, 5
_RESERVE_PRIORITIES: frozenset[str] = frozenset({"P0", "P1"})
_RESERVE_KINDS: frozenset[str] = frozenset({"BUILD", "WAIT_RESOURCES", "RESEARCH", "BUILD_SHIP"})


@dataclass(frozen=True)
class RaidCargoPlan:
    """Computed raid cargo snapshot and optional multi-yard Transmitter (`s3`) build orders."""

    lootable_now: int
    cargo_have: int
    want: int
    s3_owned: int
    s3_queued: int | None
    block: int
    factory_busy: bool = False
    loot_per_cargo_per_hour: float = 0.0
    payback_hours: float | None = None
    planet_id: int | None = None
    order_qty: int = 0
    action: PlannedAction | None = None
    actions: tuple[PlannedAction, ...] = ()

    def to_summary(self) -> dict[str, object]:
        """Serialize measurement fields for `plan_eval_samples` and dashboard combat overview."""
        return {
            "lootable_now": int(self.lootable_now),
            "cargo_have": int(self.cargo_have),
            "want": int(self.want),
            "s3_owned": int(self.s3_owned),
            "s3_queued": int(self.s3_queued) if self.s3_queued is not None else None,
            "block": int(self.block),
            "factory_busy": bool(self.factory_busy),
            "loot_per_cargo_per_hour": (
                round(self.loot_per_cargo_per_hour, 6) if math.isfinite(self.loot_per_cargo_per_hour) else 0.0
            ),
            "payback_hours": (
                round(self.payback_hours, 2)
                if (self.payback_hours is not None and math.isfinite(self.payback_hours))
                else None
            ),
        }


def _max_affordable(resources: Resources, unit_cost: Resources) -> int:
    limit: int | None = None
    for rk in ("pig_iron", "metal", "kryptonite", "spice"):
        need = max(0, _safe_strategy_int(getattr(unit_cost, rk, 0), 0))
        if need <= 0:
            continue
        fit = max(0, _safe_strategy_int(getattr(resources, rk, 0), 0)) // need
        limit = fit if limit is None else min(limit, fit)
    return max(0, limit or 0)


def _wait_action_exceeds_limit(act: PlannedAction, max_wait_seconds: float, state: GameState | None) -> bool:
    if act.wait_seconds is None:
        return True
    wait_s = coerce_finite_float(act.wait_seconds, 0.0)
    if wait_s > max_wait_seconds + 1e-6:
        return True
    if (
        wait_s <= 0.0
        and not act.missing.is_zero()
        and _safe_strategy_str(act.wait_eta) == "Ready"
        and state is not None
    ):
        eta_ws = compute_action_eta(state, act).get("wait_seconds")
        return eta_ws is None or coerce_finite_float(eta_ws, 0.0) > max_wait_seconds + 1e-6
    return False


def _planet_next_build_reserve(
    planet: PlanetState,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
    *,
    max_wait_seconds: float | None = None,
    state: GameState | None = None,
) -> Resources:
    listed = [0, 0, 0, 0]
    skipped_long_wait = False
    kept_short_wait = False
    for act in existing_plan:
        if act.planet_id != planet.planet_id or act.priority not in _RESERVE_PRIORITIES:
            continue
        if act.kind not in _RESERVE_KINDS or act.cost.is_zero():
            continue
        if act.kind == "RESEARCH" and "running" in _safe_strategy_str(act.reason).lower():
            continue
        if act.kind == "WAIT_RESOURCES" and max_wait_seconds is not None:
            if _wait_action_exceeds_limit(act, max_wait_seconds, state):
                skipped_long_wait = True
                continue
            kept_short_wait = True
        mult = max(1, _safe_strategy_int(act.target_level, 1)) if act.kind == "BUILD_SHIP" else 1
        listed[0] += max(0, _safe_strategy_int(act.cost.pig_iron, 0)) * mult
        listed[1] += max(0, _safe_strategy_int(act.cost.metal, 0)) * mult
        listed[2] += max(0, _safe_strategy_int(act.cost.kryptonite, 0)) * mult
        listed[3] += max(0, _safe_strategy_int(act.cost.spice, 0)) * mult

    need_reserve = [0, 0, 0, 0]
    if isinstance(priority_resource_need, Mapping) and planet.planet_id in priority_resource_need:
        raw_need = priority_resource_need[planet.planet_id]
        if not skip_priority_need_for_wait(
            raw_need,
            max_wait_seconds=max_wait_seconds,
            skipped_long_wait=skipped_long_wait,
            kept_short_wait=kept_short_wait,
        ):
            need_res = (
                raw_need
                if isinstance(raw_need, Resources)
                else (_resources_from_dict(raw_need) if isinstance(raw_need, Mapping) else Resources())
            )
            if not need_res.is_zero():
                stock = planet.resources
                need_reserve = [
                    (max(0, stock.pig_iron) + max(0, need_res.pig_iron)) if need_res.pig_iron > 0 else 0,
                    (max(0, stock.metal) + max(0, need_res.metal)) if need_res.metal > 0 else 0,
                    (max(0, stock.kryptonite) + max(0, need_res.kryptonite)) if need_res.kryptonite > 0 else 0,
                    (max(0, stock.spice) + max(0, need_res.spice)) if need_res.spice > 0 else 0,
                ]
    return Resources(
        pig_iron=max(listed[0], need_reserve[0]),
        metal=max(listed[1], need_reserve[1]),
        kryptonite=max(listed[2], need_reserve[2]),
        spice=max(listed[3], need_reserve[3]),
    )


def _build_yard_orders(
    state: GameState,
    cfg: StrategyConfig,
    *,
    idle_yards: Sequence[tuple[PlanetState, bool]],
    additional_needed: int,
    lootable_now: int,
    cargo_have: int,
    per_s3_cargo: int,
    want: int,
    loot_rate: float,
    payback_hours: float | None,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
    ref_now: float,
    rem_end_h: float | None = None,
) -> tuple[PlannedAction, ...]:
    if not cfg.allow_shipyard or additional_needed <= 0 or not raid_cargo_payback_clears(payback_hours, rem_end_h):
        return ()

    idle_docked = empire_idle_docked_s3(state, cfg, now_ts=ref_now)
    orders: list[PlannedAction] = []
    remaining = additional_needed
    for yard, is_hub in idle_yards:
        if remaining <= 0:
            break
        if is_hub and is_hub_slots_saturated(state, yard, cfg):
            continue
        fit_end = max_s3_before_end(yard, state, rem_end_h, micro_id=_MICRO_SYSTEM_ID)
        if fit_end is not None and fit_end <= 0:
            continue
        tname, unit_cost = _resolve_unit_offer_cost(yard, _S3_ID, _S3_SLUG, _S3_NAME)
        if unit_cost.is_zero():
            continue
        reserve = _planet_next_build_reserve(yard, existing_plan, priority_resource_need)
        if is_hub:
            sb_metal = _hub_starbase_metal_reserve(state, cfg, yard, existing_plan, reserve, now_ts=ref_now)
            reserve = replace(reserve, metal=max(reserve.metal, sb_metal))
        surplus = reserve.missing(yard.resources)
        affordable = _max_affordable(surplus, unit_cost)
        cap_48h = _max_units_in_48h(state, yard, _S3_SLUG)
        batch_qty = min(remaining, _SMALL_ORDER_MAX_QTY, affordable, cap_48h)
        if fit_end is not None:
            batch_qty = min(batch_qty, fit_end)
        min_qty = min(_MIN_ORDER_QTY, remaining) if (fit_end is None or fit_end >= _MIN_ORDER_QTY) else 1
        if batch_qty < min_qty or idle_s3_exceeds_order(
            idle_docked, batch_qty, lootable_now=lootable_now, per_s3_cargo=per_s3_cargo
        ):
            continue
        reason = (
            f"{AI_RAID_CARGO_TAG} {batch_qty} Transmitters: lootable {_fmt_compact_amount(lootable_now)}, "
            f"cargo {_fmt_compact_amount(cargo_have)}, want {_fmt_compact_amount(want)}, "
            f"rate {loot_rate:.4g}/h, pays back in {payback_hours:.1f} h"
        )
        orders.append(
            PlannedAction(
                priority="P2",
                kind="BUILD_SHIP",
                planet_id=yard.planet_id,
                planet_coords=_safe_strategy_str(yard.coords),
                target_id=_S3_ID,
                target_name=tname,
                target_level=batch_qty,
                cost=unit_cost,
                missing=Resources(),
                reason=reason,
                executable_now=True,
            )
        )
        remaining -= batch_qty
    return tuple(orders)


def compute_raid_cargo_target(
    state: GameState,
    config: StrategyConfig | None = None,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    priority_resource_need: Mapping[int, object] | None = None,
    now_ts: float | None = None,
    resource_weights: Mapping[str, float] | None = None,
) -> RaidCargoPlan:
    """Compute empire Transmitter (`s3`) deficit via 12h marginal payback and idle multi-yard orders."""
    cfg = config or StrategyConfig()
    ref_now = _resolve_now_ts(state, now_ts)
    lootable_now = _lootable_now_for_state(state, cfg, now_ts=ref_now)
    hull_counts = _empire_cargo_hull_counts(state, config=cfg, now_ts=ref_now)
    s3_owned = hull_counts[_S3_KEY]
    specs = getattr(state, "specs", None)
    miner_spec = max(0, _safe_strategy_int((specs or {}).get("miner", 0), 0))
    plunder_pct = plunder_percent_for_specs(specs)
    cargo_have = fleet_cargo_capacity(hull_counts, miner_spec_level=miner_spec)
    per_s3_cargo = max(1, fleet_cargo_capacity({_S3_KEY: 1}, miner_spec_level=miner_spec))
    max_tx = max(0, _safe_strategy_int(getattr(cfg, "raid_cargo_max_transmitters", 600), 600))

    idle_yards, all_busy = _eligible_cargo_yards(state, cfg, now_ts=ref_now)
    first_yard = idle_yards[0][0] if idle_yards else None
    s3_queued, _chosen_busy, _wait_h = _scan_shipyard_queues(state, first_yard, config=cfg, now_ts=ref_now)
    queued_cnt = s3_queued if isinstance(s3_queued, int) else 0

    _tname, unit_cost = _resolve_unit_offer_cost(first_yard, _S3_ID, _S3_SLUG, _S3_NAME)
    unit_cost_mk = s3_unit_cost_value(unit_cost, resource_weights)

    rem_end_h, eff_pb_h = raid_cargo_end_date_budget(state, cfg, ref_now)
    if (
        not bool(getattr(cfg, "raid_cargo_auto", True))
        or s3_owned >= max_tx
        or (rem_end_h is not None and rem_end_h <= 0.0)
    ):
        settled_extra, additional, loot_rate, payback_hours = 0, 0, 0.0, None
    else:
        settled_extra, additional, loot_rate, payback_hours = evaluate_marginal_s3_need(
            state,
            cfg,
            ref_now=ref_now,
            lootable_now=lootable_now,
            cargo_have=cargo_have,
            per_s3_cargo=per_s3_cargo,
            unit_cost_mk=unit_cost_mk,
            s3_owned=s3_owned,
            s3_queued=queued_cnt,
            max_tx=max_tx,
            miner_spec=miner_spec,
            plunder_pct=plunder_pct,
            payback_horizon_h=eff_pb_h,
            resource_weights=resource_weights,
        )

    want = 0 if (lootable_now <= 0 and settled_extra == 0) else (cargo_have + settled_extra * per_s3_cargo)
    actions = _build_yard_orders(
        state,
        cfg,
        idle_yards=idle_yards,
        additional_needed=additional,
        lootable_now=lootable_now,
        cargo_have=cargo_have,
        per_s3_cargo=per_s3_cargo,
        want=want,
        loot_rate=loot_rate,
        payback_hours=payback_hours,
        existing_plan=existing_plan,
        priority_resource_need=priority_resource_need,
        ref_now=ref_now,
        rem_end_h=rem_end_h,
    )
    primary = actions[0] if actions else None
    return RaidCargoPlan(
        lootable_now=lootable_now,
        cargo_have=cargo_have,
        want=want,
        s3_owned=s3_owned,
        s3_queued=s3_queued,
        block=min(_SMALL_ORDER_MAX_QTY, additional) if additional > 0 else 0,
        factory_busy=all_busy,
        loot_per_cargo_per_hour=loot_rate,
        payback_hours=payback_hours,
        planet_id=primary.planet_id if primary is not None else (first_yard.planet_id if first_yard else None),
        order_qty=sum(max(0, _safe_strategy_int(a.target_level, 0)) for a in actions),
        action=primary,
        actions=actions,
    )


def summarize_raid_cargo(
    state: GameState,
    config: StrategyConfig | None = None,
    *,
    now_ts: float | None = None,
    resource_weights: Mapping[str, float] | None = None,
) -> dict[str, object]:
    """Return telemetry summary dict `{lootable_now, cargo_have, want, s3_owned, s3_queued, block, factory_busy}`."""
    return compute_raid_cargo_target(state, config, now_ts=now_ts, resource_weights=resource_weights).to_summary()


def plan_raid_cargo_actions(
    state: GameState,
    config: StrategyConfig | None = None,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    priority_resource_need: Mapping[int, object] | None = None,
    now_ts: float | None = None,
    resource_weights: Mapping[str, float] | None = None,
) -> list[PlannedAction]:
    """Return executable `BUILD_SHIP` actions for `s3` across idle qualified shipyards."""
    plan = compute_raid_cargo_target(
        state,
        config,
        existing_plan=existing_plan,
        priority_resource_need=priority_resource_need,
        now_ts=now_ts,
        resource_weights=resource_weights,
    )
    return list(plan.actions)


def plan_raid_cargo_action(
    state: GameState,
    config: StrategyConfig | None = None,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    priority_resource_need: Mapping[int, object] | None = None,
    now_ts: float | None = None,
) -> PlannedAction | None:
    """Return the first executable `BUILD_SHIP` action for `s3` when raid cargo expansion applies."""
    acts = plan_raid_cargo_actions(
        state, config, existing_plan=existing_plan, priority_resource_need=priority_resource_need, now_ts=now_ts
    )
    return acts[0] if acts else None


__all__ = [
    "RaidCargoPlan",
    "compute_raid_cargo_target",
    "hold_program_steps_for_p1_raid_cargo",
    "plan_raid_cargo_action",
    "plan_raid_cargo_actions",
    "summarize_raid_cargo",
]
