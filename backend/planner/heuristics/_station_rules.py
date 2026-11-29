"""One-way `STATION` recycler ownership, work-in-reach, 6h no-chain cooldown, and 48h peak-keep rules."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re

from backend.combat.cargo import extract_target_debris_resources
from backend.combat.flight import (
    estimate_fleet_flight_seconds,
    normalize_coords,
)
from backend.combat.fuel import compute_planet_escape_fuel_floor
from backend.combat.harvest_floor import MAX_RECYCLE_OUTBOUND_SECONDS
from backend.core.colony_escape_reserve import reserved_s3_for_planet
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text
from backend.core.hub_drain import colony_has_ready_harvest_debris
from backend.core.model import GameState, PlanetState, PlannedAction, is_in_flight_fleet_job
from backend.core.page_cost import (
    extract_recycle_page_cost_params,
    resolve_recycle_view_price_gate,
    should_reject_recycle_by_page_cost,
    should_reject_recycle_by_view_price,
)
from backend.core.transport_hulls import transport_hulls_available
from backend.planner._starbase_counts import program_unlock_active, select_hub_planet
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._hub_lender_pool import hub_loan_locked_resources, resolve_now_ts
from backend.planner.heuristics._raid_cargo import _planet_next_build_reserve
from backend.planner.heuristics._rubble_fleet_avail import (
    effective_recycler_reserve,
    ready_rubble_rph_by_pid,
)
from backend.planner.heuristics._station_combat import owned_combat_total, planet_has_combat_garrison
from backend.planner.heuristics._transport_helpers import _collect_p01_reserved_by_planet

STATION_COOLDOWN_SECONDS: float = 21_600.0
STATION_TARGET_S11_CAP: int = 4
_RECYCLER_JOB_RE = re.compile(r"\b(\d{1,9})\s*(?:x\s*s11|Recyclers?(?:\(s\))?)\b", re.IGNORECASE | re.ASCII)
_TRANSPORT_HULL_JOB_RE = re.compile(
    r"\b(\d{1,9})\s*(?:Small\s+transport|Large\s+transport|Transmitter|Recyclers?(?:\(s\))?|x\s*s(?:1|2|3|11))\b",
    re.IGNORECASE | re.ASCII,
)
STATION_COMBAT_KEYS_NO_STARBASE: tuple[str, ...] = ("s4", "s1", "s2", "s5", "s6", "s7", "s13", "s14", "s15")
STATION_COMBAT_KEYS: tuple[str, ...] = (*STATION_COMBAT_KEYS_NO_STARBASE, "s16")


def station_combat_keys(cfg: StrategyConfig | None = None) -> tuple[str, ...]:
    """Return combat hull keys eligible for one-way ``STATION`` deployments."""
    combat_on = cfg is not None and bool(getattr(cfg, "station_combat_hulls_enabled", False))
    s16_on = cfg is not None and bool(getattr(cfg, "starbases_fly_missions", False))
    if combat_on:
        return STATION_COMBAT_KEYS if s16_on else STATION_COMBAT_KEYS_NO_STARBASE
    return ("s16",) if s16_on else ()


def planet_rec_count(planet: PlanetState) -> int:
    """Return docked ``s11`` Recycler count on ``planet``."""
    return max(0, _safe_strategy_int((planet.ships or {}).get("s11", 0), 0))


def planet_combat_total(planet: PlanetState, combat_keys: Sequence[str] = STATION_COMBAT_KEYS_NO_STARBASE) -> int:
    """Return total docked combat ship count across ``combat_keys`` on ``planet``."""
    return sum(max(0, _safe_strategy_int((planet.ships or {}).get(k, 0), 0)) for k in combat_keys)


def build_station_pools(
    state: GameState,
    donors: Sequence[PlanetState],
    combat_keys: Sequence[str] = STATION_COMBAT_KEYS_NO_STARBASE,
    *,
    ready_rubble_rph: Mapping[int, float] | None = None,
    spread_keep_by_pid: Mapping[int, int] | None = None,
) -> tuple[dict[int, dict[str, int]], dict[int, dict[str, int]]]:
    """Build mutable donor ship pools and per-colony minimum retained hull counts."""
    rub_map = ready_rubble_rph or {}
    spread_map = spread_keep_by_pid or {}
    hub = select_hub_planet(state)
    hub_pid = int(hub.planet_id) if hub is not None else None
    donor_pool = {
        d.planet_id: {k: max(0, _safe_strategy_int((d.ships or {}).get(k, 0), 0)) for k in ("s11", *combat_keys)}
        for d in donors
    }

    def _keep_s11(d: PlanetState) -> int:
        if d.planet_id != hub_pid and (
            rub_map.get(d.planet_id, 0.0) > 0.0 or colony_has_ready_harvest_debris(state, d)
        ):
            return planet_rec_count(d)
        if d.planet_id in spread_map:
            return max(0, int(spread_map[d.planet_id]))
        return donor_keep_min_s11(state, d)

    donor_keep_min = {
        d.planet_id: {
            "s11": _keep_s11(d),
            **{
                k: max(
                    (2 if k in ("s1", "s2") else 3), (max(0, _safe_strategy_int((d.ships or {}).get(k, 0), 0)) + 1) // 2
                )
                for k in combat_keys
            },
        }
        for d in donors
    }
    return donor_pool, donor_keep_min


def _job_s11_count(name: str, detail: str) -> int:
    total = 0
    for m in _RECYCLER_JOB_RE.finditer(f"{name} {detail}"):
        total += max(0, _safe_strategy_int(m.group(1), 0))
    return total


def _is_station_job(name: str, detail: str) -> bool:
    comb = f"{name} {detail}".lower()
    return "station" in comb or "one-way" in comb


def _job_dest_coords(name: str) -> str:
    dest_part = name.split("→", 1)[1] if "→" in name else (name.split("->", 1)[1] if "->" in name else name)
    return normalize_coords(extract_coords_from_text(dest_part) or extract_coords_from_text(name))


def round_trip_inflight_s11(state: GameState, planet: PlanetState) -> int:
    """Return `s11` currently in flight on round-trip missions belonging to `planet`."""
    norm_p = normalize_coords(_safe_strategy_str(planet.coords))
    if not norm_p:
        return 0
    active = state.active_planet()
    active_c = normalize_coords(_safe_strategy_str(active.coords)) if active is not None else ""
    total = 0
    for job in state.active_queues or ():
        if not is_in_flight_fleet_job(job):
            continue
        q_name = _safe_strategy_str(getattr(job, "name", ""))
        q_det = _safe_strategy_str(getattr(job, "detail", ""))
        if _is_station_job(q_name, q_det):
            continue
        orig_c = normalize_coords(_safe_strategy_str(getattr(job, "origin_coords", ""))) or active_c
        if orig_c == norm_p:
            total += _job_s11_count(q_name, q_det)
    return total


def inbound_station_s11(state: GameState, planet: PlanetState) -> int:
    """Return `s11` currently in flight on one-way `STATION` trips heading to `planet`."""
    norm_p = normalize_coords(_safe_strategy_str(planet.coords))
    if not norm_p:
        return 0
    total = 0
    for job in state.active_queues or ():
        if not is_in_flight_fleet_job(job):
            continue
        q_name = _safe_strategy_str(getattr(job, "name", ""))
        q_det = _safe_strategy_str(getattr(job, "detail", ""))
        if not _is_station_job(q_name, q_det) or "return" in q_det.lower() or "↩" in q_name:
            continue
        if _job_dest_coords(q_name) == norm_p:
            total += _job_s11_count(q_name, q_det)
    return total


def owned_recyclers(state: GameState, planet: PlanetState) -> int:
    """Return `docked + round-trip returning-to-planet + inbound stationing` `s11` count for `planet`."""
    docked = max(0, _safe_strategy_int((planet.ships or {}).get("s11", 0), 0))
    return docked + round_trip_inflight_s11(state, planet) + inbound_station_s11(state, planet)


def station_received_within(
    state: GameState,
    planet: PlanetState,
    *,
    window_s: float = STATION_COOLDOWN_SECONDS,
    now_ts: float | None = None,
) -> bool:
    """Return True when `planet` received an `s11` `STATION` deployment within `window_s` seconds."""
    rs = getattr(state, "raid_stats", None)
    raw_cd = rs.get("station_s11_received_6h") if isinstance(rs, Mapping) else None
    if not isinstance(raw_cd, Mapping):
        return False
    ref_now = resolve_now_ts(state, now_ts)
    norm_p = normalize_coords(_safe_strategy_str(planet.coords))
    for key in (str(int(planet.planet_id)), norm_p):
        if not key or key not in raw_cd:
            continue
        landed_ts = _safe_strategy_float(raw_cd.get(key), 0.0)
        if landed_ts > 0.0 and (ref_now - landed_ts) < max(0.0, float(window_s)):
            return True
    return False


def station_received_within_6h(
    state: GameState,
    planet: PlanetState,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True when `planet` received an `s11` `STATION` deployment within the last 6 hours."""
    return station_received_within(state, planet, window_s=STATION_COOLDOWN_SECONDS, now_ts=now_ts)


def donor_keep_min_s11(state: GameState, donor: PlanetState) -> int:
    """Return minimum docked `s11` `donor` keeps, respecting 48h peak concurrent `s11` in flight."""
    docked = max(0, _safe_strategy_int((donor.ships or {}).get("s11", 0), 0))
    base_keep = max(2, docked // 3) if docked >= 4 else docked
    rs = getattr(state, "raid_stats", None)
    raw_peaks = rs.get("station_s11_peak_48h") if isinstance(rs, Mapping) else None
    if not isinstance(raw_peaks, Mapping):
        return base_keep
    norm_c = normalize_coords(_safe_strategy_str(donor.coords))
    peak_48h = 0
    for key in (str(int(donor.planet_id)), norm_c):
        if key and key in raw_peaks:
            peak_48h = max(peak_48h, max(0, _safe_strategy_int(raw_peaks.get(key), 0)))
    if peak_48h <= 0:
        return base_keep
    keep_for_peak = max(0, peak_48h - round_trip_inflight_s11(state, donor))
    return min(docked, max(base_keep, keep_for_peak))


def has_debris_in_reach(state: GameState, planet: PlanetState, cfg: StrategyConfig) -> bool:
    """Return True when at least one unharvested debris target is within `s11` reach of `planet`."""
    norm_p = normalize_coords(_safe_strategy_str(planet.coords))
    if not norm_p:
        return False
    in_flight_rec: set[str] = set()
    for job in state.active_queues or ():
        if not is_in_flight_fleet_job(job):
            continue
        q_name = _safe_strategy_str(getattr(job, "name", ""))
        q_det = _safe_strategy_str(getattr(job, "detail", ""))
        if "recycle" in f"{q_name} {q_det}".lower():
            dc = _job_dest_coords(q_name)
            if dc:
                in_flight_rec.add(dc)
    _en, _price, _est, threshold_res = extract_recycle_page_cost_params(state, cfg)
    vp_en, vp_price, vp_quiet = resolve_recycle_view_price_gate(state, cfg, now_ts=resolve_now_ts(state, None))
    orig_gal = norm_p.split(":", 1)[0].lstrip("0")
    candidates: dict[str, int] = {}
    for raw in state.raid_targets or ():
        if not isinstance(raw, Mapping):
            continue
        known = extract_target_debris_resources(raw)
        if not (bool(raw.get("has_debris", False)) or known > 0):
            continue
        tc = normalize_coords(str(raw.get("coords") or raw.get("target_coords") or ""))
        if tc and tc not in in_flight_rec:
            candidates[tc] = max(candidates.get(tc, 0), known)
    rs = getattr(state, "raid_stats", None)
    raw_meta = rs.get("galaxy_debris_amounts") if isinstance(rs, Mapping) else None
    if isinstance(raw_meta, Mapping):
        for raw_c, raw_val in raw_meta.items():
            tc = normalize_coords(str(raw_c or ""))
            if not tc or tc in in_flight_rec:
                continue
            known = (
                sum(
                    max(0, _safe_strategy_int(raw_val.get(k, 0), 0))
                    for k in ("debris_pig_iron", "debris_metal", "debris_kryptonite", "debris_spice")
                )
                if isinstance(raw_val, Mapping)
                else max(0, _safe_strategy_int(raw_val, 0))
            )
            if known > 0:
                candidates[tc] = max(candidates.get(tc, 0), known)
    for tc, known in candidates.items():
        if (
            known > 0
            and should_reject_recycle_by_page_cost(known_debris=known, exp_rubble=known, threshold_res=threshold_res)
        ) or should_reject_recycle_by_view_price(
            known_debris=known,
            exp_rubble=known if known > 0 else None,
            view_price_res=vp_price,
            is_quiet_bucket=vp_quiet,
            enabled=vp_en,
        ):
            continue
        flight_s = estimate_fleet_flight_seconds(norm_p, tc, {"s11": 1}, researches=state.researches, round_trip=False)
        if 0.0 < flight_s <= MAX_RECYCLE_OUTBOUND_SECONDS and (
            tc.split(":", 1)[0].lstrip("0") == orig_gal or (2.0 * flight_s) <= 12.0 * 3600.0 + 1e-6
        ):
            return True
    return False


def _has_returning_transport_hull(state: GameState, planet: PlanetState) -> bool:
    norm_p = normalize_coords(_safe_strategy_str(planet.coords))
    if not norm_p:
        return False
    active = state.active_planet()
    active_c = normalize_coords(_safe_strategy_str(active.coords)) if active is not None else ""
    for job in state.active_queues or ():
        if not is_in_flight_fleet_job(job):
            continue
        q_name = _safe_strategy_str(getattr(job, "name", ""))
        q_det = _safe_strategy_str(getattr(job, "detail", ""))
        if _is_station_job(q_name, q_det):
            continue
        orig_c = normalize_coords(_safe_strategy_str(getattr(job, "origin_coords", ""))) or active_c
        if orig_c == norm_p and _TRANSPORT_HULL_JOB_RE.search(f"{q_name} {q_det}"):
            return True
    return False


def has_stock_to_ship_without_hull(
    state: GameState,
    planet: PlanetState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
) -> bool:
    """Return True when `planet` has zero unreserved transport hulls (docked or returning) and shippable stock."""
    ready_rph = ready_rubble_rph_by_pid(state, cfg)
    eff_rec_resv = effective_recycler_reserve(state, cfg, planet.planet_id, ready_rph_by_pid=ready_rph)
    if transport_hulls_available(
        planet.ships,
        reserved_s3=reserved_s3_for_planet(state, cfg, planet.planet_id),
        recycler_reserve=eff_rec_resv,
        disallow_recycler=ready_rph.get(planet.planet_id, 0.0) > 0.0,
    ) or _has_returning_transport_hull(state, planet):
        return False
    p01 = _collect_p01_reserved_by_planet(existing_plan).get(planet.planet_id, [0, 0, 0, 0])
    build_resv = _planet_next_build_reserve(planet, existing_plan, None)
    fuel_resv = compute_planet_escape_fuel_floor(state, planet, cfg).floor_spice
    spice_floor = max(0, _safe_strategy_int(getattr(cfg, "hub_convoy_spice_floor", 100_000), 100_000))
    hub = select_hub_planet(state)
    hub_id = int(hub.planet_id) if hub is not None else 0
    locks = hub_loan_locked_resources(state, planet, hub_id=hub_id) if hub_id > 0 else build_resv.__class__()

    avail_p = max(0, _safe_strategy_int(planet.resources.pig_iron, 0) - p01[0] - build_resv.pig_iron)
    avail_m = max(0, _safe_strategy_int(planet.resources.metal, 0) - p01[1] - build_resv.metal - locks.metal)
    avail_k = max(
        0, _safe_strategy_int(planet.resources.kryptonite, 0) - p01[2] - build_resv.kryptonite - locks.kryptonite
    )
    avail_s_raw = max(0, _safe_strategy_int(planet.resources.spice, 0) - p01[3] - build_resv.spice - locks.spice)

    if (
        bool(getattr(cfg, "hub_convoy_enabled", True))
        and program_unlock_active(state, cfg)
        and planet.planet_id != hub_id
    ):
        min_load = max(1, _safe_strategy_int(getattr(cfg, "hub_convoy_min_load", 400_000), 400_000))
        convoy_surp = avail_m + avail_k + max(0, avail_s_raw - spice_floor)
        if convoy_surp >= min_load:
            return True

    spare = (avail_p, avail_m, avail_k, max(0, avail_s_raw - fuel_resv))
    for act in existing_plan:
        if act.planet_id == planet.planet_id or act.priority != "P1":
            continue
        if act.kind not in ("BUILD", "WAIT_RESOURCES") or act.executable_now or act.missing.is_zero():
            continue
        need = (act.missing.pig_iron, act.missing.metal, act.missing.kryptonite, act.missing.spice)
        if any(s > 0 and n > 0 for s, n in zip(spare, need, strict=True)):
            return True
    return False


def has_recycler_work(
    state: GameState,
    planet: PlanetState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
) -> bool:
    """Return True when `planet` has a ready `RECYCLE` plan row, debris in reach, or shippable stock without hulls."""
    if any(a.kind == "RECYCLE" and a.planet_id == planet.planet_id for a in existing_plan):
        return True
    return has_debris_in_reach(state, planet, cfg) or has_stock_to_ship_without_hull(
        state, planet, cfg, existing_plan=existing_plan
    )


__all__ = [
    "STATION_COMBAT_KEYS",
    "STATION_COMBAT_KEYS_NO_STARBASE",
    "STATION_COOLDOWN_SECONDS",
    "STATION_TARGET_S11_CAP",
    "build_station_pools",
    "donor_keep_min_s11",
    "has_debris_in_reach",
    "has_recycler_work",
    "has_stock_to_ship_without_hull",
    "inbound_station_s11",
    "owned_combat_total",
    "owned_recyclers",
    "planet_combat_total",
    "planet_has_combat_garrison",
    "planet_rec_count",
    "round_trip_inflight_s11",
    "station_combat_keys",
    "station_received_within",
    "station_received_within_6h",
]
