"""Priced per-colony Blast furnace (`b2`) JIT-save value test (`furnace-duty`).

A Blast furnace may pause for a colony's Pig-iron step only when the step's weighted value brought
forward exceeds `1.5x` the weighted Metal forgone while the furnace is off:

    hours_brought_forward * step_value_per_hour >= metal_forgone * w_metal * 1.5

where `step_value_per_hour = weighted_step_cost / payback_hours` from the active AI plan (steps
with no payback figure count as `0`). Exemptions stay unchanged: energy-negative protection,
Metal warehouse full, manual-queue items, `P0` steps, and urgent energy steps (`b5`/`b6`) while
colony mines are throttled for energy.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
import math
import re

from backend.core.coords import normalize_coords
from backend.core.model import PlannedAction, Resources
from backend.planner._starbase_prices import PriceVec4, coerce_price_vector
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._furnace_starvation import (
    evaluate_starvation_bound,
    starvation_pause_cap_exceeded,
)
from backend.planner.heuristics._types import FUSION_PLANT, THERMOSOLAR_PLANT

JIT_SAVE_VALUE_RATIO: float = 1.5
HELD_SAVE_REASON_PREFIX: str = "[Furnace stays on:"
_ENERGY_STEP_IDS: frozenset[int] = frozenset({FUSION_PLANT, THERMOSOLAR_PLANT})
_DEFAULT_WEIGHTS: PriceVec4 = (0.0, 1.0, 1.0, 0.2)
_PAYBACK_DAYS_RE = re.compile(r"\bpayback\s+([0-9]+(?:\.[0-9]+)?)\s*d\b", re.IGNORECASE)
_PAYBACK_HOURS_RE = re.compile(r"\bpayback\s+([0-9]+(?:\.[0-9]+)?)\s*h\b", re.IGNORECASE)


@dataclass(frozen=True)
class JitValueContext:
    """Bundled plan valuation and per-colony context for the `1.5x` Blast furnace Pig-save test."""

    weights: PriceVec4 = _DEFAULT_WEIGHTS
    ai_plan_result: Mapping[str, object] | None = None
    energy_throttled: bool = False
    pig_unprofitable: bool = False
    held_save_sink: dict[int, tuple[PlannedAction | None, str]] | None = None
    funded_pig_pids: frozenset[int] = frozenset()
    ref_now: float = 0.0
    events_map: Mapping[int, object] | None = None


DEFAULT_JIT_VALUE_CTX: JitValueContext = JitValueContext()


@dataclass(frozen=True)
class JitSaveVerdict:
    """Result of the per-colony `1.5x` Blast furnace Pig-save value test."""

    allow_off: bool
    exempt: bool = False
    exempt_reason: str = ""
    cost_w: float = 0.0
    earn_w: float = 0.0
    hours_brought_forward: float = 0.0
    metal_forgone: float = 0.0
    held_reason: str = ""
    starvation_override: bool = False
    save_hours: float = 0.0
    off_reason: str = ""


def format_held_save_reason(cost_w: float, earn_w: float) -> str:
    """Format the canonical held-save tag: `[Furnace stays on: save costs X.XXM, earns Y.YYM]`."""
    c_m = max(0.0, cost_w) / 1_000_000.0
    e_m = max(0.0, earn_w) / 1_000_000.0
    return f"[Furnace stays on: save costs {c_m:.2f}M, earns {e_m:.2f}M]"


def extract_value_plan_weights(
    ai_plan_result: Mapping[str, object] | None,
    fallback_weights: Sequence[float] | None = None,
) -> PriceVec4:
    """Resolve `(w_pig, w_metal, w_kry, w_spice)` preferring `summary.value_plan.prices` -> `summary.prices`."""
    if isinstance(ai_plan_result, Mapping):
        summary = ai_plan_result.get("summary")
        if isinstance(summary, Mapping):
            vp = summary.get("value_plan")
            if isinstance(vp, Mapping):
                vec = coerce_price_vector(vp.get("prices"))
                if vec is not None:
                    return vec
            vec = coerce_price_vector(summary.get("prices"))
            if vec is not None:
                return vec
    fb = coerce_price_vector(fallback_weights)
    return fb if fb is not None else _DEFAULT_WEIGHTS


def _step_entity_key(step: PlannedAction) -> str:
    tid = _safe_strategy_int(step.target_id, 0)
    if tid <= 0:
        return ""
    if step.kind == "RESEARCH":
        return f"r{tid}"
    if step.kind in ("BUILD", "WAIT_RESOURCES"):
        return f"b{tid}"
    return ""


def _parse_payback_hours_from_reason(reason: object) -> float | None:
    txt = _safe_strategy_str(reason)
    if not txt:
        return None
    m_d = _PAYBACK_DAYS_RE.search(txt)
    if m_d is not None:
        days = _safe_strategy_float(m_d.group(1), 0.0)
        return (days * 24.0) if (math.isfinite(days) and days > 0.0) else None
    m_h = _PAYBACK_HOURS_RE.search(txt)
    if m_h is not None:
        hrs = _safe_strategy_float(m_h.group(1), 0.0)
        return hrs if (math.isfinite(hrs) and hrs > 0.0) else None
    return None


def _row_payback_hours(row: Mapping[str, object]) -> float | None:
    raw_h = row.get("payback_hours")
    if isinstance(raw_h, (int, float)) and not isinstance(raw_h, bool):
        hv = float(raw_h)
        if math.isfinite(hv) and hv > 0.0:
            return hv
    raw_d = row.get("payback_days")
    if isinstance(raw_d, (int, float)) and not isinstance(raw_d, bool):
        dv = float(raw_d)
        if math.isfinite(dv) and dv > 0.0:
            return dv * 24.0
    return None


def resolve_step_payback_hours(
    step: PlannedAction | None,
    ai_plan_result: Mapping[str, object] | None,
) -> float | None:
    """Look up a step's payback in hours from `ai_plan_result['steps']`, falling back to `step.reason`."""
    if step is None:
        return None
    ek = _step_entity_key(step)
    tgt_lvl = _safe_strategy_int(step.target_level, 0)
    step_coords = normalize_coords(step.planet_coords or "")
    raw_steps = ai_plan_result.get("steps") if isinstance(ai_plan_result, Mapping) else None
    if ek and isinstance(raw_steps, Sequence) and not isinstance(raw_steps, (str, bytes)):
        best_any_lvl: float | None = None
        for item in raw_steps:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("entity_key") or "").strip().lower() != ek:
                continue
            r_pid = _safe_strategy_int(item.get("planet_id"), 0)
            r_coords = normalize_coords(str(item.get("planet_coords") or ""))
            same_planet = (
                (r_pid > 0 and r_pid == step.planet_id)
                or (step_coords and r_coords == step_coords)
                or (step.kind == "RESEARCH" and r_pid == 0)
            )
            if not same_planet:
                continue
            pb_h = _row_payback_hours(item)
            if pb_h is None:
                continue
            r_lvl = _safe_strategy_int(item.get("target_level"), 0)
            if tgt_lvl > 0 and r_lvl == tgt_lvl:
                return pb_h
            if best_any_lvl is None:
                best_any_lvl = pb_h
        if best_any_lvl is not None:
            return best_any_lvl
    return _parse_payback_hours_from_reason(step.reason)


def weighted_step_cost(cost: Resources, weights: PriceVec4) -> float:
    """Compute weighted resource cost of `cost` under `(w_pig, w_metal, w_kry, w_spice)`."""
    return (
        max(0, _safe_strategy_int(getattr(cost, "pig_iron", 0), 0)) * max(0.0, float(weights[0]))
        + max(0, _safe_strategy_int(getattr(cost, "metal", 0), 0)) * max(0.0, float(weights[1]))
        + max(0, _safe_strategy_int(getattr(cost, "kryptonite", 0), 0)) * max(0.0, float(weights[2]))
        + max(0, _safe_strategy_int(getattr(cost, "spice", 0), 0)) * max(0.0, float(weights[3]))
    )


def is_jit_save_exempt(step: PlannedAction | None, *, energy_throttled: bool) -> tuple[bool, str]:
    """Return `(True, tag)` when `step` bypasses the `1.5x` Pig-save value test."""
    if step is None:
        return False, ""
    if step.priority == "P0":
        return True, "P0"
    if step.manual_queue_id is not None:
        return True, "manual_queue"
    if (
        energy_throttled
        and step.kind in ("BUILD", "WAIT_RESOURCES")
        and _safe_strategy_int(step.target_id, 0) in _ENERGY_STEP_IDS
    ):
        return True, "urgent_energy_throttled"
    return False, ""


def evaluate_jit_save_value(
    step: PlannedAction | None,
    *,
    gap_pig: float,
    gross_pig_hr: float,
    net_pig_on: float,
    local_b2_metal_per_hour: float,
    rem_h: float,
    weights: PriceVec4,
    ai_plan_result: Mapping[str, object] | None,
    energy_throttled: bool,
    ratio: float = JIT_SAVE_VALUE_RATIO,
    need_pig: float | None = None,
    pig_storage: int = 0,
    externally_funded_pig: bool = False,
    starvation_cap_exceeded: bool = False,
) -> JitSaveVerdict:
    """Evaluate whether pausing the local Blast furnace for `step` meets `1.5x` or the 24 h starvation bound."""
    exempt, ex_tag = is_jit_save_exempt(step, energy_throttled=energy_throttled)
    if exempt:
        return JitSaveVerdict(allow_off=True, exempt=True, exempt_reason=ex_tag)

    b2_m_hr = max(0.0, float(local_b2_metal_per_hour))
    w_metal = max(0.0, float(weights[1]))
    if b2_m_hr <= 0.0 or w_metal <= 0.0:
        return JitSaveVerdict(allow_off=True)

    pb_h = resolve_step_payback_hours(step, ai_plan_result)
    gap = max(0.0, float(gap_pig))
    rem = max(0.0, float(rem_h))
    bf_pig_hr = 2.0 * b2_m_hr
    if pb_h is None:
        ok_s, save_h, off_r = evaluate_starvation_bound(
            step,
            gap_pig=gap,
            need_pig=float(need_pig) if need_pig is not None else gap,
            gross_pig_hr=gross_pig_hr,
            net_pig_on=net_pig_on,
            bf_pig_hr=bf_pig_hr,
            rem_h=rem,
            pig_storage=pig_storage,
            externally_funded_pig=externally_funded_pig,
            cap_exceeded=starvation_cap_exceeded,
        )
        if ok_s:
            m_forg = b2_m_hr * save_h
            return JitSaveVerdict(
                True,
                cost_w=m_forg * w_metal,
                metal_forgone=m_forg,
                starvation_override=True,
                save_hours=save_h,
                off_reason=off_r,
            )
    step_val_hr = (
        (weighted_step_cost(step.cost, weights) / pb_h)
        if (step is not None and pb_h is not None and pb_h > 0.0)
        else 0.0
    )

    if gross_pig_hr <= 0.0:
        cost_w = b2_m_hr * w_metal
        return JitSaveVerdict(
            False, cost_w=cost_w, metal_forgone=b2_m_hr, held_reason=format_held_save_reason(cost_w, 0.0)
        )

    if net_pig_on > 0.0:
        t_off_h = gap / gross_pig_hr
        t_on_h = gap / net_pig_on
        off_h = max(0.0, min(t_off_h, (gap - net_pig_on * rem) / bf_pig_hr)) if bf_pig_hr > 0.0 else t_off_h
        hrs_fwd = max(0.0, t_on_h - max(rem, t_off_h))
        metal_forgone = b2_m_hr * off_h
        cost_w = metal_forgone * w_metal
        earn_w = hrs_fwd * step_val_hr
        allow = True if cost_w <= 0.0 else (earn_w >= cost_w * ratio)
        return JitSaveVerdict(
            allow,
            cost_w=cost_w,
            earn_w=earn_w,
            hours_brought_forward=hrs_fwd,
            metal_forgone=metal_forgone,
            held_reason="" if allow else format_held_save_reason(cost_w, earn_w),
        )

    eff_gap = gap if gap > 0.0 else max(0.0, -net_pig_on * rem)
    off_h = (eff_gap / gross_pig_hr) if gap > 0.0 else (min(rem, eff_gap / bf_pig_hr) if bf_pig_hr > 0.0 else rem)
    metal_forgone = b2_m_hr * (off_h if off_h > 0.0 else 1.0)
    cost_w = metal_forgone * w_metal
    if step_val_hr > 0.0:
        return JitSaveVerdict(
            True, cost_w=cost_w, earn_w=math.inf, hours_brought_forward=math.inf, metal_forgone=metal_forgone
        )
    return JitSaveVerdict(
        False, cost_w=cost_w, metal_forgone=metal_forgone, held_reason=format_held_save_reason(cost_w, 0.0)
    )


def evaluate_surplus_mode_pig_save(
    planet_id: int,
    step: PlannedAction | None,
    *,
    gap_pig: float,
    gross_pig_hr: float,
    net_pig_on: float,
    local_b2_metal_per_hour: float,
    rem_h: float,
    jit_ctx: JitValueContext,
    cur_b2_pct: int = 100,
    need_pig: float | None = None,
    pig_storage: int = 0,
    require_sb_plan: bool = True,
) -> tuple[bool, str]:
    """Return `(allow_off, reason)` (`off_reason` if allowed, `held_reason` if held) for colony Pig saves."""
    raw_plan = jit_ctx.ai_plan_result
    if require_sb_plan:
        summary = raw_plan.get("summary") if isinstance(raw_plan, Mapping) else None
        if not (
            isinstance(summary, Mapping)
            and str(summary.get("valuation") or "starbase").strip().lower() == "starbase"
            and summary.get("prices") is not None
        ):
            return True, ""
    g_hr = max(0.0, float(gross_pig_hr))
    cap_exc = starvation_pause_cap_exceeded(
        planet_id,
        step,
        cur_b2_pct=cur_b2_pct,
        gross_pig_hr=g_hr,
        ref_now=jit_ctx.ref_now,
        events_map=jit_ctx.events_map,
    )
    verdict = evaluate_jit_save_value(
        step,
        gap_pig=max(0.0, float(gap_pig)),
        gross_pig_hr=g_hr,
        net_pig_on=net_pig_on,
        local_b2_metal_per_hour=local_b2_metal_per_hour,
        rem_h=max(0.0, float(rem_h)),
        weights=jit_ctx.weights,
        ai_plan_result=raw_plan,
        energy_throttled=jit_ctx.energy_throttled,
        need_pig=need_pig,
        pig_storage=pig_storage,
        externally_funded_pig=(planet_id in jit_ctx.funded_pig_pids),
        starvation_cap_exceeded=cap_exc,
    )
    if verdict.allow_off:
        return True, verdict.off_reason
    if jit_ctx.held_save_sink is not None and verdict.held_reason:
        jit_ctx.held_save_sink[planet_id] = (step, verdict.held_reason)
    return False, verdict.held_reason


def annotate_held_save_step(
    ai_actions: Sequence[PlannedAction],
    step: PlannedAction | None,
    held_reason: str,
) -> None:
    """Append `held_reason` onto the matching waiting step in `ai_actions` when mutable."""
    if not held_reason or step is None or not isinstance(ai_actions, list):
        return
    for idx, act in enumerate(ai_actions):
        if act is step or (
            act.planet_id == step.planet_id
            and act.kind == step.kind
            and act.target_id == step.target_id
            and act.target_level == step.target_level
            and not act.executable_now
        ):
            if HELD_SAVE_REASON_PREFIX not in _safe_strategy_str(act.reason):
                ai_actions[idx] = replace(act, reason=f"{act.reason} {held_reason}")
            return


__all__ = [
    "DEFAULT_JIT_VALUE_CTX",
    "HELD_SAVE_REASON_PREFIX",
    "JIT_SAVE_VALUE_RATIO",
    "JitSaveVerdict",
    "JitValueContext",
    "annotate_held_save_step",
    "evaluate_jit_save_value",
    "evaluate_surplus_mode_pig_save",
    "extract_value_plan_weights",
    "format_held_save_reason",
    "is_jit_save_exempt",
    "resolve_step_payback_hours",
    "weighted_step_cost",
]
