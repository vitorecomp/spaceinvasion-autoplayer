"""72h surge probability vs expected value (`slot_cap_value`) decision engine."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import re

from backend.combat._slot_yardstick_queue import parse_reason_rph, parse_reason_rt_seconds
from backend.combat.flight import estimate_fleet_flight_seconds
from backend.core.catalog import safe_finite_float, safe_int
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.model import Resources
from backend.core.resource_weights import (
    RESOURCE_WEIGHT_KEYS,
    mean_resource_weight,
    normalize_resource_weights,
    weighted_resource_value,
)

DEFAULT_HORIZONS_H: tuple[int, ...] = (2, 4, 6, 8, 10, 12, 14, 16, 20, 24, 28)
MIN_VALUE_GATE_ROWS: int = 5
SLOT_VALUE_HOLD_NEEDLE: str = "slot kept for higher-yield flights"
_HARVEST_RUBBLE_RE: re.Pattern[str] = re.compile(r"Harvest\s+~?([\d,]+)\s+rubble", re.IGNORECASE)


@dataclass(frozen=True)
class SlotValueGateDecision:
    """Result of evaluating the 72h value gate for one flight launch or candidate."""

    active: bool
    permitted: bool
    r_low_meq: float
    p_need: float | None
    r_hi_meq: float | None
    horizon_h: int | None = None
    p_emp: float | None = None
    n_eff: float | None = None


@dataclass(frozen=True)
class ColonyValueGateData:
    """Parsed trailing-72h empirical surge tables and weighted `R_hi_meq` for one colony."""

    r_hi_meq: float | None
    h_hi: float
    surge_ge: dict[int, tuple[float, ...]]
    peak_ge: dict[int, tuple[float, ...]]
    win_h_by_hw: dict[int, float]


@dataclass(frozen=True)
class ValueGate72hTable:
    """Empire & per-colony 72h surge value-gate tables extracted from `slot_yardstick_history`."""

    alpha: float
    empire_r_hi_meq: float | None
    empire_h_hi: float
    horizons_h: tuple[int, ...]
    by_pid: dict[int, ColonyValueGateData]
    resource_weights: Mapping[str, float] | None = None


def format_slot_value_gate_hold_tag(r_low_meq: float, p_need: float, r_hi_meq: float) -> str:
    """Canonical hold marker when the 72h value gate holds a low-value flight."""
    need_rph = int(round(max(0.0, p_need * r_hi_meq)))
    got_rph = int(round(max(0.0, r_low_meq)))
    return f"[Hold: {SLOT_VALUE_HOLD_NEEDLE} ({got_rph:,} < {need_rph:,} meq/h; P_need {p_need:.2f})]"


def extract_scaled_resource_bundle(
    raw_map: Resources | Mapping[str, object] | None,
    *,
    cap_total: int | None = None,
) -> dict[str, int]:
    """Normalize a 4-resource map/`Resources` and optionally scale down proportionally to `cap_total`."""
    if isinstance(raw_map, Resources):
        amounts = {
            "pig_iron": max(0, int(raw_map.pig_iron)),
            "metal": max(0, int(raw_map.metal)),
            "kryptonite": max(0, int(raw_map.kryptonite)),
            "spice": max(0, int(raw_map.spice)),
        }
    elif isinstance(raw_map, Mapping):
        amounts = {k: max(0, safe_int(raw_map.get(k, 0), 0)) for k in RESOURCE_WEIGHT_KEYS}
    else:
        return dict.fromkeys(RESOURCE_WEIGHT_KEYS, 0)
    tot = sum(amounts.values())
    if cap_total is None or cap_total < 0 or tot <= cap_total:
        return amounts
    if cap_total == 0 or tot == 0:
        return dict.fromkeys(RESOURCE_WEIGHT_KEYS, 0)
    ratio = float(cap_total) / float(tot)
    scaled = {k: int(math.floor(amounts[k] * ratio)) for k in RESOURCE_WEIGHT_KEYS}
    rem = cap_total - sum(scaled.values())
    if rem > 0:
        fracs = sorted(
            RESOURCE_WEIGHT_KEYS,
            key=lambda k: (-(amounts[k] * ratio - scaled[k]), k),
        )
        for idx in range(min(rem, len(fracs))):
            scaled[fracs[idx]] += 1
    return scaled


def weighted_rph_from_bundle(
    resources: Resources | Mapping[str, object] | None,
    raw_total: float,
    flight_s: float,
    resource_weights: Mapping[str, float] | None = None,
) -> float:
    """Compute weighted `meq/h` from `resources` (or scalar `raw_total` fallback) and round-trip seconds."""
    if flight_s <= 0.0:
        return 0.0
    rt_h = max(flight_s / 3600.0, 1.0 / 3600.0)
    if resources is not None and weighted_resource_value(resources, None) > 0.0:
        w_val = weighted_resource_value(resources, resource_weights)
        return w_val / rt_h
    r_tot = max(0.0, safe_finite_float(raw_total, 0.0))
    return (r_tot * mean_resource_weight(resource_weights)) / rt_h if r_tot > 0.0 else 0.0


def _opt_pos_float(raw: object) -> float | None:
    if raw is None:
        return None
    val = safe_finite_float(raw, -1.0)
    return val if val > 0.0 else None


def _parse_int_prob_map(raw: object) -> dict[int, tuple[float, ...]]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[int, tuple[float, ...]] = {}
    for hk, seq in raw.items():
        hw = safe_int(hk, 0)
        if hw <= 0 or not isinstance(seq, Sequence) or isinstance(seq, (str, bytes)):
            continue
        out[hw] = tuple(max(0.0, min(1.0, safe_finite_float(x, 0.0))) for x in seq)
    return out


def _parse_colony_gate_data(
    raw: object,
    *,
    emp_r_hi_meq: float | None,
    emp_h_hi: float,
) -> ColonyValueGateData | None:
    if not isinstance(raw, Mapping):
        return None
    surge_ge = _parse_int_prob_map(raw.get("surge_ge"))
    peak_ge = _parse_int_prob_map(raw.get("peak_ge"))
    win_raw = raw.get("win_h_by_hw")
    win_h_by_hw: dict[int, float] = {}
    if isinstance(win_raw, Mapping):
        for hk, wv in win_raw.items():
            hw = safe_int(hk, 0)
            wf = safe_finite_float(wv, -1.0)
            if hw > 0 and wf > 0.0:
                win_h_by_hw[hw] = wf
    if not surge_ge or not peak_ge or not win_h_by_hw:
        return None
    r_cnt = max(0, safe_int(raw.get("r_hi_meq_count", 0), 0))
    col_r_hi = _opt_pos_float(raw.get("r_hi_meq")) if r_cnt >= MIN_VALUE_GATE_ROWS else None
    eff_r_hi = (
        max(col_r_hi, emp_r_hi_meq)
        if (col_r_hi is not None and emp_r_hi_meq is not None)
        else (col_r_hi if col_r_hi is not None else emp_r_hi_meq)
    )
    h_hi = safe_finite_float(raw.get("h_hi"), 0.0)
    return ColonyValueGateData(
        r_hi_meq=eff_r_hi,
        h_hi=h_hi if h_hi > 0.0 else emp_h_hi,
        surge_ge=surge_ge,
        peak_ge=peak_ge,
        win_h_by_hw=win_h_by_hw,
    )


def build_value_gate_table(
    hist: Mapping[str, object],
    planets: Sequence[object],
    *,
    enabled: bool,
    value_gate_enabled: bool,
    alpha: float,
    resource_weights: Mapping[str, float] | None = None,
) -> ValueGate72hTable | None:
    """Parse 72h value-gate payload into `ValueGate72hTable`, or `None` when disabled/cold-start."""
    if not enabled or not value_gate_enabled:
        return None
    raw_vg = hist.get("value_gate_72h")
    if not isinstance(raw_vg, Mapping):
        return None
    emp = raw_vg.get("empire")
    if not isinstance(emp, Mapping):
        return None
    emp_r_hi_cnt = max(0, safe_int(emp.get("r_hi_meq_count", 0), 0))
    emp_r_hi_meq = _opt_pos_float(emp.get("r_hi_meq")) if emp_r_hi_cnt >= MIN_VALUE_GATE_ROWS else None
    if emp_r_hi_meq is None:
        return None
    emp_h_hi = max(1.0, safe_finite_float(emp.get("h_hi"), 2.0))
    raw_horizons = raw_vg.get("horizons_h")
    horizons_h = (
        tuple(sorted({h for x in raw_horizons if (h := safe_int(x, 0)) > 0}))
        if isinstance(raw_horizons, Sequence) and not isinstance(raw_horizons, (str, bytes))
        else DEFAULT_HORIZONS_H
    ) or DEFAULT_HORIZONS_H
    by_p_raw = raw_vg.get("by_planet")
    if not isinstance(by_p_raw, Mapping):
        return None

    by_pid: dict[int, ColonyValueGateData] = {}
    for p in planets:
        pid = safe_int(getattr(p, "planet_id", 0), 0)
        if pid <= 0:
            continue
        norm_c = normalize_coords(str(getattr(p, "coords", "") or ""))
        p_raw = by_p_raw.get(str(pid)) or (by_p_raw.get(norm_c) if norm_c else None)
        parsed = _parse_colony_gate_data(p_raw, emp_r_hi_meq=emp_r_hi_meq, emp_h_hi=emp_h_hi)
        if parsed is not None:
            by_pid[pid] = parsed
    if not by_pid:
        return None
    raw_weights = raw_vg.get("resource_weights")
    eff_weights = (
        resource_weights
        if resource_weights is not None
        else (normalize_resource_weights(raw_weights) if isinstance(raw_weights, Mapping) else None)
    )
    return ValueGate72hTable(
        alpha=max(0.0, min(5.0, safe_finite_float(alpha, 0.25))),
        empire_r_hi_meq=emp_r_hi_meq,
        empire_h_hi=emp_h_hi,
        horizons_h=horizons_h,
        by_pid=by_pid,
        resource_weights=eff_weights,
    )


def evaluate_colony_value_gate(
    table: ValueGate72hTable | None,
    *,
    planet_id: int,
    max_slots: int,
    reserved_spy_slots: int,
    in_flight_high: int,
    in_flight_low: int,
    in_flight_event: int = 0,
    dispatched_high: int = 0,
    dispatched_low_or_event: int = 0,
    r_low_meq: float,
    flight_rt_s: float,
    check_low_value: bool = True,
) -> SlotValueGateDecision:
    """Evaluate 72h surge probability vs expected value (`m=1`, normalized Jeffreys prior)."""
    clean_rph = max(0.0, safe_finite_float(r_low_meq, 0.0))
    if table is None:
        return SlotValueGateDecision(False, True, clean_rph, None, None)
    col_data = table.by_pid.get(int(planet_id))
    if col_data is None or col_data.r_hi_meq is None or col_data.r_hi_meq <= 0.0:
        r_fallback = col_data.r_hi_meq if col_data is not None else table.empire_r_hi_meq
        return SlotValueGateDecision(False, True, clean_rph, None, r_fallback)

    h_hi_eff = max(1.0, col_data.h_hi if col_data.h_hi > 0.0 else table.empire_h_hi)
    rt_h = (flight_rt_s / 3600.0) if flight_rt_s > 0.0 else h_hi_eff
    hw = min(table.horizons_h, key=lambda h: (abs(h - rt_h), -h))
    surge_arr = col_data.surge_ge.get(hw)
    peak_arr = col_data.peak_ge.get(hw)
    win_h = col_data.win_h_by_hw.get(hw)
    if not surge_arr or not peak_arr or win_h is None or win_h <= 0.0:
        return SlotValueGateDecision(False, True, clean_rph, None, col_data.r_hi_meq, horizon_h=hw)

    s_slots = max(0, int(max_slots) - max(0, int(reserved_spy_slots)))
    used_now = (
        max(0, int(in_flight_high))
        + max(0, int(in_flight_low))
        + max(0, int(in_flight_event))
        + max(0, int(dispatched_high))
        + max(0, int(dispatched_low_or_event))
    )
    f_free = max(0, s_slots - used_now)
    l_after = max(0, int(in_flight_low)) + max(0, int(in_flight_event)) + max(0, int(dispatched_low_or_event)) + 1

    surge_k = max(0, f_free - 1)
    cap_k = max(0, s_slots - l_after - 1)
    p_surge = float(surge_arr[surge_k]) if surge_k < len(surge_arr) else 0.0
    p_cap = float(peak_arr[cap_k]) if cap_k < len(peak_arr) else 0.0
    p_emp = max(p_surge, p_cap)

    n_eff = max(1.0, float(win_h) / h_hi_eff)
    p_need = min(1.0, (p_emp * n_eff + table.alpha) / (n_eff + table.alpha))
    permitted = True if not check_low_value else (clean_rph >= p_need * col_data.r_hi_meq - 1e-6)
    return SlotValueGateDecision(
        active=True,
        permitted=permitted,
        r_low_meq=clean_rph,
        p_need=p_need,
        r_hi_meq=col_data.r_hi_meq,
        horizon_h=hw,
        p_emp=p_emp,
        n_eff=n_eff,
    )


def _find_debris_map(state: object, dest_coords: str) -> Mapping[str, object] | None:
    if not dest_coords:
        return None
    for row in getattr(state, "raid_targets", ()) or ():
        if not isinstance(row, Mapping):
            continue
        if normalize_coords(str(row.get("coords") or row.get("target_coords") or "")) != dest_coords:
            continue
        raw_deb = row.get("debris")
        if isinstance(raw_deb, Mapping):
            return raw_deb
        return {k: row.get(f"debris_{k}", 0) for k in RESOURCE_WEIGHT_KEYS}
    return None


def estimate_planned_action_value_inputs(
    state: object,
    act: object,
    resource_weights: Mapping[str, float] | None = None,
) -> tuple[float, float]:
    """Return `(r_low_meq, flight_rt_s)` for a `PlannedAction` against `state`."""
    kind = str(getattr(act, "kind", "") or "").upper()
    reason = str(getattr(act, "reason", "") or "")
    rt_s = parse_reason_rt_seconds(reason) or 0.0
    if rt_s <= 0.0 and kind == "RECYCLE":
        orig = normalize_coords(str(getattr(act, "planet_coords", "") or ""))
        dest = extract_coords_from_text(str(getattr(act, "target_name", "") or ""))
        if orig and dest:
            qty = max(1, safe_int(getattr(act, "target_level", 1), 1))
            researches = getattr(state, "researches", None)
            rt_s = estimate_fleet_flight_seconds(
                orig,
                dest,
                {"s11": qty},
                researches=researches if isinstance(researches, Mapping) else None,
                round_trip=True,
            )
    rph_raw = parse_reason_rph(reason) or 0.0
    if resource_weights is None:
        return max(0.0, rph_raw), rt_s
    if bool(getattr(act, "rph_weighted", False)):
        return max(0.0, rph_raw), rt_s
    if kind == "RECYCLE" and rt_s > 0.0:
        dest = extract_coords_from_text(str(getattr(act, "target_name", "") or ""))
        deb_map = _find_debris_map(state, dest)
        m_phys = _HARVEST_RUBBLE_RE.search(reason)
        phys_tot = int(m_phys.group(1).replace(",", "")) if m_phys is not None else round(rph_raw * (rt_s / 3600.0))
        if deb_map is not None and phys_tot > 0:
            bundle = extract_scaled_resource_bundle(deb_map, cap_total=phys_tot)
            if sum(bundle.values()) > 0:
                return weighted_rph_from_bundle(bundle, phys_tot, rt_s, resource_weights), rt_s
        if m_phys is not None and phys_tot > 0:
            return (float(phys_tot) / (rt_s / 3600.0)) * mean_resource_weight(resource_weights), rt_s
    return max(0.0, rph_raw) * mean_resource_weight(resource_weights), rt_s


__all__ = [
    "ColonyValueGateData",
    "DEFAULT_HORIZONS_H",
    "MIN_VALUE_GATE_ROWS",
    "SLOT_VALUE_HOLD_NEEDLE",
    "SlotValueGateDecision",
    "ValueGate72hTable",
    "build_value_gate_table",
    "estimate_planned_action_value_inputs",
    "evaluate_colony_value_gate",
    "extract_scaled_resource_bundle",
    "format_slot_value_gate_hold_tag",
    "weighted_rph_from_bundle",
]
