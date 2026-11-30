"""Shared harvest throughput floor calculation and rejected-candidate dashboard summary."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import re
from typing import Protocol

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import (
    DEFAULT_UNKNOWN_DEBRIS_RESOURCES,
    FLIGHT_SECONDS_SCALE,
    estimate_fleet_flight_seconds,
    estimate_resource_per_hour,
    ship_effective_speed,
)
from backend.core._rubble_pace import (
    RUBBLE_EVENT_HIGH_VALUE_MIN,
    RUBBLE_EVENT_SHORT_RT_MAX_SECONDS,
    resolve_rubble_pace_state,
)
from backend.core.catalog import safe_finite_float, safe_int
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_parts, flight_time_factor_parts, normalize_coords
from backend.core.event_rules import find_rubble_space_pass_task, resolve_rubblefields_event_state
from backend.core.galaxy_budget import (
    resolve_recycle_galaxy_hit_price_res,
    should_reject_recycle_by_galaxy_hit_price,
)
from backend.core.model import GameState, PlanetState, extract_in_flight_recycle_coords, normalize_planet_type
from backend.core.page_cost import (
    DEFAULT_PAGE_PRICE_RES,
    PAGE_COST_TRACKED_KINDS,
    extract_page_cost_economics,
    extract_recycle_page_cost_params,
    should_reject_recycle_by_page_cost,
)

MAX_RECYCLE_OUTBOUND_SECONDS: float = 24.0 * 3600.0
_GALAXY_PREFIX_RE = re.compile(r"(\d{1,2}):", re.ASCII)


class _YardstickEmpireProto(Protocol):
    @property
    def R_hi(self) -> float | None: ...
    @property
    def raid_R_hi(self) -> float | None: ...


class _YardstickColonyProto(Protocol):
    @property
    def R_hi(self) -> float | None: ...
    @property
    def raid_R_hi(self) -> float | None: ...


class _YardstickSnapProto(Protocol):
    @property
    def enabled(self) -> bool: ...
    @property
    def empire(self) -> _YardstickEmpireProto: ...
    def colony_for(self, planet_id: int) -> _YardstickColonyProto | None: ...


def debris_known_amount(target: Mapping[str, object]) -> int:
    """Return known total debris resources on a galaxy/raid target mapping."""
    flat_sum = sum(
        max(0, safe_int(target.get(k, 0), 0))
        for k in ("debris_pig_iron", "debris_metal", "debris_kryptonite", "debris_spice")
    )
    nested = target.get("debris")
    nested_sum = (
        sum(max(0, safe_int(nested.get(k, 0), 0)) for k in ("pig_iron", "metal", "kryptonite", "spice"))
        if isinstance(nested, Mapping)
        else 0
    )
    return max(max(0, safe_int(target.get("debris_total", 0), 0)), flat_sum, nested_sum)


def effective_colony_harvest_floor(
    cfg: StrategyConfig,
    yardstick: _YardstickSnapProto | None,
    planet_id: int,
) -> float:
    """Return per-colony `RECYCLE` `res/h` floor from explicit min, `R_hi` share, and `raid_R_hi` share."""
    floor = max(0.0, safe_finite_float(getattr(cfg, "recycle_min_res_per_hour", 0.0), 0.0))
    if not bool(getattr(cfg, "slot_yardstick_enabled", True)) or yardstick is None:
        return floor
    col = yardstick.colony_for(planet_id)
    r_hi = (col.R_hi if col is not None and col.R_hi else None) or yardstick.empire.R_hi
    raid_r_hi = (col.raid_R_hi if col is not None and col.raid_R_hi else None) or yardstick.empire.raid_R_hi
    r_hi_share = max(0.0, safe_finite_float(getattr(cfg, "harvest_floor_r_hi_share", 0.0), 0.0))
    raid_share = max(0.0, safe_finite_float(getattr(cfg, "harvest_floor_raid_share", 0.0), 0.0))
    if r_hi_share > 0.0 and r_hi is not None and r_hi > 0.0:
        floor = max(floor, r_hi_share * float(r_hi))
    if raid_share > 0.0 and raid_r_hi is not None and raid_r_hi > 0.0:
        floor = max(floor, raid_share * float(raid_r_hi))
    return floor


def _colony_debris_eval(
    state: GameState,
    rp: PlanetState,
    norm_coords: str,
    known_debris: int,
    *,
    per_rec_cap: int,
    miner_spec: int,
    debris_count: int,
) -> tuple[float, float, int, bool] | None:
    avail_s11 = max(0, safe_int((rp.ships or {}).get("s11", 0), 0))
    if avail_s11 <= 0:
        return None
    if debris_count <= 1:
        qty = avail_s11
    elif known_debris > 0:
        qty = max(1, min(avail_s11, math.ceil(known_debris / per_rec_cap)))
    else:
        qty = max(1, min(avail_s11, max(2, math.ceil(DEFAULT_UNKNOWN_DEBRIS_RESOURCES / per_rec_cap))))
    cap = fleet_cargo_capacity({"s11": qty}, miner_spec_level=miner_spec)
    exp_rubble = min(known_debris, cap) if known_debris > 0 else min(cap, DEFAULT_UNKNOWN_DEBRIS_RESOURCES)
    flight_s = estimate_fleet_flight_seconds(
        str(rp.coords or ""), norm_coords, {"s11": qty}, researches=state.researches, round_trip=True
    )
    if (flight_s / 2.0) > MAX_RECYCLE_OUTBOUND_SECONDS + 1e-6:
        return None
    if flight_s > 12.0 * 3600.0:
        m_rp = _GALAXY_PREFIX_RE.match(str(rp.coords or "").strip())
        m_tg = _GALAXY_PREFIX_RE.match(norm_coords)
        if m_rp and m_tg and int(m_rp.group(1)) != int(m_tg.group(1)):
            return None
    rph = estimate_resource_per_hour(exp_rubble, flight_s)
    full_clear = bool(known_debris > 0 and (avail_s11 * per_rec_cap) >= known_debris)
    return rph, flight_s, exp_rubble, full_clear


def _event_exempt_recycle_coords(
    state: GameState,
    cfg: StrategyConfig,
    rec_planets: list[PlanetState],
    debris_targets: list[tuple[str, int]],
    *,
    in_flight_rec: set[str],
    per_rec_cap: int,
    miner_spec: int,
    yardstick: _YardstickSnapProto | None = None,
    cost_gate: RecycleCostGate | None = None,
) -> set[str]:
    ev = resolve_rubblefields_event_state(state, cfg)
    ev_rem = safe_int(ev.get("remaining"), 0) if bool(ev.get("active")) and bool(ev.get("bypass_low_cap")) else 0
    ev_cap = safe_int(ev.get("max_concurrent_slots"), 0)
    if ev_cap > 0:
        ev_rem = min(ev_rem, max(0, ev_cap - len(in_flight_rec)))
    if ev_rem <= 0:
        return set()
    rs = getattr(state, "raid_stats", None) or {}
    sp_status = rs.get("space_pass_status") if isinstance(rs, Mapping) else None
    ref_now = max(0.0, safe_finite_float(getattr(state, "timestamp", 0.0), 0.0))
    pace = resolve_rubble_pace_state(
        ev,
        sp_status,
        find_rubble_space_pass_task(sp_status),
        in_flight_rec=len(in_flight_rec),
        now_ts=ref_now if ref_now > 0.0 else 0.0,
    )
    pace_behind = bool(pace.get("pace_behind", False))
    ev_cands: list[tuple[float, float, str]] = []
    for nc, known in debris_targets:
        if known <= 0:
            continue
        is_valuable = known >= RUBBLE_EVENT_HIGH_VALUE_MIN
        best_cand: tuple[float, float] | None = None
        for rp in rec_planets:
            res = _colony_debris_eval(
                state, rp, nc, known, per_rec_cap=per_rec_cap, miner_spec=miner_spec, debris_count=len(debris_targets)
            )
            if res is None or not res[3]:
                continue
            rph, ft, exp_rubble, _full_clear = res
            if not is_valuable and ft > RUBBLE_EVENT_SHORT_RT_MAX_SECONDS + 1e-6:
                continue
            if not is_valuable and not pace_behind:
                if cost_gate is not None and cost_gate.rejects(
                    known_debris=known, exp_rubble=exp_rubble, is_event=False, is_tutorial=False
                ):
                    continue
                floor = effective_colony_harvest_floor(cfg, yardstick, rp.planet_id)
                if floor > 0.0 and rph < floor - 1e-6:
                    continue
            if best_cand is None or (-rph, ft) < (-best_cand[0], best_cand[1]):
                best_cand = (rph, ft)
        if best_cand is not None:
            ev_cands.append((best_cand[0], best_cand[1], nc))
    ev_cands.sort(key=lambda item: (-item[0], item[1], item[2]))
    return {nc for _rph, _ft, nc in ev_cands[:ev_rem]}


def _collect_debris_targets(state: GameState, own_coords: set[str], in_flight_rec: set[str]) -> list[tuple[str, int]]:
    debris_targets: list[tuple[str, int]] = []
    seen_coords: set[str] = set()
    for t in getattr(state, "raid_targets", ()) or ():
        if not isinstance(t, Mapping) or not bool(t.get("has_debris")):
            continue
        nc = normalize_coords(str(t.get("coords") or ""))
        if not nc or nc in own_coords or nc in seen_coords or nc in in_flight_rec:
            continue
        seen_coords.add(nc)
        debris_targets.append((nc, debris_known_amount(t)))
    return debris_targets


@dataclass(frozen=True)
class RecycleCostGate:
    """Combined page-cost + galaxy-hit-price rejection gate for `RECYCLE`."""

    page_threshold: float
    hit_enabled: bool
    hit_price_res: float
    is_night: bool

    def rejects(
        self,
        *,
        known_debris: int,
        exp_rubble: int,
        is_event: bool = False,
        is_tutorial: bool = False,
    ) -> bool:
        """Return True when the debris target fails either cost or galaxy-hit-price gate."""
        return should_reject_recycle_by_page_cost(
            known_debris=known_debris,
            exp_rubble=exp_rubble,
            threshold_res=self.page_threshold,
            is_event=is_event,
            is_tutorial=is_tutorial,
        ) or should_reject_recycle_by_galaxy_hit_price(
            known_debris=known_debris,
            exp_rubble=exp_rubble,
            hit_price_res=self.hit_price_res,
            is_night=self.is_night,
            is_event=is_event,
            is_tutorial=is_tutorial,
            enabled=self.hit_enabled,
        )


def extract_recycle_cost_gate(
    state: GameState | None,
    cfg: StrategyConfig,
    *,
    ref_now: float | None = None,
) -> RecycleCostGate:
    """Resolve `RecycleCostGate` from state/ref_now clock and `StrategyConfig`."""
    _, _, _, page_threshold = extract_recycle_page_cost_params(state, cfg)
    eff_now: float | None = None
    if ref_now is not None and float(ref_now) > 0.0:
        eff_now = float(ref_now)
    elif state is not None and state.timestamp and float(state.timestamp) > 0.0:
        eff_now = float(state.timestamp)
    hit_enabled, hit_price_res, is_night = resolve_recycle_galaxy_hit_price_res(
        cfg, now_ts=eff_now, state_or_stats=state
    )
    return RecycleCostGate(
        page_threshold=page_threshold,
        hit_enabled=hit_enabled,
        hit_price_res=hit_price_res,
        is_night=is_night,
    )


def _eval_target_floor_vs_page_cost(
    state: GameState,
    cfg: StrategyConfig,
    yardstick: _YardstickSnapProto | None,
    rec_planets: list[PlanetState],
    nc: str,
    known: int,
    *,
    per_rec_cap: int,
    miner_spec: int,
    debris_count: int,
    cost_gate: RecycleCostGate,
    is_tut: bool,
) -> tuple[str, float, float]:
    any_valid = False
    best_rej_rph = 0.0
    saw_page_rej = False
    best_page_flight_s = 0.0
    for rp in rec_planets:
        ev_res = _colony_debris_eval(
            state, rp, nc, known, per_rec_cap=per_rec_cap, miner_spec=miner_spec, debris_count=debris_count
        )
        if ev_res is None:
            continue
        rph, flight_s, exp_rubble, _full_clear = ev_res
        any_valid = True
        floor = effective_colony_harvest_floor(cfg, yardstick, rp.planet_id)
        if floor > 0.0 and rph < floor - 1e-6:
            best_rej_rph = max(best_rej_rph, rph)
            continue
        if cost_gate.rejects(known_debris=known, exp_rubble=exp_rubble, is_event=False, is_tutorial=is_tut):
            saw_page_rej = True
            best_page_flight_s = flight_s if best_page_flight_s <= 0.0 else min(best_page_flight_s, flight_s)
            continue
        return "accepted", 0.0, 0.0
    if not any_valid:
        return "none", 0.0, 0.0
    return ("page_cost", 0.0, best_page_flight_s) if saw_page_rej else ("floor", best_rej_rph, 0.0)


def _eval_target_floor_vs_page_cost_fast(
    rec_meta: list[tuple[int, tuple[int, int, int] | None, int | None, float]],
    nc: str,
    known: int,
    *,
    per_rec_cap: int,
    base_s11_cargo: int,
    spec_lvl: int,
    s11_sqrt: float,
    debris_count: int,
    cost_gate: RecycleCostGate,
    is_tut: bool,
) -> tuple[str, float, float]:
    any_valid = False
    best_rej_rph = 0.0
    saw_page_rej = False
    best_page_flight_s = 0.0
    t_parts = extract_coords_parts(nc)
    m_tg = _GALAXY_PREFIX_RE.match(nc)
    tg_gal = int(m_tg.group(1)) if m_tg else None
    need_qty = (
        math.ceil(known / per_rec_cap)
        if known > 0
        else max(2, math.ceil(DEFAULT_UNKNOWN_DEBRIS_RESOURCES / per_rec_cap))
    )
    known_eff = known if known > 0 else DEFAULT_UNKNOWN_DEBRIS_RESOURCES
    for avail_s11, rp_parts, rp_gal, floor in rec_meta:
        qty = avail_s11 if debris_count <= 1 else max(1, min(avail_s11, need_qty))
        raw_cap = qty * base_s11_cargo
        cap = (
            (int(raw_cap * (1.0 + 0.05 * spec_lvl)) if raw_cap < 10**290 else (raw_cap * (100 + 5 * spec_lvl)) // 100)
            if spec_lvl > 0
            else raw_cap
        )
        exp_rubble = min(known_eff, cap)
        flight_s = round(
            max(1.0, 2.0 * (FLIGHT_SECONDS_SCALE * flight_time_factor_parts(rp_parts, t_parts) / s11_sqrt)), 2
        )
        if (flight_s / 2.0) > MAX_RECYCLE_OUTBOUND_SECONDS + 1e-6:
            continue
        if flight_s > 12.0 * 3600.0 and rp_gal is not None and tg_gal is not None and rp_gal != tg_gal:
            continue
        rph = estimate_resource_per_hour(exp_rubble, flight_s)
        any_valid = True
        if floor > 0.0 and rph < floor - 1e-6:
            best_rej_rph = max(best_rej_rph, rph)
            continue
        if cost_gate.rejects(known_debris=known, exp_rubble=exp_rubble, is_event=False, is_tutorial=is_tut):
            saw_page_rej = True
            best_page_flight_s = flight_s if best_page_flight_s <= 0.0 else min(best_page_flight_s, flight_s)
            continue
        return "accepted", 0.0, 0.0
    if not any_valid:
        return "none", 0.0, 0.0
    return ("page_cost", 0.0, best_page_flight_s) if saw_page_rej else ("floor", best_rej_rph, 0.0)


def summarize_recycle_rejections(
    state: GameState | None,
    cfg: StrategyConfig,
    yardstick: _YardstickSnapProto | None,
) -> dict[str, object]:
    """Return mutually exclusive RECYCLE floor vs page-cost rejection metrics and `pages_saved_per_hour_est`."""
    empty_map = {kind: 0 for kind in PAGE_COST_TRACKED_KINDS}
    base_out: dict[str, object] = {
        "floor_rejected_count": 0,
        "floor_rejected_value_per_day": 0,
        "rejected_by_floor": dict(empty_map),
        "rejected_by_page_cost": dict(empty_map),
        "pages_saved_per_hour_est": 0.0,
    }
    if state is None or not state.planets:
        return base_out
    rec_planets = [
        p
        for p in state.planets
        if normalize_planet_type(p) != "raid" and safe_int((p.ships or {}).get("s11", 0), 0) > 0
    ]
    if not rec_planets:
        return base_out
    in_flight_rec = extract_in_flight_recycle_coords(state)
    debris_targets = _collect_debris_targets(
        state, {normalize_coords(str(p.coords or "")) for p in state.planets}, in_flight_rec
    )
    if not debris_targets:
        return base_out

    miner_spec = safe_int((getattr(state, "specs", None) or {}).get("miner", 0), 0)
    base_s11_cargo = fleet_cargo_capacity({"s11": 1})
    spec_lvl = min(100_000, max(0, miner_spec))
    per_rec_cap = max(1, fleet_cargo_capacity({"s11": 1}, miner_spec_level=miner_spec))
    _, _price_res, est_pages_rec, _page_threshold = extract_recycle_page_cost_params(state, cfg)
    cost_gate = extract_recycle_cost_gate(state, cfg)
    ev_exempt = _event_exempt_recycle_coords(
        state,
        cfg,
        rec_planets,
        debris_targets,
        in_flight_rec=in_flight_rec,
        per_rec_cap=per_rec_cap,
        miner_spec=miner_spec,
        yardstick=yardstick,
        cost_gate=cost_gate,
    )
    is_tut = bool(getattr(state, "tutorial", None) is not None and not getattr(state.tutorial, "can_complete", False))
    s11_spd = ship_effective_speed("s11", state.researches)
    s11_sqrt = math.sqrt(s11_spd if s11_spd > 0.0 else 3000.0)
    rec_meta: list[tuple[int, tuple[int, int, int] | None, int | None, float]] = []
    for rp in rec_planets:
        avail_s11 = max(0, safe_int((rp.ships or {}).get("s11", 0), 0))
        if avail_s11 <= 0:
            continue
        rp_c = str(rp.coords or "")
        m_rp = _GALAXY_PREFIX_RE.match(rp_c.strip())
        rec_meta.append(
            (
                avail_s11,
                extract_coords_parts(rp_c),
                int(m_rp.group(1)) if m_rp else None,
                effective_colony_harvest_floor(cfg, yardstick, rp.planet_id),
            )
        )
    floor_cnt, floor_val_day, page_cnt, pages_saved_h = 0, 0.0, 0, 0.0
    n_debris = len(debris_targets)
    for nc, known in debris_targets:
        if nc in ev_exempt:
            continue
        verdict, rej_rph, page_flight_s = _eval_target_floor_vs_page_cost_fast(
            rec_meta,
            nc,
            known,
            per_rec_cap=per_rec_cap,
            base_s11_cargo=base_s11_cargo,
            spec_lvl=spec_lvl,
            s11_sqrt=s11_sqrt,
            debris_count=n_debris,
            cost_gate=cost_gate,
            is_tut=is_tut,
        )
        if verdict == "page_cost":
            page_cnt += 1
            if est_pages_rec is not None and est_pages_rec > 0.0 and page_flight_s > 0.0:
                pages_saved_h += est_pages_rec / max(page_flight_s / 3600.0, 1.0 / 3600.0)
        elif verdict == "floor":
            floor_cnt += 1
            floor_val_day += rej_rph * 24.0

    rej_floor_map, rej_page_map = dict(empty_map), dict(empty_map)
    rej_floor_map["RECYCLE"] = floor_cnt
    rej_page_map["RECYCLE"] = page_cnt
    return {
        "floor_rejected_count": floor_cnt,
        "floor_rejected_value_per_day": round(floor_val_day),
        "rejected_by_floor": rej_floor_map,
        "rejected_by_page_cost": rej_page_map,
        "pages_saved_per_hour_est": round(pages_saved_h, 2),
    }


def extract_yardstick_page_cost_meta(state: GameState | None, cfg: StrategyConfig) -> dict[str, object]:
    """Return typed rolling page-cost metadata dict for `SlotYardstickSnapshot`."""
    pc_econ = extract_page_cost_economics(state)
    pc_enabled, pc_price, _est_rec, pc_thresh = extract_recycle_page_cost_params(state, cfg)
    raw_est = pc_econ.get("est_pages")
    est_pages_map: dict[str, float | None] = {}
    for k in PAGE_COST_TRACKED_KINDS:
        fv = safe_finite_float(raw_est.get(k), -1.0) if isinstance(raw_est, Mapping) else -1.0
        est_pages_map[k] = round(fv, 2) if fv > 0.0 else None
    med_raw = pc_econ.get("median_stop_hours")
    med_h = float(med_raw) if isinstance(med_raw, (int, float)) and not isinstance(med_raw, bool) else None
    return {
        "page_cost_enabled": pc_enabled,
        "page_price_res": round(pc_price) if pc_price > 0.0 else int(DEFAULT_PAGE_PRICE_RES),
        "using_default_page_price": bool(pc_econ.get("using_default_price", True)),
        "gates_used": safe_int(pc_econ.get("gates_used", 0), 0),
        "median_stop_hours": med_h,
        "recycle_page_cost_threshold_res": round(pc_thresh),
        "est_pages": est_pages_map,
    }


def summarize_harvest_floor_rejections(
    state: GameState | None,
    cfg: StrategyConfig,
    yardstick: _YardstickSnapProto | None,
) -> tuple[int, int]:
    """Return `(rejected_candidate_count, rejected_value_per_day)` caused by the active harvest floor."""
    info = summarize_recycle_rejections(state, cfg, yardstick)
    return safe_int(info.get("floor_rejected_count"), 0), safe_int(info.get("floor_rejected_value_per_day"), 0)


@dataclass(frozen=True)
class ReadyHarvestDemand:
    """Per-origin ready RECYCLE slot and `s11` demand used to detect raid-vs-harvest contention."""

    ready_slots_by_pid: Mapping[int, int]
    ready_low_slots_by_pid: Mapping[int, int]
    ready_s11_by_pid: Mapping[int, int]
    docked_s11_by_pid: Mapping[int, int]


def raid_competes_with_ready_harvest(
    demand: ReadyHarvestDemand | None,
    *,
    planet_id: int,
    ships: Mapping[str, int],
    free_slots: int,
    free_low_slots: int | None = None,
    is_low_value: bool = False,
    docked_s11: int | None = None,
) -> bool:
    """Return True only when an ATTACK contests BOTH a ready harvest slot AND ready harvest `s11` hulls."""
    if demand is None:
        return False
    raid_s11 = max(0, safe_int(ships.get("s11", 0), 0))
    if raid_s11 <= 0:
        return False
    ready_slots = max(0, safe_int(demand.ready_slots_by_pid.get(planet_id, 0), 0))
    if ready_slots <= 0:
        return False
    avail_s11 = (
        max(0, safe_int(docked_s11, 0))
        if docked_s11 is not None
        else max(0, safe_int(demand.docked_s11_by_pid.get(planet_id, 0), 0))
    )
    ready_s11 = max(0, safe_int(demand.ready_s11_by_pid.get(planet_id, 0), 0))
    if avail_s11 >= ready_s11 + raid_s11:
        return False
    if free_slots <= ready_slots:
        return True
    if is_low_value and free_low_slots is not None:
        ready_low = max(0, safe_int(demand.ready_low_slots_by_pid.get(planet_id, 0), 0))
        if ready_low > 0 and free_low_slots <= ready_low:
            return True
    return False


__all__ = [
    "MAX_RECYCLE_OUTBOUND_SECONDS",
    "ReadyHarvestDemand",
    "RecycleCostGate",
    "debris_known_amount",
    "effective_colony_harvest_floor",
    "extract_recycle_cost_gate",
    "extract_yardstick_page_cost_meta",
    "raid_competes_with_ready_harvest",
    "summarize_harvest_floor_rejections",
    "summarize_recycle_rejections",
]
