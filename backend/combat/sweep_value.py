"""Pure self-tuning `sweep-value` rules: nearest-first selection, 2.5d backlog cap, and 300-hit brake."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
import re

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import DEFAULT_UNKNOWN_DEBRIS_RESOURCES, estimate_fleet_flight_seconds
from backend.combat.harvest_floor import debris_known_amount
from backend.core._inflight import count_in_flight_ships_by_planet
from backend.core._view_price import evaluate_sweep_view_price_cadence
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.coords import ARROW_NAV_MAX_DISTANCE, normalize_coords
from backend.core.event_rules import resolve_rubblefields_event_state
from backend.core.model import GameState, normalize_planet_type

RUBBLE_OFF_MIN_AGE_MINUTES: int = 4320
RUBBLE_ON_MIN_AGE_MINUTES: int = 720
SWEEP_OVERDUE_MULTIPLIER: float = 1.5
SWEEP_DEBRIS_BACKLOG_DAYS: float = 2.5
SWEEP_DEBRIS_BACKLOG_MAX_AGE_SECONDS: float = 72.0 * 3600.0
AUTO_SWEEP_GATE_VIEW_BRAKE: int = 300
EFFECTIVE_RECYCLE_DUTY_SHARE: float = 0.55
MIN_RECYCLE_TRIPS_PER_DAY: float = 2.0
MAX_RECYCLE_TRIPS_PER_DAY: float = 6.0
SWEEP_REFERENCE_ORIGIN: str = "02:380:06"
SWEEP_REFERENCE_TARGET: str = "02:365:06"
_GAL_SYS_RE = re.compile(r"(\d{1,2})\s*:\s*(\d{1,3})", re.ASCII)


def ring_system_distance(a: int, b: int, *, systems_per_galaxy: int = 400) -> int:
    """Return circular ring distance between two 1-based solar systems (`1..systems_per_galaxy`)."""
    n_sys = max(1, int(systems_per_galaxy))
    diff = abs(((int(a) - 1) % n_sys) - ((int(b) - 1) % n_sys))
    return min(diff, n_sys - diff)


def colony_systems_for_galaxy(state: GameState | None, galaxy: int) -> tuple[int, ...]:
    """Extract sorted unique system numbers of owned non-raid (or fallback owned) planets in `galaxy`."""
    if state is None:
        return ()
    normal_sys: set[int] = set()
    any_sys: set[int] = set()
    for planet in getattr(state, "planets", ()) or ():
        match = _GAL_SYS_RE.search(str(getattr(planet, "coords", "") or ""))
        if not match:
            continue
        pg, ps = int(match.group(1)), int(match.group(2))
        if pg != int(galaxy) or not (1 <= ps <= 400):
            continue
        any_sys.add(ps)
        if normalize_planet_type(planet) != "raid":
            normal_sys.add(ps)
    chosen = normal_sys or any_sys
    return tuple(sorted(chosen))


def _collect_directional_arc(
    seed: int,
    direction: int,
    *,
    max_count: int,
    eligible_set: set[int],
    dist_map: dict[int, int],
    systems_per_galaxy: int = 400,
    max_arrow_gap: int = ARROW_NAV_MAX_DISTANCE,
) -> tuple[int, float, int, list[int]]:
    picks: list[int] = [seed]
    gap = 0
    for step in range(1, systems_per_galaxy):
        if len(picks) >= max_count:
            break
        cand = ((seed - 1 + direction * step) % systems_per_galaxy) + 1
        if cand in eligible_set:
            picks.append(cand)
            gap = 0
        else:
            gap += 1
            if gap > max(0, int(max_arrow_gap)):
                break
    mean_dist = sum(dist_map[s] for s in picks) / float(len(picks))
    # Sort tuple ascending cleanly: maximize length, minimize mean colony distance, prefer +1 ascending ray.
    return (len(picks), -mean_dist, 1 if direction > 0 else 0, picks)


def select_nearest_stale_systems(
    *,
    galaxy: int,
    max_count: int,
    colony_systems: Sequence[int],
    is_eligible_fn: Callable[[int], bool],
    systems_per_galaxy: int = 400,
    max_arrow_gap: int = ARROW_NAV_MAX_DISTANCE,
) -> list[tuple[int, int]]:
    """Select up to `max_count` nearest-to-colonies eligible stale systems along a single smooth ring arc."""
    n_sys = max(1, int(systems_per_galaxy))
    limit = max(0, min(n_sys, int(max_count)))
    if limit <= 0:
        return []
    anchors = [max(1, min(n_sys, int(cs))) for cs in colony_systems if 1 <= int(cs) <= n_sys] or [1]
    dist_map: dict[int, int] = {
        s: min(ring_system_distance(s, a, systems_per_galaxy=n_sys) for a in anchors) for s in range(1, n_sys + 1)
    }
    eligible_set: set[int] = {s for s in range(1, n_sys + 1) if is_eligible_fn(s)}
    if not eligible_set:
        return []
    seed = min(eligible_set, key=lambda s: (dist_map[s], ring_system_distance(s, 1, systems_per_galaxy=n_sys), s))
    if limit == 1:
        return [(int(galaxy), seed)]
    fwd = _collect_directional_arc(
        seed,
        1,
        max_count=limit,
        eligible_set=eligible_set,
        dist_map=dist_map,
        systems_per_galaxy=n_sys,
        max_arrow_gap=max_arrow_gap,
    )
    bwd = _collect_directional_arc(
        seed,
        -1,
        max_count=limit,
        eligible_set=eligible_set,
        dist_map=dist_map,
        systems_per_galaxy=n_sys,
        max_arrow_gap=max_arrow_gap,
    )
    best = max(fwd, bwd, key=lambda item: (item[0], item[1], item[2]))
    return [(int(galaxy), s) for s in best[3]]


def is_rubblefields_sweep_active(
    state_or_stats: object,
    config: object | None = None,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True when a Rubblefields week is active in `event_calendar` and enabled."""
    ev = resolve_rubblefields_event_state(state_or_stats, config, now_ts=now_ts)
    return bool(ev.get("event_active"))


def evaluate_sweep_age_floor(
    state_or_stats: object,
    cfg: object | None = None,
    *,
    now_ts: float | None = None,
    hour_utc: int | None = None,
    block_systems: int = 400,
) -> dict[str, object]:
    """Compute effective self-tuning staleness age floor (`>= 72h` when Rubblefields OFF, `>= 12h` when ON)."""
    rubble_active = is_rubblefields_sweep_active(state_or_stats, cfg, now_ts=now_ts)
    floor_minutes = RUBBLE_ON_MIN_AGE_MINUTES if rubble_active else RUBBLE_OFF_MIN_AGE_MINUTES
    cadence = evaluate_sweep_view_price_cadence(
        state_or_stats,
        cfg,
        block_systems=block_systems,
        base_max_age_minutes=floor_minutes,
        now_ts=now_ts,
        hour_utc=hour_utc,
    )
    scaled_minutes = max(floor_minutes, coerce_int(cadence.get("scaled_max_age_minutes"), floor_minutes))
    return {
        "rubble_event_active": rubble_active,
        "floor_minutes": floor_minutes,
        "effective_max_age_minutes": scaled_minutes,
        "effective_max_age_seconds": float(scaled_minutes) * 60.0,
        "cadence": cadence,
    }


def estimate_empire_recycler_daily_capacity(state: GameState | None) -> tuple[int, int, float]:
    """Return `(total_s11_owned, per_recycler_cargo, daily_capacity_res)` across docked + in-flight hulls."""
    if state is None:
        return 0, 25_000, 0.0
    docked = sum(max(0, coerce_int((getattr(p, "ships", None) or {}).get("s11", 0), 0)) for p in state.planets or ())
    inflight_info = count_in_flight_ships_by_planet(state)
    raw_emp = inflight_info.get("empire_in_flight")
    in_flight = max(0, coerce_int(raw_emp.get("s11", 0), 0)) if isinstance(raw_emp, Mapping) else 0
    total_s11 = docked + in_flight
    per_rec_cap = max(1, int(fleet_cargo_capacity({"s11": 1})))
    if total_s11 <= 0:
        return 0, per_rec_cap, 0.0
    rt_ref_s = estimate_fleet_flight_seconds(
        SWEEP_REFERENCE_ORIGIN,
        SWEEP_REFERENCE_TARGET,
        {"s11": 1},
        researches=getattr(state, "researches", None),
        round_trip=True,
    )
    trips_per_day = min(
        MAX_RECYCLE_TRIPS_PER_DAY,
        max(MIN_RECYCLE_TRIPS_PER_DAY, (86_400.0 / max(600.0, float(rt_ref_s))) * EFFECTIVE_RECYCLE_DUTY_SHARE),
    )
    daily_cap = float(total_s11) * float(per_rec_cap) * trips_per_day
    return total_s11, per_rec_cap, round(daily_cap, 3)


def _debris_row_in_scope(
    nc: str,
    *,
    own_coords: Collection[str],
    gal_filter: set[int] | None,
    cutoff_ts: float | None,
    row_ts: float,
) -> bool:
    if not nc or nc in own_coords:
        return False
    if gal_filter is not None:
        match = _GAL_SYS_RE.match(nc)
        if match is None or int(match.group(1)) not in gal_filter:
            return False
    if cutoff_ts is not None and row_ts > 0.0 and row_ts < cutoff_ts:
        return False
    return True


def compute_known_unharvested_debris(
    state: GameState | None,
    *,
    galaxy_debris_amounts: Mapping[str, Mapping[str, object]] | None = None,
    raid_targets: Sequence[Mapping[str, object]] | None = None,
    now_ts: float | None = None,
    max_age_seconds: float | None = None,
    allowed_galaxies: Collection[int] | None = None,
) -> tuple[int, int]:
    """Sum known unharvested debris resources excluding own-planet wreck fields and stale/out-of-scope entries."""
    own_coords: set[str] = set()
    if state is not None:
        for planet in getattr(state, "planets", ()) or ():
            nc = normalize_coords(str(getattr(planet, "coords", "") or ""))
            if nc:
                own_coords.add(nc)

    gal_filter = {int(g) for g in allowed_galaxies} if allowed_galaxies else None
    cutoff_ts = (
        float(now_ts) - float(max_age_seconds)
        if (now_ts is not None and max_age_seconds is not None and float(max_age_seconds) > 0.0)
        else None
    )

    by_coords: dict[str, int] = {}
    if isinstance(galaxy_debris_amounts, Mapping):
        for raw_c, row in galaxy_debris_amounts.items():
            nc = normalize_coords(str(raw_c or ""))
            if not isinstance(row, Mapping):
                continue
            row_ts = coerce_finite_float(row.get("updated_ts"), 0.0)
            if not _debris_row_in_scope(
                nc, own_coords=own_coords, gal_filter=gal_filter, cutoff_ts=cutoff_ts, row_ts=row_ts
            ):
                continue
            amt = max(
                coerce_int(row.get("total"), 0),
                sum(max(0, coerce_int(row.get(k), 0)) for k in ("pig_iron", "metal", "kryptonite", "spice")),
            )
            if amt > 0:
                by_coords[nc] = max(by_coords.get(nc, 0), amt)

    target_rows: Sequence[object] = ()
    if raid_targets is not None:
        target_rows = raid_targets
    elif state is not None:
        target_rows = getattr(state, "raid_targets", ()) or ()
    for target_row in target_rows:
        if not isinstance(target_row, Mapping) or not bool(target_row.get("has_debris")):
            continue
        nc = normalize_coords(str(target_row.get("coords") or target_row.get("target_coords") or ""))
        row_ts = coerce_finite_float(target_row.get("last_scanned_ts"), 0.0)
        if not _debris_row_in_scope(
            nc, own_coords=own_coords, gal_filter=gal_filter, cutoff_ts=cutoff_ts, row_ts=row_ts
        ):
            continue
        amt = debris_known_amount(target_row)
        if amt <= 0 and nc not in by_coords:
            amt = DEFAULT_UNKNOWN_DEBRIS_RESOURCES
        if amt > 0:
            by_coords[nc] = max(by_coords.get(nc, 0), amt)

    return len(by_coords), sum(by_coords.values())


def evaluate_debris_backlog_coverage(
    state: GameState | None,
    *,
    galaxy_debris_amounts: Mapping[str, Mapping[str, object]] | None = None,
    raid_targets: Sequence[Mapping[str, object]] | None = None,
    backlog_days_cap: float = SWEEP_DEBRIS_BACKLOG_DAYS,
    now_ts: float | None = None,
    max_age_seconds: float | None = None,
    allowed_galaxies: Collection[int] | None = None,
) -> dict[str, object]:
    """Pause automatic sweeps once known unharvested debris covers >= `2.5` days of Recycler capacity."""
    field_count, known_res = compute_known_unharvested_debris(
        state,
        galaxy_debris_amounts=galaxy_debris_amounts,
        raid_targets=raid_targets,
        now_ts=now_ts,
        max_age_seconds=max_age_seconds,
        allowed_galaxies=allowed_galaxies,
    )
    total_s11, per_rec_cap, daily_cap_res = estimate_empire_recycler_daily_capacity(state)
    cap_days = max(0.0, float(backlog_days_cap))
    threshold_res = daily_cap_res * cap_days
    backlog_days = (float(known_res) / daily_cap_res) if daily_cap_res > 0.0 else 0.0
    paused = bool(total_s11 > 0 and daily_cap_res > 0.0 and known_res >= threshold_res - 1e-6)
    reason = (
        f"Paused automatic galaxy sweep: backlog covers {backlog_days:.2f}d of Recycler capacity "
        f"({known_res:,} across {field_count} fields >= {cap_days:.1f}d of {total_s11} Recyclers at {daily_cap_res:,.0f}/day)."
        if paused
        else ""
    )
    return {
        "field_count": field_count,
        "known_debris_res": known_res,
        "total_recyclers": total_s11,
        "per_recycler_cargo": per_rec_cap,
        "daily_capacity_res": round(daily_cap_res),
        "threshold_days": cap_days,
        "threshold_res": round(threshold_res),
        "backlog_days": round(backlog_days, 2),
        "paused": paused,
        "reason": reason,
    }


def select_stale_spacia_home_systems(
    *,
    state: GameState | None,
    raid_targets: Sequence[object],
    galaxy: int,
    scanned_systems: Mapping[str, object],
    own_battle_debris_systems: Collection[tuple[int, int]],
    discovery_max_age_hours: int,
    now_ts: float,
    require_previously_scanned: bool = False,
) -> list[int]:
    """Return stale known-Spacia system numbers in `galaxy` ordered nearest to colonies."""
    disc_h = max(12, coerce_int(discovery_max_age_hours, 24))
    cutoff_ts = float(now_ts) - float(disc_h) * 3600.0
    anchors = colony_systems_for_galaxy(state, galaxy) or (1,)
    stale_sys: set[int] = set()
    for row in raid_targets:
        if not isinstance(row, Mapping) or not bool(row.get("is_spacia")):
            continue
        if str(row.get("status_color") or "").strip().lower() == "free":
            continue
        match = _GAL_SYS_RE.search(str(row.get("coords") or row.get("target_coords") or ""))
        if not match:
            continue
        gal_i, sys_num = int(match.group(1)), int(match.group(2))
        if gal_i != galaxy or not (1 <= sys_num <= 400):
            continue
        if (galaxy, sys_num) in own_battle_debris_systems:
            continue
        prev_ts = coerce_finite_float(
            scanned_systems.get(f"{galaxy:02d}:{sys_num:03d}", scanned_systems.get(f"{galaxy}:{sys_num}", 0.0)), 0.0
        )
        eff_ts = prev_ts if prev_ts > 0.0 else coerce_finite_float(row.get("last_scanned_ts"), 0.0)
        if eff_ts <= 0.0:
            if not require_previously_scanned:
                stale_sys.add(sys_num)
        elif eff_ts <= cutoff_ts:
            stale_sys.add(sys_num)
    return sorted(
        stale_sys,
        key=lambda s: (min(ring_system_distance(s, a) for a in anchors), ring_system_distance(s, 1), s),
    )


__all__ = [
    "AUTO_SWEEP_GATE_VIEW_BRAKE",
    "EFFECTIVE_RECYCLE_DUTY_SHARE",
    "MAX_RECYCLE_TRIPS_PER_DAY",
    "MIN_RECYCLE_TRIPS_PER_DAY",
    "RUBBLE_OFF_MIN_AGE_MINUTES",
    "RUBBLE_ON_MIN_AGE_MINUTES",
    "SWEEP_DEBRIS_BACKLOG_DAYS",
    "SWEEP_DEBRIS_BACKLOG_MAX_AGE_SECONDS",
    "SWEEP_OVERDUE_MULTIPLIER",
    "SWEEP_REFERENCE_ORIGIN",
    "SWEEP_REFERENCE_TARGET",
    "colony_systems_for_galaxy",
    "compute_known_unharvested_debris",
    "estimate_empire_recycler_daily_capacity",
    "evaluate_debris_backlog_coverage",
    "evaluate_sweep_age_floor",
    "is_rubblefields_sweep_active",
    "ring_system_distance",
    "select_nearest_stale_systems",
    "select_stale_spacia_home_systems",
]
