"""Pure phase resolution and live-boost furnace lock helpers for `boost-prep` (Page 18).

Never activates any Bonus Inventory item; strictly computes preparation phases, dynamic 24 h x5
warehouse targets, and read-only readiness summaries from live state and `economy_stacking_state`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import re
import time

from backend.core._boost_prep_warehouses import (
    BOOST_PREP_DURATION_HOURS,
    BOOST_PREP_FACTOR,
    BOOST_PREP_SPICE_CLIFF_WARN_RATIO,
    BOOST_PREP_WAREHOUSE_MIN_ROI,
    BoostPrepWarehouseNeed,
    collect_boost_prep_warnings,
    compute_boost_prep_warehouse_needs,
    hub_spice_fill_pct_for_state,
)
from backend.core.account_end import parse_account_end_utc_ts
from backend.core.coercion import coerce_int, coerce_optional_finite_float
from backend.core.model import GameState, normalize_planet_type

BOOST_PREP_FORECAST_LEAD_HOURS: float = 48.0
BOOST_PREP_WAREHOUSE_LEAD_HOURS: float = 24.0
BOOST_PREP_DRAIN_LEAD_HOURS: float = 4.0
BOOST_PREP_FURNACE_PRESPIN_HOURS: float = 0.5
BOOST_PREP_ABORT_GRACE_HOURS: float = 1.0
BOOST_PREP_ABORT_OBS_MIN_HOURS: float = 0.25
BOOST_PREP_REASON_PREFIX: str = "Boost-Prep (x5):"
BOOST_PREP_META_KEY: str = "boost_prep_state"
ECONOMY_STACKING_META_KEY: str = "economy_stacking_state"
BOOST_PREP_NOTIFICATION_CATEGORY: str = "boost_prep"

_HMS_RE = re.compile(r"(?:(\d+)\s*[dDtT]\s*)?(\d{1,2}):(\d{2})(?::(\d{2}))?")


@dataclass(frozen=True)
class BoostPrepPhase:
    """Resolved deterministic boost-prep schedule and live-boost lock state."""

    phase: str
    target_utc: str
    target_ts: float | None
    hours_to_start: float | None
    stacking_outcome: str
    prep_mode: str
    live_boost_active: bool
    live_boost_bucket: str
    live_boost_expires_ts: float | None
    warehouses_active: bool
    furnace_lock_active: bool
    abort_released: bool
    t30_notify_due: bool


def extract_economy_stacking_state(state: object) -> Mapping[str, object]:
    """Return attached `economy_stacking_state` dict from `state.raid_stats`, or `{}`."""
    rs = getattr(state, "raid_stats", None)
    if isinstance(rs, Mapping):
        raw = rs.get(ECONOMY_STACKING_META_KEY)
        if isinstance(raw, Mapping):
            return raw
    return {}


def resolve_stacking_outcome(stacking_state: Mapping[str, object] | None) -> str:
    """Extract normalized stacking-check verdict (`1A`, `1B`, `2`, `inconclusive`, or `unknown`)."""
    if not isinstance(stacking_state, Mapping):
        return "unknown"
    last_res = stacking_state.get("last_result")
    raw = str(last_res.get("outcome") or "").strip() if isinstance(last_res, Mapping) else ""
    up = raw.upper()
    if up in ("1A", "1B", "2"):
        return up
    return "inconclusive" if raw.lower() == "inconclusive" else "unknown"


def _parse_timer_seconds(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) and val > 0.0 else None
    txt = str(raw).strip()
    if not txt or txt.lower() in ("null", "none", "false", "0"):
        return None
    if txt.isdigit():
        iv = int(txt)
        return float(iv) if iv > 0 else None
    m = _HMS_RE.search(txt)
    if m is None:
        return None
    total = (
        int(m.group(1) or 0) * 86400 + int(m.group(2) or 0) * 3600 + int(m.group(3) or 0) * 60 + int(m.group(4) or 0)
    )
    return float(total) if total > 0 else None


def resolve_post_start_inactive_eco_ts(stacking_state: Mapping[str, object] | None) -> float | None:
    """Return latest timestamp where an `internalEconomy` read observed NO active multi-production."""
    if not isinstance(stacking_state, Mapping):
        return None
    candidates: list[float] = []
    direct = coerce_optional_finite_float(stacking_state.get("last_inactive_eco_ts"))
    if direct is not None and direct > 0.0:
        candidates.append(direct)
    baseline = stacking_state.get("baseline")
    if isinstance(baseline, Mapping):
        b_ts = coerce_optional_finite_float(baseline.get("recorded_ts"))
        if b_ts is not None and b_ts > 0.0:
            candidates.append(b_ts)
    return max(candidates) if candidates else None


def resolve_live_multi_prod_active(
    stacking_state: Mapping[str, object] | None,
    now_ts: float,
) -> tuple[bool, str, float | None]:
    """Return `(is_active, bucket, expires_ts)` from `economy_stacking_state` timers and detections."""
    if not isinstance(stacking_state, Mapping):
        return False, "", None
    inactive_ts = resolve_post_start_inactive_eco_ts(stacking_state)
    best_exp: float | None = None
    best_bucket = ""

    def _consider_eco(eco: object, rec_ts: float | None) -> None:
        nonlocal best_exp, best_bucket
        if not isinstance(eco, Mapping) or rec_ts is None or rec_ts <= 0.0:
            return
        if inactive_ts is not None and inactive_ts > rec_ts + 1.0:
            return
        for key, bkt in (("prod_left", "normal"), ("event_left", "event")):
            rem_s = _parse_timer_seconds(eco.get(key))
            if rem_s is not None and (rec_ts + rem_s) > now_ts and (best_exp is None or (rec_ts + rem_s) > best_exp):
                best_exp, best_bucket = rec_ts + rem_s, bkt

    last_res = stacking_state.get("last_result")
    if isinstance(last_res, Mapping):
        after_r = last_res.get("after_reading")
        if isinstance(after_r, Mapping):
            _consider_eco(after_r.get("eco_overview"), coerce_optional_finite_float(last_res.get("checked_ts")))
    last_eco = stacking_state.get("last_eco_overview")
    if isinstance(last_eco, Mapping):
        _consider_eco(last_eco, coerce_optional_finite_float(last_eco.get("recorded_ts")))

    act = stacking_state.get("active_detection")
    if isinstance(act, Mapping):
        start_ts = coerce_optional_finite_float(act.get("started_ts"))
        if start_ts is not None and start_ts > 0.0 and not (inactive_ts is not None and inactive_ts >= start_ts + 60.0):
            dur_h = coerce_optional_finite_float(act.get("duration_hours"))
            exp = start_ts + (dur_h if (dur_h is not None and dur_h > 0.0) else BOOST_PREP_DURATION_HOURS) * 3600.0
            if exp > now_ts and (best_exp is None or exp > best_exp):
                best_exp, best_bucket = exp, str(act.get("bucket") or "normal").strip() or "normal"
    return (
        (True, best_bucket or "normal", best_exp) if (best_exp is not None and best_exp > now_ts) else (False, "", None)
    )


def _phase_record(
    phase: str,
    *,
    target_utc: str,
    target_ts: float | None,
    eff_now: float,
    outcome: str,
    prep_mode: str,
    live: tuple[bool, str, float | None],
    warehouses: bool = False,
    furnace_lock: bool = False,
    abort_released: bool = False,
    t30_notify: bool = False,
) -> BoostPrepPhase:
    return BoostPrepPhase(
        phase=phase,
        target_utc=target_utc,
        target_ts=target_ts,
        hours_to_start=((target_ts - eff_now) / 3600.0) if target_ts is not None else None,
        stacking_outcome=outcome,
        prep_mode=prep_mode,
        live_boost_active=live[0],
        live_boost_bucket=live[1],
        live_boost_expires_ts=live[2],
        warehouses_active=warehouses,
        furnace_lock_active=furnace_lock,
        abort_released=abort_released,
        t30_notify_due=t30_notify,
    )


def resolve_boost_prep_phase(
    cfg: object,
    stacking_state: Mapping[str, object] | None,
    now_ts: float | None = None,
) -> BoostPrepPhase:
    """Resolve current `boost-prep` phase, warehouse flag, furnace lock, and T-30m alert flag."""
    eff_now = float(now_ts) if (now_ts is not None and math.isfinite(now_ts) and now_ts > 0.0) else time.time()
    raw_target = str(getattr(cfg, "boost_day_start_utc", "") or "").strip()
    target_ts = parse_account_end_utc_ts(raw_target, field_name="boost_day_start_utc") if raw_target else None
    outcome = resolve_stacking_outcome(stacking_state)
    live = resolve_live_multi_prod_active(stacking_state, eff_now)
    live_on = live[0]
    if outcome == "2":
        in_win = (
            target_ts is not None
            and -BOOST_PREP_FORECAST_LEAD_HOURS <= (eff_now - target_ts) / 3600.0 < BOOST_PREP_DURATION_HOURS
        )
        return _phase_record(
            "suppressed_outcome_2" if in_win else "off",
            target_utc=raw_target if target_ts is not None else "",
            target_ts=target_ts,
            eff_now=eff_now,
            outcome="2",
            prep_mode="suppressed",
            live=live,
        )
    prep_mode = "prep_b" if outcome == "1B" else "prep_a"
    allow_lock = outcome != "1B"
    tgt_str = raw_target if target_ts is not None else ""

    def _rec(
        name: str, *, wh: bool = False, lock: bool = False, abort: bool = False, t30: bool = False
    ) -> BoostPrepPhase:
        return _phase_record(
            name,
            target_utc=tgt_str,
            target_ts=target_ts,
            eff_now=eff_now,
            outcome=outcome,
            prep_mode=prep_mode,
            live=live,
            warehouses=wh,
            furnace_lock=lock,
            abort_released=abort,
            t30_notify=t30,
        )

    if target_ts is None:
        return _rec("active_live" if live_on else "off", lock=bool(live_on and allow_lock))
    delta_h = (eff_now - target_ts) / 3600.0
    if delta_h < -BOOST_PREP_FORECAST_LEAD_HOURS or delta_h >= BOOST_PREP_DURATION_HOURS:
        return _rec("active_live" if live_on else "off", lock=bool(live_on and allow_lock))
    if delta_h < -BOOST_PREP_WAREHOUSE_LEAD_HOURS:
        return _rec("forecast", lock=bool(live_on and allow_lock))
    if delta_h < -BOOST_PREP_DRAIN_LEAD_HOURS:
        return _rec("warehouse_prep", wh=True, lock=bool(live_on and allow_lock))
    if delta_h < 0.0:
        prespin = delta_h >= -BOOST_PREP_FURNACE_PRESPIN_HOURS
        return _rec("pre_boost", lock=bool((prespin or live_on) and allow_lock), t30=prespin)
    abort_rel = False
    if delta_h >= BOOST_PREP_ABORT_GRACE_HOURS and not live_on:
        inact_ts = resolve_post_start_inactive_eco_ts(stacking_state)
        abort_rel = bool(inact_ts is not None and inact_ts >= target_ts + BOOST_PREP_ABORT_OBS_MIN_HOURS * 3600.0)
    return _rec("active_boost", lock=bool(allow_lock and not abort_rel), abort=abort_rel)


def build_boost_prep_forecast_summary(
    state: GameState,
    cfg: object,
    stacking_state: Mapping[str, object] | None,
    *,
    in_flight_buildings: Mapping[int, Mapping[str, int]] | None = None,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Build compact read-only `boost_prep` readiness dict, or `None` when phase is `off`."""
    eff_now = float(now_ts) if (now_ts is not None and math.isfinite(now_ts) and now_ts > 0.0) else time.time()
    phase = resolve_boost_prep_phase(cfg, stacking_state, now_ts=eff_now)
    if phase.phase == "off":
        return None
    needs = compute_boost_prep_warehouse_needs(
        state,
        cfg,
        prep_mode=phase.prep_mode,
        target_ts=phase.target_ts,
        in_flight_buildings=in_flight_buildings,
        now_ts=eff_now,
        include_all_levels=True,
    )
    normal_planets = [p for p in (state.planets or ()) if normalize_planet_type(p) == "normal"]
    furnaces_100 = sum(
        1
        for p in normal_planets
        if p.building_level(2) > 0 and coerce_int((p.economy_rates or {}).get("resource2", 100), 100) >= 100
    )
    furnaces_total = sum(1 for p in normal_planets if p.building_level(2) > 0)
    sb_ok, warnings = collect_boost_prep_warnings(
        state, target_ts=phase.target_ts, stacking_outcome=phase.stacking_outcome
    )
    viable = [n for n in needs if n.fits_before_start and n.free_fields_ok]
    per_p_q: dict[int, float] = {}
    for n in viable:
        per_p_q[n.planet_id] = per_p_q.get(n.planet_id, 0.0) + n.build_seconds
    return {
        "phase": phase.phase,
        "target_utc": phase.target_utc,
        "hours_to_start": round(phase.hours_to_start, 2) if phase.hours_to_start is not None else None,
        "stacking_outcome": phase.stacking_outcome,
        "prep_mode": phase.prep_mode,
        "warehouses_active": phase.warehouses_active,
        "furnace_lock_active": phase.furnace_lock_active,
        "abort_released": phase.abort_released,
        "live_boost_active": phase.live_boost_active,
        "missing_warehouses_count": len(viable),
        "missing_warehouses_cost_meq": round(sum(n.cost_meq for n in viable), 1),
        "max_warehouse_queue_hours": round(max(per_p_q.values(), default=0.0) / 3600.0, 2),
        "furnaces_at_100": furnaces_100,
        "furnaces_total": furnaces_total,
        "hub_spice_fill_pct": hub_spice_fill_pct_for_state(state),
        "speed_bonus_ok": sb_ok,
        "warnings": warnings,
    }


__all__ = [
    "BOOST_PREP_ABORT_GRACE_HOURS",
    "BOOST_PREP_ABORT_OBS_MIN_HOURS",
    "BOOST_PREP_DRAIN_LEAD_HOURS",
    "BOOST_PREP_DURATION_HOURS",
    "BOOST_PREP_FACTOR",
    "BOOST_PREP_FORECAST_LEAD_HOURS",
    "BOOST_PREP_FURNACE_PRESPIN_HOURS",
    "BOOST_PREP_META_KEY",
    "BOOST_PREP_NOTIFICATION_CATEGORY",
    "BOOST_PREP_REASON_PREFIX",
    "BOOST_PREP_SPICE_CLIFF_WARN_RATIO",
    "BOOST_PREP_WAREHOUSE_LEAD_HOURS",
    "BOOST_PREP_WAREHOUSE_MIN_ROI",
    "BoostPrepPhase",
    "BoostPrepWarehouseNeed",
    "ECONOMY_STACKING_META_KEY",
    "build_boost_prep_forecast_summary",
    "compute_boost_prep_warehouse_needs",
    "extract_economy_stacking_state",
    "resolve_boost_prep_phase",
    "resolve_live_multi_prod_active",
    "resolve_post_start_inactive_eco_ts",
    "resolve_stacking_outcome",
]
