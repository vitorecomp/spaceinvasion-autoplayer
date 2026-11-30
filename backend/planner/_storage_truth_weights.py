"""Landing-cargo accounting and structural Starbase weights for `backend.planner.storage_truth`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import re

from backend.core import catalog
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.economy_focus import effective_payback_window_days
from backend.core.model import (
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
    classify_queue_mission,
    is_in_flight_fleet_job,
    normalize_planet_type,
)
from backend.core.starbase_hub_truth import compute_hub_truth_weights, hub_truth_weights_from_raid_stats
from backend.core.starbase_value import STARBASE_RECIPE_COST, STARBASE_RESOURCE_KEYS
from backend.planner._starbase_counts import select_hub_planet
from backend.planner._starbase_value_state import (
    _hub_in_flight_escape_spice,
    compute_state_starbase_value,
    hub_convoy_starbase_policy,
)

STORAGE_TRUTH_REASON_PREFIX: str = "Storage truth:"
STORAGE_FRESH_CAP_FLOOR_HOURS_PER_DAY: float = 2.0
STORAGE_IMMINENT_CAP_HOURS: float = 4.0
STORAGE_SHORT_SUPPLY_SB_UNITS: float = 20.0
STORAGE_SHORT_SUPPLY_WEIGHT_FLOOR: float = 0.05
STORAGE_HUB_SPICE_SURPLUS_SB_UNITS: float = 20.0
STORAGE_HUB_SPICE_SURPLUS_WEIGHT_CAP: float = 1e-6
STORAGE_DEFAULT_PAYBACK_DAYS: float = 14.0
STORAGE_TRAILING_HORIZON_HOURS: float = 72.0

RESOURCE_KEYS: tuple[str, str, str, str] = ("pig_iron", "metal", "kryptonite", "spice")
WAREHOUSE_BY_RESOURCE: dict[str, tuple[int, str]] = {
    "pig_iron": (11, "Pig iron warehouse"),
    "metal": (12, "Metal warehouse"),
    "kryptonite": (13, "Kryptonite warehouse"),
    "spice": (14, "Spice warehouse"),
}
RATE_KEY_BY_RESOURCE: dict[str, str] = {
    "pig_iron": "pig_iron_per_hr",
    "metal": "metal_per_hr",
    "kryptonite": "kryptonite_per_hr",
    "spice": "spice_per_hr",
}
MERCHANT_WEIGHTS_MEQ: dict[str, float] = {"pig_iron": 0.5, "metal": 1.0, "kryptonite": 1.5, "spice": 2.0}
MAX_FLOAT_DIFF: int = 10**18
_SPEND_ACTION_KINDS: frozenset[str] = frozenset({"BUILD", "WAIT_RESOURCES", "RESEARCH", "BUILD_SHIP"})
_EMBEDDED_COORDS_RE: re.Pattern[str] = re.compile(r"\b(\d{1,2}:\d{1,3}:\d{1,2})\b", re.ASCII)


def res_amount(res: object, rk: str) -> int:
    """Safely read non-negative integer resource amount from a `Resources` or mapping."""
    if res is None:
        return 0
    if isinstance(res, Mapping):
        return max(0, coerce_int(res.get(rk), 0))
    return max(0, coerce_int(getattr(res, rk, 0), 0))


def _is_job_expired(job: object, state_ts: float) -> bool:
    rem = getattr(job, "remaining_seconds", None)
    if isinstance(rem, (int, float)) and not isinstance(rem, bool) and math.isfinite(rem) and rem <= 0.0:
        return True
    fin = getattr(job, "finish_ts", None)
    if state_ts > 0.0 and isinstance(fin, (int, float)) and not isinstance(fin, bool) and math.isfinite(fin):
        return fin <= state_ts
    return False


def _normal_planet_pid_map(state: GameState) -> dict[str, int]:
    pid_by_coords: dict[str, int] = {}
    for planet in state.planets or ():
        if normalize_planet_type(planet) != "normal":
            continue
        raw_c = str(planet.coords or "").strip()
        if raw_c:
            pid_by_coords[raw_c] = int(planet.planet_id)
            pid_by_coords[normalize_coords(raw_c)] = int(planet.planet_id)
    return pid_by_coords


def _overlay_hub_in_flight_fallback(
    state: GameState,
    hub_pid: int,
    totals: dict[int, list[int]],
) -> None:
    found = hub_truth_weights_from_raid_stats(getattr(state, "raid_stats", None))
    if found is None:
        return
    raw_if = found[1].get("in_flight")
    if not isinstance(raw_if, Mapping):
        return
    if_vals = [max(0, int(round(coerce_finite_float(raw_if.get(rk), 0.0)))) for rk in RESOURCE_KEYS]
    if sum(if_vals) <= 0:
        return
    buf = totals.setdefault(hub_pid, [0, 0, 0, 0])
    for idx in range(4):
        buf[idx] = max(buf[idx], if_vals[idx])


def compute_landing_cargo_by_planet(state: GameState) -> dict[int, Resources]:
    """Return ``{planet_id: Resources}`` of friendly cargo that will unload on each normal planet.

    Includes returning own fleets (saves, escapes, raids, recycles, transports), own outbound
    `ESCAPE_FLIGHT`/standing saves (which bounce back and unload at origin), and outbound
    `TRANSPORT`/`STATION` flights headed to the planet. Another planet's outbound `ESCAPE_FLIGHT`
    targeted at this planet only turns around and is never attributed to the destination.
    """
    pid_by_coords = _normal_planet_pid_map(state)
    if not pid_by_coords:
        return {}
    state_ts = max(0.0, coerce_finite_float(getattr(state, "timestamp", 0.0), 0.0))
    hub_proto = select_hub_planet(state)
    hub_pid = int(hub_proto.planet_id) if hub_proto is not None else 0
    hub_coords = normalize_coords(str(getattr(hub_proto, "coords", "") or "")) if hub_proto is not None else ""

    totals: dict[int, list[int]] = {}
    hub_escape_q_count = 0
    hub_escape_all_have_cargo = True
    for job in state.active_queues or ():
        if not is_in_flight_fleet_job(job) or _is_job_expired(job, state_ts) or bool(getattr(job, "hostile", False)):
            continue
        q_name, q_det = str(getattr(job, "name", "") or ""), str(getattr(job, "detail", "") or "")
        q_name_l, q_det_l = q_name.lower(), q_det.lower()
        if "hostile" in q_name_l or "hostile" in q_det_l or "enemy" in q_name_l or "enemy" in q_det_l:
            continue
        mission = classify_queue_mission(job)
        orig_norm = normalize_coords(str(getattr(job, "origin_coords", "") or ""))
        raw_cargo = getattr(job, "cargo", None)
        if hub_coords and mission == "ESCAPE_FLIGHT" and orig_norm == hub_coords:
            hub_escape_q_count += 1
            if raw_cargo is None:
                hub_escape_all_have_cargo = False
        if raw_cargo is None:
            continue
        vals = [res_amount(raw_cargo, rk) for rk in RESOURCE_KEYS]
        if sum(vals) <= 0:
            continue
        is_returning = ("return" in q_det_l) or ("↩" in q_name)
        dest_pid: int | None = None
        if is_returning or mission == "ESCAPE_FLIGHT":
            dest_pid = pid_by_coords.get(orig_norm) if orig_norm else None
        elif mission in ("TRANSPORT", "STATION"):
            matches = _EMBEDDED_COORDS_RE.findall(q_name) or _EMBEDDED_COORDS_RE.findall(q_det)
            if matches:
                dest_pid = pid_by_coords.get(normalize_coords(matches[-1]))
        if dest_pid is not None:
            buf = totals.setdefault(dest_pid, [0, 0, 0, 0])
            for idx in range(4):
                buf[idx] += vals[idx]

    if hub_pid > 0 and (hub_escape_q_count == 0 or not hub_escape_all_have_cargo):
        _overlay_hub_in_flight_fallback(state, hub_pid, totals)
    return {
        pid: Resources(pig_iron=buf[0], metal=buf[1], kryptonite=buf[2], spice=buf[3])
        for pid, buf in totals.items()
        if sum(buf) > 0
    }


def _extract_trailing_hub_truth_weights(
    hub: PlanetState,
    payload: Mapping[str, object] | None,
    *,
    now_ts: float,
) -> dict[str, float]:
    out = dict.fromkeys(RESOURCE_KEYS, 0.0)
    if not isinstance(payload, Mapping):
        return out
    raw_tw = payload.get("trailing_weights")
    if isinstance(raw_tw, Mapping):
        for rk in RESOURCE_KEYS:
            out[rk] = max(out[rk], max(0.0, coerce_finite_float(raw_tw.get(rk), 0.0)))
    raw_inflow = payload.get("inflow_per_hour")
    raw_if = payload.get("in_flight")
    if isinstance(raw_inflow, Mapping):
        long_res = compute_hub_truth_weights(
            hub_stock=hub.resources,
            inflow_per_hour=raw_inflow,
            now_ts=now_ts,
            hub_reserved=None,
            hub_in_flight=raw_if if isinstance(raw_if, Mapping) else None,
            pig_build_value=max(0.0, coerce_finite_float(payload.get("pig_build_value"), 0.0)),
            pig_headroom=max(0.0, coerce_finite_float(payload.get("pig_headroom"), 0.0)),
            forward_hours=STORAGE_TRAILING_HORIZON_HOURS,
        )
        long_w = long_res.weights.as_mapping()
        for rk in RESOURCE_KEYS:
            out[rk] = max(out[rk], max(0.0, float(long_w.get(rk, 0.0))))
    return out


def compute_structural_storage_weights(
    state: GameState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    landing_cargo: Mapping[int, Resources] | None = None,
    now_ts: float | None = None,
) -> tuple[dict[str, float], bool]:
    """Return ``(structural_weights_meq, starbase_active)`` for permanent warehouse payback checks."""
    sb_val = compute_state_starbase_value(state, cfg, existing_plan=existing_plan, now_ts=now_ts)
    if not sb_val.active:
        return dict(MERCHANT_WEIGHTS_MEQ), False

    w_live = {rk: max(0.0, float(v)) for rk, v in sb_val.weights.as_mapping().items()}
    hub_proto = select_hub_planet(state)
    hub = (
        next((p for p in (state.planets or ()) if p.planet_id == int(hub_proto.planet_id)), None)
        if hub_proto is not None
        else None
    )
    found_ht = hub_truth_weights_from_raid_stats(getattr(state, "raid_stats", None))
    ht_payload = found_ht[1] if found_ht is not None else None
    eff_now = coerce_finite_float(now_ts, 0.0) or coerce_finite_float(getattr(state, "timestamp", 0.0), 0.0)
    w_trail = (
        _extract_trailing_hub_truth_weights(hub, ht_payload, now_ts=eff_now)
        if hub is not None
        else dict.fromkeys(RESOURCE_KEYS, 0.0)
    )
    w_out = {rk: max(w_live.get(rk, 0.0), w_trail.get(rk, 0.0)) for rk in RESOURCE_KEYS}

    supply_units: dict[str, float] = {}
    raw_su = ht_payload.get("supply_units") if isinstance(ht_payload, Mapping) else None
    if isinstance(raw_su, Mapping):
        for rk in STARBASE_RESOURCE_KEYS:
            supply_units[rk] = max(0.0, coerce_finite_float(raw_su.get(rk), 0.0))

    hub_spice_total = 0
    if hub is not None:
        land_hub = landing_cargo.get(hub.planet_id) if isinstance(landing_cargo, Mapping) else None
        in_flight_s = max(_hub_in_flight_escape_spice(state, hub), res_amount(land_hub, "spice"))
        hub_spice_total = max(0, coerce_int(hub.resources.spice, 0)) + in_flight_s
        for rk in STARBASE_RESOURCE_KEYS:
            if rk not in supply_units:
                add_if = in_flight_s if rk == "spice" else res_amount(land_hub, rk)
                eff_s = max(0, res_amount(hub.resources, rk)) + add_if
                supply_units[rk] = eff_s / float(STARBASE_RECIPE_COST[rk])

    for rk in ("metal", "kryptonite"):
        if supply_units.get(rk, 0.0) < STORAGE_SHORT_SUPPLY_SB_UNITS:
            w_out[rk] = max(w_out[rk], STORAGE_SHORT_SUPPLY_WEIGHT_FLOOR)
    if w_out["metal"] > 0.0 and supply_units.get("metal", 0.0) < STORAGE_SHORT_SUPPLY_SB_UNITS:
        w_out["pig_iron"] = max(w_out["pig_iron"], 0.49 * w_out["metal"])

    hub_spice_sb_units = hub_spice_total / float(STARBASE_RECIPE_COST["spice"])
    if hub_spice_sb_units > STORAGE_HUB_SPICE_SURPLUS_SB_UNITS:
        w_out["spice"] = min(w_live.get("spice", 0.0), STORAGE_HUB_SPICE_SURPLUS_WEIGHT_CAP)
    elif supply_units.get("spice", 0.0) < STORAGE_SHORT_SUPPLY_SB_UNITS:
        w_out["spice"] = max(w_out["spice"], STORAGE_SHORT_SUPPLY_WEIGHT_FLOOR)
    return w_out, True


def resolve_warn_ratio(cfg: object, override: float | None = None) -> float:
    """Resolve finite `storage_warn_ratio` clamped to `[0.1, 0.99]` with `0.85` fallback."""
    raw = override if override is not None else getattr(cfg, "storage_warn_ratio", 0.85)
    val = coerce_finite_float(raw, 0.85)
    return min(0.99, max(0.1, val)) if (0.1 <= val <= 0.99) else 0.85


def resolve_payback_days(cfg: object, *, starbase_active: bool, speedup: float) -> float:
    """Resolve effective payback threshold in days (`payback_window_days` in Starbase mode)."""
    raw = effective_payback_window_days(cfg, default=STORAGE_DEFAULT_PAYBACK_DAYS)
    base = raw if raw > 0.0 else 90.0
    return base if starbase_active else base * max(1.0, 20.0 / max(1.0, speedup))


def has_imminent_spend(
    planet: PlanetState,
    rk: str,
    eff_cap: int,
    land: int,
    hours_to_cap: float,
    existing_plan: Sequence[PlannedAction],
    warn_ratio: float,
    landing_for_p: Resources | None,
) -> bool:
    """Return True when `existing_plan` already schedules an imminent spend of `rk` on `planet`."""
    pid = int(planet.planet_id)
    warn_floor = int(eff_cap * warn_ratio) if eff_cap <= MAX_FLOAT_DIFF else eff_cap
    inb_r = res_amount(landing_for_p, rk)
    for act in existing_plan:
        if int(act.planet_id) != pid or act.kind not in _SPEND_ACTION_KINDS:
            continue
        if act.target_id in (11, 12, 13, 14) and act.kind in ("BUILD", "WAIT_RESOURCES"):
            continue
        cost_r = res_amount(act.cost, rk)
        if cost_r <= 0 or (land - cost_r >= warn_floor and cost_r * 4 < eff_cap):
            continue
        if act.executable_now:
            return True
        if act.wait_seconds is not None and math.isfinite(act.wait_seconds) and act.wait_seconds <= hours_to_cap * 3600:
            return True
        if landing_for_p is not None and not act.missing.is_zero():
            all_covered = all(
                res_amount(act.missing, k) <= res_amount(landing_for_p, k)
                for k in RESOURCE_KEYS
                if res_amount(act.missing, k) > 0
            )
            if all_covered and (inb_r > 0 or res_amount(act.missing, rk) == 0):
                return True
    return False


def resolve_hub_spice_skip_planet_id(
    state: GameState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> int | None:
    """Return the Starbase hub `planet_id` when Pass-2 spare fill must skip Spice (`hub_spice_full`)."""
    hub = select_hub_planet(state)
    if hub is None:
        return None
    skip_spice, _ = hub_convoy_starbase_policy(state, cfg, hub, existing_plan=existing_plan, now_ts=now_ts)
    return int(hub.planet_id) if skip_spice else None


def warehouse_clearance_cost_meq(
    wh_id: int,
    level_from: int,
    level_to: int,
    weights: Mapping[str, float],
) -> float:
    """Sum M-eq cost across all warehouse levels `level_from + 1 .. level_to`."""
    total = 0.0
    for lvl in range(level_from + 1, level_to + 1):
        raw = catalog.building_cost(wh_id, lvl)
        for rk in RESOURCE_KEYS:
            total += float(max(0, coerce_int(raw.get(rk), 0))) * max(0.0, float(weights.get(rk, 0.0)))
    return total


__all__ = [
    "MAX_FLOAT_DIFF",
    "MERCHANT_WEIGHTS_MEQ",
    "RATE_KEY_BY_RESOURCE",
    "RESOURCE_KEYS",
    "STORAGE_DEFAULT_PAYBACK_DAYS",
    "STORAGE_FRESH_CAP_FLOOR_HOURS_PER_DAY",
    "STORAGE_HUB_SPICE_SURPLUS_SB_UNITS",
    "STORAGE_HUB_SPICE_SURPLUS_WEIGHT_CAP",
    "STORAGE_IMMINENT_CAP_HOURS",
    "STORAGE_SHORT_SUPPLY_SB_UNITS",
    "STORAGE_SHORT_SUPPLY_WEIGHT_FLOOR",
    "STORAGE_TRAILING_HORIZON_HOURS",
    "STORAGE_TRUTH_REASON_PREFIX",
    "WAREHOUSE_BY_RESOURCE",
    "compute_landing_cargo_by_planet",
    "compute_structural_storage_weights",
    "has_imminent_spend",
    "res_amount",
    "resolve_hub_spice_skip_planet_id",
    "resolve_payback_days",
    "resolve_warn_ratio",
    "warehouse_clearance_cost_meq",
]
