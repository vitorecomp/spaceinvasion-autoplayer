"""Shared 24-48h per-planet fleet-slot saturation test and marginal slot yield helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.combat._slot_yardstick_queue import _classify_queue_mission
from backend.core.coercion import coerce_int
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.model import GameState, QueueJob, is_in_flight_fleet_job, normalize_planet_type

_HIGH_LIVE_MISSIONS: frozenset[str] = frozenset(
    {"ATTACK", "ALIEN_ATTACK", "TRANSPORT", "STATION", "COLONIZE", "ESCAPE_FLIGHT"}
)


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
                last_lim = coerce_int(entry.get("last_limit"), -1)
                if last_lim > 0:
                    cur_slots = last_lim
    if cur_slots is None:
        cur_slots = 1 + cur_b10
    ip_map = in_prog_b10 if in_prog_b10 is not None else in_progress_b10_by_planet(state)
    after_b10 = max(cur_b10, ip_map.get(pid, 0))
    return cur_slots, cur_slots + max(0, after_b10 - cur_b10)


def _classify_saturation_mission(job: object) -> str:
    if isinstance(job, QueueJob):
        by_name = _classify_queue_mission(QueueJob(category=job.category, name=job.name, detail=""))
        if by_name != "OTHER":
            return by_name
        return _classify_queue_mission(job)
    fake = QueueJob(category="fleet", name=str(getattr(job, "name", "") or ""), detail="")
    by_name = _classify_queue_mission(fake)
    if by_name != "OTHER":
        return by_name
    return _classify_queue_mission(
        QueueJob(category="fleet", name=fake.name, detail=str(getattr(job, "detail", "") or ""))
    )


def planet_live_high_p01_in_flight(state: object, planet: object) -> int:
    """Count live in-flight high-value / P0 / P1 fleets originating from `planet`."""
    pid, coords = _planet_id_and_coords(planet)
    if state is None or pid <= 0:
        return 0
    recent: Sequence[object] = ()
    if isinstance(state, GameState):
        rs = getattr(state, "raid_stats", None)
        sy = rs.get("slot_yardstick_history") if isinstance(rs, Mapping) else None
        raw_rec = sy.get("recent_classes") if isinstance(sy, Mapping) else None
        if isinstance(raw_rec, Sequence) and not isinstance(raw_rec, (str, bytes)):
            recent = raw_rec
    recent_maps = [r for r in recent if isinstance(r, Mapping)]
    used_recent: set[int] = set()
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
        mission = _classify_saturation_mission(q)
        if mission not in _HIGH_LIVE_MISSIONS:
            continue
        if mission == "ATTACK" and recent_maps:
            dest_c = extract_coords_from_text(str(getattr(q, "name", "") or ""))
            is_low = False
            for idx, rec in enumerate(recent_maps):
                if idx in used_recent or coerce_int(rec.get("pid"), 0) != pid:
                    continue
                if str(rec.get("kind") or "").upper() != "ATTACK":
                    continue
                rec_c = normalize_coords(str(rec.get("target_coords") or ""))
                if dest_c and rec_c and rec_c != dest_c:
                    continue
                cls_s = str(rec.get("slot_class") or "").strip().lower()
                if cls_s in ("high", "low"):
                    used_recent.add(idx)
                    is_low = cls_s == "low"
                    break
            if is_low:
                continue
        count += 1
    return count


def is_planet_slot_saturated(
    state: object,
    planet: object,
    *,
    telemetry: Mapping[str, object] | None = None,
    sat_override: Mapping[str, object] | None = None,
    in_prog_b10: Mapping[int, int] | None = None,
) -> tuple[bool, int, int]:
    """Return `(saturated, effective_slots, peak_hi_p01)` from 48h history + live in-flight queues."""
    pid, coords = _planet_id_and_coords(planet)
    sat_root = extract_sat_root(state, telemetry, sat_override)
    raw_bp = sat_root.get("by_planet")
    by_p: Mapping[object, object] = raw_bp if isinstance(raw_bp, Mapping) else {}
    entry = by_p.get(str(pid)) or (by_p.get(coords) if coords else None)
    hist_peak = max(0, coerce_int(entry.get("peak_hi_p01_48h"), 0)) if isinstance(entry, Mapping) else 0
    live_hi = planet_live_high_p01_in_flight(state, planet)
    peak_hi_p01 = max(hist_peak, live_hi)
    _cur_slots, eff_slots = planet_effective_slot_limit(state, planet, sat_root, in_prog_b10=in_prog_b10)
    return (eff_slots > 0 and peak_hi_p01 >= eff_slots), eff_slots, peak_hi_p01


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
) -> int:
    """Clamp Config Optimizer `b10` target to built/reserved floor (+1 if saturated, min 1)."""
    floor_b10 = max(1, int(built_b10), int(reserved_b10), int(required_b10))
    wanted = max(floor_b10, int(wanted_b10))
    if not slot_saturation_enabled:
        return wanted
    if is_placeholder or state is None or planet is None:
        return floor_b10
    sat, eff_slots, _peak = is_planet_slot_saturated(state, planet)
    if sat and eff_slots > 0:
        return floor_b10 + 1
    return floor_b10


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
    "clamp_config_opt_b10_target",
    "evaluate_heuristic_fleet_base_upgrade",
    "extract_live_normal_by_pid",
    "extract_sat_root",
    "in_progress_b10_by_planet",
    "is_planet_slot_saturated",
    "is_slot_saturation_enabled",
    "planet_effective_slot_limit",
    "planet_live_high_p01_in_flight",
    "resolve_heuristic_fleet_base_target",
]
