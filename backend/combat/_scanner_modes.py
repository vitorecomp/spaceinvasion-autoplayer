"""Target generators and ranking helpers for the 3-Mode Galaxy Scanner."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import re
import time
from typing import Any

from backend.combat._scanner_sectors import format_age_short
from backend.combat._scanner_walk import order_sectors_for_smooth_walk
from backend.core.catalog import safe_finite_float
from backend.core.coercion import coerce_int
from backend.core.coords import normalize_coords
from backend.core.model import GameState, PlanetState, normalize_planet_type

_GAL_SYS_RE = re.compile(r"(\d{1,2})\s*:\s*(\d{1,3})", re.ASCII)

VALID_SWEEP_MODES: tuple[str, ...] = ("home", "strategic", "universe", "inactive_stage0")


def _extract_gal_from_coords(coords: object, *, max_galaxies: int) -> int | None:
    match = _GAL_SYS_RE.search(str(coords or ""))
    if not match:
        return None
    gal = coerce_int(match.group(1), 0)
    return gal if 1 <= gal <= max_galaxies else None


def resolve_home_galaxy(
    source: GameState | Sequence[PlanetState | str] | str | None,
    *,
    max_galaxies: int = 14,
    default_galaxy: int = 1,
) -> int:
    """Resolve the Homeworld / primary cluster galaxy (`1..max_galaxies`)."""
    eff_max = max(1, min(14, coerce_int(max_galaxies, 14)))
    eff_def = max(1, min(eff_max, coerce_int(default_galaxy, 1)))
    if source is None:
        return eff_def
    if isinstance(source, str):
        return _extract_gal_from_coords(source, max_galaxies=eff_max) or eff_def

    planets: Sequence[object] = source.planets if isinstance(source, GameState) else source
    non_raid: list[PlanetState] = []
    coord_candidates: list[str] = []
    for item in planets:
        if isinstance(item, PlanetState):
            if normalize_planet_type(item) != "raid":
                non_raid.append(item)
        elif isinstance(item, str) and item.strip():
            coord_candidates.append(item.strip())

    for planet in non_raid:
        pname = str(planet.name or "").strip().lower()
        if pname in ("homeworld", "heimatplanet", "home planet"):
            gal = _extract_gal_from_coords(planet.coords, max_galaxies=eff_max)
            if gal is not None:
                return gal
    for planet in non_raid:
        gal = _extract_gal_from_coords(planet.coords, max_galaxies=eff_max)
        if gal is not None:
            return gal
    for raw_c in coord_candidates:
        gal = _extract_gal_from_coords(raw_c, max_galaxies=eff_max)
        if gal is not None:
            return gal
    return eff_def


def build_home_galaxy_sweep_targets(
    home_galaxy: int,
    *,
    start_system: int = 1,
    systems_per_galaxy: int = 400,
    max_galaxies: int = 14,
) -> list[tuple[int, int]]:
    """Build a full 400-system sequential arrow sweep `(1..400)` of `home_galaxy`."""
    eff_max_g = max(1, min(14, coerce_int(max_galaxies, 14)))
    eff_gal = max(1, min(eff_max_g, coerce_int(home_galaxy, 1)))
    n_sys = max(1, coerce_int(systems_per_galaxy, 400))
    s0 = max(1, min(n_sys, coerce_int(start_system, 1)))
    return [(eff_gal, ((s0 - 1 + idx) % n_sys) + 1) for idx in range(n_sys)]


def serpentine_index_of(
    galaxy: int,
    system: int,
    *,
    max_galaxies: int = 14,
    systems_per_galaxy: int = 400,
) -> int:
    """Return 0-based serpentine index (`0 .. max_galaxies * systems_per_galaxy - 1`)."""
    eff_max_g = max(1, min(14, coerce_int(max_galaxies, 14)))
    n_sys = max(1, coerce_int(systems_per_galaxy, 400))
    g = max(1, min(eff_max_g, coerce_int(galaxy, 1)))
    s = max(1, min(n_sys, coerce_int(system, 1)))
    offset_in_gal = (s - 1) if (g % 2 == 1) else (n_sys - s)
    return (g - 1) * n_sys + offset_in_gal


def serpentine_coord_at(
    index: int,
    *,
    max_galaxies: int = 14,
    systems_per_galaxy: int = 400,
) -> tuple[int, int]:
    """Return `(galaxy, system)` at 0-based serpentine `index`."""
    eff_max_g = max(1, min(14, coerce_int(max_galaxies, 14)))
    n_sys = max(1, coerce_int(systems_per_galaxy, 400))
    total = eff_max_g * n_sys
    clamped = coerce_int(index, 0) % total
    gal_zero, offset = divmod(clamped, n_sys)
    gal = gal_zero + 1
    sys_num = (offset + 1) if (gal % 2 == 1) else (n_sys - offset)
    return gal, sys_num


def build_universe_serpentine_targets(
    *,
    start_galaxy: int = 1,
    start_system: int = 1,
    max_pages: int | None = None,
    max_galaxies: int = 14,
    systems_per_galaxy: int = 400,
) -> list[tuple[int, int]]:
    """Build pure single-click serpentine targets from `(start_galaxy, start_system)` to universe end."""
    eff_max_g = max(1, min(14, coerce_int(max_galaxies, 14)))
    n_sys = max(1, coerce_int(systems_per_galaxy, 400))
    total = eff_max_g * n_sys
    start_idx = serpentine_index_of(start_galaxy, start_system, max_galaxies=eff_max_g, systems_per_galaxy=n_sys)
    rem = total - start_idx
    take = rem if max_pages is None else max(1, min(rem, coerce_int(max_pages, rem)))
    return [
        serpentine_coord_at(start_idx + off, max_galaxies=eff_max_g, systems_per_galaxy=n_sys) for off in range(take)
    ]


def _collect_spacia_counts_from_raid_targets(
    raid_targets: Sequence[Mapping[str, Any]] | None,
    *,
    max_galaxies: int,
    n_sys: int,
) -> tuple[dict[str, int], dict[str, float]]:
    spacia_by_sec: dict[str, set[str]] = {}
    ts_by_sec: dict[str, float] = {}
    for row in raid_targets or ():
        if not isinstance(row, Mapping):
            continue
        raw_c = normalize_coords(str(row.get("coords") or row.get("target_coords") or ""))
        match = _GAL_SYS_RE.search(raw_c)
        if not match:
            continue
        gi, si = coerce_int(match.group(1), 0), coerce_int(match.group(2), 0)
        if not (1 <= gi <= max_galaxies and 1 <= si <= n_sys):
            continue
        skey = f"{gi:02d}:{si:03d}"
        row_ts = safe_finite_float(row.get("last_scanned_ts"), 0.0)
        if row_ts > ts_by_sec.get(skey, 0.0):
            ts_by_sec[skey] = row_ts
        is_sp = bool(row.get("is_spacia")) or str(row.get("owner") or "").strip().lower() == "spacia"
        if is_sp:
            spacia_by_sec.setdefault(skey, set()).add(raw_c)
    return {k: len(v) for k, v in spacia_by_sec.items()}, ts_by_sec


def _collect_scanned_ts_map(
    scanned_systems: Mapping[Any, Any] | Iterable[Any] | None,
) -> dict[str, float]:
    out: dict[str, float] = {}
    if isinstance(scanned_systems, Mapping):
        for raw_k, raw_v in scanned_systems.items():
            match = _GAL_SYS_RE.search(str(raw_k))
            if match:
                skey = f"{int(match.group(1)):02d}:{int(match.group(2)):03d}"
                out[skey] = max(out.get(skey, 0.0), safe_finite_float(raw_v, 0.0))
    return out


def _build_strategic_candidate(
    skey: str,
    gal: int,
    sys_num: int,
    sec_map: Mapping[str, Any] | None,
    *,
    home_galaxy: int,
    fallback_spacia: int,
    fallback_ts: float,
    min_spacia: int,
    eff_now: float,
    max_galaxy_delta: int | None = None,
) -> dict[str, Any] | None:
    if gal == home_galaxy:
        return None
    if max_galaxy_delta is not None and abs(gal - home_galaxy) > max(0, coerce_int(max_galaxy_delta, 1)):
        return None
    spacia_cnt = max(
        fallback_spacia,
        coerce_int(sec_map.get("spacia_count"), 0) if sec_map is not None else 0,
    )
    if spacia_cnt < min_spacia:
        return None
    last_ts = max(
        fallback_ts,
        safe_finite_float(sec_map.get("last_scanned_ts"), 0.0) if sec_map is not None else 0.0,
    )
    if last_ts <= 0.0:
        return None
    age_s = max(0.0, eff_now - last_ts)
    debris_cnt = max(0, coerce_int(sec_map.get("debris_count"), 0)) if sec_map is not None else 0
    inact_cnt = max(0, coerce_int(sec_map.get("inactive_count"), 0)) if sec_map is not None else 0
    occ_cnt = max(spacia_cnt, coerce_int(sec_map.get("occupied_count"), 0)) if sec_map is not None else spacia_cnt
    free_cnt = (
        max(0, coerce_int(sec_map.get("free_count"), 16 - occ_cnt)) if sec_map is not None else max(0, 16 - occ_cnt)
    )
    gal_dist = abs(gal - home_galaxy)
    score = round(spacia_cnt * (age_s / 3600.0), 2)
    return {
        "sector": skey,
        "galaxy": gal,
        "system": sys_num,
        "phase": "targeted_refresh",
        "scanned": True,
        "last_scanned_ts": round(last_ts, 3),
        "age_seconds": round(age_s, 1),
        "spacia_count": spacia_cnt,
        "inactive_count": inact_cnt,
        "target_count": max(spacia_cnt + inact_cnt, coerce_int(sec_map.get("target_count"), 0) if sec_map else 0),
        "debris_count": debris_cnt,
        "occupied_count": occ_cnt,
        "free_count": free_cnt,
        "distance": gal_dist * 400,
        "galaxy_delta": gal_dist,
        "direct_raid_count": max(0, coerce_int(sec_map.get("direct_raid_count"), 0)) if sec_map else 0,
        "owner_affinity_raid_count": max(0, coerce_int(sec_map.get("owner_affinity_raid_count"), 0)) if sec_map else 0,
        "score": score,
        "importance": float(spacia_cnt),
        "reason": f"{spacia_cnt} Spacia · age {format_age_short(age_s)} · ΔG={gal_dist}",
    }


def _collect_eligible_strategic_candidates(
    sectors_map: Mapping[str, Any],
    rt_spacia: Mapping[str, int],
    rt_ts: Mapping[str, float],
    sc_ts_map: Mapping[str, float],
    *,
    eff_home: int,
    eff_min_spacia: int,
    eff_max_g: int,
    n_sys: int,
    eff_now: float,
    max_galaxy_delta: int | None = None,
) -> list[dict[str, Any]]:
    eligible: list[dict[str, Any]] = []
    for raw_key in set(sectors_map.keys()) | set(rt_spacia.keys()):
        match = _GAL_SYS_RE.search(str(raw_key))
        if not match:
            continue
        gal, sys_num = coerce_int(match.group(1), 0), coerce_int(match.group(2), 0)
        if not (1 <= gal <= eff_max_g and 1 <= sys_num <= n_sys):
            continue
        skey = f"{gal:02d}:{sys_num:03d}"
        sec_raw = sectors_map.get(skey) or sectors_map.get(str(raw_key))
        cand = _build_strategic_candidate(
            skey,
            gal,
            sys_num,
            sec_raw if isinstance(sec_raw, Mapping) else None,
            home_galaxy=eff_home,
            fallback_spacia=rt_spacia.get(skey, 0),
            fallback_ts=max(rt_ts.get(skey, 0.0), sc_ts_map.get(skey, 0.0)),
            min_spacia=eff_min_spacia,
            eff_now=eff_now,
            max_galaxy_delta=max_galaxy_delta,
        )
        if cand is not None:
            eligible.append(cand)
    eligible.sort(
        key=lambda it: (
            -float(it["score"]),
            int(it["galaxy_delta"]),
            -int(it["spacia_count"]),
            -int(it["debris_count"]),
            -int(it["inactive_count"]),
            int(it["galaxy"]),
            int(it["system"]),
        )
    )
    return eligible


def select_strategic_spacia_sectors(
    *,
    home_galaxy: int,
    sector_intel: Mapping[str, Any] | None = None,
    scanned_systems: Mapping[Any, Any] | Iterable[Any] | None = None,
    raid_targets: Sequence[Mapping[str, Any]] | None = None,
    budget: int = 50,
    min_interval_seconds: float = 3600.0,
    min_spacia: int = 2,
    max_galaxy_delta: int | None = None,
    current_cursor: tuple[int, int] | None = None,
    smooth_walk: bool = True,
    max_galaxies: int = 14,
    systems_per_galaxy: int = 400,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Select out-of-home-galaxy Spacia-rich sectors due for refresh (`spacia_count × staleness`)."""
    eff_max_g = max(1, min(14, coerce_int(max_galaxies, 14)))
    n_sys = max(1, coerce_int(systems_per_galaxy, 400))
    eff_home = max(1, min(eff_max_g, coerce_int(home_galaxy, 1)))
    eff_budget = max(0, min(400, coerce_int(budget, 50)))
    eff_min_spacia = max(1, min(16, coerce_int(min_spacia, 2)))
    eff_min_iv = max(0.0, safe_finite_float(min_interval_seconds, 3600.0))
    eff_delta = None if max_galaxy_delta is None else max(0, coerce_int(max_galaxy_delta, 1))
    eff_now = safe_finite_float(now_ts, 0.0) or time.time()

    raw_sectors = sector_intel.get("sectors") if isinstance(sector_intel, Mapping) else None
    sectors_map: Mapping[str, Any] = raw_sectors if isinstance(raw_sectors, Mapping) else {}
    rt_spacia, rt_ts = _collect_spacia_counts_from_raid_targets(raid_targets, max_galaxies=eff_max_g, n_sys=n_sys)
    eligible = _collect_eligible_strategic_candidates(
        sectors_map,
        rt_spacia,
        rt_ts,
        _collect_scanned_ts_map(scanned_systems),
        eff_home=eff_home,
        eff_min_spacia=eff_min_spacia,
        eff_max_g=eff_max_g,
        n_sys=n_sys,
        eff_now=eff_now,
        max_galaxy_delta=eff_delta,
    )
    due = [it for it in eligible if float(it["age_seconds"]) >= eff_min_iv]
    picked = due[:eff_budget] if eff_budget > 0 else []
    if smooth_walk and len(picked) > 1:
        anchor_g = current_cursor[0] if (current_cursor and 1 <= current_cursor[0] <= eff_max_g) else eff_home
        picked_sorted = sorted(picked, key=lambda it: (abs(int(it["galaxy"]) - anchor_g), int(it["galaxy"])))
        selected = order_sectors_for_smooth_walk(picked_sorted, current_cursor=current_cursor, systems_per_galaxy=n_sys)
    else:
        selected = list(picked)
    sample_keys = (
        "sector",
        "galaxy",
        "system",
        "phase",
        "score",
        "distance",
        "direct_raid_count",
        "owner_affinity_raid_count",
        "reason",
    )
    fallback_galaxies = [
        g for g in range(1, eff_max_g + 1) if g != eff_home and (eff_delta is None or abs(g - eff_home) <= eff_delta)
    ]
    return {
        "phase": "targeted_refresh",
        "scan_phase": "strategic_spacia",
        "home_galaxy": eff_home,
        "galaxies": list(dict.fromkeys(int(it["galaxy"]) for it in selected)) or fallback_galaxies,
        "eligible_count": len(eligible),
        "due_count": len(due),
        "exploratory_count": 0,
        "refresh_count": len(selected),
        "selected_sectors": selected,
        "eligible_sectors": eligible,
        "sample_targets": [{k: it[k] for k in sample_keys} for it in picked[:5]],
    }


def _collect_stage0_systems_from_raid_targets(
    raid_targets: Sequence[Mapping[str, Any]] | None,
    *,
    home_galaxy: int,
    n_sys: int,
) -> list[dict[str, Any]]:
    by_sys: dict[int, dict[str, Any]] = {}
    for row in raid_targets or ():
        if not isinstance(row, Mapping):
            continue
        if bool(row.get("is_spacia")) or bool(row.get("is_own_planet")):
            continue
        col = str(row.get("status_color") or "").strip().lower()
        is_inact = bool(row.get("is_inactive")) or col == "yellow"
        if not is_inact or (col and col != "yellow"):
            continue
        raw_c = str(row.get("coords") or row.get("target_coords") or "")
        match = _GAL_SYS_RE.search(raw_c)
        if not match:
            continue
        gal, sys_num = coerce_int(match.group(1), 0), coerce_int(match.group(2), 0)
        if gal != home_galaxy or not (1 <= sys_num <= n_sys):
            continue
        ts_v = safe_finite_float(row.get("last_scanned_ts"), 0.0)
        bucket = by_sys.get(sys_num)
        if bucket is None:
            by_sys[sys_num] = {
                "galaxy": home_galaxy,
                "system": sys_num,
                "sector": f"{home_galaxy:02d}:{sys_num:03d}",
                "last_scanned_ts": ts_v,
                "inactive_count": 1,
            }
        else:
            bucket["last_scanned_ts"] = max(float(bucket["last_scanned_ts"]), ts_v)
            bucket["inactive_count"] = int(bucket["inactive_count"]) + 1
    return [by_sys[s] for s in sorted(by_sys)]


def select_stage0_inactive_refresh_sectors(
    *,
    home_galaxy: int,
    stage0_systems: Sequence[Mapping[str, Any]] | None = None,
    scanned_systems: Mapping[Any, Any] | Iterable[Any] | None = None,
    raid_targets: Sequence[Mapping[str, Any]] | None = None,
    budget: int = 42,
    min_interval_seconds: float = 12.0 * 3600.0,
    current_cursor: tuple[int, int] | None = None,
    smooth_walk: bool = True,
    max_galaxies: int = 14,
    systems_per_galaxy: int = 400,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Select ONLY known home-galaxy yellow inactive systems due for targeted Stage-0 refresh (no blind sweeps)."""
    eff_max_g = max(1, min(14, coerce_int(max_galaxies, 14)))
    n_sys = max(1, coerce_int(systems_per_galaxy, 400))
    eff_home = max(1, min(eff_max_g, coerce_int(home_galaxy, 1)))
    eff_budget = max(0, min(400, coerce_int(budget, 42)))
    eff_min_iv = max(60.0, safe_finite_float(min_interval_seconds, 12.0 * 3600.0))
    eff_now = safe_finite_float(now_ts, 0.0) or time.time()
    sc_ts_map = _collect_scanned_ts_map(scanned_systems)

    raw_list: Sequence[Mapping[str, Any]] = (
        stage0_systems
        if stage0_systems is not None
        else _collect_stage0_systems_from_raid_targets(raid_targets, home_galaxy=eff_home, n_sys=n_sys)
    )
    by_sys: dict[int, dict[str, Any]] = {}
    for row in raw_list:
        if not isinstance(row, Mapping):
            continue
        gal = coerce_int(row.get("galaxy"), eff_home)
        sys_num = coerce_int(row.get("system"), 0)
        if gal != eff_home or not (1 <= sys_num <= n_sys):
            continue
        skey = f"{eff_home:02d}:{sys_num:03d}"
        last_ts = max(safe_finite_float(row.get("last_scanned_ts"), 0.0), sc_ts_map.get(skey, 0.0))
        age_s = max(0.0, eff_now - last_ts) if last_ts > 0.0 else eff_min_iv * 2.0
        cnt = max(1, coerce_int(row.get("inactive_count"), 1))
        prev = by_sys.get(sys_num)
        if prev is not None:
            cnt = max(cnt, int(prev["inactive_count"]))
            age_s = max(age_s, float(prev["age_seconds"]))
        by_sys[sys_num] = {
            "sector": skey,
            "galaxy": eff_home,
            "system": sys_num,
            "phase": "targeted_refresh",
            "inactive_count": cnt,
            "age_seconds": round(age_s, 1),
            "score": round(float(cnt) * (age_s / 3600.0), 2),
            "distance": 0,
            "direct_raid_count": cnt,
            "owner_affinity_raid_count": 0,
            "reason": f"Stage-0 G{eff_home} inactive x{cnt}, age {format_age_short(age_s)}",
        }
    eligible = sorted(
        by_sys.values(),
        key=lambda it: (-int(it["inactive_count"]), -float(it["age_seconds"]), int(it["system"])),
    )
    due = [it for it in eligible if float(it["age_seconds"]) >= eff_min_iv]
    picked = due[:eff_budget] if eff_budget > 0 else []
    if smooth_walk and len(picked) > 1:
        selected = order_sectors_for_smooth_walk(picked, current_cursor=current_cursor, systems_per_galaxy=n_sys)
    else:
        selected = list(picked)
    sample_keys = (
        "sector",
        "galaxy",
        "system",
        "phase",
        "score",
        "distance",
        "direct_raid_count",
        "owner_affinity_raid_count",
        "reason",
    )
    return {
        "phase": "targeted_refresh",
        "scan_phase": "inactive_stage0",
        "home_galaxy": eff_home,
        "galaxies": [eff_home] if selected else [],
        "eligible_count": len(eligible),
        "due_count": len(due),
        "exploratory_count": 0,
        "refresh_count": len(selected),
        "selected_sectors": selected,
        "eligible_sectors": eligible,
        "sample_targets": [{k: it[k] for k in sample_keys} for it in picked[:5]],
    }
