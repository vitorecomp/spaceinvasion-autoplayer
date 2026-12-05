"""Stage-0 home-galaxy yellow-inactive targeted refresh planner for 3-mode galaxy scanning."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import re
import time
from typing import Any

from backend.combat._scanner_sectors import format_age_short
from backend.combat._scanner_walk import order_sectors_for_smooth_walk
from backend.core.catalog import safe_finite_float
from backend.core.coercion import coerce_int
from backend.core.model import GameState, PlanetState, normalize_planet_type

_GAL_SYS_RE = re.compile(r"(\d{1,2})\s*:\s*(\d{1,3})", re.ASCII)


def is_sweep_raid_planet(planet: PlanetState) -> bool:
    """Return True when `planet` is flagged as a `[RK]` / `raid` colony."""
    return normalize_planet_type(planet) == "raid" or "[rk]" in str(planet.name or "").lower()


def collect_sweep_coords(state: GameState | None, *, include_raid: bool = False) -> list[str]:
    """Return ordered planet coords starting with active planet (excluding raid colonies unless `include_raid`)."""
    if state is None:
        return []
    ap = state.active_planet()
    ordered = ([ap] if ap is not None else []) + [p for p in state.planets if ap is None or p.planet_id != ap.planet_id]
    out: list[str] = []
    for planet in ordered:
        ptype = normalize_planet_type(planet)
        if ptype == "asteroid" or (not include_raid and is_sweep_raid_planet(planet)):
            continue
        coords = str(planet.coords or "").strip()
        if coords and coords not in out:
            out.append(coords)
    return out


def collect_sweep_galaxies(state: GameState | None, *, max_galaxies: int = 14, include_raid: bool = False) -> list[int]:
    """Return ordered galaxy numbers hosting owned planets (excluding raid colonies unless `include_raid`)."""
    max_g = max(1, min(14, coerce_int(max_galaxies, 14)))
    gals: list[int] = []
    if state is not None:
        for planet in state.planets:
            ptype = normalize_planet_type(planet)
            if ptype == "asteroid" or (not include_raid and is_sweep_raid_planet(planet)):
                continue
            match = _GAL_SYS_RE.search(str(planet.coords or ""))
            if match:
                gal = max(1, min(max_g, int(match.group(1))))
                if gal not in gals:
                    gals.append(gal)
    return gals or [1]


def _collect_scanned_ts_map_stage0(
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
    sc_ts_map = _collect_scanned_ts_map_stage0(scanned_systems)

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
