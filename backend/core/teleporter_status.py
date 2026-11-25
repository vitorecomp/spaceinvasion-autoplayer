"""Pure domain helpers for Teleporter (b18) status, daily read scheduling, charge rate, and jump logging."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
import time
from zoneinfo import ZoneInfo

from backend.core.coercion import cap_json_int, coerce_finite_float, coerce_int, coerce_optional_int, fmt_compact_int
from backend.core.redaction import redact_text

TELEPORTER_BUILDING_ID: int = 18
TELEPORTER_META_KEY: str = "teleporter_status"
TELEPORTER_ACTIVATION_PARTICLES: int = 50_000
_BERLIN_TZ: ZoneInfo = ZoneInfo("Europe/Berlin")


def teleporter_day_key(ts: float | None = None) -> str:
    """Return `YYYY-MM-DD` calendar date in `Europe/Berlin` (SpaceInvasion server timezone)."""
    eff_ts = coerce_finite_float(ts, time.time()) if ts is not None else time.time()
    return datetime.fromtimestamp(eff_ts, tz=_BERLIN_TZ).strftime("%Y-%m-%d")


def _clean_opt_int(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    val = coerce_optional_int(raw, None)
    return cap_json_int(max(0, val)) if val is not None else None


def _clean_opt_float(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)) or (isinstance(raw, str) and raw.strip()):
        val = coerce_finite_float(raw, float("nan"))
        if val == val and abs(val) < 1e30:
            return float(val)
    return None


def _clean_opt_bool(raw: object) -> bool | None:
    return raw if isinstance(raw, bool) else None


def _clean_opt_str(raw: object, *, limit: int = 240) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = redact_text(" ".join(raw.split())).strip()
    return cleaned[:limit] if cleaned else None


def compute_charge_metrics(
    *,
    particles_prev: int | None,
    particles_prev_ts: float | None,
    particles_current: int | None,
    read_ts: float | None,
) -> tuple[float | None, float | None]:
    """Compute `(particles_per_hour, hours_to_50k)` from two positive non-decreasing readings."""
    if particles_current is None:
        return None, None
    cur = max(0, int(particles_current))
    rate: float | None = None
    if (
        particles_prev is not None
        and particles_prev_ts is not None
        and read_ts is not None
        and read_ts > particles_prev_ts
        and cur >= max(0, int(particles_prev))
    ):
        dt_s = float(read_ts) - float(particles_prev_ts)
        raw_rate = (float(cur - max(0, int(particles_prev))) * 3600.0) / dt_s
        if raw_rate >= 0.0 and raw_rate < 1e15:
            rate = round(raw_rate, 2)
    if cur >= TELEPORTER_ACTIVATION_PARTICLES:
        return rate, 0.0
    if rate is None or rate <= 0.0:
        return rate, None
    hours = float(TELEPORTER_ACTIVATION_PARTICLES - cur) / rate
    return rate, round(max(0.0, hours), 2)


def is_teleporter_planet_due(
    entry: Mapping[str, object] | None,
    *,
    current_level: int,
    now_ts: float | None = None,
) -> bool:
    """Return True when a planet with `b18 >= 1` needs a daily Berlin-day read or finished building `b18`."""
    if current_level < 1:
        return False
    if not isinstance(entry, Mapping):
        return True
    stored_level = max(0, coerce_int(entry.get("level"), 0))
    if stored_level < current_level:
        return True
    read_ts = coerce_finite_float(entry.get("read_ts"), 0.0)
    read_day = str(entry.get("read_day") or "").strip() or (teleporter_day_key(read_ts) if read_ts > 0.0 else "")
    if read_ts <= 0.0 or not read_day:
        return True
    return read_day != teleporter_day_key(now_ts)


def normalize_teleporter_planet_entry(
    raw: Mapping[str, object] | None,
    *,
    planet_id: int,
    coords: str = "",
    name: str = "",
    state_level: int | None = None,
) -> dict[str, object]:
    """Normalize one planet's Teleporter status entry with computed charge rate & ETA to 50k."""
    src: Mapping[str, object] = raw if isinstance(raw, Mapping) else {}
    stored_level = max(0, coerce_int(src.get("level"), 0))
    eff_level = max(0, int(state_level)) if state_level is not None else stored_level
    read_ts = max(0.0, coerce_finite_float(src.get("read_ts"), 0.0))
    read_day = str(src.get("read_day") or "").strip()[:16] or (teleporter_day_key(read_ts) if read_ts > 0.0 else "")
    p_cur = _clean_opt_int(src.get("particles_current"))
    p_max = _clean_opt_int(src.get("particles_max"))
    if p_max is None and p_cur is not None and eff_level >= 1:
        p_max = cap_json_int(TELEPORTER_ACTIVATION_PARTICLES * eff_level)
    p_prev = _clean_opt_int(src.get("particles_prev"))
    p_prev_ts = _clean_opt_float(src.get("particles_prev_ts"))
    rate, hrs_to_50k = compute_charge_metrics(
        particles_prev=p_prev,
        particles_prev_ts=p_prev_ts,
        particles_current=p_cur,
        read_ts=read_ts if read_ts > 0.0 else None,
    )
    eff_coords = _clean_opt_str(coords, limit=24) or _clean_opt_str(src.get("coords"), limit=24) or ""
    eff_name = _clean_opt_str(name, limit=80) or _clean_opt_str(src.get("name"), limit=80) or ""
    return {
        "planet_id": int(planet_id),
        "coords": eff_coords,
        "name": eff_name,
        "level": eff_level,
        "particles_current": p_cur,
        "particles_max": p_max,
        "particles_prev": p_prev,
        "particles_prev_ts": p_prev_ts,
        "particles_per_hour": rate,
        "hours_to_50k": hrs_to_50k,
        "portal_active": _clean_opt_bool(src.get("portal_active")),
        "portal_countdown_seconds": _clean_opt_int(src.get("portal_countdown_seconds")),
        "portal_countdown_text": _clean_opt_str(src.get("portal_countdown_text"), limit=40),
        "charge_rate_text": _clean_opt_str(src.get("charge_rate_text"), limit=80),
        "surplus_energy": coerce_optional_int(src.get("surplus_energy"), None),
        "urplasma_detected": bool(src.get("urplasma_detected", False)),
        "read_ts": read_ts,
        "read_day": read_day,
        "last_jump_ts": _clean_opt_float(src.get("last_jump_ts")),
        "last_jump_particles_before": _clean_opt_int(src.get("last_jump_particles_before")),
        "last_jump_particles_after": _clean_opt_int(src.get("last_jump_particles_after")),
    }


def apply_teleporter_observation(
    prev_entry: Mapping[str, object] | None,
    *,
    planet_id: int,
    coords: str,
    name: str,
    level: int,
    particles_current: int | None,
    particles_max: int | None,
    portal_active: bool | None,
    portal_countdown_seconds: int | None,
    portal_countdown_text: str | None,
    charge_rate_text: str | None,
    surplus_energy: int | None,
    urplasma_detected: bool,
    now_ts: float,
) -> dict[str, object]:
    """Merge a newly parsed `internalDetail&id=18` reading, preserving 2-point baseline or resetting post-jump."""
    prev: Mapping[str, object] = prev_entry if isinstance(prev_entry, Mapping) else {}
    prev_cur = _clean_opt_int(prev.get("particles_current"))
    prev_ts = max(0.0, coerce_finite_float(prev.get("read_ts"), 0.0))
    old_prev = _clean_opt_int(prev.get("particles_prev"))
    old_prev_ts = _clean_opt_float(prev.get("particles_prev_ts"))

    next_prev: int | None = old_prev
    next_prev_ts: float | None = old_prev_ts
    next_cur: int | None = prev_cur
    next_ts: float = now_ts

    if particles_current is not None:
        cur_val = max(0, int(particles_current))
        next_cur = cur_val
        if prev_cur is not None and prev_ts > 0.0 and now_ts > prev_ts:
            if cur_val >= prev_cur:
                next_prev = prev_cur
                next_prev_ts = prev_ts
            else:
                # Particle count dropped (e.g. jump or manual activation); reset baseline cleanly.
                next_prev = None
                next_prev_ts = None
    else:
        next_cur = prev_cur

    merged_raw: dict[str, object] = {
        "planet_id": int(planet_id),
        "coords": coords,
        "name": name,
        "level": max(0, int(level)),
        "particles_current": next_cur,
        "particles_max": particles_max if particles_max is not None else prev.get("particles_max"),
        "particles_prev": next_prev,
        "particles_prev_ts": next_prev_ts,
        "portal_active": portal_active if portal_active is not None else prev.get("portal_active"),
        "portal_countdown_seconds": portal_countdown_seconds,
        "portal_countdown_text": portal_countdown_text,
        "charge_rate_text": charge_rate_text if charge_rate_text is not None else prev.get("charge_rate_text"),
        "surplus_energy": surplus_energy if surplus_energy is not None else prev.get("surplus_energy"),
        "urplasma_detected": bool(urplasma_detected),
        "read_ts": next_ts,
        "read_day": teleporter_day_key(next_ts),
        "last_jump_ts": prev.get("last_jump_ts"),
        "last_jump_particles_before": prev.get("last_jump_particles_before"),
        "last_jump_particles_after": prev.get("last_jump_particles_after"),
    }
    return normalize_teleporter_planet_entry(
        merged_raw,
        planet_id=planet_id,
        coords=coords,
        name=name,
        state_level=max(0, int(level)),
    )


def apply_teleporter_jump_delta(
    prev_entry: Mapping[str, object] | None,
    *,
    planet_id: int,
    coords: str,
    name: str,
    level: int,
    particles_before: int | None,
    particles_after: int | None,
    particles_max: int | None,
    now_ts: float,
) -> dict[str, object]:
    """Record particle readings before/after a jump and reset baseline cleanly so rate never turns negative."""
    prev: Mapping[str, object] = prev_entry if isinstance(prev_entry, Mapping) else {}
    eff_cur = particles_after if particles_after is not None else _clean_opt_int(prev.get("particles_current"))
    merged_raw: dict[str, object] = {
        **dict(prev),
        "planet_id": int(planet_id),
        "coords": coords,
        "name": name,
        "level": max(1, int(level)),
        "particles_current": eff_cur,
        "particles_max": particles_max if particles_max is not None else prev.get("particles_max"),
        "particles_prev": None,
        "particles_prev_ts": None,
        "read_ts": now_ts,
        "read_day": teleporter_day_key(now_ts),
        "last_jump_ts": now_ts,
        "last_jump_particles_before": particles_before,
        "last_jump_particles_after": particles_after,
    }
    return normalize_teleporter_planet_entry(
        merged_raw,
        planet_id=planet_id,
        coords=coords,
        name=name,
        state_level=max(1, int(level)),
    )


def build_teleporter_status_payload(
    raw_meta: Mapping[str, object] | None,
    *,
    state_planets: Sequence[object] = (),
    now_ts: float | None = None,
) -> dict[str, object]:
    """Build normalized `dashboard.teleporter` dictionary combining persisted readings & live planet levels."""
    eff_now = coerce_finite_float(now_ts, time.time()) if now_ts is not None else time.time()
    today = teleporter_day_key(eff_now)
    raw_planets = raw_meta.get("planets") if isinstance(raw_meta, Mapping) else None
    stored_by_pid: dict[str, Mapping[str, object]] = {}
    if isinstance(raw_planets, Mapping):
        for raw_pid, raw_entry in raw_planets.items():
            pid_i = coerce_optional_int(raw_pid, None)
            if pid_i is not None and pid_i > 0 and isinstance(raw_entry, Mapping):
                stored_by_pid[str(pid_i)] = raw_entry

    state_meta_by_pid: dict[int, tuple[str, str, int]] = {}
    for planet in state_planets or ():
        pid_i = coerce_optional_int(getattr(planet, "planet_id", None), None)
        if pid_i is None or pid_i <= 0:
            continue
        raw_bldgs = getattr(planet, "buildings", None)
        b18 = coerce_int(raw_bldgs.get("b18", 0), 0) if isinstance(raw_bldgs, Mapping) else 0
        coords_s = str(getattr(planet, "coords", "") or "")
        name_s = str(getattr(planet, "name", "") or "")
        state_meta_by_pid[pid_i] = (coords_s, name_s, max(0, b18))

    out_planets: dict[str, dict[str, object]] = {}
    all_pids = sorted(
        {int(k) for k in stored_by_pid} | {pid for pid, (_c, _n, lvl) in state_meta_by_pid.items() if lvl >= 1}
    )
    due_planet_ids: list[int] = []
    ready_count = 0
    active_count = 0

    for pid in all_pids:
        s_coords, s_name, s_lvl = state_meta_by_pid.get(pid, ("", "", 0))
        raw_entry = stored_by_pid.get(str(pid))
        lvl_arg = s_lvl if pid in state_meta_by_pid else None
        norm = normalize_teleporter_planet_entry(
            raw_entry,
            planet_id=pid,
            coords=s_coords,
            name=s_name,
            state_level=lvl_arg,
        )
        eff_lvl = coerce_int(norm.get("level"), 0)
        if eff_lvl < 1 and raw_entry is None:
            continue
        out_planets[str(pid)] = norm
        if is_teleporter_planet_due(raw_entry, current_level=eff_lvl, now_ts=eff_now):
            due_planet_ids.append(pid)
        p_cur = norm.get("particles_current")
        if isinstance(p_cur, int) and p_cur >= TELEPORTER_ACTIVATION_PARTICLES:
            ready_count += 1
        if norm.get("portal_active") is True:
            active_count += 1

    return {
        "today_day_key": today,
        "activation_particles": TELEPORTER_ACTIVATION_PARTICLES,
        "due_planet_ids": due_planet_ids,
        "planets": out_planets,
        "total_built": len(out_planets),
        "ready_count": ready_count,
        "active_count": active_count,
    }


def format_teleporter_jump_cargo_summary(cargo: Mapping[str, int] | None) -> str:
    """Format jump cargo summary text for human messages and audit telemetry."""
    if not isinstance(cargo, Mapping):
        return "0 res"
    parts: list[str] = []
    for key, label in (("pig_iron", "PigIron"), ("metal", "Metal"), ("kryptonite", "Krypt"), ("spice", "Spice")):
        amt = max(0, coerce_int(cargo.get(key, 0), 0))
        if amt > 0:
            parts.append(f"{label}={fmt_compact_int(amt, grouped=True)}")
    return ", ".join(parts) if parts else "0 res"


__all__ = [
    "TELEPORTER_ACTIVATION_PARTICLES",
    "TELEPORTER_BUILDING_ID",
    "TELEPORTER_META_KEY",
    "apply_teleporter_jump_delta",
    "apply_teleporter_observation",
    "build_teleporter_status_payload",
    "compute_charge_metrics",
    "format_teleporter_jump_cargo_summary",
    "is_teleporter_planet_due",
    "normalize_teleporter_planet_entry",
    "teleporter_day_key",
]
