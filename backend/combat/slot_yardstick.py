"""Unified fleet-slot yardstick, per-colony low-value slot caps, and live telemetry snapshot."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import math
import statistics

from backend.combat._slot_yardstick_queue import (
    classify_queue_mission,
    match_in_flight_classes,
    parse_reason_rph,
    parse_reason_rt_seconds,
)
from backend.combat.cargo import extract_target_debris_resources
from backend.combat.harvest_floor import extract_yardstick_page_cost_meta, summarize_recycle_rejections
from backend.core._rubble_pace import (
    RUBBLE_EVENT_HIGH_VALUE_MIN,
    derive_rubble_slot_reserve_sigma,
    resolve_rubble_pace_state,
)
from backend.core.catalog import safe_finite_float, safe_int
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.event_rules import find_rubble_space_pass_task, resolve_rubblefields_event_state
from backend.core.hostile_alerts import effective_non_escape_slots, effective_now_ts
from backend.core.model import GameState, PlanetState, normalize_planet_type
from backend.core.page_cost import DEFAULT_PAGE_PRICE_RES, PAGE_COST_TRACKED_KINDS
from backend.core.redaction import redact_sensitive

SLOT_YARDSTICK_MIN_HISTORY_ROWS: int = 5
SLOT_YARDSTICK_WINDOW_SECONDS: float = 86400.0
SLOT_YARDSTICK_HIGH_KINDS: frozenset[str] = frozenset({"ATTACK", "TRANSPORT", "STATION"})
SLOT_YARDSTICK_VALUE_KINDS: frozenset[str] = frozenset({"ATTACK", "TRANSPORT"})
SLOT_RESERVE_HOLD_NEEDLE: str = "slot kept for higher-yield flights"


@dataclass(frozen=True)
class ColonyYardstickMetrics:
    """Computed fleet-slot yardstick metrics and active low-value cap for one colony."""

    planet_id: int
    coords: str
    name: str
    max_slots: int
    reserved_spy_slots: int
    in_flight_high: int
    in_flight_low: int
    L_hi: float
    H_hi: float
    peak_hi: int
    low_cap: int
    R_hi: float | None
    raid_R_hi: float | None
    hi_launches_24h: int
    cap_active: bool
    in_flight_event: int = 0

    def to_dict(self) -> dict[str, object]:
        """Serialize into the canonical dashboard / combat overview colony row."""
        return {
            "planet_id": int(self.planet_id),
            "coords": self.coords,
            "name": self.name,
            "max_slots": int(self.max_slots),
            "reserved_spy_slots": int(self.reserved_spy_slots),
            "in_flight_high": int(self.in_flight_high),
            "in_flight_low": int(self.in_flight_low),
            "in_flight_event": int(self.in_flight_event),
            "L_hi": round(self.L_hi, 3),
            "H_hi": round(self.H_hi, 3),
            "peak_hi": int(self.peak_hi),
            "low_cap": int(self.low_cap),
            "R_hi": round(self.R_hi, 2) if self.R_hi is not None else None,
            "raid_R_hi": round(self.raid_R_hi, 2) if self.raid_R_hi is not None else None,
            "hi_launches_24h": int(self.hi_launches_24h),
            "cap_active": bool(self.cap_active),
        }


@dataclass(frozen=True)
class EmpireYardstickSummary:
    """Empire-wide sums and medians for `combat['slot_yardstick']` and `plan_eval_samples`."""

    max_slots: int
    in_flight_high: int
    in_flight_low: int
    L_hi: float
    H_hi: float
    peak_hi: int
    low_cap: int
    R_hi: float | None
    raid_R_hi: float | None
    hi_launches_24h: int
    in_flight_event: int = 0

    def to_dict(self) -> dict[str, object]:
        """Serialize empire summary with exact metric keys."""
        return {
            "max_slots": int(self.max_slots),
            "in_flight_high": int(self.in_flight_high),
            "in_flight_low": int(self.in_flight_low),
            "in_flight_event": int(self.in_flight_event),
            "L_hi": round(self.L_hi, 3),
            "H_hi": round(self.H_hi, 3),
            "peak_hi": int(self.peak_hi),
            "low_cap": int(self.low_cap),
            "R_hi": round(self.R_hi, 2) if self.R_hi is not None else None,
            "raid_R_hi": round(self.raid_R_hi, 2) if self.raid_R_hi is not None else None,
            "hi_launches_24h": int(self.hi_launches_24h),
        }


@dataclass(frozen=True)
class SlotYardstickSnapshot:
    """Full fleet-slot yardstick evaluation for a `GameState`."""

    enabled: bool
    sigma: float
    harvest_floor_raid_share: float
    empire: EmpireYardstickSummary
    colonies: dict[int, ColonyYardstickMetrics]
    harvest_floor_r_hi_share: float = 0.0
    harvest_floor_rejected_count: int = 0
    harvest_floor_rejected_value_per_day: int = 0
    page_cost_enabled: bool = True
    page_price_res: int = int(DEFAULT_PAGE_PRICE_RES)
    using_default_page_price: bool = True
    gates_used: int = 0
    median_stop_hours: float | None = None
    recycle_page_cost_threshold_res: int = 0
    est_pages: dict[str, float | None] = field(default_factory=lambda: {k: None for k in PAGE_COST_TRACKED_KINDS})
    rejected_by_floor: dict[str, int] = field(default_factory=lambda: {k: 0 for k in PAGE_COST_TRACKED_KINDS})
    rejected_by_page_cost: dict[str, int] = field(default_factory=lambda: {k: 0 for k in PAGE_COST_TRACKED_KINDS})
    pages_saved_per_hour_est: float = 0.0

    def colony_for(self, planet_id: int) -> ColonyYardstickMetrics | None:
        return self.colonies.get(int(planet_id))

    def to_dict(self) -> dict[str, object]:
        """Serialize full payload for `combat['slot_yardstick']`."""
        return {
            "enabled": bool(self.enabled),
            "sigma": round(self.sigma, 3),
            "harvest_floor_raid_share": round(self.harvest_floor_raid_share, 4),
            "harvest_floor_r_hi_share": round(self.harvest_floor_r_hi_share, 4),
            "harvest_floor_rejected_count": int(self.harvest_floor_rejected_count),
            "harvest_floor_rejected_value_per_day": int(self.harvest_floor_rejected_value_per_day),
            "page_cost_enabled": bool(self.page_cost_enabled),
            "page_price_res": int(self.page_price_res),
            "using_default_page_price": bool(self.using_default_page_price),
            "gates_used": int(self.gates_used),
            "median_stop_hours": self.median_stop_hours,
            "recycle_page_cost_threshold_res": int(self.recycle_page_cost_threshold_res),
            "est_pages": dict(self.est_pages),
            "rejected_by_floor": dict(self.rejected_by_floor),
            "rejected_by_page_cost": dict(self.rejected_by_page_cost),
            "pages_saved_per_hour_est": round(float(self.pages_saved_per_hour_est), 2),
            "empire": self.empire.to_dict(),
            "colonies": [self.colonies[pid].to_dict() for pid in sorted(self.colonies)],
        }


def compute_colony_slot_cap(max_slots: int, reserved_spy_slots: int, l_hi: float, sigma: float) -> tuple[int, int]:
    """Return `(peak_hi, low_cap)` from high-value concurrency `L_hi` and reserve `sigma`."""
    m_slots = max(0, int(max_slots))
    r_spy = max(0, int(reserved_spy_slots))
    l_val = max(0.0, safe_finite_float(l_hi, 0.0))
    sig = max(0.0, min(5.0, safe_finite_float(sigma, 2.0)))
    peak_hi = 0 if l_val <= 0.0 else math.ceil(l_val + sig * math.sqrt(l_val))
    return peak_hi, max(0, m_slots - r_spy - peak_hi)


def median_or_none(values: Sequence[float]) -> float | None:
    """Return finite positive median of `values`, or `None` when empty."""
    clean = [float(v) for v in values if math.isfinite(v) and v > 0.0]
    return round(float(statistics.median(clean)), 2) if clean else None


def is_low_value_flight(
    *,
    kind: str,
    priority: str,
    rph: float,
    r_hi: float | None,
    is_priority: bool = False,
) -> bool:
    """Return True when a flight counts as low-value against `low_cap(p)` (`RECYCLE` below `R_hi`)."""
    if r_hi is None or not math.isfinite(r_hi) or r_hi <= 0.0:
        return False
    if is_priority or str(priority or "").upper() in ("P0", "P1"):
        return False
    if str(kind or "").upper() == "RECYCLE":
        return safe_finite_float(rph, 0.0) < float(r_hi) - 1e-6
    return False


def format_slot_yardstick_hold_tag(low_cap: int, max_slots: int) -> str:
    """Canonical hold marker when low-value slots on a colony are full."""
    return (
        f"[Hold: {SLOT_RESERVE_HOLD_NEEDLE} — cap {max(0, int(low_cap))} low-value of {max(0, int(max_slots))} slots]"
    )


def _opt_pos_float(raw: object) -> float | None:
    if raw is None:
        return None
    val = safe_finite_float(raw, -1.0)
    return val if val > 0.0 else None


def _as_mapping(raw: object) -> Mapping[str, object]:
    return raw if isinstance(raw, Mapping) else {}


def _build_colony_metrics(
    p: PlanetState,
    *,
    max_slots: int,
    eff_spy: int,
    p_hist: Mapping[str, object],
    emp_fallback: tuple[float, float | None, float | None],
    in_hi: int,
    in_lo: int,
    in_ev: int,
    enabled: bool,
    sigma: float,
) -> ColonyYardstickMetrics:
    emp_h_hi, emp_r_hi, emp_raid_r_hi = emp_fallback
    p_hi_cnt = max(0, safe_int(p_hist.get("hi_count_24h", 0), 0))
    p_rt_cnt = max(0, safe_int(p_hist.get("hi_rt_count", 0), 0))
    p_mean_rt_h = max(0.0, safe_finite_float(p_hist.get("hi_mean_rt_h", 0.0), 0.0))
    p_r_hi_cnt = max(0, safe_int(p_hist.get("r_hi_count", 0), 0))
    p_r_hi = _opt_pos_float(p_hist.get("r_hi")) if p_r_hi_cnt >= SLOT_YARDSTICK_MIN_HISTORY_ROWS else None
    p_raid_cnt = max(0, safe_int(p_hist.get("raid_r_hi_count", 0), 0))
    p_raid_r_hi = (
        _opt_pos_float(p_hist.get("raid_r_hi")) if p_raid_cnt >= SLOT_YARDSTICK_MIN_HISTORY_ROWS else emp_raid_r_hi
    )
    h_hi = p_mean_rt_h if p_rt_cnt >= SLOT_YARDSTICK_MIN_HISTORY_ROWS else emp_h_hi
    r_hi = p_r_hi if p_r_hi is not None else emp_r_hi
    l_hi = (p_hi_cnt / 24.0) * h_hi if (p_hi_cnt > 0 and h_hi > 0.0) else 0.0
    cap_active = bool(enabled and r_hi is not None)
    peak_hi, low_cap = compute_colony_slot_cap(max_slots, eff_spy, l_hi, sigma) if cap_active else (0, max_slots)
    return ColonyYardstickMetrics(
        planet_id=int(p.planet_id),
        coords=normalize_coords(str(p.coords or "")) or str(p.coords or ""),
        name=redact_sensitive(str(p.name or "")),
        max_slots=max_slots,
        reserved_spy_slots=eff_spy,
        in_flight_high=in_hi,
        in_flight_low=in_lo,
        L_hi=l_hi,
        H_hi=h_hi,
        peak_hi=peak_hi,
        low_cap=low_cap,
        R_hi=r_hi,
        raid_R_hi=p_raid_r_hi,
        hi_launches_24h=p_hi_cnt,
        cap_active=cap_active,
        in_flight_event=in_ev,
    )


def _evaluate_colonies(
    state: GameState,
    *,
    by_planet: Mapping[str, object],
    emp_fallback: tuple[float, float | None, float | None],
    limits_map: Mapping[int, int],
    rs_limits: Mapping[str, object],
    reserved_spy_by_pid: Mapping[int, int] | None,
    res_spy_cfg: int,
    colony_escape_reserved: int = 1,
    in_high_map: Mapping[int, int],
    in_low_map: Mapping[int, int],
    in_event_map: Mapping[int, int],
    enabled: bool,
    sigma: float,
) -> dict[int, ColonyYardstickMetrics]:
    colonies: dict[int, ColonyYardstickMetrics] = {}
    for p in state.planets:
        if normalize_planet_type(p) == "raid":
            continue
        pid = int(p.planet_id)
        fallback_slots = 1 + max(0, p.building_level(10))
        raw_limit = limits_map.get(pid, rs_limits.get(str(pid), fallback_slots))
        physical_slots = max(0, safe_int(raw_limit, fallback_slots))
        max_slots = effective_non_escape_slots(physical_slots, p, state=state, colony_reserved=colony_escape_reserved)
        if reserved_spy_by_pid is not None and pid in reserved_spy_by_pid:
            eff_spy = max(0, safe_int(reserved_spy_by_pid[pid], 0))
        else:
            has_probes = safe_int((p.ships or {}).get("s10", 0), 0) > 0
            eff_spy = min(res_spy_cfg, max(0, max_slots - 1)) if (res_spy_cfg > 0 and has_probes) else 0
        p_hist = _as_mapping(by_planet.get(str(pid)) or by_planet.get(normalize_coords(str(p.coords or ""))))
        colonies[pid] = _build_colony_metrics(
            p,
            max_slots=max_slots,
            eff_spy=eff_spy,
            p_hist=p_hist,
            emp_fallback=emp_fallback,
            in_hi=in_high_map.get(pid, 0),
            in_lo=in_low_map.get(pid, 0),
            in_ev=in_event_map.get(pid, 0),
            enabled=enabled,
            sigma=sigma,
        )
    return colonies


def _snap_with_meta(
    *,
    enabled: bool,
    sigma: float,
    floor_share: float,
    r_hi_share: float,
    empire: EmpireYardstickSummary,
    colonies: dict[int, ColonyYardstickMetrics],
    pc_meta: Mapping[str, object],
    rej_info: Mapping[str, object] | None = None,
) -> SlotYardstickSnapshot:
    rej_f = rej_info.get("rejected_by_floor") if isinstance(rej_info, Mapping) else None
    rej_p = rej_info.get("rejected_by_page_cost") if isinstance(rej_info, Mapping) else None
    est_raw = pc_meta.get("est_pages")
    est_map: dict[str, float | None] = (
        {k: (float(v) if isinstance(v := est_raw.get(k), (int, float)) else None) for k in PAGE_COST_TRACKED_KINDS}
        if isinstance(est_raw, Mapping)
        else {k: None for k in PAGE_COST_TRACKED_KINDS}
    )
    med_raw = pc_meta.get("median_stop_hours")
    med_h = float(med_raw) if isinstance(med_raw, (int, float)) and not isinstance(med_raw, bool) else None
    return SlotYardstickSnapshot(
        enabled=enabled,
        sigma=sigma,
        harvest_floor_raid_share=floor_share,
        harvest_floor_r_hi_share=r_hi_share,
        empire=empire,
        colonies=colonies,
        harvest_floor_rejected_count=safe_int(rej_info.get("floor_rejected_count"), 0) if rej_info else 0,
        harvest_floor_rejected_value_per_day=safe_int(rej_info.get("floor_rejected_value_per_day"), 0)
        if rej_info
        else 0,
        page_cost_enabled=bool(pc_meta.get("page_cost_enabled", True)),
        page_price_res=safe_int(pc_meta.get("page_price_res"), int(DEFAULT_PAGE_PRICE_RES)),
        using_default_page_price=bool(pc_meta.get("using_default_page_price", True)),
        gates_used=safe_int(pc_meta.get("gates_used"), 0),
        median_stop_hours=med_h,
        recycle_page_cost_threshold_res=safe_int(pc_meta.get("recycle_page_cost_threshold_res"), 0),
        est_pages=est_map,
        rejected_by_floor=(
            {k: safe_int(rej_f.get(k), 0) for k in PAGE_COST_TRACKED_KINDS}
            if isinstance(rej_f, Mapping)
            else {k: 0 for k in PAGE_COST_TRACKED_KINDS}
        ),
        rejected_by_page_cost=(
            {k: safe_int(rej_p.get(k), 0) for k in PAGE_COST_TRACKED_KINDS}
            if isinstance(rej_p, Mapping)
            else {k: 0 for k in PAGE_COST_TRACKED_KINDS}
        ),
        pages_saved_per_hour_est=safe_finite_float(rej_info.get("pages_saved_per_hour_est"), 0.0) if rej_info else 0.0,
    )


def _resolve_event_slot_sigma(state: GameState | None, eff_cfg: StrategyConfig, base_sigma: float) -> float:
    if state is None:
        return base_sigma
    eff_now = effective_now_ts(state)
    ev = resolve_rubblefields_event_state(state, eff_cfg, now_ts=eff_now)
    if not bool(ev.get("event_active")):
        return base_sigma
    rs_ev = _as_mapping(getattr(state, "raid_stats", None))
    sp_status = rs_ev.get("space_pass_status")
    sp_task = find_rubble_space_pass_task(sp_status)
    pace = resolve_rubble_pace_state(ev, sp_status, sp_task, now_ts=eff_now)
    min_debris = RUBBLE_EVENT_HIGH_VALUE_MIN // 2
    has_open_debris = any(
        extract_target_debris_resources(t) >= min_debris
        for t in (getattr(state, "raid_targets", None) or ())
        if isinstance(t, Mapping)
    )
    return derive_rubble_slot_reserve_sigma(
        base_sigma,
        ev,
        pace_behind=bool(pace.get("pace_behind")),
        has_open_debris=has_open_debris,
    )


def summarize_slot_yardstick(
    state: GameState | None,
    cfg: StrategyConfig | None = None,
    *,
    fleet_slot_limits: Mapping[int, int] | None = None,
    reserved_spy_by_pid: Mapping[int, int] | None = None,
    history_override: Mapping[str, object] | None = None,
) -> SlotYardstickSnapshot:
    """Compute per-colony and empire slot-yardstick metrics from `state` and 24h telemetry."""
    eff_cfg = cfg or StrategyConfig()
    enabled = bool(getattr(eff_cfg, "slot_yardstick_enabled", True))
    base_sigma = max(0.0, min(5.0, safe_finite_float(getattr(eff_cfg, "slot_reserve_sigma", 2.0), 2.0)))
    sigma = _resolve_event_slot_sigma(state, eff_cfg, base_sigma)
    floor_share = max(0.0, safe_finite_float(getattr(eff_cfg, "harvest_floor_raid_share", 0.0), 0.0))
    r_hi_share = max(0.0, safe_finite_float(getattr(eff_cfg, "harvest_floor_r_hi_share", 0.0), 0.0))
    pc_meta = extract_yardstick_page_cost_meta(state, eff_cfg)
    if state is None or not state.planets:
        return _snap_with_meta(
            enabled=enabled,
            sigma=sigma,
            floor_share=floor_share,
            r_hi_share=r_hi_share,
            empire=EmpireYardstickSummary(0, 0, 0, 0.0, 0.0, 0, 0, None, None, 0),
            colonies={},
            pc_meta=pc_meta,
        )
    rs = _as_mapping(getattr(state, "raid_stats", None))
    hist = (
        _as_mapping(history_override) if history_override is not None else _as_mapping(rs.get("slot_yardstick_history"))
    )
    emp = _as_mapping(hist.get("empire"))
    emp_hi_cnt = max(0, safe_int(emp.get("hi_count_24h", 0), 0))
    emp_h_hi = (
        max(0.0, safe_finite_float(emp.get("hi_mean_rt_h", 0.0), 0.0))
        if safe_int(emp.get("hi_rt_count", 0), 0) >= SLOT_YARDSTICK_MIN_HISTORY_ROWS
        else 0.0
    )
    emp_r_hi = (
        _opt_pos_float(emp.get("r_hi"))
        if safe_int(emp.get("r_hi_count", 0), 0) >= SLOT_YARDSTICK_MIN_HISTORY_ROWS
        else None
    )
    emp_raid_r_hi = (
        _opt_pos_float(emp.get("raid_r_hi"))
        if safe_int(emp.get("raid_r_hi_count", 0), 0) >= SLOT_YARDSTICK_MIN_HISTORY_ROWS
        else None
    )
    in_high_map, in_low_map, in_event_map = match_in_flight_classes(state, hist.get("recent_classes"))
    colonies = _evaluate_colonies(
        state,
        by_planet=_as_mapping(hist.get("by_planet")),
        emp_fallback=(emp_h_hi, emp_r_hi, emp_raid_r_hi),
        limits_map=fleet_slot_limits or {},
        rs_limits=_as_mapping(rs.get("fleet_slot_limits")),
        reserved_spy_by_pid=reserved_spy_by_pid,
        res_spy_cfg=max(0, safe_int(getattr(eff_cfg, "reserved_spy_slots", 1), 1)),
        colony_escape_reserved=max(0, safe_int(getattr(eff_cfg, "colony_escape_reserved_slots", 1), 1)),
        in_high_map=in_high_map,
        in_low_map=in_low_map,
        in_event_map=in_event_map,
        enabled=enabled,
        sigma=sigma,
    )
    rows = list(colonies.values())
    empire = EmpireYardstickSummary(
        max_slots=sum(r.max_slots for r in rows),
        in_flight_high=sum(r.in_flight_high for r in rows),
        in_flight_low=sum(r.in_flight_low for r in rows),
        L_hi=sum(r.L_hi for r in rows),
        H_hi=emp_h_hi,
        peak_hi=sum(r.peak_hi for r in rows),
        low_cap=sum(r.low_cap for r in rows),
        R_hi=emp_r_hi,
        raid_R_hi=emp_raid_r_hi,
        hi_launches_24h=emp_hi_cnt or sum(r.hi_launches_24h for r in rows),
        in_flight_event=sum(r.in_flight_event for r in rows),
    )
    base_snap = SlotYardstickSnapshot(
        enabled=enabled,
        sigma=sigma,
        harvest_floor_raid_share=floor_share,
        harvest_floor_r_hi_share=r_hi_share,
        empire=empire,
        colonies=colonies,
    )
    return _snap_with_meta(
        enabled=enabled,
        sigma=sigma,
        floor_share=floor_share,
        r_hi_share=r_hi_share,
        empire=empire,
        colonies=colonies,
        pc_meta=pc_meta,
        rej_info=summarize_recycle_rejections(state, eff_cfg, base_snap),
    )


def extract_recycle_median_rph_48h(state_or_stats: object) -> float:
    """Return rolling 48h median `RECYCLE` `res/h` from `raid_stats`, or `0.0` when unavailable."""
    rs = _as_mapping(getattr(state_or_stats, "raid_stats", state_or_stats))
    hist = _as_mapping(rs.get("slot_yardstick_history"))
    emp = _as_mapping(hist.get("empire"))
    for raw in (
        rs.get("recycle_median_rph_48h"),
        hist.get("recycle_median_rph_48h"),
        emp.get("recycle_median_rph_48h"),
    ):
        val = safe_finite_float(raw, 0.0)
        if val > 0.0:
            return val
    return 0.0


__all__ = [
    "ColonyYardstickMetrics",
    "EmpireYardstickSummary",
    "SLOT_RESERVE_HOLD_NEEDLE",
    "SLOT_YARDSTICK_HIGH_KINDS",
    "SLOT_YARDSTICK_MIN_HISTORY_ROWS",
    "SLOT_YARDSTICK_VALUE_KINDS",
    "SLOT_YARDSTICK_WINDOW_SECONDS",
    "SlotYardstickSnapshot",
    "classify_queue_mission",
    "compute_colony_slot_cap",
    "extract_recycle_median_rph_48h",
    "format_slot_yardstick_hold_tag",
    "is_low_value_flight",
    "median_or_none",
    "parse_reason_rph",
    "parse_reason_rt_seconds",
    "summarize_slot_yardstick",
]
