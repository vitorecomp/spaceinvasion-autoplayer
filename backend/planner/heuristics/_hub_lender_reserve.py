"""Piecewise time-integrated hub starbase horizon reserve for `hub_lender`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import math
import re
import time

from backend.core import catalog
from backend.core.coercion import coerce_optional_finite_float, coerce_optional_int
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.planner._starbase_capacity import starbase_shipyard_rate_per_day
from backend.planner._starbase_counts import (
    BLACK_HOLE_KEY,
    BLACK_HOLE_REQUIRED_LEVEL,
    WEAPONS_FACTORY_ID,
    is_active_construction_status,
    job_on_planet,
    queue_job_building_id_lvl,
)
from backend.planner._starbase_horizon import cfg_starbase_horizon_hours
from backend.planner._starbase_prices import STARBASE_RECIPE
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_int, _safe_strategy_str

_TIMER_TEXT_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_TRAILING_LEVEL_RE = re.compile(r"(?:^|\s)(?:level|lvl|l)?\s*(\d{1,3})\s*$", re.IGNORECASE | re.ASCII)


def resolve_now_ts(state: GameState | None, now_ts: float | None) -> float:
    """Resolve current epoch seconds from `now_ts`, `state.timestamp`, or wall clock."""
    if now_ts is not None and math.isfinite(now_ts) and now_ts > 0.0:
        return float(now_ts)
    if state is not None:
        st_ts = _safe_strategy_float(getattr(state, "timestamp", 0.0), 0.0)
        if st_ts > 0.0:
            return st_ts
    return time.time()


def _queue_rem_seconds(job: object, ref_now: float) -> float | None:
    fin = coerce_optional_finite_float(getattr(job, "finish_ts", None))
    if fin is not None and fin > 0.0 and ref_now > 0.0:
        return max(0.0, fin - ref_now)
    rem = coerce_optional_finite_float(getattr(job, "remaining_seconds", None))
    return max(0.0, rem) if rem is not None else None


def _parse_job_name_and_level(raw_name: str, category: str) -> tuple[str | None, int | None]:
    clean = _TIMER_TEXT_RE.sub("", re.sub(r"\(.*?\)", "", raw_name)).strip()
    lvl_match = _TRAILING_LEVEL_RE.search(clean)
    parsed_lvl = coerce_optional_int(lvl_match.group(1), None) if lvl_match else None
    base_name = clean[: lvl_match.start()].strip() if lvl_match else clean
    unit = catalog.resolve_unit(category, base_name)
    uid = str(unit["id"]) if isinstance(unit, Mapping) and unit.get("id") else None
    return uid, parsed_lvl


def _black_hole_unlock_wait_hours(state: GameState, ref_now: float) -> float:
    r15 = max(0, _safe_strategy_int((state.researches or {}).get(BLACK_HOLE_KEY, 0), 0))
    if r15 >= BLACK_HOLE_REQUIRED_LEVEL:
        return 0.0
    for job in state.active_queues or ():
        if _safe_strategy_str(getattr(job, "category", "")).strip().lower() != "research":
            continue
        raw_name = _safe_strategy_str(getattr(job, "name", ""))
        uid, parsed_lvl = _parse_job_name_and_level(raw_name, "research")
        low_name = raw_name.lower()
        is_r15 = (
            uid == BLACK_HOLE_KEY
            or "black hole" in low_name
            or "schwarzes-loch" in low_name
            or "schwarzes loch" in low_name
        )
        if not is_r15:
            continue
        tgt = coerce_optional_int(getattr(job, "target_level", None), None) or parsed_lvl or (r15 + 1)
        if tgt < BLACK_HOLE_REQUIRED_LEVEL:
            continue
        rem_s = _queue_rem_seconds(job, ref_now)
        return (rem_s / 3600.0) if (rem_s is not None and rem_s > 0.0) else 0.0
    return 0.0


def _hub_under_construction_events(
    state: GameState,
    hub: PlanetState,
    ref_now: float,
) -> list[tuple[float, int, int]]:
    events: list[tuple[float, int, int]] = []
    seen: set[tuple[int, int]] = set()
    for job in state.active_queues or ():
        if _safe_strategy_str(getattr(job, "category", "")).strip().lower() != "building":
            continue
        if not job_on_planet(state, hub, job):
            continue
        bid, lvl = queue_job_building_id_lvl(job)
        if bid is None or lvl is None:
            uid, parsed_lvl = _parse_job_name_and_level(_safe_strategy_str(getattr(job, "name", "")), "buildings")
            if bid is None and uid and uid.startswith("b") and uid[1:].isdigit():
                bid = int(uid[1:])
            if lvl is None:
                lvl = parsed_lvl
        if bid not in (WEAPONS_FACTORY_ID, 17):
            continue
        built = max(0, hub.building_level(bid))
        new_lvl = max(built + 1, int(lvl or (built + 1)))
        rem_s = _queue_rem_seconds(job, ref_now)
        done_h = (rem_s / 3600.0) if rem_s is not None else 0.0
        events.append((done_h, bid, new_lvl))
        seen.add((bid, new_lvl))
    is_active_hub = state.active_planet_id is None or int(hub.planet_id) == int(state.active_planet_id)
    if is_active_hub:
        for off in hub.building_offers or ():
            if not is_active_construction_status(off.status_text):
                continue
            bid = coerce_optional_int(off.building_id, None)
            if bid not in (WEAPONS_FACTORY_ID, 17):
                continue
            built = max(0, hub.building_level(bid))
            new_lvl = max(built + 1, _safe_strategy_int(off.target_level, built + 1))
            if (bid, new_lvl) not in seen:
                events.append((0.0, bid, new_lvl))
    events.sort()
    return events


def _format_reserve_basis(
    ref_now: float,
    horizon_h: float,
    unlock_h: float,
    built_b17: int,
    events: Sequence[tuple[float, int, int]],
) -> str:
    parts: list[str] = []
    if unlock_h > 1e-9:
        parts.append(f"unlock in {unlock_h:.1f} h")
    for done_h, bid, lvl in events:
        if done_h <= 1e-9 or (horizon_h > 0.0 and done_h >= horizon_h):
            continue
        hh_mm = datetime.fromtimestamp(ref_now + done_h * 3600.0, tz=timezone.utc).strftime("%H:%M")
        parts.append(f"level {lvl} from {hh_mm}" if bid == 17 else f"b{bid} level {lvl} from {hh_mm}")
    if not parts:
        parts.append("horizon 0 h (min 1)" if horizon_h <= 0.0 else f"level {built_b17} built, {horizon_h:g} h")
    return ", ".join(parts)


def compute_hub_horizon_reserve_details(
    state: GameState,
    hub: PlanetState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> tuple[int, Resources, str]:
    """Integrate hub starbase consumption over `starbase_queue_horizon_hours` and return `(count, resources, basis)`."""
    del existing_plan  # Planned steps that have not started do not raise the reserve.
    if not bool(getattr(cfg, "hub_lender_enabled", True)):
        return 0, Resources(), "disabled"
    min_wf = max(1, _safe_strategy_int(getattr(cfg, "starbase_min_weapons_factory_level", 13), 13))
    built_b9 = max(0, hub.building_level(WEAPONS_FACTORY_ID))
    if built_b9 < min_wf:
        return 0, Resources(), "unqualified"

    ref_now = resolve_now_ts(state, now_ts)
    horizon_h = cfg_starbase_horizon_hours(cfg)
    unlock_h = _black_hole_unlock_wait_hours(state, ref_now)
    events = _hub_under_construction_events(state, hub, ref_now)
    built_b17 = max(0, hub.building_level(17))
    speedup = _safe_strategy_float(getattr(state, "speedup_factor", 1.0), 1.0)
    if speedup <= 0.0:
        speedup = 1.0

    if horizon_h <= 0.0:
        n_s16 = 0 if unlock_h > 1e-9 else 1
    elif unlock_h >= horizon_h - 1e-9:
        n_s16 = 0
    else:
        t_start = max(0.0, unlock_h)
        pts = sorted({t_start, horizon_h} | {dh for dh, _b, _l in events if t_start < dh < horizon_h})
        consumed = 0.0
        for t0, t1 in zip(pts, pts[1:], strict=False):
            if (t1 - t0) <= 1e-9:
                continue
            b9_t = max([built_b9, *(lv for dh, bid, lv in events if bid == WEAPONS_FACTORY_ID and dh <= t0 + 1e-9)])
            b17_t = max([built_b17, *(lv for dh, bid, lv in events if bid == 17 and dh <= t0 + 1e-9)])
            rate_day = starbase_shipyard_rate_per_day(min(b9_t, 1_000_000), min(b17_t, 60), speedup, min_wf=min_wf)
            if math.isfinite(rate_day) and rate_day > 0.0:
                consumed += (t1 - t0) * (rate_day / 24.0)
        raw_ceil = max(0, math.ceil(consumed - 1e-9))
        n_s16 = max(1, raw_ceil) if unlock_h <= 1e-9 else raw_ceil

    basis = _format_reserve_basis(ref_now, horizon_h, unlock_h, built_b17, events)
    resv = Resources(
        pig_iron=0,
        metal=n_s16 * int(STARBASE_RECIPE[1]),
        kryptonite=n_s16 * int(STARBASE_RECIPE[2]),
        spice=n_s16 * int(STARBASE_RECIPE[3]),
    )
    return n_s16, resv, basis


def compute_hub_horizon_reserve(
    state: GameState,
    hub: PlanetState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> tuple[int, Resources]:
    """Return `(starbases_reserved, reserve_resources)` over `starbase_queue_horizon_hours` on `hub`."""
    n_s16, resv, _basis = compute_hub_horizon_reserve_details(
        state, hub, cfg, existing_plan=existing_plan, now_ts=now_ts
    )
    return n_s16, resv


__all__ = [
    "compute_hub_horizon_reserve",
    "compute_hub_horizon_reserve_details",
    "resolve_now_ts",
]
