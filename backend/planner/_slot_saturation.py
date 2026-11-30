"""Shared 24-48h per-planet fleet-slot saturation test and marginal slot yield helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.hostile_alerts import DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS, effective_non_escape_slots
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    Resources,
    classify_queue_mission,
    is_in_flight_fleet_job,
    normalize_planet_type,
)
from backend.planner._slot_sat_payback import B10PaybackVerdict, evaluate_b10_payback, format_b10_hold_reason
from backend.planner._starbase_prices import PriceVec4

MIN_SLOT_SAT_SAMPLES: int = 60


@runtime_checkable
class _EscapeReserveConfigLike(Protocol):
    colony_escape_reserved_slots: int


@dataclass(frozen=True)
class SlotSaturationDetail:
    """Resolved per-planet slot saturation metrics evaluated against usable non-escape slots."""

    saturated: bool
    share: float
    eff_slots: int
    usable_slots: int
    samples: int
    min_samples: int
    sat_samples: int
    mean_flights: float
    peak_flights: int
    telemetry_present: bool
    window_hours: float = 48.0


@dataclass(frozen=True)
class B10ClampDecision:
    """Config Optimizer ``b10`` target decision with optional hold explanation metadata."""

    target_b10: int
    wanted_b10: int
    floor_b10: int
    held_below_wanted: bool
    sat_detail: SlotSaturationDetail
    payback: B10PaybackVerdict | None
    hold_reason: str = ""


def is_slot_saturation_enabled(source: object = None, fallback: object = None) -> bool:
    """Resolve boolean `ai_slot_saturation_enabled` toggle from config/params/meta (default True)."""
    for obj in (source, fallback):
        if isinstance(obj, Mapping) and "ai_slot_saturation_enabled" in obj:
            raw = obj.get("ai_slot_saturation_enabled")
            if isinstance(raw, bool):
                return raw
            if isinstance(raw, (int, float)):
                return bool(raw)
            if isinstance(raw, str):
                low = raw.strip().lower()
                if low in ("false", "0", "no", "off"):
                    return False
                if low in ("true", "1", "yes", "on"):
                    return True
        elif obj is not None and not isinstance(obj, Mapping) and hasattr(obj, "ai_slot_saturation_enabled"):
            return bool(getattr(obj, "ai_slot_saturation_enabled", True))
    return True


def extract_sat_root(
    state: object,
    attack_telemetry: Mapping[str, object] | None = None,
    sat_override: Mapping[str, object] | None = None,
) -> Mapping[str, object]:
    """Extract the 48h slot-saturation telemetry map from override, telemetry, or `state.raid_stats`."""
    if isinstance(sat_override, Mapping) and sat_override:
        return sat_override
    if isinstance(attack_telemetry, Mapping):
        raw = attack_telemetry.get("slot_saturation")
        if isinstance(raw, Mapping) and raw:
            return raw
    rs = getattr(state, "raid_stats", None) if state is not None else None
    if isinstance(rs, Mapping):
        raw_s = rs.get("slot_saturation")
        if isinstance(raw_s, Mapping):
            return raw_s
    return {}


def extract_live_normal_by_pid(state: object) -> dict[int, object]:
    """Return `{planet_id: planet}` for live normal planets in `state.planets`."""
    live_by_pid: dict[int, object] = {}
    for p in getattr(state, "planets", None) or ():
        if normalize_planet_type(p) == "normal":
            pid, _ = _planet_id_and_coords(p)
            if pid > 0:
                live_by_pid[pid] = p
    return live_by_pid


def _planet_id_and_coords(planet: object) -> tuple[int, str]:
    if isinstance(planet, Mapping):
        pid = coerce_int(planet.get("planet_id"), 0)
        coords = normalize_coords(str(planet.get("coords") or ""))
        return pid, coords
    pid = coerce_int(getattr(planet, "planet_id", 0), 0)
    coords = normalize_coords(str(getattr(planet, "coords", "") or ""))
    return pid, coords


def _planet_b10_level(planet: object) -> int:
    if isinstance(planet, Mapping):
        lvls = planet.get("levels") or planet.get("buildings") or planet.get("built_levels")
        return max(0, coerce_int(lvls.get("b10"), 0)) if isinstance(lvls, Mapping) else 0
    bld_fn = getattr(planet, "building_level", None)
    if callable(bld_fn):
        return max(0, coerce_int(bld_fn(10), 0))
    bld_map = getattr(planet, "buildings", None)
    return max(0, coerce_int(bld_map.get("b10"), 0)) if isinstance(bld_map, Mapping) else 0


def in_progress_b10_by_planet(state: object) -> dict[int, int]:
    """Return max in-progress Fleet base (`b10`) target level per planet ID from `state.active_queues`."""
    if state is None:
        return {}
    pid_by_coords: dict[str, int] = {}
    for p in getattr(state, "planets", None) or ():
        pid, norm_c = _planet_id_and_coords(p)
        if pid > 0 and norm_c:
            pid_by_coords[norm_c] = pid
    default_pid = coerce_int(getattr(state, "active_planet_id", 0), 0)
    out: dict[int, int] = {}
    for q in getattr(state, "active_queues", None) or ():
        if str(getattr(q, "category", "") or "").strip().lower() != "building":
            continue
        bid = coerce_int(getattr(q, "building_id", 0), 0)
        name_low = str(getattr(q, "name", "") or "").strip().lower()
        if bid != 10 and "fleet base" not in name_low:
            continue
        orig_c = normalize_coords(str(getattr(q, "origin_coords", "") or ""))
        pid = pid_by_coords.get(orig_c, default_pid)
        lvl = max(0, coerce_int(getattr(q, "target_level", 0), 0))
        if pid > 0 and lvl > out.get(pid, 0):
            out[pid] = lvl
    return out


def planet_effective_slot_limit(
    state: object,
    planet: object,
    sat_root: Mapping[str, object] | None = None,
    *,
    in_prog_b10: Mapping[int, int] | None = None,
) -> tuple[int, int]:
    """Return `(current_slots, slots_including_in_progress_b10)` using reported limits or `1 + b10`."""
    pid, coords = _planet_id_and_coords(planet)
    cur_b10 = _planet_b10_level(planet)
    rs = getattr(state, "raid_stats", None) if state is not None else None
    limits = rs.get("fleet_slot_limits") if isinstance(rs, Mapping) else None
    cur_slots: int | None = None
    if isinstance(limits, Mapping):
        raw_lim = limits.get(pid)
        if raw_lim is None:
            raw_lim = limits.get(str(pid))
        if raw_lim is not None:
            lim_i = coerce_int(raw_lim, -1)
            if lim_i >= 0:
                cur_slots = lim_i
    if cur_slots is None and isinstance(sat_root, Mapping):
        by_p = sat_root.get("by_planet")
        if isinstance(by_p, Mapping):
            entry = by_p.get(str(pid)) or (by_p.get(coords) if coords else None)
            if isinstance(entry, Mapping):
                last_lim = coerce_int(entry.get("current_limit", entry.get("last_limit")), -1)
                last_lvl = coerce_int(entry.get("last_level"), -1)
                if last_lim > 0:
                    if last_lvl >= 1 and cur_b10 != last_lvl:
                        off = max(0, min(1, last_lim - last_lvl))
                        cur_slots = max(1, cur_b10 + off)
                    else:
                        cur_slots = last_lim
    if cur_slots is None:
        cur_slots = 1 + cur_b10
    ip_map = in_prog_b10 if in_prog_b10 is not None else in_progress_b10_by_planet(state)
    after_b10 = max(cur_b10, ip_map.get(pid, 0))
    return cur_slots, cur_slots + max(0, after_b10 - cur_b10)


def resolve_colony_escape_reserved(
    colony_reserved: int | None = None,
    *,
    state: object = None,
    telemetry: Mapping[str, object] | None = None,
    sat_override: Mapping[str, object] | None = None,
) -> int:
    """Resolve `colony_escape_reserved_slots` from explicit arg, config/state, or telemetry."""
    if colony_reserved is not None:
        return max(0, int(colony_reserved))
    cfg = getattr(state, "config", None) if state is not None else None
    if isinstance(cfg, _EscapeReserveConfigLike):
        return max(0, coerce_int(cfg.colony_escape_reserved_slots, DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS))
    sat_root = extract_sat_root(state, telemetry, sat_override)
    if "colony_escape_reserved_slots" in sat_root:
        return max(0, coerce_int(sat_root.get("colony_escape_reserved_slots"), DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS))
    return DEFAULT_COLONY_ESCAPE_RESERVED_SLOTS


def resolve_planet_marginal_vec4(
    state: object,
    planet: object,
    *,
    telemetry: Mapping[str, object] | None = None,
    sat_override: Mapping[str, object] | None = None,
    slot_income: Mapping[str, float] | None = None,
) -> PriceVec4:
    """Resolve uncramped per-planet measured marginal `res/h` vector across primary resources."""
    pid, coords = _planet_id_and_coords(planet)
    sat_root = extract_sat_root(state, telemetry, sat_override)
    raw_mh = sat_root.get("marginal_hourly")
    marg_h = raw_mh if isinstance(raw_mh, Mapping) else {}
    base_vec: PriceVec4 = (
        max(0.0, coerce_finite_float(marg_h.get("pig_iron"), 0.0)),
        max(0.0, coerce_finite_float(marg_h.get("metal"), 0.0)),
        max(0.0, coerce_finite_float(marg_h.get("kryptonite"), 0.0)),
        max(0.0, coerce_finite_float(marg_h.get("spice"), 0.0)),
    )
    base_rph = sum(base_vec)
    raw_bp = sat_root.get("by_planet")
    by_p: Mapping[object, object] = raw_bp if isinstance(raw_bp, Mapping) else {}
    entry = by_p.get(str(pid)) or (by_p.get(coords) if coords else None)
    p_rph = coerce_finite_float(entry.get("marginal_rph"), 0.0) if isinstance(entry, Mapping) else 0.0
    if base_rph > 0.0:
        target_rph = min(p_rph, base_rph) if p_rph > 0.0 else base_rph
        scale = max(0.0, target_rph) / base_rph
        return (base_vec[0] * scale, base_vec[1] * scale, base_vec[2] * scale, base_vec[3] * scale)
    if p_rph > 0.0:
        return (0.25 * p_rph, 0.25 * p_rph, 0.25 * p_rph, 0.25 * p_rph)
    if isinstance(slot_income, Mapping):
        emp_vec: PriceVec4 = (
            max(0.0, coerce_finite_float(slot_income.get("pig_iron"), 0.0)),
            max(0.0, coerce_finite_float(slot_income.get("metal"), 0.0)),
            max(0.0, coerce_finite_float(slot_income.get("kryptonite"), 0.0)),
            max(0.0, coerce_finite_float(slot_income.get("spice"), 0.0)),
        )
        if sum(emp_vec) > 0.0:
            return emp_vec
    return (0.0, 0.0, 0.0, 0.0)


def planet_live_high_p01_in_flight(state: object, planet: object) -> int:
    """Count all live in-flight non-`SPY` fleets originating from `planet`."""
    pid, coords = _planet_id_and_coords(planet)
    if state is None or pid <= 0:
        return 0
    default_pid = coerce_int(getattr(state, "active_planet_id", 0), 0)
    count = 0
    for q in getattr(state, "active_queues", None) or ():
        if not is_in_flight_fleet_job(q):
            continue
        q_c = extract_coords_from_text(str(getattr(q, "origin_coords", "") or ""))
        if q_c:
            if not coords or q_c != coords:
                continue
        elif default_pid != pid:
            continue
        if classify_queue_mission(q) == "SPY":
            continue
        count += 1
    return count


def _coerce_planet_for_escape_slots(planet: object) -> PlanetState | None:
    if isinstance(planet, PlanetState):
        return planet
    pid, coords = _planet_id_and_coords(planet)
    if pid <= 0 and not coords:
        return None
    return PlanetState(
        planet_id=pid,
        name="",
        coords=coords,
        planet_type="normal",
        temperature=0,
        fields_used=0,
        fields_max=0,
        resources=Resources(),
        storage=Resources(),
        energy=EnergyBalance(),
    )


def _detail_from_db_entry(
    *,
    entry: Mapping[object, object],
    sat_root: Mapping[str, object],
    cur_slots: int,
    eff_slots: int,
    usable_slots: int,
    cur_b10: int,
    win_h: float,
) -> SlotSaturationDetail:
    entry_lim = coerce_int(entry.get("current_limit", entry.get("last_limit")), -1)
    entry_lvl = coerce_int(entry.get("last_level"), -1)
    limit_matches = (
        eff_slots == cur_slots
        and (entry_lim <= 0 or entry_lim == eff_slots)
        and (entry_lvl < 0 or cur_b10 == entry_lvl)
    )
    min_s = max(1, coerce_int(entry.get("min_samples", sat_root.get("min_samples")), MIN_SLOT_SAT_SAMPLES))
    if not limit_matches:
        return SlotSaturationDetail(False, 0.0, eff_slots, usable_slots, 0, min_s, 0, 0.0, 0, True, win_h)

    samples = max(0, coerce_int(entry.get("samples"), 0))
    raw_sat = entry.get("sat_samples", entry.get("hi_cap_samples"))
    sat_samples = min(samples, max(0, coerce_int(raw_sat, 0))) if raw_sat is not None else 0
    if samples >= min_s and samples > 0:
        if raw_sat is not None:
            share = sat_samples / float(samples)
        else:
            raw_share = coerce_finite_float(entry.get("sat_share"), 0.0)
            share = min(1.0, max(0.0, raw_share))
            sat_samples = round(share * samples)
    else:
        share = 0.0
    mean_flights = max(0.0, coerce_finite_float(entry.get("mean_flights_48h"), 0.0))
    peak_flights = max(0, coerce_int(entry.get("peak_flights_48h", entry.get("peak_hi_p01_48h")), 0))
    saturated = eff_slots > 0 and usable_slots >= 0 and samples >= min_s and share > 0.0
    return SlotSaturationDetail(
        saturated=saturated,
        share=share,
        eff_slots=eff_slots,
        usable_slots=usable_slots,
        samples=samples,
        min_samples=min_s,
        sat_samples=sat_samples,
        mean_flights=mean_flights,
        peak_flights=peak_flights,
        telemetry_present=True,
        window_hours=win_h,
    )


def planet_slot_saturation_detail(
    state: object,
    planet: object,
    *,
    telemetry: Mapping[str, object] | None = None,
    sat_override: Mapping[str, object] | None = None,
    in_prog_b10: Mapping[int, int] | None = None,
    colony_reserved: int | None = None,
) -> SlotSaturationDetail:
    """Compute share-based slot saturation on running current-limit samples against usable slots."""
    pid, coords = _planet_id_and_coords(planet)
    sat_root = extract_sat_root(state, telemetry, sat_override)
    cur_slots, eff_slots = planet_effective_slot_limit(state, planet, sat_root, in_prog_b10=in_prog_b10)
    eff_resv = resolve_colony_escape_reserved(
        colony_reserved, state=state, telemetry=telemetry, sat_override=sat_override
    )
    gs = state if isinstance(state, GameState) else None
    ps = _coerce_planet_for_escape_slots(planet)
    usable_slots = effective_non_escape_slots(eff_slots, ps, state=gs, colony_reserved=eff_resv) if eff_slots > 0 else 0
    win_h = max(1.0, coerce_finite_float(sat_root.get("window_hours"), 48.0))
    raw_bp = sat_root.get("by_planet")
    if not isinstance(raw_bp, Mapping):
        live_non_spy = planet_live_high_p01_in_flight(state, planet)
        return SlotSaturationDetail(
            saturated=False,
            share=0.0,
            eff_slots=eff_slots,
            usable_slots=usable_slots,
            samples=0,
            min_samples=MIN_SLOT_SAT_SAMPLES,
            sat_samples=0,
            mean_flights=0.0,
            peak_flights=live_non_spy,
            telemetry_present=False,
            window_hours=win_h,
        )

    entry = raw_bp.get(str(pid)) or (raw_bp.get(coords) if coords else None)
    if not isinstance(entry, Mapping):
        return SlotSaturationDetail(
            False, 0.0, eff_slots, usable_slots, 0, MIN_SLOT_SAT_SAMPLES, 0, 0.0, 0, True, win_h
        )
    return _detail_from_db_entry(
        entry=entry,
        sat_root=sat_root,
        cur_slots=cur_slots,
        eff_slots=eff_slots,
        usable_slots=usable_slots,
        cur_b10=_planet_b10_level(planet),
        win_h=win_h,
    )


def is_planet_slot_saturated(
    state: object,
    planet: object,
    *,
    telemetry: Mapping[str, object] | None = None,
    sat_override: Mapping[str, object] | None = None,
    in_prog_b10: Mapping[int, int] | None = None,
    colony_reserved: int | None = None,
) -> tuple[bool, int, int]:
    """Return `(saturated, effective_slots, peak_non_spy_flights)` from running usable-cap telemetry."""
    detail = planet_slot_saturation_detail(
        state,
        planet,
        telemetry=telemetry,
        sat_override=sat_override,
        in_prog_b10=in_prog_b10,
        colony_reserved=colony_reserved,
    )
    return detail.saturated, detail.eff_slots, detail.peak_flights


def clamp_config_opt_b10_decision(
    state: object | None,
    planet: object | None,
    wanted_b10: int,
    *,
    built_b10: int,
    reserved_b10: int,
    required_b10: int = 0,
    is_placeholder: bool = False,
    slot_saturation_enabled: bool = True,
    telemetry: Mapping[str, object] | None = None,
    valuation_mode: str = "starbase",
    payback_window_days: float = 14.0,
    colony_reserved: int | None = None,
    speedup_factor: float | None = None,
    starbase_prices: object = None,
    prev_starbase_prices: object = None,
) -> B10ClampDecision:
    """Compute Config Optimizer ``b10`` target following the same payback verdict as AI-Planner."""
    floor_b10 = max(1, int(built_b10), int(reserved_b10), int(required_b10))
    wanted = max(floor_b10, int(wanted_b10))
    empty_detail = SlotSaturationDetail(False, 0.0, 0, 0, 0, MIN_SLOT_SAT_SAMPLES, 0, 0.0, 0, False)
    if not slot_saturation_enabled:
        return B10ClampDecision(wanted, wanted, floor_b10, False, empty_detail, None, "")
    if is_placeholder or state is None or planet is None:
        return B10ClampDecision(floor_b10, wanted, floor_b10, wanted > floor_b10, empty_detail, None, "")

    detail = planet_slot_saturation_detail(state, planet, telemetry=telemetry, colony_reserved=colony_reserved)
    pid, _ = _planet_id_and_coords(planet)
    eff_b10 = max(int(built_b10), in_progress_b10_by_planet(state).get(pid, 0))
    if floor_b10 > eff_b10:
        reason = format_b10_hold_reason(
            wanted_b10=wanted,
            target_b10=floor_b10,
            samples=detail.samples,
            min_samples=detail.min_samples,
            sat_samples=detail.sat_samples,
            usable_slots=detail.usable_slots,
            mean_flights=detail.mean_flights,
            peak_flights=detail.peak_flights,
            window_hours=detail.window_hours,
        )
        return B10ClampDecision(floor_b10, wanted, floor_b10, wanted > floor_b10, detail, None, reason)

    marg4 = resolve_planet_marginal_vec4(state, planet, telemetry=telemetry)
    payback = evaluate_b10_payback(
        state=state,
        planet=planet,
        target_level=floor_b10 + 1,
        share=detail.share if detail.saturated else 0.0,
        marginal_vec4=marg4,
        telemetry=telemetry,
        valuation_mode=valuation_mode,
        payback_window_days=payback_window_days,
        speedup_factor=speedup_factor,
        starbase_prices=starbase_prices,
        prev_starbase_prices=prev_starbase_prices,
        reason_if_empty=("insufficient_samples" if 0 < detail.samples < detail.min_samples else "no_samples_at_cap"),
    )
    target_b10 = (floor_b10 + 1) if (detail.saturated and detail.eff_slots > 0 and payback.passes) else floor_b10
    reason = format_b10_hold_reason(
        wanted_b10=wanted,
        target_b10=target_b10,
        samples=detail.samples,
        min_samples=detail.min_samples,
        sat_samples=detail.sat_samples,
        usable_slots=detail.usable_slots,
        mean_flights=detail.mean_flights,
        peak_flights=detail.peak_flights,
        window_hours=detail.window_hours,
        payback=payback,
    )
    return B10ClampDecision(target_b10, wanted, floor_b10, wanted > target_b10, detail, payback, reason)


def clamp_config_opt_b10_target(
    state: object | None,
    planet: object | None,
    wanted_b10: int,
    *,
    built_b10: int,
    reserved_b10: int,
    required_b10: int = 0,
    is_placeholder: bool = False,
    slot_saturation_enabled: bool = True,
    telemetry: Mapping[str, object] | None = None,
    valuation_mode: str = "starbase",
    payback_window_days: float = 14.0,
    colony_reserved: int | None = None,
    speedup_factor: float | None = None,
    starbase_prices: object = None,
    prev_starbase_prices: object = None,
) -> int:
    """Clamp Config Optimizer `b10` target to built/reserved floor (+1 if saturated & passes payback)."""
    return clamp_config_opt_b10_decision(
        state,
        planet,
        wanted_b10,
        built_b10=built_b10,
        reserved_b10=reserved_b10,
        required_b10=required_b10,
        is_placeholder=is_placeholder,
        slot_saturation_enabled=slot_saturation_enabled,
        telemetry=telemetry,
        valuation_mode=valuation_mode,
        payback_window_days=payback_window_days,
        colony_reserved=colony_reserved,
        speedup_factor=speedup_factor,
        starbase_prices=starbase_prices,
        prev_starbase_prices=prev_starbase_prices,
    ).target_b10


def resolve_heuristic_fleet_base_target(
    state: object,
    planet: object,
    *,
    fb: int,
    slot_saturation_enabled: bool = True,
) -> tuple[int, bool, int, int]:
    """Return `(target_fb, slots_saturated, cur_slots, peak_hi_p01)` under slot saturation."""
    if not slot_saturation_enabled:
        cur_slots, _ = planet_effective_slot_limit(state, planet)
        return fb, False, cur_slots, 0
    saturated, eff_slots, peak = is_planet_slot_saturated(state, planet)
    cur_slots, _ = planet_effective_slot_limit(state, planet)
    if cur_slots <= 0 or fb < 1:
        return max(fb, 1), True, cur_slots, peak
    if saturated:
        return fb + 1, True, eff_slots, peak
    return fb, False, eff_slots, peak


def evaluate_heuristic_fleet_base_upgrade(
    state: object,
    planet: object,
    *,
    fb: int,
    dev: int,
    pig: int,
    kryp: int,
    wf: int,
    mission_ships: int,
    in_flight_here: int,
    staging_colony_ready: bool,
    is_fleeter: bool,
    slot_saturation_enabled: bool = True,
) -> tuple[int, bool, str, str]:
    """Return `(target_fb, slots_saturated, priority, reason)` for `_plan_fleet_base_upgrade`."""
    if slot_saturation_enabled:
        target_fb, slots_saturated, eff_slots, peak_hi = resolve_heuristic_fleet_base_target(
            state, planet, fb=fb, slot_saturation_enabled=True
        )
        if fb >= target_fb:
            return target_fb, slots_saturated, "", ""
        if eff_slots <= 0 or fb < 1:
            return (
                target_fb,
                slots_saturated,
                "P2",
                f"Build Fleet base L{fb + 1} (preserve >= 2 concurrent fleet slots for colony & P0/P1 ops)",
            )
        return (
            target_fb,
            slots_saturated,
            "P2",
            f"Expand Fleet base to L{fb + 1} (+1 per-planet concurrent flight slot: "
            f"{1 + fb} -> {2 + fb} flights; {peak_hi}/{eff_slots} high-value/P0-P1 flights)",
        )
    slots_saturated = in_flight_here >= (1 + fb)
    target_fb = 0
    if slots_saturated:
        target_fb = max(fb + 1, in_flight_here + 1)
    elif mission_ships >= 1 or in_flight_here > 0:
        target_fb = min(15, max(4 if is_fleeter else 2, dev // 2 + (3 if is_fleeter else 1)))
    elif staging_colony_ready:
        target_fb = min(15, max(3 if is_fleeter else 2, dev // 2 + (2 if is_fleeter else 1)))
    elif wf >= 1 and is_fleeter and min(pig, kryp) >= 8:
        target_fb = min(15, max(2, dev // 2 + 2))
    if fb >= target_fb:
        return target_fb, slots_saturated, "", ""
    fb_prio = "P2" if (slots_saturated or fb < 3 or in_flight_here >= max(1, fb)) else "P3"
    if slots_saturated:
        fb_reason = (
            f"Expand Fleet base to L{fb + 1} (+1 per-planet concurrent flight slot: "
            f"{1 + fb} -> {2 + fb} flights; {in_flight_here}/{1 + fb} currently in transit)"
        )
    elif wf == 0 and mission_ships == 0:
        fb_reason = (
            f"Build Fleet base L{fb + 1} ({1 + fb} -> {2 + fb} independent per-planet flight slots "
            f"for stationed raids & recyclers — no Weapons factory required)"
        )
    else:
        fb_reason = f"Increase Fleet base to L{fb + 1} ({1 + fb} -> {2 + fb} per-planet concurrent fleet flights)"
    return target_fb, slots_saturated, fb_prio, fb_reason


__all__ = [
    "MIN_SLOT_SAT_SAMPLES",
    "B10ClampDecision",
    "B10PaybackVerdict",
    "SlotSaturationDetail",
    "clamp_config_opt_b10_decision",
    "clamp_config_opt_b10_target",
    "evaluate_b10_payback",
    "evaluate_heuristic_fleet_base_upgrade",
    "extract_live_normal_by_pid",
    "extract_sat_root",
    "in_progress_b10_by_planet",
    "is_planet_slot_saturated",
    "is_slot_saturation_enabled",
    "planet_effective_slot_limit",
    "planet_live_high_p01_in_flight",
    "planet_slot_saturation_detail",
    "resolve_colony_escape_reserved",
    "resolve_heuristic_fleet_base_target",
    "resolve_planet_marginal_vec4",
]
