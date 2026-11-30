"""Raid target ranking, 24h outbound reachability, unspied priors, and spy budget helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
import math
import statistics
from typing import TypeVar

from backend.combat.flight import (
    FLIGHT_SECONDS_SCALE,
    MAX_RAID_OUTBOUND_SECONDS,
    estimate_fleet_flight_seconds,
    estimate_resource_per_hour,
    fleet_effective_speed,
    normalize_coords,
)
from backend.combat.specs import plunder_percent_for_specs
from backend.core.catalog import safe_finite_float, safe_int
from backend.core.coords import extract_coords_parts, flight_time_factor_parts
from backend.core.model import GameState, PlannedAction, normalize_planet_type
from backend.core.quiet_hours import is_quiet_hours_utc

_T = TypeVar("_T")

DEFAULT_SPACIA_UNSPIED_RAW_PRIOR: int = 10_909_079
DEFAULT_YELLOW_UNSPIED_RAW_PRIOR: int = 686_394
DEFAULT_ACTIVE_UNSPIED_RAW_PRIOR: int = 250_000
STALE_INTEL_SECONDS: float = 4.0 * 3600.0
SPY_PAGES_PER_FLIGHT: float = 3.0
MIN_EMPIRICAL_PRIOR_SAMPLES: int = 5


def _row_resources_sum(raw: Mapping[str, object]) -> int:
    src = raw.get("resources") if isinstance(raw.get("resources"), Mapping) else raw
    if not isinstance(src, Mapping):
        return 0
    return sum(max(0, safe_int(src.get(k, 0), 0)) for k in ("pig_iron", "metal", "kryptonite", "spice"))


def is_target_spied(raw: Mapping[str, object]) -> bool:
    """Return True when target row carries prior spy intel or scouted fleet/resources."""
    if bool(raw.get("has_spy_intel")) or safe_finite_float(raw.get("last_spied_ts"), 0.0) > 0.0:
        return True
    if _row_resources_sum(raw) > 0:
        return True
    raw_f = raw.get("fleet")
    raw_d = raw.get("defense")
    return bool(isinstance(raw_f, Mapping) and any(safe_int(v, 0) > 0 for v in raw_f.values())) or bool(
        isinstance(raw_d, Mapping) and any(safe_int(v, 0) > 0 for v in raw_d.values())
    )


def compute_unspied_loot_priors(
    rows: Sequence[object],
    *,
    plunder_percent: int = 50,
) -> tuple[int, int]:
    """Return `(spacia_expected_loot, yellow_expected_loot)` from empirical spied medians or fallbacks."""
    spacia_samples: list[int] = []
    yellow_samples: list[int] = []
    for raw in rows:
        if not isinstance(raw, Mapping):
            continue
        if safe_finite_float(raw.get("last_spied_ts"), 0.0) <= 0.0:
            continue
        raw_sum = _row_resources_sum(raw)
        if raw_sum <= 0:
            continue
        if bool(raw.get("is_spacia", False)):
            spacia_samples.append(raw_sum)
        elif str(raw.get("status_color") or "").strip().lower() == "yellow" or bool(raw.get("is_inactive", False)):
            yellow_samples.append(raw_sum)
    spacia_raw = (
        int(round(statistics.median(spacia_samples)))
        if len(spacia_samples) >= MIN_EMPIRICAL_PRIOR_SAMPLES
        else DEFAULT_SPACIA_UNSPIED_RAW_PRIOR
    )
    yellow_raw = (
        int(round(statistics.median(yellow_samples)))
        if len(yellow_samples) >= MIN_EMPIRICAL_PRIOR_SAMPLES
        else DEFAULT_YELLOW_UNSPIED_RAW_PRIOR
    )
    pct = max(1, min(100, int(plunder_percent))) / 100.0
    return max(1, int(round(spacia_raw * pct))), max(1, int(round(yellow_raw * pct)))


def raid_origins_and_reference_ships(state: GameState | None) -> tuple[list[str], dict[str, int]]:
    """Return normal and raid-colony origin coordinates and representative raid cargo hull key."""
    if state is None:
        return [], {"s3": 1}
    origins: list[str] = []
    seen: set[str] = set()
    has_s3 = False
    has_s2 = False
    has_s1 = False
    for p in state.planets or ():
        if normalize_planet_type(p) not in ("normal", "raid"):
            continue
        nc = normalize_coords(str(p.coords or ""))
        if nc and nc not in seen:
            seen.add(nc)
            origins.append(nc)
        sh = p.ships or {}
        if safe_int(sh.get("s3", 0), 0) > 0:
            has_s3 = True
        if safe_int(sh.get("s2", 0), 0) > 0:
            has_s2 = True
        if safe_int(sh.get("s1", 0), 0) > 0:
            has_s1 = True
    if has_s3 or safe_int((state.researches or {}).get("r6", 0), 0) >= 2:
        ref_ships = {"s3": 1}
    elif has_s2 or safe_int((state.researches or {}).get("r5", 0), 0) >= 1:
        ref_ships = {"s2": 1}
    elif has_s1:
        ref_ships = {"s1": 1}
    else:
        ref_ships = {"s3": 1}
    return origins, ref_ships


def min_flight_times_seconds(
    origin_coords: Sequence[str],
    target_coords: str,
    *,
    ships: Mapping[str, int],
    researches: Mapping[str, object] | None = None,
) -> tuple[float, float]:
    """Return `(min_outbound_seconds, min_round_trip_seconds)` across `origin_coords`."""
    clean_origins = [normalize_coords(c) for c in origin_coords if str(c or "").strip()]
    if not clean_origins:
        one = estimate_fleet_flight_seconds(
            target_coords, target_coords, ships, researches=researches, round_trip=False
        )
        return one, round(2.0 * one, 2)
    speed = fleet_effective_speed(ships, researches)
    if speed <= 0.0:
        speed = 3000.0
    t_parts = extract_coords_parts(target_coords)
    best_factor = min(flight_time_factor_parts(extract_coords_parts(orig), t_parts) for orig in clean_origins)
    best_out = round(max(1.0, FLIGHT_SECONDS_SCALE * best_factor / math.sqrt(speed)), 2)
    return best_out, round(2.0 * best_out, 2)


def estimate_min_outbound_flight_seconds(
    origin_coords: Sequence[str] | object,
    target_coords: object,
    ships: Mapping[str, int],
    *,
    researches: Mapping[str, object] | None = None,
) -> float:
    """Return shortest one-way flight time in seconds from any origin in `origin_coords`."""
    origins: tuple[str, ...] = (
        (origin_coords,)
        if isinstance(origin_coords, str)
        else tuple(str(o) for o in origin_coords if str(o or "").strip())
        if isinstance(origin_coords, Sequence)
        else ()
    )
    return min_flight_times_seconds(origins, str(target_coords or ""), ships=ships, researches=researches)[0]


def expected_target_loot(
    raw: Mapping[str, object],
    *,
    spacia_prior_loot: int,
    yellow_prior_loot: int,
    plunder_percent: int,
) -> int:
    """Return expected plunderable loot (known spied stock * plunder%, or unspied prior)."""
    pct = max(1, min(100, int(plunder_percent))) / 100.0
    if is_target_spied(raw):
        return max(0, int(round(_row_resources_sum(raw) * pct)))
    if bool(raw.get("is_spacia", False)):
        return max(0, int(spacia_prior_loot))
    color = str(raw.get("status_color") or "").strip().lower()
    if color == "yellow" or bool(raw.get("is_inactive", False)):
        return max(0, int(yellow_prior_loot))
    return max(0, int(round(DEFAULT_ACTIVE_UNSPIED_RAW_PRIOR * pct)))


def rank_and_filter_raid_targets(
    rows: Sequence[Mapping[str, object]],
    *,
    origin_coords: Sequence[str],
    raid_ships: Mapping[str, int],
    researches: Mapping[str, object] | None = None,
    specs: Mapping[str, object] | None = None,
    allow_pvp_in_az: bool = False,
    max_outbound_seconds: float = MAX_RAID_OUTBOUND_SECONDS,
    include_debris: bool = True,
    include_free_colonies: bool = True,
) -> tuple[dict[str, object], ...]:
    """Keep all reachable targets (<=24h outbound) and rank raid targets by expected loot per RT hour."""
    plunder_pct = plunder_percent_for_specs(specs)
    spacia_prior, yellow_prior = compute_unspied_loot_priors(rows, plunder_percent=plunder_pct)
    ranked_rows: list[tuple[tuple[int, float, float, str], dict[str, object]]] = []
    seen_coords: set[str] = set()
    origin_set = {nc for c in origin_coords if (nc := normalize_coords(str(c or "")))}
    max_out = max(60.0, float(max_outbound_seconds))

    for raw in rows:
        if not isinstance(raw, Mapping):
            continue
        nc = normalize_coords(str(raw.get("coords") or raw.get("target_coords") or ""))
        if not nc or nc in seen_coords:
            continue
        has_debris = bool(raw.get("has_debris", False))
        is_own = bool(raw.get("is_own_planet", False)) or (nc in origin_set)
        if is_own:
            if include_debris and has_debris:
                seen_coords.add(nc)
                _, rt_s = min_flight_times_seconds(origin_coords, nc, ships={"s11": 1}, researches=researches)
                deb_tot = safe_int(raw.get("debris_total"), 0)
                deb_rph = estimate_resource_per_hour(deb_tot if deb_tot > 0 else 25_000, rt_s)
                item = dict(raw)
                item["is_own_planet"] = True
                ranked_rows.append(((1, -deb_rph, rt_s, nc), item))
            continue
        is_spacia = bool(raw.get("is_spacia", False))
        color = str(raw.get("status_color") or "").strip().lower()
        is_inactive = bool(raw.get("is_inactive", False)) or color == "yellow"
        is_free = color == "free" or (
            not str(raw.get("owner") or "").strip()
            and (raw.get("uninhabited_fields") is not None or raw.get("colonize_max_fields") is not None)
        )
        if is_free:
            if not include_free_colonies:
                continue
            seen_coords.add(nc)
            _, rt_s = min_flight_times_seconds(origin_coords, nc, ships={"s10": 1}, researches=researches)
            ranked_rows.append(((2, 0.0, rt_s, nc), dict(raw)))
            continue

        eligible_raid = (
            is_spacia or color == "yellow" or (allow_pvp_in_az and color == "light_red") or (not color and is_inactive)
        )
        spied = is_target_spied(raw)
        if not eligible_raid:
            if include_debris and has_debris:
                seen_coords.add(nc)
                _, rt_s = min_flight_times_seconds(origin_coords, nc, ships={"s11": 1}, researches=researches)
                deb_tot = safe_int(raw.get("debris_total"), 0)
                deb_rph = estimate_resource_per_hour(deb_tot if deb_tot > 0 else 25_000, rt_s)
                ranked_rows.append(((1, -deb_rph, rt_s, nc), dict(raw)))
            elif spied:
                seen_coords.add(nc)
                _, rt_s = min_flight_times_seconds(origin_coords, nc, ships=raid_ships, researches=researches)
                exp_loot = expected_target_loot(
                    raw, spacia_prior_loot=spacia_prior, yellow_prior_loot=yellow_prior, plunder_percent=plunder_pct
                )
                item = dict(raw)
                item["expected_loot_per_hour"] = round(estimate_resource_per_hour(exp_loot, rt_s), 2)
                item["expected_rt_seconds"] = rt_s
                ranked_rows.append(((3, 0.0, rt_s, nc), item))
            continue

        out_s, rt_s = min_flight_times_seconds(origin_coords, nc, ships=raid_ships, researches=researches)
        if origin_coords and out_s > max_out + 1e-6 and not (include_debris and has_debris):
            continue
        seen_coords.add(nc)
        exp_loot = expected_target_loot(
            raw,
            spacia_prior_loot=spacia_prior,
            yellow_prior_loot=yellow_prior,
            plunder_percent=plunder_pct,
        )
        exp_rph = estimate_resource_per_hour(exp_loot, rt_s)
        item = dict(raw)
        item["expected_loot_per_hour"] = round(exp_rph, 2)
        item["expected_rt_seconds"] = rt_s
        bucket = 0 if not (include_debris and has_debris and exp_loot <= 0) else 1
        ranked_rows.append(((bucket, -exp_rph, rt_s, nc), item))

    ranked_rows.sort(key=lambda pair: pair[0])
    return tuple(item for _, item in ranked_rows)


def order_spy_actions_with_budget(
    unspied: Sequence[_T],
    respy: Sequence[_T],
    *,
    recent_unspied_24h: int = 0,
    recent_respy_24h: int = 0,
) -> list[_T]:
    """Order spy actions so never-spied targets receive at least half of spy launches while in reach."""
    if not unspied:
        return list(respy)
    if not respy:
        return list(unspied)

    out: list[_T] = []
    u_idx = 0
    r_idx = 0
    u_len = len(unspied)
    r_len = len(respy)

    deficit = max(0, int(recent_respy_24h) - int(recent_unspied_24h))
    lead = min(u_len, deficit)
    while u_idx < lead:
        out.append(unspied[u_idx])
        u_idx += 1

    while u_idx < u_len and r_idx < r_len:
        out.append(unspied[u_idx])
        u_idx += 1
        out.append(respy[r_idx])
        r_idx += 1

    if u_idx < u_len:
        out.extend(unspied[u_idx:])
    if r_idx < r_len:
        out.extend(respy[r_idx:])
    return out


def is_in_quiet_hours_utc(now_ts: float, quiet_hours_utc: str) -> bool:
    """Return True when UTC clock minute at `now_ts` falls inside `'HH:MM-HH:MM'` (wraps midnight cleanly)."""
    return is_quiet_hours_utc(quiet_hours_utc, now_ts=now_ts)


def order_discovery_targets_by_system(
    items: Sequence[tuple[int, int, int, float, float, str, _T]],
) -> list[tuple[int, int, int, float, float, str, _T]]:
    """Group unspied discovery targets by `(galaxy, system)` nearest-by-s10-system first.

    Each input tuple is `(hold_rank, galaxy, system, s10_rt_s, exp_rph, coords, payload)`.
    Targets sharing a solar system sit contiguously so consecutive galaxy-bar spies reuse the view.
    """
    sys_best: dict[tuple[int, int, int], tuple[float, float]] = {}
    for hold_rank, gal, sys_num, s10_s, exp_rph, _coords, _payload in items:
        key = (hold_rank, gal, sys_num)
        cur = sys_best.get(key)
        if cur is None:
            sys_best[key] = (s10_s, exp_rph)
        else:
            sys_best[key] = (min(cur[0], s10_s), max(cur[1], exp_rph))
    return sorted(
        items,
        key=lambda item: (
            item[0],
            sys_best[(item[0], item[1], item[2])][0],
            -sys_best[(item[0], item[1], item[2])][1],
            item[1],
            item[2],
            -item[4],
            item[5],
        ),
    )


def order_spy_system_clusters_with_budget(
    unspied_items: Sequence[tuple[int, int, int, float, float, str, _T]],
    respy: Sequence[_T],
    *,
    recent_unspied_24h: int = 0,
    recent_respy_24h: int = 0,
) -> list[_T]:
    """Order unspied clusters (grouped by system) vs respy so >=50% launches go to unspied without splitting systems."""
    if not unspied_items:
        return list(respy)
    grouped: list[list[_T]] = []
    cur_gs: tuple[int, int] | None = None
    for item in unspied_items:
        gs = (item[1], item[2])
        if cur_gs != gs:
            grouped.append([])
            cur_gs = gs
        grouped[-1].append(item[6])
    if not respy:
        return [act for grp in grouped for act in grp]

    out: list[_T] = []
    g_idx = 0
    r_idx = 0
    g_len = len(grouped)
    r_len = len(respy)
    balance = max(0, int(recent_unspied_24h)) - max(0, int(recent_respy_24h))
    while g_idx < g_len or r_idx < r_len:
        if g_idx < g_len and (balance <= 0 or r_idx >= r_len):
            grp = grouped[g_idx]
            out.extend(grp)
            balance += len(grp)
            g_idx += 1
        elif r_idx < r_len:
            out.append(respy[r_idx])
            balance -= 1
            r_idx += 1
    return out


def apply_discovery_cap_and_quiet(
    ordered_unspied: Sequence[tuple[int, int, int, float, float, str, PlannedAction]],
    *,
    spies_used_1h: int,
    spies_cap: int,
    quiet_active: bool,
    tutorial_spy_pending: bool,
    paused_refusals: bool = False,
    paused_until_ts: float = 0.0,
    consecutive_refusals: int = 0,
) -> tuple[
    list[tuple[int, int, int, float, float, str, PlannedAction]],
    list[tuple[int, int, int, float, float, str, PlannedAction]],
]:
    """Apply quiet-hours pause, consecutive-refusal pause, and rolling 1h discovery spy cap."""
    exec_out: list[tuple[int, int, int, float, float, str, PlannedAction]] = []
    hold_out: list[tuple[int, int, int, float, float, str, PlannedAction]] = []
    for entry in ordered_unspied:
        hold_rank, gal, sys_num, s10_s, exp_rph, nc, act = entry
        if hold_rank != 0 or not act.executable_now:
            hold_out.append(entry)
            continue
        if tutorial_spy_pending:
            exec_out.append(entry)
            continue
        if quiet_active:
            hold_out.append(
                (
                    1,
                    gal,
                    sys_num,
                    s10_s,
                    exp_rph,
                    nc,
                    replace(act, executable_now=False, reason=f"{act.reason} [Hold: Quiet hours]"),
                )
            )
            continue
        if paused_refusals:
            until_lbl = ""
            if paused_until_ts > 0.0:
                dt_until = datetime.fromtimestamp(float(paused_until_ts), tz=timezone.utc)
                until_lbl = f" until {dt_until:%H:%M} UTC"
            cnt_lbl = (
                f"{max(3, int(consecutive_refusals))} consecutive refusals"
                if consecutive_refusals > 0
                else "consecutive refusals"
            )
            hold_out.append(
                (
                    1,
                    gal,
                    sys_num,
                    s10_s,
                    exp_rph,
                    nc,
                    replace(
                        act,
                        executable_now=False,
                        reason=f"{act.reason} [Hold: Discovery paused after {cnt_lbl}{until_lbl}]",
                    ),
                )
            )
            continue
        if spies_cap == 0 or spies_used_1h + len(exec_out) + 1 > spies_cap:
            hold_tag = (
                "[Hold: discovery_spies_per_hour=0]"
                if spies_cap == 0
                else f"[Hold: Discovery cap ({spies_used_1h}/{spies_cap} spies/1h)]"
            )
            hold_out.append(
                (
                    1,
                    gal,
                    sys_num,
                    s10_s,
                    exp_rph,
                    nc,
                    replace(act, executable_now=False, reason=f"{act.reason} {hold_tag}"),
                )
            )
            continue
        exec_out.append(entry)
    return exec_out, hold_out


__all__ = [
    "DEFAULT_ACTIVE_UNSPIED_RAW_PRIOR",
    "DEFAULT_SPACIA_UNSPIED_RAW_PRIOR",
    "DEFAULT_YELLOW_UNSPIED_RAW_PRIOR",
    "SPY_PAGES_PER_FLIGHT",
    "STALE_INTEL_SECONDS",
    "apply_discovery_cap_and_quiet",
    "compute_unspied_loot_priors",
    "estimate_min_outbound_flight_seconds",
    "expected_target_loot",
    "is_in_quiet_hours_utc",
    "is_target_spied",
    "min_flight_times_seconds",
    "order_discovery_targets_by_system",
    "order_spy_actions_with_budget",
    "order_spy_system_clusters_with_budget",
    "raid_origins_and_reference_ships",
    "rank_and_filter_raid_targets",
]
