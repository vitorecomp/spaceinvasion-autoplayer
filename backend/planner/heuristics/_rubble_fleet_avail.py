"""Ready-rubble slot-hour valuation and dynamic Recycler reserve helpers for Rubblefields events."""

from __future__ import annotations

from collections.abc import Mapping
import math

from backend.combat.cargo import (
    extract_target_debris_resources,
    fleet_cargo_capacity,
    select_transport_ships,
)
from backend.combat.flight import (
    DEFAULT_UNKNOWN_DEBRIS_RESOURCES,
    FLIGHT_SECONDS_SCALE,
    estimate_fleet_flight_seconds,
    estimate_resource_per_hour,
    normalize_coords,
    ship_effective_speed,
)
from backend.combat.harvest_floor import (
    MAX_RECYCLE_OUTBOUND_SECONDS,
    RecycleCostGate,
    effective_colony_harvest_floor,
    extract_recycle_cost_gate,
)
from backend.combat.slot_yardstick import SlotYardstickSnapshot
from backend.core._rubble_pace import (
    RUBBLE_EVENT_HIGH_VALUE_MIN,
    RUBBLE_EVENT_SHORT_RT_MAX_SECONDS,
    resolve_rubble_pace_state,
)
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text, extract_coords_parts, flight_time_factor_parts
from backend.core.event_rules import find_rubble_space_pass_task, resolve_rubblefields_event_state
from backend.core.hostile_alerts import effective_now_ts, resolve_hostile_locked_planet_ids
from backend.core.hub_drain import resolve_hub_planet
from backend.core.model import GameState, PlanetState, is_in_flight_fleet_job
from backend.core.rubble_withhold import p1_rubble_s11_keep_for_trip, transport_s11_block_reason
from backend.core.transport_hulls import RECYCLER_TRANSPORT_RESERVE
from backend.planner.heuristics._common import _norm_planet_type, _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._fleet_slot_limits import fleet_slot_limit


def configured_recycler_reserve(cfg: StrategyConfig | object | None) -> int:
    """Return configured docked Recycler (`s11`) transport reserve (default 20)."""
    return max(
        0,
        _safe_strategy_int(
            getattr(cfg, "recycler_transport_reserve", RECYCLER_TRANSPORT_RESERVE),
            RECYCLER_TRANSPORT_RESERVE,
        ),
    )


def _galaxy_prefix(coords: str) -> str:
    return coords.split(":", 1)[0].lstrip("0")


def _in_flight_recycle_and_slots(state: GameState) -> tuple[set[str], dict[str, int]]:
    active = state.active_planet()
    active_c = normalize_coords(_safe_strategy_str(active.coords)) if active is not None else ""
    in_flight_rec: set[str] = set()
    used_by_orig: dict[str, int] = {}
    for job in state.active_queues or ():
        if not is_in_flight_fleet_job(job):
            continue
        q_name = _safe_strategy_str(getattr(job, "name", ""))
        q_det = _safe_strategy_str(getattr(job, "detail", ""))
        orig_c = normalize_coords(_safe_strategy_str(getattr(job, "origin_coords", ""))) or active_c
        if orig_c:
            used_by_orig[orig_c] = used_by_orig.get(orig_c, 0) + 1
        if "recycle" in f"{q_name} {q_det}".lower():
            dest_part = (
                q_name.split("→", 1)[1] if "→" in q_name else (q_name.split("->", 1)[1] if "->" in q_name else q_name)
            )
            tc = normalize_coords(extract_coords_from_text(dest_part) or extract_coords_from_text(q_name))
            if tc:
                in_flight_rec.add(tc)
    return in_flight_rec, used_by_orig


def _collect_debris_targets(state: GameState, in_flight_rec: set[str]) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    seen: set[str] = set()
    for raw in state.raid_targets or ():
        if not isinstance(raw, Mapping):
            continue
        known = extract_target_debris_resources(raw)
        if not (bool(raw.get("has_debris", False)) or known > 0):
            continue
        tc = normalize_coords(_safe_strategy_str(raw.get("coords") or raw.get("target_coords") or ""))
        if not tc or tc in seen or tc in in_flight_rec:
            continue
        seen.add(tc)
        out.append((tc, known))
    return out


def _s11_cargo_cap(qty: int, *, base_s11_cap: int, miner_spec_clamped: int) -> int:
    total = qty * base_s11_cap
    if miner_spec_clamped > 0:
        try:
            return int(total * (1.0 + 0.05 * miner_spec_clamped))
        except OverflowError:
            return (total * (100 + 5 * miner_spec_clamped)) // 100
    return total


def _best_planet_rubble_rph(
    cfg: StrategyConfig,
    planet: PlanetState,
    debris_targets: list[tuple[tuple[int, int, int] | None, str, int]],
    *,
    per_rec_cap: int,
    base_s11_cap: int,
    miner_spec_clamped: int,
    s11_sqrt_speed: float,
    cost_gate: RecycleCostGate,
    yardstick: SlotYardstickSnapshot | None,
    event_slots_open: bool,
    pace_behind: bool,
) -> float:
    avail_s11 = max(0, _safe_strategy_int((planet.ships or {}).get("s11", 0), 0))
    orig_c = normalize_coords(_safe_strategy_str(planet.coords))
    if avail_s11 <= 0 or not orig_c:
        return 0.0
    eff_floor = effective_colony_harvest_floor(cfg, yardstick, planet.planet_id)
    orig_gal = _galaxy_prefix(orig_c)
    orig_parts = extract_coords_parts(orig_c)
    avail_cap = _s11_cargo_cap(avail_s11, base_s11_cap=base_s11_cap, miner_spec_clamped=miner_spec_clamped)
    debris_count = len(debris_targets)
    best_rph = 0.0
    unknown_qty = max(1, min(avail_s11, max(2, math.ceil(DEFAULT_UNKNOWN_DEBRIS_RESOURCES / per_rec_cap))))
    unknown_cap = _s11_cargo_cap(unknown_qty, base_s11_cap=base_s11_cap, miner_spec_clamped=miner_spec_clamped)

    for tc_parts, tc_gal, known_d in debris_targets:
        flight_s = round(
            max(1.0, 2.0 * (FLIGHT_SECONDS_SCALE * flight_time_factor_parts(orig_parts, tc_parts) / s11_sqrt_speed)),
            2,
        )
        if flight_s <= 0.0 or (flight_s / 2.0) > MAX_RECYCLE_OUTBOUND_SECONDS + 1e-6:
            continue
        if flight_s > 12.0 * 3600.0 and orig_gal != tc_gal:
            continue
        is_full_event = False
        if known_d > 0 and event_slots_open and avail_cap >= known_d:
            qty = max(1, min(avail_s11, math.ceil(known_d / per_rec_cap)))
            while qty < avail_s11 and (
                _s11_cargo_cap(qty, base_s11_cap=base_s11_cap, miner_spec_clamped=miner_spec_clamped) < known_d
            ):
                qty += 1
            is_full_event = True
            exp_rubble = known_d
        else:
            if debris_count <= 1:
                cap = avail_cap
            elif known_d > 0:
                qty = max(1, min(avail_s11, math.ceil(known_d / per_rec_cap)))
                cap = _s11_cargo_cap(qty, base_s11_cap=base_s11_cap, miner_spec_clamped=miner_spec_clamped)
            else:
                cap = unknown_cap
            exp_rubble = min(cap, known_d if known_d > 0 else DEFAULT_UNKNOWN_DEBRIS_RESOURCES)

        rph = estimate_resource_per_hour(exp_rubble, flight_s)
        if is_full_event:
            is_valuable = known_d >= RUBBLE_EVENT_HIGH_VALUE_MIN
            if not is_valuable and flight_s > RUBBLE_EVENT_SHORT_RT_MAX_SECONDS + 1e-6:
                continue
            if (
                not is_valuable
                and not pace_behind
                and (
                    cost_gate.rejects(known_debris=known_d, exp_rubble=exp_rubble, is_event=False, is_tutorial=False)
                    or (eff_floor > 0.0 and rph < eff_floor - 1e-6)
                )
            ):
                continue
        elif (eff_floor > 0.0 and rph < eff_floor - 1e-6) or cost_gate.rejects(
            known_debris=known_d, exp_rubble=exp_rubble, is_tutorial=False
        ):
            continue

        if rph > best_rph:
            best_rph = rph
    return best_rph


def ready_rubble_rph_by_pid(
    state: GameState,
    cfg: StrategyConfig,
    *,
    now_ts: float | None = None,
    yardstick: SlotYardstickSnapshot | None = None,
) -> dict[int, float]:
    """Return `{planet_id: best_ready_rubble_rph}` when colonies can launch eligible `RECYCLE` work."""
    ref_now = effective_now_ts(state, now_ts=now_ts)
    ev = resolve_rubblefields_event_state(state, cfg, now_ts=ref_now)
    if not (bool(getattr(cfg, "allow_raids", False)) or bool(getattr(cfg, "allow_galaxy_scan", False))):
        return {}
    in_flight_rec, used_by_orig = _in_flight_recycle_and_slots(state)
    debris_targets = _collect_debris_targets(state, in_flight_rec)
    if not debris_targets:
        return {}

    miner_spec = _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0)
    miner_spec_clamped = min(100_000, max(0, miner_spec))
    base_s11_cap = fleet_cargo_capacity({"s11": 1}, miner_spec_level=0)
    per_rec_cap = max(1, _s11_cargo_cap(1, base_s11_cap=base_s11_cap, miner_spec_clamped=miner_spec_clamped))
    s11_spd = ship_effective_speed("s11", state.researches)
    s11_sqrt_speed = math.sqrt(s11_spd if s11_spd > 0.0 else 3000.0)
    prepped_debris = [(extract_coords_parts(tc), _galaxy_prefix(tc), known_d) for tc, known_d in debris_targets]
    cost_gate = extract_recycle_cost_gate(state, cfg, ref_now=ref_now)
    locked_pids = resolve_hostile_locked_planet_ids(state, now_ts=ref_now)

    rem_goal = max(0, _safe_strategy_int(ev.get("remaining"), 0) - len(in_flight_rec))
    max_conc = _safe_strategy_int(ev.get("max_concurrent_slots"), 0)
    if max_conc > 0:
        rem_goal = min(rem_goal, max(0, max_conc - len(in_flight_rec)))
    event_slots_open = bool(ev.get("active")) and rem_goal > 0
    pace_behind = False
    if event_slots_open:
        rs = getattr(state, "raid_stats", None) or {}
        sp_status = rs.get("space_pass_status") if isinstance(rs, Mapping) else None
        sp_task = find_rubble_space_pass_task(sp_status)
        pace_behind = bool(
            resolve_rubble_pace_state(ev, sp_status, sp_task, in_flight_rec=len(in_flight_rec), now_ts=ref_now).get(
                "pace_behind", False
            )
        )

    out: dict[int, float] = {}
    for planet in state.planets or ():
        if planet.planet_id in locked_pids or _norm_planet_type(planet) == "raid":
            continue
        orig_c = normalize_coords(_safe_strategy_str(planet.coords))
        if not orig_c or used_by_orig.get(orig_c, 0) >= fleet_slot_limit(state, planet):
            continue
        rph = _best_planet_rubble_rph(
            cfg,
            planet,
            prepped_debris,
            per_rec_cap=per_rec_cap,
            base_s11_cap=base_s11_cap,
            miner_spec_clamped=miner_spec_clamped,
            s11_sqrt_speed=s11_sqrt_speed,
            cost_gate=cost_gate,
            yardstick=yardstick,
            event_slots_open=event_slots_open,
            pace_behind=pace_behind,
        )
        if rph > 0.0:
            out[planet.planet_id] = rph
    return out


def effective_recycler_reserve(
    state: GameState | None,
    cfg: StrategyConfig | object | None,
    planet_id: int,
    *,
    ready_rph_by_pid: Mapping[int, float] | None = None,
    now_ts: float | None = None,
) -> int:
    """Return `0` on a rubble-ready planet during an active Rubblefields event, else `cfg.recycler_transport_reserve`."""
    base = configured_recycler_reserve(cfg)
    if state is None or cfg is None or base <= 0:
        return base
    if not bool(
        resolve_rubblefields_event_state(state, cfg, now_ts=effective_now_ts(state, now_ts=now_ts)).get("event_active")
    ):
        return base
    rph_map = (
        ready_rph_by_pid
        if ready_rph_by_pid is not None
        else (ready_rubble_rph_by_pid(state, cfg, now_ts=now_ts) if isinstance(cfg, StrategyConfig) else {})
    )
    return 0 if rph_map.get(planet_id, 0.0) > 0.0 else base


def should_withhold_recycler_for_rubble(
    ready_rph_by_pid: Mapping[int, float],
    planet_id: int,
    cargo_rph: float,
    *,
    is_p01: bool,
    hub_planet_id: int | None = None,
) -> bool:
    """Return True when transport must withhold `s11` (colony ready harvest or lower-RPH P2 trip)."""
    ready_rph = float(ready_rph_by_pid.get(planet_id, 0.0))
    if ready_rph <= 0.0:
        return False
    if hub_planet_id is None or int(planet_id) != int(hub_planet_id):
        return True
    if is_p01:
        return False
    return ready_rph > float(cargo_rph) + 1e-6


def topup_withholds_s11(
    ready_rph_by_pid: Mapping[int, float] | None,
    donor: PlanetState,
    dest: PlanetState,
    new_ships: Mapping[str, int],
    topped_tot: int,
    *,
    researches: Mapping[str, int] | None,
    is_p01: bool,
    state: GameState | None = None,
) -> bool:
    """Return True when Pass-2 transport cargo top-up uses forbidden or lower-RPH `s11`."""
    if new_ships.get("s11", 0) <= 0:
        return False
    hub = resolve_hub_planet(state) if state is not None else None
    hub_pid = _safe_strategy_int(getattr(hub, "planet_id", None), 0) or None
    if state is not None:
        if transport_s11_block_reason(state, donor, target_id=dest.planet_id, dest_coords=dest.coords):
            return True
        keep = p1_rubble_s11_keep_for_trip(
            state, donor, dest.coords, researches=researches, transport_ships=new_ships, transport_cargo_tot=topped_tot
        )
        docked_s11 = max(0, _safe_strategy_int((donor.ships or {}).get("s11", 0), 0))
        if keep > 0 and new_ships.get("s11", 0) > max(0, docked_s11 - keep):
            return True
    if not ready_rph_by_pid:
        return False
    flight_s = estimate_fleet_flight_seconds(
        donor.coords, dest.coords, new_ships, researches=researches, round_trip=True
    )
    rph = estimate_resource_per_hour(topped_tot, flight_s)
    return should_withhold_recycler_for_rubble(
        ready_rph_by_pid, donor.planet_id, rph, is_p01=is_p01, hub_planet_id=hub_pid
    )


def pick_transport_ships(
    ships: Mapping[str, int],
    cargo_units: int,
    *,
    miner_spec: int,
    ready_rubble: Mapping[int, float] | bool | None = None,
    raid_s3_reserve: int = 0,
) -> dict[str, int]:
    """Select transport hulls (`s1 -> s2 -> unreserved s3 -> s11` while rubble is ready)."""
    return select_transport_ships(
        ships,
        cargo_units,
        miner_spec_level=miner_spec,
        prefer_fast_before_recycler=bool(ready_rubble),
        raid_s3_reserve=raid_s3_reserve,
    )


__all__ = [
    "configured_recycler_reserve",
    "effective_recycler_reserve",
    "pick_transport_ships",
    "ready_rubble_rph_by_pid",
    "should_withhold_recycler_for_rubble",
    "topup_withholds_s11",
]
