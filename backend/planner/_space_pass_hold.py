"""Smart claim-hold evaluator for timed Space Pass Assistant packs, Multi-Production, and Research Reductions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
import math
import time

from backend.core.catalog import building_level_stats
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.merchant_status import is_merchant_window_closed
from backend.core.model import GameState
from backend.parsing.trade import DEFAULT_TRADE_RATES
from backend.planner._merchant_inflow import (
    RECIPE_RESOURCE_KEYS,
    planet_shipyard_starbase_capacity_per_day,
    res_amount,
    spice_value,
)
from backend.planner._merchant_recipe import starbase_recipe_cost
from backend.planner._space_pass_rewards import (
    active_research_remaining_seconds,
    has_multi_production_reward,
    is_held_space_pass_reward,
    is_timed_assistant_reward,
    parse_research_reduction_seconds,
    resolve_task_deadline_window,
)
from backend.planner._starbase_counts import select_hub_planet
from backend.planner._starbase_pig_value import extract_ai_pig_metal_weights, merchant_pig_hold_rates

CLAIM_HOLD_CAPACITY_RATIO: float = 0.80
_STORAGE_HEADROOM_RATIO: float = 0.95
_METAL_STORAGE_ID: int = 12
_KRY_STORAGE_ID: int = 13


@dataclass(frozen=True)
class HubWindowCapacity:
    """Live Hub starbase conversion headroom for one 24h Merchant window."""

    yard_24h_s16: float
    m_cap_s16: float
    k_cap_s16: float
    paired_wh_s16: float
    window_capacity_s16: float
    convertible_s16: float
    next_metal_wh_added_s16: float


@dataclass(frozen=True)
class TaskClaimHoldDecision:
    """Claim-hold verdict for a completed held Space Pass reward task."""

    hold: bool
    reason: str
    latest_claim_ts: float | None
    latest_claim_utc: str | None
    task_end_ts: float | None
    pass_end_ts: float | None
    capacity: HubWindowCapacity
    override_dashboard_line: str | None = None

    @property
    def threshold_s16(self) -> float:
        return CLAIM_HOLD_CAPACITY_RATIO * self.capacity.window_capacity_s16

    @property
    def dashboard_line(self) -> str:
        if self.override_dashboard_line is not None:
            return self.override_dashboard_line
        return (
            f"this window can convert {self.capacity.window_capacity_s16:.1f} starbases; "
            f"one more Metal warehouse level would add {self.capacity.next_metal_wh_added_s16:.1f}"
        )


def _fmt_utc(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if ts is not None else None


def _resolve_rates(merchant_status: Mapping[str, object] | None) -> dict[str, float]:
    rates = dict(DEFAULT_TRADE_RATES)
    raw = merchant_status.get("rates") if isinstance(merchant_status, Mapping) else None
    if isinstance(raw, Mapping):
        for k in DEFAULT_TRADE_RATES:
            val = coerce_finite_float(raw.get(k), 0.0)
            if val > 0.0:
                rates[k] = val
    return rates


def compute_hub_assistant_window_capacity(
    state: GameState,
    cfg: StrategyConfig,
    *,
    merchant_status: Mapping[str, object] | None = None,
    ai_plan_result: Mapping[str, object] | None = None,
) -> HubWindowCapacity:
    """Compute live Hub 24h shipyard capacity, paired warehouse headroom `N`, convertible stock, and `M`."""
    hub_proto = select_hub_planet(state)
    hub = (
        next((p for p in state.planets if int(p.planet_id) == int(hub_proto.planet_id)), None)
        if hub_proto is not None
        else None
    )
    if hub is None:
        return HubWindowCapacity(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    yard_24h = planet_shipyard_starbase_capacity_per_day(state, hub, cfg, hub_pid=hub.planet_id)
    recipe = starbase_recipe_cost()
    m_lvl, k_lvl = hub.building_level(_METAL_STORAGE_ID), hub.building_level(_KRY_STORAGE_ID)
    m_cap = int(building_level_stats(_METAL_STORAGE_ID, m_lvl).get("storage_capacity") or 0) or max(
        0, int(hub.storage.metal)
    )
    k_cap = int(building_level_stats(_KRY_STORAGE_ID, k_lvl).get("storage_capacity") or 0) or max(
        0, int(hub.storage.kryptonite)
    )
    next_m_stat = int(building_level_stats(_METAL_STORAGE_ID, m_lvl + 1).get("storage_capacity") or 0)
    next_m_cap = next_m_stat if next_m_stat > 0 else (m_cap * 2 if m_cap > 0 else 0)

    m_cap_s16 = (float(m_cap) * _STORAGE_HEADROOM_RATIO) / float(recipe["metal"]) if m_cap > 0 else 0.0
    k_cap_s16 = (float(k_cap) * _STORAGE_HEADROOM_RATIO) / float(recipe["kryptonite"]) if k_cap > 0 else 0.0
    next_m_s16 = (float(next_m_cap) * _STORAGE_HEADROOM_RATIO) / float(recipe["metal"]) if next_m_cap > 0 else m_cap_s16
    paired_wh = min(m_cap_s16, k_cap_s16)
    next_paired = min(next_m_s16, k_cap_s16)

    rates = _resolve_rates(merchant_status)
    hold_all, _ = merchant_pig_hold_rates(extract_ai_pig_metal_weights(ai_plan_result, cfg), rates)
    conv_pig = 0 if hold_all else max(0, res_amount(hub.resources, "pig_iron") - max(0, int(cfg.merchant_pig_floor)))
    conv_spice = max(0, res_amount(hub.resources, "spice") - max(0, int(cfg.merchant_spice_reserve)))
    total_v = (
        spice_value("pig_iron", float(conv_pig), rates)
        + spice_value("metal", float(res_amount(hub.resources, "metal")), rates)
        + spice_value("kryptonite", float(res_amount(hub.resources, "kryptonite")), rates)
        + spice_value("spice", float(conv_spice), rates)
    )
    v_recipe = sum(spice_value(k, float(recipe[k]), rates) for k in RECIPE_RESOURCE_KEYS)
    conv_s16 = (total_v / v_recipe) if v_recipe > 0.0 else 0.0
    return HubWindowCapacity(
        yard_24h_s16=round(yard_24h, 3),
        m_cap_s16=round(m_cap_s16, 3),
        k_cap_s16=round(k_cap_s16, 3),
        paired_wh_s16=round(paired_wh, 3),
        window_capacity_s16=round(yard_24h + paired_wh, 3),
        convertible_s16=round(conv_s16, 3),
        next_metal_wh_added_s16=round(max(0.0, next_paired - paired_wh), 3),
    )


def _evaluate_boost_or_research_hold(
    state: GameState,
    task: Mapping[str, object],
    *,
    cap: HubWindowCapacity,
    task_end: float | None,
    pass_end: float | None,
    soft_ts: float | None,
    hard_ts: float | None,
    eff_now: float,
) -> TaskClaimHoldDecision:
    has_mp = has_multi_production_reward(task)
    red_s = parse_research_reduction_seconds(task) or 0.0
    active_rem_s = active_research_remaining_seconds(state, now_ts=eff_now)
    soft_utc, hard_utc = _fmt_utc(soft_ts), _fmt_utc(hard_ts)
    red_days = red_s / 86400.0
    reward_lbl = (
        f"multi-production + {red_days:.1f}d research cut"
        if (has_mp and red_s > 0.0)
        else ("multi-production" if has_mp else f"{red_days:.1f}d research reduction")
    )

    if hard_ts is not None and eff_now >= hard_ts:
        return TaskClaimHoldDecision(
            False,
            f"Hard release inside 12h of period end ({hard_utc})",
            hard_ts,
            hard_utc,
            task_end,
            pass_end,
            cap,
            override_dashboard_line=f"hard release reached ({hard_utc}); claiming {reward_lbl}",
        )
    if red_s > 0.0 and active_rem_s >= red_s and (not has_mp or (soft_ts is not None and eff_now >= soft_ts)):
        return TaskClaimHoldDecision(
            False,
            f"Active research ({active_rem_s / 3600.0:.1f}h) covers {red_days:.1f}d reduction",
            hard_ts if soft_ts is not None and eff_now >= soft_ts else soft_ts,
            hard_utc if soft_ts is not None and eff_now >= soft_ts else soft_utc,
            task_end,
            pass_end,
            cap,
            override_dashboard_line=f"active research covers {red_days:.1f}d reduction; claiming now",
        )
    if soft_ts is not None and eff_now >= soft_ts:
        if red_s <= 0.0:
            return TaskClaimHoldDecision(
                False,
                f"Inside 36h window ({soft_utc}); ready to claim multi-production",
                hard_ts,
                hard_utc,
                task_end,
                pass_end,
                cap,
                override_dashboard_line=f"within 36h of period end ({soft_utc}); claiming now",
            )
        return TaskClaimHoldDecision(
            True,
            f"Waiting for active research >= {red_days:.1f}d before hard release ({hard_utc})",
            hard_ts,
            hard_utc,
            task_end,
            pass_end,
            cap,
            override_dashboard_line=f"waiting for >= {red_days:.1f}d active research until {hard_utc or 'deadline'} (hard release)",
        )
    if soft_ts is None:
        return TaskClaimHoldDecision(
            False,
            f"No task end date parsed; releasing {reward_lbl}",
            None,
            None,
            task_end,
            pass_end,
            cap,
            override_dashboard_line=f"no end date parsed; claiming {reward_lbl}",
        )
    wait_txt = (
        f"holding {reward_lbl} until {soft_utc} (then needs >= {red_days:.1f}d research; hard release {hard_utc})"
        if red_s > 0.0
        else f"holding {reward_lbl} until {soft_utc} (hard release {hard_utc})"
    )
    return TaskClaimHoldDecision(
        True,
        f"Holding {reward_lbl} until {soft_utc}",
        hard_ts,
        hard_utc,
        task_end,
        pass_end,
        cap,
        override_dashboard_line=wait_txt,
    )


def evaluate_task_claim_hold(
    state: GameState,
    cfg: StrategyConfig,
    task: Mapping[str, object],
    *,
    space_pass_status: Mapping[str, object] | None = None,
    merchant_status: Mapping[str, object] | None = None,
    ai_plan_result: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> TaskClaimHoldDecision:
    """Evaluate whether a completed held Space Pass task must hold before claiming."""
    eff_now = float(now_ts) if isinstance(now_ts, (int, float)) and math.isfinite(float(now_ts)) else time.time()
    cap = compute_hub_assistant_window_capacity(
        state, cfg, merchant_status=merchant_status, ai_plan_result=ai_plan_result
    )
    task_end, pass_end, latest_ts, hard_ts = resolve_task_deadline_window(
        task, space_pass_status=space_pass_status, now_ts=eff_now
    )
    latest_utc = _fmt_utc(latest_ts)
    if not is_timed_assistant_reward(task) and (
        has_multi_production_reward(task) or parse_research_reduction_seconds(task) is not None
    ):
        return _evaluate_boost_or_research_hold(
            state,
            task,
            cap=cap,
            task_end=task_end,
            pass_end=pass_end,
            soft_ts=latest_ts,
            hard_ts=hard_ts,
            eff_now=eff_now,
        )

    m_active = bool(
        isinstance(merchant_status, Mapping) and merchant_status.get("active")
    ) and not is_merchant_window_closed(merchant_status, now_ts=eff_now)
    deadline_reached = latest_ts is not None and eff_now >= latest_ts
    threshold = CLAIM_HOLD_CAPACITY_RATIO * cap.window_capacity_s16
    capacity_ready = cap.yard_24h_s16 > 0.0 and cap.convertible_s16 >= threshold

    if m_active:
        return TaskClaimHoldDecision(
            True, "Merchant window already active", latest_ts, latest_utc, task_end, pass_end, cap
        )
    if cap.yard_24h_s16 <= 0.0 and not deadline_reached:
        return TaskClaimHoldDecision(
            True,
            "Holding until Hub starbase shipyard unlocks or 36h deadline",
            latest_ts,
            latest_utc,
            task_end,
            pass_end,
            cap,
        )
    if deadline_reached:
        return TaskClaimHoldDecision(
            False, "Within 36h of claim deadline", latest_ts, latest_utc, task_end, pass_end, cap
        )
    if capacity_ready:
        return TaskClaimHoldDecision(
            False,
            f"Stock >= 80% window capacity ({cap.convertible_s16:.1f}/{cap.window_capacity_s16:.1f} starbases)",
            latest_ts,
            latest_utc,
            task_end,
            pass_end,
            cap,
        )
    return TaskClaimHoldDecision(
        True,
        f"Holding until >= 80% window capacity ({cap.convertible_s16:.1f}/{cap.window_capacity_s16:.1f} starbases) or 36h deadline",
        latest_ts,
        latest_utc,
        task_end,
        pass_end,
        cap,
    )


def build_space_pass_claim_hold_summary(
    state: GameState,
    cfg: StrategyConfig,
    *,
    space_pass_status: Mapping[str, object] | None = None,
    merchant_status: Mapping[str, object] | None = None,
    ai_plan_result: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Return dashboard `claim_hold` summary for the next ready timed-assistant Space Pass task, or `None`."""
    if not isinstance(space_pass_status, Mapping):
        return None
    raw_tasks = space_pass_status.get("tasks")
    if not isinstance(raw_tasks, Sequence) or isinstance(raw_tasks, (str, bytes)):
        return None
    raw_claimed = space_pass_status.get("claimed_keys")
    claimed = (
        {str(k).strip().lower() for k in raw_claimed if isinstance(k, str) and k.strip()}
        if isinstance(raw_claimed, Sequence) and not isinstance(raw_claimed, (str, bytes))
        else set()
    )
    for task in raw_tasks:
        if not isinstance(task, Mapping) or bool(task.get("free_collected", False)):
            continue
        name = str(task.get("name") or "").strip()
        period = str(task.get("period") or "").strip()
        if not name or f"{' '.join(period.lower().split())}|{' '.join(name.lower().split())}" in claimed:
            continue
        done, goal = coerce_int(task.get("done"), -1), coerce_int(task.get("goal"), 0)
        if goal <= 0 or done < goal or not is_held_space_pass_reward(task):
            continue
        dec = evaluate_task_claim_hold(
            state,
            cfg,
            task,
            space_pass_status=space_pass_status,
            merchant_status=merchant_status,
            ai_plan_result=ai_plan_result,
            now_ts=now_ts,
        )
        raw_rew = task.get("free_rewards")
        rewards = (
            [str(r) for r in raw_rew if isinstance(r, str)]
            if isinstance(raw_rew, Sequence) and not isinstance(raw_rew, (str, bytes))
            else []
        )
        return {
            "held": dec.hold,
            "task_name": name,
            "period": period,
            "rewards": rewards,
            "reason": dec.reason,
            "latest_claim_ts": dec.latest_claim_ts,
            "latest_claim_utc": dec.latest_claim_utc,
            "convertible_starbases": dec.capacity.convertible_s16,
            "window_capacity_starbases": dec.capacity.window_capacity_s16,
            "yard_capacity_24h_starbases": dec.capacity.yard_24h_s16,
            "paired_warehouse_starbases": dec.capacity.paired_wh_s16,
            "next_metal_wh_starbases_added": dec.capacity.next_metal_wh_added_s16,
            "threshold_starbases": round(dec.threshold_s16, 3),
            "dashboard_line": dec.dashboard_line,
        }
    return None
