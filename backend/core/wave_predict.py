"""Pure SpaceInvasion Classic hourly hostile-wave cadence prediction (stdlib only)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import time

from backend.core._model_types import FleetAlert, GameState, PlanetState
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import effective_now_ts, is_hostile_attack_alert

RECENT_HOSTILE_ALERT_EVENTS_META_KEY: str = "recent_hostile_alert_events"
DEFAULT_WAVE_CADENCE_SECONDS: float = 3600.0
MIN_WAVE_CADENCE_SECONDS: float = 1200.0
MAX_WAVE_CADENCE_SECONDS: float = 10_800.0
WAVE_BURST_CLUSTER_SECONDS: float = 900.0
WAVE_AVOID_MARGIN_SECONDS: float = 600.0
_MAX_FUTURE_WAVES: int = 128


def _cluster_anchors(timestamps: Sequence[float]) -> list[float]:
    ordered = sorted(t for t in timestamps if math.isfinite(t) and t > 0.0)
    if not ordered:
        return []
    clusters: list[float] = [ordered[0]]
    for ts in ordered[1:]:
        if (ts - clusters[-1]) > WAVE_BURST_CLUSTER_SECONDS:
            clusters.append(ts)
    return clusters


def _estimate_cadence_seconds(anchors: Sequence[float]) -> float:
    if len(anchors) < 2:
        return DEFAULT_WAVE_CADENCE_SECONDS
    gaps = [
        b - a
        for a, b in zip(anchors, anchors[1:], strict=False)
        if MIN_WAVE_CADENCE_SECONDS <= (b - a) <= MAX_WAVE_CADENCE_SECONDS
    ]
    if not gaps:
        # Also allow occasional missed-hour gaps (e.g. ~2h / ~3h) normalized to ~1h multiples.
        folded: list[float] = []
        for a, b in zip(anchors, anchors[1:], strict=False):
            span = b - a
            if span > MAX_WAVE_CADENCE_SECONDS and span <= 8.0 * 3600.0:
                mult = max(1, int(round(span / DEFAULT_WAVE_CADENCE_SECONDS)))
                unit = span / float(mult)
                if MIN_WAVE_CADENCE_SECONDS <= unit <= MAX_WAVE_CADENCE_SECONDS:
                    folded.append(unit)
        gaps = folded
    if not gaps:
        return DEFAULT_WAVE_CADENCE_SECONDS
    gaps.sort()
    mid = len(gaps) // 2
    if len(gaps) % 2 == 1:
        return float(gaps[mid])
    return float(0.5 * (gaps[mid - 1] + gaps[mid]))


def _extract_event_anchors(
    state: GameState | None,
    planet: PlanetState | None,
    *,
    ref_now: float,
) -> tuple[list[float], list[float]]:
    target_pid = coerce_int(getattr(planet, "planet_id", 0), 0) if planet is not None else 0
    target_coords = normalize_coords(str(getattr(planet, "coords", "") or "")) if planet is not None else ""
    per_planet: list[float] = []
    empire: list[float] = []
    seen_limit = ref_now + 60.0

    rs = getattr(state, "raid_stats", None) if state is not None else None
    raw_events = rs.get(RECENT_HOSTILE_ALERT_EVENTS_META_KEY) if isinstance(rs, Mapping) else None
    if isinstance(raw_events, Sequence) and not isinstance(raw_events, (str, bytes, bytearray)):
        for item in raw_events:
            if isinstance(item, Mapping):
                ts = coerce_finite_float(
                    item.get("first_seen_ts") if item.get("first_seen_ts") is not None else item.get("ts"),
                    0.0,
                )
                ev_pid = coerce_int(item.get("planet_id", 0), 0)
                ev_coords = normalize_coords(str(item.get("planet_coords") or item.get("target_coords") or ""))
                matches_planet = bool(
                    planet is not None
                    and ((target_pid > 0 and ev_pid == target_pid) or (target_coords and ev_coords == target_coords))
                )
            elif isinstance(item, (int, float)) and not isinstance(item, bool):
                ts = coerce_finite_float(item, 0.0)
                matches_planet = True
            else:
                continue
            if 0.0 < ts <= seen_limit:
                empire.append(ts)
                if matches_planet:
                    per_planet.append(ts)

    for fa in (getattr(state, "fleet_alerts", ()) or ()) if state is not None else ():
        if not isinstance(fa, FleetAlert) or not is_hostile_attack_alert(fa):
            continue
        arr = coerce_finite_float(fa.arrival_ts, 0.0)
        rem = coerce_finite_float(fa.remaining_seconds, 0.0) if fa.remaining_seconds is not None else 0.0
        est_ts = 0.0
        if arr > 0.0 and arr <= seen_limit:
            est_ts = arr
        elif arr > ref_now:
            # Active hostile alert: anchor wave near detection/arrival window (`ref_now` when unknown start).
            est_ts = ref_now
        elif rem > 0.0:
            est_ts = ref_now
        if est_ts <= 0.0:
            continue
        fa_coords = normalize_coords(str(fa.target_coords or ""))
        empire.append(est_ts)
        if planet is None or (target_coords and fa_coords == target_coords):
            per_planet.append(est_ts)

    return _cluster_anchors(per_planet), _cluster_anchors(empire)


def predict_next_hostile_wave_timestamps(
    state: GameState | None,
    planet: PlanetState | None = None,
    *,
    now_ts: float | None = None,
    horizon_seconds: float = 48.0 * 3600.0,
) -> tuple[tuple[float, ...], float]:
    """Predict future hostile alert start timestamps `(wave_timestamps, cadence_seconds)`.

    Uses planet-specific intervals when the planet has at least 2 clustered historical alerts,
    falling back to empire-wide wave anchors/cadence (defaulting to 3600s after a single alert).
    """
    ref_now = (
        coerce_finite_float(now_ts, 0.0)
        if (now_ts is not None and coerce_finite_float(now_ts, 0.0) > 0.0)
        else (effective_now_ts(state, now_ts=now_ts) if state is not None else time.time())
    )
    per_planet_anchors, empire_anchors = _extract_event_anchors(state, planet, ref_now=ref_now)
    anchors = per_planet_anchors if len(per_planet_anchors) >= 2 else (empire_anchors or per_planet_anchors)
    if not anchors:
        return (), DEFAULT_WAVE_CADENCE_SECONDS

    cadence_s = _estimate_cadence_seconds(anchors)
    latest = anchors[-1]
    max_ts = ref_now + max(3600.0, float(horizon_seconds))
    min_ts = ref_now - WAVE_AVOID_MARGIN_SECONDS

    waves: list[float] = []
    if min_ts <= latest <= max_ts:
        waves.append(round(latest, 3))
    cur = latest
    for _ in range(_MAX_FUTURE_WAVES):
        cur += cadence_s
        if cur > max_ts:
            break
        if cur >= min_ts:
            waves.append(round(cur, 3))
    return tuple(waves), round(cadence_s, 3)


__all__ = [
    "DEFAULT_WAVE_CADENCE_SECONDS",
    "MAX_WAVE_CADENCE_SECONDS",
    "MIN_WAVE_CADENCE_SECONDS",
    "RECENT_HOSTILE_ALERT_EVENTS_META_KEY",
    "WAVE_AVOID_MARGIN_SECONDS",
    "predict_next_hostile_wave_timestamps",
]
