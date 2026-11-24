"""Pure raid cargo sizing and Transmitter (`s3`) auto-growth target planner."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.points import estimate_planet_hourly_economy
from backend.core import catalog
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.core.raid_ships import raid_hulls_docked
from backend.planner.heuristics._common import (
    _norm_planet_type,
    _resources_from_dict,
    _safe_strategy_float,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._raid_cargo_helpers import (
    _compute_raid_cargo_payback,
    _empire_cargo_hull_counts,
    _lootable_now_for_state,
    _resolve_now_ts,
    _resolve_s3_unit_build_hours,
    _scan_shipyard_queues,
    hold_program_steps_for_p1_raid_cargo,
)
from backend.planner.heuristics._types import AI_RAID_CARGO_TAG, WEAPONS_FACTORY

_S3_ID: int = 3
_S3_KEY: str = "s3"
_S3_SLUG: str = "transmitter"
_S3_NAME: str = "Transmitter"
_MICRO_SYSTEM_ID: int = 17
_BLOCK_SMALL: int = 40
_BLOCK_SMALL_THRESHOLD: int = 40
_BLOCK_LARGE: int = 20
_MIN_ORDER_QTY: int = 5
_PACKAGE_LIMIT_SECONDS: float = 48.0 * 3600.0
_MAX_PAYBACK_HOURS: float = 336.0
_RESERVE_PRIORITIES: frozenset[str] = frozenset({"P0", "P1"})
_RESERVE_KINDS: frozenset[str] = frozenset({"BUILD", "WAIT_RESOURCES", "RESEARCH", "BUILD_SHIP"})


@dataclass(frozen=True)
class RaidCargoPlan:
    """Computed raid cargo snapshot and optional Transmitter (`s3`) build order."""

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


def _fmt_compact_amount(value: int | float) -> str:
    if isinstance(value, int):
        v_i = max(0, value)
        if v_i >= 10**18:
            return f"{v_i // 1_000_000_000}B"
        val = float(v_i)
    else:
        val = max(0.0, float(value))
    if val >= 1_000_000_000.0:
        return f"{val / 1_000_000_000.0:.1f}B"
    if val >= 1_000_000.0:
        return f"{val / 1_000_000.0:.1f}M"
    if val >= 1_000.0:
        return f"{val / 1_000.0:.1f}k"
    return str(int(round(val)))


def _max_affordable(resources: Resources, unit_cost: Resources) -> int:
    limit: int | None = None
    for rk in ("pig_iron", "metal", "kryptonite", "spice"):
        need = max(0, _safe_strategy_int(getattr(unit_cost, rk, 0), 0))
        if need <= 0:
            continue
        have = max(0, _safe_strategy_int(getattr(resources, rk, 0), 0))
        fit = have // need
        limit = fit if limit is None else min(limit, fit)
    return max(0, limit or 0)


def _max_units_in_48h(state: GameState, planet: PlanetState, slug: str) -> int:
    info = catalog.resolve_unit("ships", slug) or {}
    base_s = _safe_strategy_float(info.get("base_build_time_s", 0.0), 0.0)
    if base_s <= 0.0:
        return 1_000_000_000
    wf_lvl = min(max(1, planet.building_level(WEAPONS_FACTORY)), 1_000_000)
    micro_lvl = max(0, min(60, planet.building_level(_MICRO_SYSTEM_ID)))
    econ = estimate_planet_hourly_economy(state, planet)
    speedup = max(1.0, _safe_strategy_float(econ.get("speedup_factor"), 1.0))
    divisor = max(1.0, float(wf_lvl) * float(2**micro_lvl) * speedup)
    per_ship_s = base_s / divisor
    if per_ship_s <= 0.0:
        return 1_000_000_000
    return max(0, int((_PACKAGE_LIMIT_SECONDS + 1e-9) // per_ship_s))


def _pick_raid_cargo_planet(state: GameState, cfg: StrategyConfig) -> PlanetState | None:
    active = state.active_planet()
    candidates: list[PlanetState] = [
        p
        for p in (getattr(state, "planets", ()) or ())
        if isinstance(p, PlanetState)
        and (cfg.allow_multi_planet or (active is not None and p.planet_id == active.planet_id))
        and _norm_planet_type(p) not in ("raid", "asteroid")
        and not catalog.missing_prerequisites("ships", _S3_SLUG, buildings=p.buildings, researches=state.researches)
    ]
    if not candidates:
        return None
    candidates.sort(
        key=lambda p: (
            -p.building_level(WEAPONS_FACTORY),
            -sum(raid_hulls_docked(p.ships).values()),
            0 if (active is not None and p.planet_id == active.planet_id) else 1,
            p.planet_id,
        )
    )
    return candidates[0]


def _planet_next_build_reserve(
    planet: PlanetState,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
) -> Resources:
    total = [0, 0, 0, 0]
    found_step = False
    for act in existing_plan:
        if act.planet_id != planet.planet_id or act.priority not in _RESERVE_PRIORITIES:
            continue
        if act.kind not in _RESERVE_KINDS or act.cost.is_zero():
            continue
        mult = max(1, _safe_strategy_int(act.target_level, 1)) if act.kind == "BUILD_SHIP" else 1
        total[0] += max(0, _safe_strategy_int(act.cost.pig_iron, 0)) * mult
        total[1] += max(0, _safe_strategy_int(act.cost.metal, 0)) * mult
        total[2] += max(0, _safe_strategy_int(act.cost.kryptonite, 0)) * mult
        total[3] += max(0, _safe_strategy_int(act.cost.spice, 0)) * mult
        found_step = True
    if found_step:
        return Resources(pig_iron=total[0], metal=total[1], kryptonite=total[2], spice=total[3])
    if isinstance(priority_resource_need, Mapping) and planet.planet_id in priority_resource_need:
        raw_need = priority_resource_need[planet.planet_id]
        need_res = (
            raw_need
            if isinstance(raw_need, Resources)
            else (_resources_from_dict(raw_need) if isinstance(raw_need, Mapping) else Resources())
        )
        if not need_res.is_zero():
            stock = planet.resources
            return Resources(
                pig_iron=(max(0, stock.pig_iron) + max(0, need_res.pig_iron)) if need_res.pig_iron > 0 else 0,
                metal=(max(0, stock.metal) + max(0, need_res.metal)) if need_res.metal > 0 else 0,
                kryptonite=(max(0, stock.kryptonite) + max(0, need_res.kryptonite)) if need_res.kryptonite > 0 else 0,
                spice=(max(0, stock.spice) + max(0, need_res.spice)) if need_res.spice > 0 else 0,
            )
    return Resources()


def _resolve_s3_offer_and_cost(chosen: PlanetState | None) -> tuple[str, Resources]:
    offers = (chosen.ship_offers or ()) if chosen is not None else ()
    offer = next((o for o in offers if o.unit_id == _S3_ID), None)
    info = catalog.resolve_unit("ships", _S3_SLUG) or {}
    unit_cost = (
        offer.cost
        if (offer is not None and not offer.cost.is_zero())
        else _resources_from_dict(info.get("base_cost", {}))
    )
    tname = (_safe_strategy_str(offer.name) if offer is not None else "") or _S3_NAME
    return tname, unit_cost


def _build_raid_cargo_order(
    state: GameState,
    cfg: StrategyConfig,
    chosen: PlanetState,
    *,
    target_name: str,
    unit_cost: Resources,
    block: int,
    lootable_now: int,
    cargo_have: int,
    want: int,
    loot_rate: float,
    payback_hours: float | None,
    wait_hours: float,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
) -> tuple[int, PlannedAction | None]:
    if payback_hours is None or not math.isfinite(payback_hours) or payback_hours > _MAX_PAYBACK_HOURS:
        return 0, None
    fast_hours = max(0.0, _safe_strategy_float(getattr(cfg, "raid_cargo_fast_payback_hours", 6.0), 6.0))
    cap_48h = _max_units_in_48h(state, chosen, _S3_SLUG)
    unit_h = _resolve_s3_unit_build_hours(state, chosen) if wait_hours > 0.0 else 0.0
    qty_b1 = min(block, cap_48h)
    eff_b1 = payback_hours + wait_hours + float(qty_b1) * unit_h
    if eff_b1 <= fast_hours:
        order_qty = qty_b1
        if order_qty < _MIN_ORDER_QTY:
            return 0, None
        total_cost = Resources(
            *(max(0, getattr(unit_cost, k)) * order_qty for k in ("pig_iron", "metal", "kryptonite", "spice"))
        )
        missing = chosen.resources.missing(total_cost)
        priority = "P1"
        executable_now = missing.is_zero() and not total_cost.is_zero()
    else:
        reserve = _planet_next_build_reserve(chosen, existing_plan, priority_resource_need)
        surplus = Resources(
            *(
                max(0, getattr(chosen.resources, k) - getattr(reserve, k))
                for k in ("pig_iron", "metal", "kryptonite", "spice")
            )
        )
        order_qty = min(block, _max_affordable(surplus, unit_cost), cap_48h)
        eff_b2 = payback_hours + wait_hours + float(order_qty) * unit_h
        if order_qty < _MIN_ORDER_QTY or eff_b2 > _MAX_PAYBACK_HOURS:
            return 0, None
        missing = Resources()
        priority = "P2"
        executable_now = True

    wait_note = f" (wait {wait_hours:.1f} h)" if wait_hours > 0.0 else ""
    reason = (
        f"{AI_RAID_CARGO_TAG} {order_qty} Transmitters: lootable {_fmt_compact_amount(lootable_now)}, "
        f"cargo {_fmt_compact_amount(cargo_have)}, want {_fmt_compact_amount(want)}, "
        f"rate {loot_rate:.4g}/h, pays back in {payback_hours:.1f} h{wait_note}"
    )
    return order_qty, PlannedAction(
        priority=priority,
        kind="BUILD_SHIP",
        planet_id=chosen.planet_id,
        planet_coords=_safe_strategy_str(chosen.coords),
        target_id=_S3_ID,
        target_name=target_name,
        target_level=order_qty,
        cost=unit_cost,
        missing=missing,
        reason=reason,
        executable_now=executable_now,
    )


def compute_raid_cargo_target(
    state: GameState,
    config: StrategyConfig | None = None,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    priority_resource_need: Mapping[int, object] | None = None,
    now_ts: float | None = None,
) -> RaidCargoPlan:
    """Compute empire Transmitter (`s3`) raid cargo deficit, payback, block target, planet, and order."""
    cfg = config or StrategyConfig()
    ref_now = _resolve_now_ts(state, now_ts)
    lootable_now = _lootable_now_for_state(state, cfg, now_ts=ref_now)
    hull_counts = _empire_cargo_hull_counts(state)
    s3_owned = hull_counts[_S3_KEY]
    miner_spec = max(0, _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0))
    cargo_have = fleet_cargo_capacity(hull_counts, miner_spec_level=miner_spec)

    fill_share = max(0.05, min(1.0, _safe_strategy_float(getattr(cfg, "raid_cargo_fill_share", 0.5), 0.5)))
    share_bps = max(500, min(10_000, int(round(fill_share * 10_000.0))))
    max_tx = max(0, _safe_strategy_int(getattr(cfg, "raid_cargo_max_transmitters", 600), 600))
    cap_ceiling = fleet_cargo_capacity(
        {"s1": hull_counts["s1"], "s2": hull_counts["s2"], "s3": max_tx},
        miner_spec_level=miner_spec,
    )
    scaled_loot = (lootable_now * share_bps + 5_000) // 10_000
    want = min(scaled_loot, cap_ceiling)
    per_s3_cargo = max(1, fleet_cargo_capacity({_S3_KEY: 1}, miner_spec_level=miner_spec))

    chosen = _pick_raid_cargo_planet(state, cfg)
    s3_queued, factory_busy, queue_wait_hours = _scan_shipyard_queues(state, chosen, now_ts=ref_now)

    auto_on = bool(getattr(cfg, "raid_cargo_auto", True))
    if not auto_on or lootable_now <= 0 or cargo_have >= want or s3_owned >= max_tx:
        block = 0
    else:
        raw_block = _BLOCK_SMALL if s3_owned < _BLOCK_SMALL_THRESHOLD else _BLOCK_LARGE
        needed = ((want - cargo_have) + per_s3_cargo - 1) // per_s3_cargo
        headroom = max(0, max_tx - s3_owned)
        queued_cnt = s3_queued if isinstance(s3_queued, int) else 0
        block = max(0, min(raw_block, headroom, needed) - queued_cnt)

    tname, unit_cost = _resolve_s3_offer_and_cost(chosen)
    unit_cost_mk = max(0, _safe_strategy_int(unit_cost.metal, 0)) + max(0, _safe_strategy_int(unit_cost.kryptonite, 0))
    loot_rate, payback_hours = _compute_raid_cargo_payback(
        state,
        ref_now=ref_now,
        lootable_now=lootable_now,
        cargo_have=cargo_have,
        block=block,
        per_s3_cargo=per_s3_cargo,
        unit_cost_mk=unit_cost_mk,
    )

    order_qty = 0
    action: PlannedAction | None = None
    wait_ok = (not factory_busy) or (queue_wait_hours is not None)
    if block >= _MIN_ORDER_QTY and chosen is not None and wait_ok and cfg.allow_shipyard:
        order_qty, action = _build_raid_cargo_order(
            state,
            cfg,
            chosen,
            target_name=tname,
            unit_cost=unit_cost,
            block=block,
            lootable_now=lootable_now,
            cargo_have=cargo_have,
            want=want,
            loot_rate=loot_rate,
            payback_hours=payback_hours,
            wait_hours=max(0.0, float(queue_wait_hours or 0.0)),
            existing_plan=existing_plan,
            priority_resource_need=priority_resource_need,
        )

    return RaidCargoPlan(
        lootable_now=lootable_now,
        cargo_have=cargo_have,
        want=want,
        s3_owned=s3_owned,
        s3_queued=s3_queued,
        block=block,
        factory_busy=factory_busy,
        loot_per_cargo_per_hour=loot_rate,
        payback_hours=payback_hours,
        planet_id=chosen.planet_id if chosen is not None else None,
        order_qty=order_qty,
        action=action,
    )


def summarize_raid_cargo(
    state: GameState,
    config: StrategyConfig | None = None,
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Return telemetry summary dict `{lootable_now, cargo_have, want, s3_owned, s3_queued, block, factory_busy}`."""
    return compute_raid_cargo_target(state, config, now_ts=now_ts).to_summary()


def plan_raid_cargo_action(
    state: GameState,
    config: StrategyConfig | None = None,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    priority_resource_need: Mapping[int, object] | None = None,
    now_ts: float | None = None,
) -> PlannedAction | None:
    """Return a single executable `BUILD_SHIP` action for `s3` when raid cargo expansion applies."""
    return compute_raid_cargo_target(
        state,
        config,
        existing_plan=existing_plan,
        priority_resource_need=priority_resource_need,
        now_ts=now_ts,
    ).action


__all__ = [
    "RaidCargoPlan",
    "compute_raid_cargo_target",
    "hold_program_steps_for_p1_raid_cargo",
    "plan_raid_cargo_action",
    "summarize_raid_cargo",
]
