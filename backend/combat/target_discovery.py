"""Raid target ranking, 24h outbound reachability, unspied priors, and spy budget helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import statistics

from backend.combat._target_discovery_ordering import (
    apply_discovery_cap_and_quiet,
    is_in_quiet_hours_utc,
    order_discovery_targets_by_system,
    order_spy_actions_with_budget,
    order_spy_system_clusters_with_budget,
)
from backend.combat.flight import (
    FLIGHT_SECONDS_SCALE,
    MAX_RAID_OUTBOUND_SECONDS,
    estimate_fleet_flight_seconds,
    estimate_resource_per_hour,
    fleet_effective_speed,
    normalize_coords,
)
from backend.combat.specs import fleeter_inactive_speed_multiplier, plunder_percent_for_specs
from backend.core.catalog import safe_finite_float, safe_int
from backend.core.coords import extract_coords_parts, flight_time_factor_parts
from backend.core.model import GameState, normalize_planet_type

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
    raw_f, raw_d = raw.get("fleet"), raw.get("defense")
    return bool(isinstance(raw_f, Mapping) and any(safe_int(v, 0) > 0 for v in raw_f.values())) or bool(
        isinstance(raw_d, Mapping) and any(safe_int(v, 0) > 0 for v in raw_d.values())
    )


def _prior_median(samples: list[int], fallback: int) -> int:
    return int(round(statistics.median(samples))) if len(samples) >= MIN_EMPIRICAL_PRIOR_SAMPLES else fallback


def compute_unspied_loot_priors(
    rows: Sequence[object],
    *,
    plunder_percent: int = 50,
) -> tuple[int, int]:
    """Return `(spacia_expected_loot, yellow_expected_loot)` from empirical spied medians or fallbacks."""
    spacia_samples: list[int] = []
    yellow_samples: list[int] = []
    for raw in rows:
        if not isinstance(raw, Mapping) or safe_finite_float(raw.get("last_spied_ts"), 0.0) <= 0.0:
            continue
        if (raw_sum := _row_resources_sum(raw)) <= 0:
            continue
        if bool(raw.get("is_spacia", False)):
            spacia_samples.append(raw_sum)
        elif str(raw.get("status_color") or "").strip().lower() == "yellow" or bool(raw.get("is_inactive", False)):
            yellow_samples.append(raw_sum)
    pct = max(1, min(100, int(plunder_percent))) / 100.0
    spacia_raw = _prior_median(spacia_samples, DEFAULT_SPACIA_UNSPIED_RAW_PRIOR)
    yellow_raw = _prior_median(yellow_samples, DEFAULT_YELLOW_UNSPIED_RAW_PRIOR)
    return max(1, int(round(spacia_raw * pct))), max(1, int(round(yellow_raw * pct)))


def raid_origins_and_reference_ships(state: GameState | None) -> tuple[list[str], dict[str, int]]:
    """Return normal and raid-colony origin coordinates and representative raid cargo hull key."""
    if state is None:
        return [], {"s3": 1}
    origins: list[str] = []
    seen: set[str] = set()
    has_s3 = has_s2 = has_s1 = False
    for p in state.planets or ():
        if normalize_planet_type(p) not in ("normal", "raid"):
            continue
        nc = normalize_coords(str(p.coords or ""))
        if nc and nc not in seen:
            seen.add(nc)
            origins.append(nc)
        sh = p.ships or {}
        has_s3 = has_s3 or safe_int(sh.get("s3", 0), 0) > 0
        has_s2 = has_s2 or safe_int(sh.get("s2", 0), 0) > 0
        has_s1 = has_s1 or safe_int(sh.get("s1", 0), 0) > 0
    if has_s3 or safe_int((state.researches or {}).get("r6", 0), 0) >= 2:
        ref_ships = {"s3": 1}
    elif has_s2 or safe_int((state.researches or {}).get("r5", 0), 0) >= 1:
        ref_ships = {"s2": 1}
    elif has_s1:
        ref_ships = {"s1": 1}
    else:
        ref_ships = {"s3": 1}
    return origins, ref_ships


def _fleet_sqrt_speed(
    ships: Mapping[str, int],
    researches: Mapping[str, object] | None,
    *,
    specs: Mapping[str, object] | None = None,
    is_inactive: bool = False,
) -> float:
    speed = fleet_effective_speed(ships, researches, specs=specs, is_inactive=is_inactive)
    return math.sqrt(speed if speed > 0.0 else 3000.0)


def _min_flight_from_parts(
    origin_parts: Sequence[tuple[int, int, int] | None],
    t_parts: tuple[int, int, int] | None,
    sqrt_speed: float,
) -> tuple[float, float]:
    best_factor = (
        min(flight_time_factor_parts(orig_p, t_parts) for orig_p in origin_parts)
        if origin_parts
        else flight_time_factor_parts(t_parts, t_parts)
    )
    best_out = round(max(1.0, FLIGHT_SECONDS_SCALE * best_factor / sqrt_speed), 2)
    return best_out, round(2.0 * best_out, 2)


def min_flight_times_seconds(
    origin_coords: Sequence[str],
    target_coords: str,
    *,
    ships: Mapping[str, int],
    researches: Mapping[str, object] | None = None,
    specs: Mapping[str, object] | None = None,
    is_inactive: bool = False,
) -> tuple[float, float]:
    """Return `(min_outbound_seconds, min_round_trip_seconds)` across `origin_coords`."""
    clean_origins = [nc for c in origin_coords if str(c or "").strip() and (nc := normalize_coords(c))]
    if not clean_origins:
        one = estimate_fleet_flight_seconds(
            target_coords,
            target_coords,
            ships,
            researches=researches,
            round_trip=False,
            specs=specs,
            is_inactive=is_inactive,
        )
        return one, round(2.0 * one, 2)
    return _min_flight_from_parts(
        [extract_coords_parts(orig) for orig in clean_origins],
        extract_coords_parts(target_coords),
        _fleet_sqrt_speed(ships, researches, specs=specs, is_inactive=is_inactive),
    )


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


def _append_ineligible_target_row(
    ranked_rows: list[tuple[tuple[int, float, float, str], dict[str, object]]],
    seen_coords: set[str],
    raw: Mapping[str, object],
    nc: str,
    *,
    has_debris: bool,
    spied: bool,
    include_debris: bool,
    origin_parts: tuple[tuple[int, int, int] | None, ...],
    t_parts: tuple[int, int, int] | None,
    s11_sqrt: float,
    raid_sqrt: float,
    spacia_prior: int,
    yellow_prior: int,
    plunder_pct: int,
) -> None:
    is_debris_ok = include_debris and has_debris
    if is_debris_ok:
        seen_coords.add(nc)
        _, rt_s = _min_flight_from_parts(origin_parts, t_parts, s11_sqrt)
        deb_tot = safe_int(raw.get("debris_total"), 0)
        deb_rph = estimate_resource_per_hour(deb_tot if deb_tot > 0 else 25_000, rt_s)
        ranked_rows.append(((1, -deb_rph, rt_s, nc), dict(raw)))
    elif spied:
        seen_coords.add(nc)
        _, rt_s = _min_flight_from_parts(origin_parts, t_parts, raid_sqrt)
        exp_loot = expected_target_loot(
            raw, spacia_prior_loot=spacia_prior, yellow_prior_loot=yellow_prior, plunder_percent=plunder_pct
        )
        item = dict(raw)
        item["expected_loot_per_hour"] = round(estimate_resource_per_hour(exp_loot, rt_s), 2)
        item["expected_rt_seconds"] = rt_s
        ranked_rows.append(((3, 0.0, rt_s, nc), item))


def _append_own_or_free_target_row(
    ranked_rows: list[tuple[tuple[int, float, float, str], dict[str, object]]],
    seen_coords: set[str],
    raw: Mapping[str, object],
    nc: str,
    *,
    is_own: bool,
    is_free: bool,
    has_debris: bool,
    include_debris: bool,
    include_free_colonies: bool,
    origin_parts: tuple[tuple[int, int, int] | None, ...],
    t_parts: tuple[int, int, int] | None,
    s11_sqrt: float,
    s10_sqrt: float,
) -> bool:
    if is_own:
        if include_debris and has_debris:
            seen_coords.add(nc)
            _, rt_s = _min_flight_from_parts(origin_parts, t_parts, s11_sqrt)
            deb_tot = safe_int(raw.get("debris_total"), 0)
            deb_rph = estimate_resource_per_hour(deb_tot if deb_tot > 0 else 25_000, rt_s)
            item = dict(raw)
            item["is_own_planet"] = True
            ranked_rows.append(((1, -deb_rph, rt_s, nc), item))
        return True
    if bool(raw.get("is_event_planet", False)):
        seen_coords.add(nc)
        _, rt_s = _min_flight_from_parts(origin_parts, t_parts, s10_sqrt)
        ranked_rows.append(((1, -1e15, rt_s, nc), dict(raw)))
        return True
    if is_free:
        if include_free_colonies:
            seen_coords.add(nc)
            _, rt_s = _min_flight_from_parts(origin_parts, t_parts, s10_sqrt)
            ranked_rows.append(((2, 0.0, rt_s, nc), dict(raw)))
        return True
    return False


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
    clean_origins = [nc for c in origin_coords if (nc := normalize_coords(str(c or "")))]
    origin_set = set(clean_origins)
    origin_parts = tuple(extract_coords_parts(nc) for nc in clean_origins)
    raid_sqrt = _fleet_sqrt_speed(raid_ships, researches, specs=specs)
    raid_inact_sqrt = raid_sqrt * math.sqrt(fleeter_inactive_speed_multiplier(specs))
    s11_sqrt = _fleet_sqrt_speed({"s11": 1}, researches, specs=specs)
    s10_sqrt = _fleet_sqrt_speed({"s10": 1}, researches, specs=specs)
    max_out = max(60.0, float(max_outbound_seconds))

    for raw in rows:
        if (
            not isinstance(raw, Mapping)
            or not (nc := normalize_coords(str(raw.get("coords") or raw.get("target_coords") or "")))
            or nc in seen_coords
        ):
            continue
        t_parts = extract_coords_parts(nc)
        has_debris = bool(raw.get("has_debris", False))
        is_own = bool(raw.get("is_own_planet", False)) or (nc in origin_set)
        is_spacia = bool(raw.get("is_spacia", False))
        color = str(raw.get("status_color") or "").strip().lower()
        is_inactive = bool(raw.get("is_inactive", False)) or color == "yellow"
        is_free = color == "free" or (
            not str(raw.get("owner") or "").strip()
            and (raw.get("uninhabited_fields") is not None or raw.get("colonize_max_fields") is not None)
        )
        if _append_own_or_free_target_row(
            ranked_rows,
            seen_coords,
            raw,
            nc,
            is_own=is_own,
            is_free=is_free,
            has_debris=has_debris,
            include_debris=include_debris,
            include_free_colonies=include_free_colonies,
            origin_parts=origin_parts,
            t_parts=t_parts,
            s11_sqrt=s11_sqrt,
            s10_sqrt=s10_sqrt,
        ):
            continue

        eligible_raid = (
            is_spacia or color == "yellow" or (allow_pvp_in_az and color == "light_red") or (not color and is_inactive)
        )
        spied = is_target_spied(raw)
        if not eligible_raid:
            _append_ineligible_target_row(
                ranked_rows,
                seen_coords,
                raw,
                nc,
                has_debris=has_debris,
                spied=spied,
                include_debris=include_debris,
                origin_parts=origin_parts,
                t_parts=t_parts,
                s11_sqrt=s11_sqrt,
                raid_sqrt=raid_sqrt,
                spacia_prior=spacia_prior,
                yellow_prior=yellow_prior,
                plunder_pct=plunder_pct,
            )
            continue

        pair_sqrt = raid_inact_sqrt if (is_inactive and not is_spacia) else raid_sqrt
        out_s, rt_s = _min_flight_from_parts(origin_parts, t_parts, pair_sqrt)
        if origin_coords and out_s > max_out + 1e-6 and not (include_debris and has_debris):
            continue
        seen_coords.add(nc)
        exp_loot = expected_target_loot(
            raw, spacia_prior_loot=spacia_prior, yellow_prior_loot=yellow_prior, plunder_percent=plunder_pct
        )
        exp_rph = estimate_resource_per_hour(exp_loot, rt_s)
        item = {**raw, "expected_loot_per_hour": round(exp_rph, 2), "expected_rt_seconds": rt_s}
        bucket = 0 if not (include_debris and has_debris and exp_loot <= 0) else 1
        ranked_rows.append(((bucket, -exp_rph, rt_s, nc), item))

    ranked_rows.sort(key=lambda pair: pair[0])
    return tuple(item for _, item in ranked_rows)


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
