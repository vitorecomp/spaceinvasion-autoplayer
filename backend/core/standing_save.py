"""Pure standing starbase SAVE targeting, speed selection, and escape-note codecs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import re

from backend.core import catalog
from backend.core._model_types import GameState, PlanetState
from backend.core.coercion import coerce_int
from backend.core.coords import flight_time_factor, normalize_coords
from backend.core.hostile_alerts import effective_now_ts, plan_ready_escape_targets
from backend.core.model import normalize_planet_type
from backend.core.quiet_hours import seconds_until_quiet_window_ends
from backend.core.universe_profile import (
    UniverseProfile,
    effective_flight_seconds_scale,
    min_flight_seconds_for_mission,
    resolve_universe_profile,
)

STANDING_SAVE_SPEED_OPTIONS: tuple[int, ...] = (100, 90, 80, 70, 60, 50, 40, 30, 20, 10)
STANDING_SAVE_REASON_PREFIX: str = "Standing starbase save:"
STANDING_SAVE_MARKER: str = "[Standing save]"
STARBASE_SAVE_DEFAULT_RT_HOURS: float = 8.0
STARBASE_SAVE_DEFAULT_MIN_DOCKED: int = 1

_SHIPS_NOTE_RE = re.compile(r"\[Ships:\s*([^\]]+)\]", re.IGNORECASE | re.ASCII)
_SHIP_TOKEN_RE = re.compile(r"\b(\d{1,9})\s*x\s*(s\d{1,3})\b", re.IGNORECASE | re.ASCII)
_SPEED_NOTE_RE = re.compile(r"\[Speed:\s*(\d{1,3})\s*%\]", re.IGNORECASE | re.ASCII)
_COORD_PARTS_RE = re.compile(r"(\d{1,2}):(\d{1,3}):(\d{1,2})", re.ASCII)
_FLIGHT_SECONDS_SCALE: float = 1000.0


def normalize_speed_pct(raw: object) -> int | None:
    """Validate and return an integer speed percentage in `10..100` (step 10), or `None` when unset."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError("speed_pct must be an integer percentage from 10 to 100 in steps of 10.")
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            raise ValueError("speed_pct must be an integer percentage from 10 to 100 in steps of 10.")
        val = int(raw)
    elif isinstance(raw, str):
        txt = raw.strip().rstrip("%").strip()
        if not txt:
            return None
        if not txt.isascii() or not txt.isdigit():
            raise ValueError("speed_pct must be an integer percentage from 10 to 100 in steps of 10.")
        val = int(txt)
    else:
        raise ValueError("speed_pct must be an integer percentage from 10 to 100 in steps of 10.")
    if val not in STANDING_SAVE_SPEED_OPTIONS:
        raise ValueError("speed_pct must be one of 10, 20, 30, 40, 50, 60, 70, 80, 90, 100.")
    return val


def normalize_escape_ships(raw: object) -> dict[str, int]:
    """Validate a mapping of `{ship_key: positive_count}` for escape subsets (excluding `s9`)."""
    if not isinstance(raw, Mapping):
        raise ValueError("ships must be a JSON object mapping ship keys (e.g. 's16') to positive integers.")
    out: dict[str, int] = {}
    for k, v in raw.items():
        skey = catalog.safe_key(k).strip().lower()
        if skey not in catalog.SHIP_SLUG_BY_KEY or skey == "s9":
            raise ValueError(f"Unsupported escape ship key {k!r}.")
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError(f"Ship quantity for {skey!r} must be a positive integer.")
        if v <= 0:
            raise ValueError(f"Ship quantity for {skey!r} must be >= 1.")
        out[skey] = catalog.cap_json_int(v)
    if not out:
        raise ValueError("ships must specify at least one mobile ship key with quantity >= 1.")
    return out


def format_escape_ships_note(ships: Mapping[str, int]) -> str:
    """Format an escape ship-subset note (`[Ships: 6x s16]`) for planner/executor handoff."""
    parts = [
        f"{int(qty)}x {skey}"
        for skey, qty in sorted(
            ships.items(),
            key=lambda kv: (int(kv[0][1:]) if kv[0].startswith("s") and kv[0][1:].isdigit() else 999, kv[0]),
        )
        if int(qty) > 0 and skey in catalog.SHIP_SLUG_BY_KEY and skey != "s9"
    ]
    return f"[Ships: {', '.join(parts)}]" if parts else ""


def parse_escape_ships_note(text: object) -> dict[str, int]:
    """Parse `[Ships: ...]` from an escape action reason into `{ship_key: qty}` (empty when absent)."""
    m_note = _SHIPS_NOTE_RE.search(str(text or ""))
    if m_note is None:
        return {}
    out: dict[str, int] = {}
    for m_tok in _SHIP_TOKEN_RE.finditer(m_note.group(1)):
        qty = max(0, coerce_int(m_tok.group(1), 0))
        skey = m_tok.group(2).lower()
        if qty > 0 and skey in catalog.SHIP_SLUG_BY_KEY and skey != "s9":
            out[skey] = out.get(skey, 0) + qty
    return out


def format_escape_speed_note(speed_pct: int) -> str:
    """Format an escape speed note (`[Speed: 40%]`) for planner/executor handoff."""
    val = normalize_speed_pct(speed_pct)
    return f"[Speed: {val}%]" if val is not None else ""


def parse_escape_speed_note(text: object) -> int | None:
    """Parse `[Speed: NN%]` from an escape action reason into a valid speed percentage or `None`."""
    m_spd = _SPEED_NOTE_RE.search(str(text or ""))
    if m_spd is None:
        return None
    try:
        return normalize_speed_pct(m_spd.group(1))
    except ValueError:
        return None


def is_standing_save_reason(reason: object) -> bool:
    """Return True when `reason` belongs to a P1 standing starbase save (fuel-only, normal slot)."""
    low = str(reason or "").lower()
    return "[standing save]" in low or STANDING_SAVE_REASON_PREFIX.lower() in low


def is_standing_save_action(action: object) -> bool:
    """Return True when `action` is a P1 standing starbase `ESCAPE_FLIGHT` (not P0 emergency escape)."""
    if str(getattr(action, "kind", "") or "").strip().upper() != "ESCAPE_FLIGHT":
        return False
    if str(getattr(action, "priority", "") or "").strip().upper() == "P0":
        return False
    return is_standing_save_reason(getattr(action, "reason", ""))


def _position_gap(origin_coords: str, target_coords: str) -> int:
    ma = _COORD_PARTS_RE.search(origin_coords)
    mb = _COORD_PARTS_RE.search(target_coords)
    if ma is None or mb is None:
        return 999
    if int(ma.group(1)) == int(mb.group(1)) and int(ma.group(2)) == int(mb.group(2)):
        return abs(int(ma.group(3)) - int(mb.group(3)))
    return 999


def pick_nearest_own_save_target(
    state: GameState,
    origin: PlanetState,
    *,
    excluded_planet_ids: frozenset[int] = frozenset(),
) -> PlanetState | None:
    """Pick the nearest owned planet other than `origin` (preferring planets outside `excluded_planet_ids`)."""
    norm_orig = normalize_coords(str(origin.coords or ""))
    candidates: list[tuple[int, float, int, int, int, PlanetState]] = []
    for planet in state.planets or ():
        pid = int(planet.planet_id)
        if pid == int(origin.planet_id):
            continue
        norm_c = normalize_coords(str(planet.coords or ""))
        if not norm_c or (norm_orig and norm_c == norm_orig):
            continue
        locked_rank = 1 if pid in excluded_planet_ids else 0
        factor = flight_time_factor(norm_orig or origin.coords, norm_c)
        pos_gap = _position_gap(norm_orig, norm_c) if norm_orig else 999
        type_rank = 0 if normalize_planet_type(planet) == "normal" else 1
        candidates.append((locked_rank, factor, pos_gap, type_rank, pid, planet))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3], item[4]))
    return candidates[0][5]


def _starbase_base_speed() -> float:
    info = catalog.SHIPS.get("imperial-starbase") or catalog.resolve_unit("ships", "imperial-starbase")
    stats = info.get("stats") if isinstance(info, Mapping) else None
    raw = coerce_int(stats.get("speed", 300), 300) if isinstance(stats, Mapping) else 300
    return float(max(1, raw))


def estimate_starbase_round_trip_seconds(
    origin_coords: object,
    target_coords: object,
    *,
    warp_level: int = 0,
    speed_pct: int = 100,
    universe_profile: UniverseProfile | None = None,
) -> float:
    """Estimate round-trip seconds for an `s16`-only fleet at `speed_pct` (`10..100` step 10)."""
    prof = universe_profile if universe_profile is not None else resolve_universe_profile()
    eff_warp = max(0, min(10_000, coerce_int(warp_level, 0)))
    eff_speed = _starbase_base_speed() * (1.0 + 0.10 * eff_warp)
    scale = effective_flight_seconds_scale(prof)
    factor = flight_time_factor(origin_coords, target_coords, systems_per_galaxy=prof.systems_per_galaxy)
    raw_one_way_100 = scale * factor / math.sqrt(eff_speed)
    pct = max(10, min(100, coerce_int(speed_pct, 100)))
    min_ow = min_flight_seconds_for_mission("ESCAPE_FLIGHT", prof)
    one_way_scaled = max(min_ow, raw_one_way_100 * (100.0 / float(pct)))
    return round(max(2.0, 2.0 * one_way_scaled), 2)


def choose_standing_save_speed_pct(
    origin_coords: object,
    target_coords: object,
    *,
    warp_level: int = 0,
    target_rt_hours: float = STARBASE_SAVE_DEFAULT_RT_HOURS,
    quiet_hours_utc: str = "",
    now_ts: float | None = None,
    available_options: Sequence[int] = STANDING_SAVE_SPEED_OPTIONS,
    universe_profile: UniverseProfile | None = None,
) -> tuple[int, float]:
    """Choose `(speed_pct, est_rt_seconds)` closest to target RT (or past quiet-hours end, capped at 10%)."""
    opts = tuple(
        sorted(
            {
                int(p)
                for p in available_options
                if isinstance(p, int) and not isinstance(p, bool) and p in STANDING_SAVE_SPEED_OPTIONS
            },
            reverse=True,
        )
    )
    if not opts:
        opts = STANDING_SAVE_SPEED_OPTIONS

    target_rt_s = max(3600.0, float(target_rt_hours) * 3600.0)
    quiet_rem_s = seconds_until_quiet_window_ends(quiet_hours_utc, now_ts=now_ts)
    min_rt_s = float(quiet_rem_s) if quiet_rem_s is not None else 0.0

    rt_by_pct = {
        pct: estimate_starbase_round_trip_seconds(
            origin_coords, target_coords, warp_level=warp_level, speed_pct=pct, universe_profile=universe_profile
        )
        for pct in opts
    }
    valid = [pct for pct in opts if rt_by_pct[pct] >= min_rt_s]
    if not valid:
        slowest = min(opts)
        return slowest, rt_by_pct[slowest]
    desired_s = max(target_rt_s, min_rt_s)
    best_pct = min(valid, key=lambda pct: (abs(rt_by_pct[pct] - desired_s), pct))
    return best_pct, rt_by_pct[best_pct]


def planet_has_active_hostile_attack(
    state: GameState | None,
    planet: PlanetState | None,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True when an active hostile attack alert currently targets ``planet``."""
    if state is None or planet is None or not (state.fleet_alerts or ()):
        return False
    eff_now = effective_now_ts(state, now_ts=now_ts)
    targets, _has_attack = plan_ready_escape_targets(state, now_ts=eff_now)
    pid = int(planet.planet_id)
    return any(int(p.planet_id) == pid for p, _al, _ln in targets)


def allow_escape_last_slot(
    state: GameState | None,
    planet: PlanetState | None,
    action: object,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True when ``action`` may use the planet's last fleet slot (P0 escape or unattacked standing save)."""
    if str(getattr(action, "kind", "") or "").strip().upper() != "ESCAPE_FLIGHT":
        return False
    if not is_standing_save_action(action):
        return True
    return not planet_has_active_hostile_attack(state, planet, now_ts=now_ts)


__all__ = [
    "STANDING_SAVE_MARKER",
    "STANDING_SAVE_REASON_PREFIX",
    "STANDING_SAVE_SPEED_OPTIONS",
    "STARBASE_SAVE_DEFAULT_MIN_DOCKED",
    "STARBASE_SAVE_DEFAULT_RT_HOURS",
    "allow_escape_last_slot",
    "choose_standing_save_speed_pct",
    "estimate_starbase_round_trip_seconds",
    "format_escape_ships_note",
    "format_escape_speed_note",
    "is_standing_save_action",
    "is_standing_save_reason",
    "normalize_escape_ships",
    "normalize_speed_pct",
    "parse_escape_ships_note",
    "parse_escape_speed_note",
    "pick_nearest_own_save_target",
    "planet_has_active_hostile_attack",
]
