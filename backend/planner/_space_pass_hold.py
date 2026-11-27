"""Smart claim-hold evaluator for timed Space Pass Merchant/Assistant packs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import math
import re
import time
from zoneinfo import ZoneInfo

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
from backend.planner._starbase_counts import select_hub_planet
from backend.planner._starbase_pig_value import extract_ai_pig_metal_weights, merchant_pig_hold_rates

_BERLIN_TZ = ZoneInfo("Europe/Berlin")
CLAIM_HOLD_DEADLINE_BUFFER_SECONDS: float = 36.0 * 3600.0
CLAIM_HOLD_CAPACITY_RATIO: float = 0.80
_STORAGE_HEADROOM_RATIO: float = 0.95
_METAL_STORAGE_ID: int = 12
_KRY_STORAGE_ID: int = 13

_TIMED_ASSISTANT_RE = re.compile(
    r"\b(?:assistant\s+pack|assistent(?:en)?[-\s]*paket|merchant(?:\s+(?:assistant|pack))?|handels?\s*assistent(?:en)?|händler|haendler)\b",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_DMY_DOT_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(?:(\d{4}))?")
_DM_WORD_RE = re.compile(r"\b(\d{1,2})\.?\s+([A-Za-zÄÖÜäöüß]+)(?:\s+(\d{4}))?", re.UNICODE)

_MONTH_MAP: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "januar": 1,
    "feb": 2,
    "february": 2,
    "februar": 2,
    "mar": 3,
    "march": 3,
    "märz": 3,
    "maerz": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "mai": 5,
    "jun": 6,
    "june": 6,
    "juni": 6,
    "jul": 7,
    "july": 7,
    "juli": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "okt": 10,
    "oktober": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
    "dez": 12,
    "dezember": 12,
}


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
    """Claim-hold verdict for a single completed timed-assistant Space Pass task."""

    hold: bool
    reason: str
    latest_claim_ts: float | None
    latest_claim_utc: str | None
    task_end_ts: float | None
    pass_end_ts: float | None
    capacity: HubWindowCapacity

    @property
    def threshold_s16(self) -> float:
        return CLAIM_HOLD_CAPACITY_RATIO * self.capacity.window_capacity_s16

    @property
    def dashboard_line(self) -> str:
        return (
            f"this window can convert {self.capacity.window_capacity_s16:.1f} starbases; "
            f"one more Metal warehouse level would add {self.capacity.next_metal_wh_added_s16:.1f}"
        )


def is_timed_assistant_reward(task: Mapping[str, object]) -> bool:
    """Return True only when `task.free_rewards` grants a timed Merchant/Assistant pack."""
    raw = task.get("free_rewards")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return False
    return any(isinstance(item, str) and bool(_TIMED_ASSISTANT_RE.search(item)) for item in raw)


def _infer_year_end_ts(month: int, day: int, explicit_year: int | None, ref_dt: datetime) -> float | None:
    years = [explicit_year] if explicit_year is not None else [ref_dt.year - 1, ref_dt.year, ref_dt.year + 1]
    best_ts: float | None = None
    best_dist = math.inf
    ref_ts = ref_dt.timestamp()
    for yr in years:
        try:
            end_dt = datetime(yr, month, day, tzinfo=_BERLIN_TZ) + timedelta(days=1)
        except ValueError:
            continue
        dist = abs(end_dt.timestamp() - ref_ts)
        if dist < best_dist:
            best_dist = dist
            best_ts = end_dt.timestamp()
    return best_ts


def parse_space_pass_task_end_ts(period: str, *, ref_ts: float) -> float | None:
    """Parse `period` (Europe/Berlin inclusive end day -> next 00:00) into UTC epoch seconds."""
    text = str(period or "").strip()
    if not text:
        return None
    ref_dt = datetime.fromtimestamp(ref_ts, tz=_BERLIN_TZ)
    if "daily" in text.lower() or "täglich" in text.lower():
        return (datetime(ref_dt.year, ref_dt.month, ref_dt.day, tzinfo=_BERLIN_TZ) + timedelta(days=1)).timestamp()
    candidates: list[float] = []
    for m in _ISO_DATE_RE.finditer(text):
        ts = _infer_year_end_ts(int(m.group(2)), int(m.group(3)), int(m.group(1)), ref_dt)
        if ts is not None:
            candidates.append(ts)
    for m in _DM_WORD_RE.finditer(text):
        month = _MONTH_MAP.get(m.group(2).strip().lower())
        if month is None:
            continue
        yr = int(m.group(3)) if m.group(3) else None
        ts = _infer_year_end_ts(month, int(m.group(1)), yr, ref_dt)
        if ts is not None:
            candidates.append(ts)
    for m in _DMY_DOT_RE.finditer(text):
        yr = int(m.group(3)) if m.group(3) else None
        ts = _infer_year_end_ts(int(m.group(2)), int(m.group(1)), yr, ref_dt)
        if ts is not None:
            candidates.append(ts)
    return max(candidates) if candidates else None


def resolve_space_pass_end_ts(space_pass_status: Mapping[str, object] | None) -> float | None:
    """Return season end timestamp from `read_ts + runtime.seconds` when available."""
    if not isinstance(space_pass_status, Mapping):
        return None
    read_ts = coerce_finite_float(space_pass_status.get("read_ts"), 0.0)
    runtime = space_pass_status.get("runtime")
    secs = coerce_int(runtime.get("seconds"), 0) if isinstance(runtime, Mapping) else 0
    return round(read_ts + float(secs), 3) if read_ts > 0.0 and secs > 0 else None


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
    """Evaluate whether a completed timed-assistant Space Pass task must hold before claiming."""
    eff_now = float(now_ts) if isinstance(now_ts, (int, float)) and math.isfinite(float(now_ts)) else time.time()
    cap = compute_hub_assistant_window_capacity(
        state, cfg, merchant_status=merchant_status, ai_plan_result=ai_plan_result
    )
    task_end = parse_space_pass_task_end_ts(str(task.get("period") or ""), ref_ts=eff_now)
    pass_end = resolve_space_pass_end_ts(space_pass_status)
    ends = [ts for ts in (task_end, pass_end) if ts is not None]
    earliest_end = min(ends) if ends else None
    latest_ts = round(earliest_end - CLAIM_HOLD_DEADLINE_BUFFER_SECONDS, 3) if earliest_end is not None else None
    latest_utc = (
        datetime.fromtimestamp(latest_ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if latest_ts is not None else None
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
        if goal <= 0 or done < goal or not is_timed_assistant_reward(task):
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
