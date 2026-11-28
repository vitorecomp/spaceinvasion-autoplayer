"""Ship-selection and own-planet guard helpers for `MissionRunner`."""

from __future__ import annotations

from collections.abc import Mapping
import re

from backend.core import catalog
from backend.core.colony_escape_reserve import COLONY_ESCAPE_RESERVE_TAG
from backend.core.coords import normalize_coords
from backend.core.escape_fuel import resolve_escape_fuel_settings
from backend.core.model import PlannedAction
from backend.core.model import Resources as ModelResources
from backend.core.raid_ships import raid_hulls_to_send
from backend.core.standing_save import parse_escape_ships_note
from backend.core.transport_hulls import (
    resolve_transport_exec_prefer_fast,
    resolve_transport_exec_recycler_flags,
    transport_hulls_available,
)
from backend.parsing.fleet_page import parse_station_ships_spec
from backend.parsing.models import GameState, PlanetState, Resources
from backend.session.executor._cargo_spec import fleet_cargo_capacity, select_transport_ships
from backend.session.executor._escape_fuel_ops import apply_transport_pad_floor
from backend.session.executor._types import ExecutionResult, safe_str
from backend.session.executor.fleet_dispatch import to_parsing_resources

_ESCAPE_PREFERRED_ORDER: tuple[str, ...] = tuple("s1 s10 s2 s4 s5 s11 s3 s6 s7 s8 s12 s13 s14 s15 s16".split())
_OWN_DEST_COORDS_RE = re.compile(r"(\d{1,2}:\d{1,3}:\d{1,2})", re.ASCII)


def find_origin_planet(state: GameState, planet_id: int) -> PlanetState | None:
    """Resolve `planet_id` in `state.planets`, falling back to `state.active_planet()`."""
    return next((p for p in state.planets if p.planet_id == planet_id), None) or state.active_planet()


def select_escape_ships(
    planet: PlanetState | None,
    action: PlannedAction,
    *,
    wanted: Mapping[str, int] | None = None,
) -> dict[str, int]:
    """Select requested escape subset (or all stationed mobile ships, or 1 ship for tutorial escape)."""
    stationed: dict[str, int] = {}
    if planet is not None:
        for k in _ESCAPE_PREFERRED_ORDER:
            qty = catalog.cap_json_int(catalog.safe_int((planet.ships or {}).get(k, 0), 0))
            if qty > 0:
                stationed[k] = qty
        for raw_k, raw_v in (planet.ships or {}).items():
            sk = safe_str(raw_k).strip()
            if sk == "s9" or sk in stationed:
                continue
            if sk.startswith("s") and sk[1:].isascii() and sk[1:].isdigit():
                qty = catalog.cap_json_int(catalog.safe_int(raw_v, 0))
                if qty > 0:
                    stationed[sk] = qty
    if not stationed:
        return {}
    eff_wanted = wanted if wanted is not None else parse_escape_ships_note(action.reason)
    if eff_wanted:
        subset: dict[str, int] = {}
        for k in _ESCAPE_PREFERRED_ORDER:
            req_q = catalog.cap_json_int(catalog.safe_int(eff_wanted.get(k, 0), 0))
            if req_q > 0 and stationed.get(k, 0) > 0:
                subset[k] = min(stationed[k], req_q)
        for raw_k, raw_v in eff_wanted.items():
            sk = safe_str(raw_k).strip().lower()
            if sk == "s9" or sk in subset:
                continue
            req_q = catalog.cap_json_int(catalog.safe_int(raw_v, 0))
            if req_q > 0 and stationed.get(sk, 0) > 0:
                subset[sk] = min(stationed[sk], req_q)
        return subset
    if "tutorial" in safe_str(action.reason).lower():
        return {next(iter(stationed)): 1}
    return dict(stationed)


def select_attack_ships(
    planet: PlanetState | None,
    wanted: Mapping[str, int] | None = None,
    *,
    allow_starbases: bool = False,
    reserved_s3: int = 0,
) -> dict[str, int]:
    """Select the docked raid hulls for an `ATTACK` dispatch: every one, or the `wanted` ones still docked.

    `wanted` is the fleet named in the action's `[Fleet: ...]` note. Recyclers are not raid hulls and
    are never selected, whatever the note says; starbases stay docked unless ``allow_starbases=True``;
    reserved `s3` escape hulls stay docked.
    """
    if planet is None:
        return {}
    return {
        k: catalog.cap_json_int(qty)
        for k, qty in raid_hulls_to_send(
            planet.ships, wanted, allow_starbases=allow_starbases, reserved_s3=reserved_s3
        ).items()
    }


def resolve_own_origin_and_dest(
    state: GameState,
    action: PlannedAction,
    *,
    mission_label: str,
) -> tuple[PlanetState | None, PlanetState | None, ExecutionResult | None]:
    """Verify both origin and destination belong to the player's empire and are distinct planets."""
    origin = find_origin_planet(state, action.planet_id)
    if origin is None:
        return (
            None,
            None,
            ExecutionResult(
                executed=False,
                dry_run=False,
                action=action,
                message=f"Aborted: origin planet_id={action.planet_id} not found in empire state.",
            ),
        )
    tname_s = safe_str(action.target_name)
    m_c = _OWN_DEST_COORDS_RE.search(tname_s)
    norm_dest = normalize_coords(m_c.group(1)) if m_c else ""
    dest = next(
        (
            p
            for p in state.planets
            if (action.target_id is not None and p.planet_id == action.target_id)
            or (norm_dest and normalize_coords(p.coords) == norm_dest)
        ),
        None,
    )
    if dest is None:
        return (
            origin,
            None,
            ExecutionResult(
                executed=False,
                dry_run=False,
                action=action,
                message=f"Aborted: {mission_label} destination {norm_dest or tname_s!r} is not one of your own planets.",
            ),
        )
    if dest.planet_id == origin.planet_id:
        return (
            origin,
            dest,
            ExecutionResult(
                executed=False,
                dry_run=False,
                action=action,
                message=f"Aborted: {mission_label} origin and destination are the same planet [{origin.coords}].",
            ),
        )
    return origin, dest, None


def compute_transport_cargo_and_ships(
    state: GameState,
    origin: PlanetState,
    action: PlannedAction,
    *,
    reserved_s3: int = 0,
    cfg: object | None = None,
) -> tuple[Resources | None, dict[str, int], ExecutionResult | None]:
    """Clamp requested transport cargo to safe surplus, select cargo ships, and apply fuel-headroom scaling."""
    raw_cost = action.cost
    req_cargo = to_parsing_resources(raw_cost) if isinstance(raw_cost, (Resources, ModelResources)) else Resources()
    if req_cargo is None or req_cargo.is_zero():
        return None, {}, ExecutionResult(False, False, action, "Aborted: Transport cargo is zero.")
    cfg_floor, lookahead_min = resolve_escape_fuel_settings(state)
    fuel_reserve = 500
    safe_cargo = Resources(
        pig_iron=min(max(0, req_cargo.pig_iron), max(0, origin.resources.pig_iron)),
        metal=min(max(0, req_cargo.metal), max(0, origin.resources.metal)),
        kryptonite=min(max(0, req_cargo.kryptonite), max(0, origin.resources.kryptonite)),
        spice=min(max(0, req_cargo.spice), max(0, origin.resources.spice - cfg_floor)),
    )
    total_units = safe_cargo.pig_iron + safe_cargo.metal + safe_cargo.kryptonite + safe_cargo.spice
    if total_units <= 0:
        return (
            None,
            {},
            ExecutionResult(
                False, False, action, f"Aborted: insufficient surplus resources on [{origin.coords}] to transport."
            ),
        )
    miner_spec = catalog.safe_int((state.specs or {}).get("miner", 0), 0)
    reason_s = safe_str(action.reason)
    eff_rec_reserve, disallow_rec = resolve_transport_exec_recycler_flags(
        state, cfg, priority=action.priority, reason=reason_s
    )
    if reason_s.startswith("Hub convoy:") or "[Explicit hulls:" in reason_s:
        req_ships = parse_station_ships_spec(reason_s)
        ships_to_send = {
            k: cnt_ok
            for k, cnt in req_ships.items()
            if (cnt_ok := min(cnt, max(0, catalog.safe_int(origin.ships.get(k, 0), 0)))) > 0
        }
    else:
        avail_tr = transport_hulls_available(
            origin.ships, reserved_s3=reserved_s3, recycler_reserve=eff_rec_reserve, disallow_recycler=disallow_rec
        )
        prefer_fast = resolve_transport_exec_prefer_fast(state, cfg, reason=reason_s)
        ships_to_send = select_transport_ships(
            avail_tr,
            total_units + fuel_reserve,
            miner_spec_level=miner_spec,
            prefer_fast_before_recycler=prefer_fast,
        )
    if not ships_to_send:
        msg = (
            f"Aborted: no cargo hulls stationed on [{origin.coords}] (Small or Large transports, "
            f"Transmitters, or Recyclers above the reserve of {eff_rec_reserve})."
        )
        return None, {}, ExecutionResult(False, False, action, msg)
    safe_cargo, ships_to_send, pad_err = apply_transport_pad_floor(
        state,
        origin,
        action,
        req_cargo,
        safe_cargo,
        ships_to_send,
        cfg_floor=cfg_floor,
        lookahead_min=lookahead_min,
        fuel_reserve=fuel_reserve,
        miner_spec=miner_spec,
        reason_s=reason_s,
    )
    if pad_err is not None:
        return None, {}, pad_err
    total_units = safe_cargo.pig_iron + safe_cargo.metal + safe_cargo.kryptonite + safe_cargo.spice
    cap = fleet_cargo_capacity(ships_to_send, miner_spec_level=miner_spec)
    hold_fuel_buf = min(cap // 10, max(fuel_reserve, int(cap * 0.03))) if cap > 0 else 0
    effective_cap = max(0, cap - hold_fuel_buf)
    if total_units > effective_cap and effective_cap > 0:
        ratio = effective_cap / float(total_units)
        safe_cargo = Resources(
            pig_iron=int(safe_cargo.pig_iron * ratio),
            metal=int(safe_cargo.metal * ratio),
            kryptonite=int(safe_cargo.kryptonite * ratio),
            spice=int(safe_cargo.spice * ratio),
        )
    return safe_cargo, ships_to_send, None


def resolve_station_ships(
    origin: PlanetState,
    dest: PlanetState,
    action: PlannedAction,
    *,
    reserved_s3: int = 0,
) -> tuple[dict[str, int], ExecutionResult | None]:
    """Validate destination type, parse requested station ship counts, and check Spice fuel."""
    if str(dest.planet_type or "normal").strip().lower() == "raid":
        return (
            {},
            ExecutionResult(
                executed=False,
                dry_run=False,
                action=action,
                message=f"Aborted: cannot Station ships to raid colony [{dest.coords}].",
            ),
        )
    tname_s = safe_str(action.target_name)
    req_ships = parse_station_ships_spec(tname_s) or parse_station_ships_spec(safe_str(action.reason))
    if not req_ships:
        return (
            {},
            ExecutionResult(
                executed=False,
                dry_run=False,
                action=action,
                message=f"Aborted: no valid mobile ship counts specified for Station to [{dest.coords}].",
            ),
        )
    is_reserve_station = COLONY_ESCAPE_RESERVE_TAG in safe_str(action.reason)
    ships_to_send: dict[str, int] = {}
    for skey, req_qty in req_ships.items():
        if skey == "s9":
            continue
        avail = max(0, catalog.safe_int((origin.ships or {}).get(skey, 0), 0))
        if skey == "s3" and reserved_s3 > 0 and not is_reserve_station:
            avail = max(0, avail - max(0, int(reserved_s3)))
        send_qty = min(max(0, int(req_qty)), avail)
        if send_qty > 0:
            ships_to_send[skey] = send_qty
    if not ships_to_send:
        return {}, _station_abort(
            action, f"Aborted: requested Station ships are not currently stationed on [{origin.coords}]."
        )
    if max(0, catalog.safe_int(origin.resources.spice, 0)) < 200:
        return {}, _station_abort(action, f"Aborted: insufficient Spice fuel on [{origin.coords}] for Station flight.")
    return ships_to_send, None


def _station_abort(action: PlannedAction, message: str) -> ExecutionResult:
    return ExecutionResult(executed=False, dry_run=False, action=action, message=message)


def _colonize_abort(action: PlannedAction, *, dry_run: bool, message: str) -> ExecutionResult:
    return ExecutionResult(
        executed=False,
        dry_run=dry_run,
        action=action,
        message=message,
        validated=False,
        validation_error=message,
    )


def _validate_colonize_cargo(
    state: GameState,
    origin: PlanetState,
    action: PlannedAction,
    ships_to_send: Mapping[str, int],
    *,
    coords_s: str,
    dry_run: bool,
) -> tuple[Resources | None, ExecutionResult | None]:
    raw_cost = action.cost
    req_cargo = to_parsing_resources(raw_cost) if isinstance(raw_cost, (Resources, ModelResources)) else None
    if req_cargo is None or req_cargo.is_zero():
        return None, None
    stock_checks = (
        ("pig_iron", req_cargo.pig_iron, max(0, int(origin.resources.pig_iron))),
        ("metal", req_cargo.metal, max(0, int(origin.resources.metal))),
        ("kryptonite", req_cargo.kryptonite, max(0, int(origin.resources.kryptonite))),
        ("spice", req_cargo.spice, max(0, int(origin.resources.spice))),
    )
    for res_key, need_amt, have_amt in stock_checks:
        if need_amt > have_amt:
            msg = (
                f"Aborted: insufficient {res_key} on [{coords_s}] for colonize cargo "
                f"({catalog.fmt_compact_int(have_amt)}/{catalog.fmt_compact_int(need_amt)})."
            )
            return None, _colonize_abort(action, dry_run=dry_run, message=msg)
    miner_spec = catalog.safe_int((state.specs or {}).get("miner", 0), 0)
    cap = fleet_cargo_capacity(ships_to_send, miner_spec_level=miner_spec)
    total_cargo = req_cargo.pig_iron + req_cargo.metal + req_cargo.kryptonite + req_cargo.spice
    if total_cargo > cap:
        msg = (
            f"Aborted: colonize cargo ({catalog.fmt_compact_int(total_cargo)}) exceeds fleet cargo capacity "
            f"({catalog.fmt_compact_int(cap)})."
        )
        return None, _colonize_abort(action, dry_run=dry_run, message=msg)
    return req_cargo, None


def resolve_colonize_ships_and_cargo(
    state: GameState,
    origin: PlanetState | None,
    action: PlannedAction,
    *,
    dry_run: bool,
) -> tuple[dict[str, int], Resources | None, ExecutionResult | None]:
    """Validate `s8: 1`, optional docked escort ships, and optional starter cargo for colonization."""
    coords_s = safe_str(action.planet_coords)
    avail_s8 = catalog.cap_json_int(catalog.safe_int(origin.ships.get("s8", 0), 0)) if origin is not None else 0
    if origin is None or avail_s8 <= 0:
        return (
            {},
            None,
            _colonize_abort(
                action, dry_run=dry_run, message=f"Aborted: no colony ship (s8) stationed on [{coords_s}]."
            ),
        )
    ships_to_send: dict[str, int] = {"s8": 1}
    escort_spec = parse_station_ships_spec(safe_str(action.target_name)) or parse_station_ships_spec(
        safe_str(action.reason)
    )
    for skey, req_qty in escort_spec.items():
        if skey in ("s8", "s9") or req_qty <= 0:
            continue
        avail = catalog.cap_json_int(catalog.safe_int((origin.ships or {}).get(skey, 0), 0))
        if avail < req_qty:
            msg = f"Aborted: insufficient {skey} stationed on [{coords_s}] ({avail}/{req_qty} requested)."
            return {}, None, _colonize_abort(action, dry_run=dry_run, message=msg)
        ships_to_send[skey] = req_qty

    req_cargo, cargo_err = _validate_colonize_cargo(
        state, origin, action, ships_to_send, coords_s=coords_s, dry_run=dry_run
    )
    if cargo_err is not None:
        return {}, None, cargo_err
    return ships_to_send, req_cargo, None
