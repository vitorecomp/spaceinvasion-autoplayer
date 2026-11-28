"""Leaf helpers for hub surplus convoy parsing, formatting, and P1 commitment accounting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re

from backend.combat.cargo import fleet_cargo_capacity, pack_weighted_resource_budget
from backend.combat.flight import estimate_fleet_flight_seconds, flight_slot_value_per_hour, format_flight_duration
from backend.core import catalog
from backend.core.hostile_alerts import is_hostile_attack_alert, resolve_alert_target_planets
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.core.transport_hulls import (
    RECYCLER_TRANSPORT_RESERVE,
    TRANSPORT_HULL_NAMING_ORDER,
    hub_convoy_hulls_available,
    load_hub_convoy_hulls,
)
from backend.planner.heuristics._common import _safe_strategy_int, _safe_strategy_str

HUB_CONVOY_PREFIX: str = "Hub convoy:"
HUB_CONVOY_SPICE_FULL_PCT: int = 95
_SHIP_TOKEN_RE = re.compile(r"\b(\d{1,9})\s*x\s*(s\d{1,3})\b", re.IGNORECASE | re.ASCII)
_RESOURCE_KEYS: tuple[str, ...] = ("pig_iron", "metal", "kryptonite", "spice")
_ALLOWED_HULL_KEYS: frozenset[str] = frozenset({"s1", "s2", "s3", "s11"})
_CONVOY_GUARD_HULL_KEYS: tuple[str, ...] = ("s3", "s2", "s1", "s11")


def is_hub_convoy_action(act: PlannedAction) -> bool:
    """Return True when `act` is a Hub surplus convoy `TRANSPORT` action."""
    return act.kind == "TRANSPORT" and _safe_strategy_str(act.reason).startswith(HUB_CONVOY_PREFIX)


def hub_convoy_reason_ships(reason: object) -> dict[str, int]:
    """Parse ``Nx sK`` hull counts from a Hub convoy reason string."""
    out: dict[str, int] = {}
    for qty_s, sk_raw in _SHIP_TOKEN_RE.findall(_safe_strategy_str(reason)):
        qty = _safe_strategy_int(qty_s, 0)
        sk = sk_raw.lower()
        if qty > 0 and sk in _ALLOWED_HULL_KEYS:
            out[sk] = out.get(sk, 0) + qty
    return out


def _fmt_convoy_amt(value: int) -> str:
    val = max(0, int(value))
    return f"{val / 1_000_000.0:.1f}M" if val >= 100_000 else (f"{val / 1_000.0:.1f}k" if val >= 1_000 else str(val))


def _planet_next_build_label(
    planet: PlanetState,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
) -> str:
    for act in existing_plan:
        if act.planet_id != planet.planet_id or act.priority not in ("P0", "P1"):
            continue
        if act.kind not in ("BUILD", "WAIT_RESOURCES", "RESEARCH", "BUILD_SHIP") or act.cost.is_zero():
            continue
        tname = _safe_strategy_str(act.target_name).strip()
        if not tname:
            continue
        if act.kind == "BUILD_SHIP" and act.target_level is not None and act.target_level > 0:
            return f"{int(act.target_level)}x {tname}"
        if act.target_level is not None and act.target_level > 0:
            return f"{tname} {int(act.target_level)}"
        return tname
    if isinstance(priority_resource_need, Mapping) and isinstance(
        raw := priority_resource_need.get(planet.planet_id), Mapping
    ):
        lbl = _safe_strategy_str(raw.get("label")).strip()
        if lbl:
            return lbl
    return ""


def _collect_p1_transport_commitments(
    p1_transports: Sequence[PlannedAction],
) -> tuple[dict[int, dict[str, int]], dict[int, list[int]]]:
    ships_by_pid: dict[int, dict[str, int]] = {}
    res_by_pid: dict[int, list[int]] = {}
    for act in p1_transports:
        if act.kind != "TRANSPORT" or act.planet_id <= 0:
            continue
        buf = res_by_pid.setdefault(act.planet_id, [0, 0, 0, 0])
        for i, rk in enumerate(_RESOURCE_KEYS):
            buf[i] += max(0, _safe_strategy_int(getattr(act.cost, rk, 0), 0))
        if parsed_ships := hub_convoy_reason_ships(act.reason):
            s_buf = ships_by_pid.setdefault(act.planet_id, {})
            for sk, qty in parsed_ships.items():
                s_buf[sk] = s_buf.get(sk, 0) + qty
    return ships_by_pid, res_by_pid


def convoy_usable_capacity(raw_cap: int, fuel_reserve: int) -> int:
    """Return cargo capacity after subtracting convoy fuel headroom (`min(cap//10, max(fuel_reserve, 3%))`)."""
    cap = max(0, int(raw_cap))
    if cap <= 0:
        return 0
    return max(0, cap - min(cap // 10, max(int(fuel_reserve), int(cap * 0.03))))


def min_raw_cap_for_usable(min_load: int, fuel_reserve: int) -> int:
    """Return the smallest raw fleet capacity whose `convoy_usable_capacity` is at least `min_load`."""
    need = max(0, int(min_load))
    if need <= 0:
        return 0
    return max(min(need + max(0, int(fuel_reserve)), -(-need * 10 // 9)), -(-need * 100 // 97))


def convoy_relieves_capped_storage(planet: PlanetState, cargo: Resources, warn_ratio: float) -> bool:
    """Return True when `cargo` removes any resource sitting at or above `warn_ratio` of warehouse storage."""
    for rk in ("metal", "kryptonite", "spice"):
        if _safe_strategy_int(getattr(cargo, rk, 0), 0) <= 0:
            continue
        sto = _safe_strategy_int(getattr(planet.storage, rk, 0), 0)
        if sto > 0 and _safe_strategy_int(getattr(planet.resources, rk, 0), 0) >= sto * warn_ratio:
            return True
    return False


def _has_open_hostile_alert(state: GameState, planet: PlanetState, *, hub_id: int) -> bool:
    for fa in getattr(state, "fleet_alerts", ()) or ():
        if not is_hostile_attack_alert(fa):
            continue
        targets = resolve_alert_target_planets(state, fa, hub_planet_id=hub_id)
        if not targets or any(int(p.planet_id) == int(planet.planet_id) for p in targets):
            return True
    return False


def _build_convoy_reason(
    load_res: Resources,
    load_tot: int,
    norm_orig: str,
    kept_total: int,
    build_label: str,
    spice_floor: int,
    chosen_ships: Mapping[str, int],
    *,
    flight_s: float = 0.0,
    rph: float = 0.0,
) -> str:
    parts = [
        f"{_fmt_convoy_amt(v)} {lbl}"
        for k, lbl in (("metal", "Metal"), ("kryptonite", "Kryptonite"), ("spice", "Spice"))
        if (v := getattr(load_res, k)) > 0
    ]
    keep_note = (
        f", keeps {_fmt_convoy_amt(kept_total)} for {build_label}"
        if build_label
        else f", keeps {_fmt_convoy_amt(spice_floor)} Spice floor"
    )
    ship_desc = ", ".join(f"{chosen_ships[k]}x {k}" for k in TRANSPORT_HULL_NAMING_ORDER if chosen_ships.get(k, 0) > 0)
    rph_note = (
        f" ({format_flight_duration(flight_s)} RT · {catalog.fmt_compact_int(round(rph), grouped=True)} res/h)"
        if (flight_s > 0.0 and rph > 0.0)
        else ""
    )
    return (
        f"{HUB_CONVOY_PREFIX} {_fmt_convoy_amt(load_tot)} ({', '.join(parts)}) "
        f"from [{norm_orig}]{keep_note} [{ship_desc}]{rph_note}"
    )


def _select_guarded_convoy_load(
    planet: PlanetState,
    uncommitted: Mapping[str, int],
    *,
    surp: tuple[int, int, int],
    limits: tuple[int, int, int, int],
    resource_weights: Mapping[str, float] | None,
    reserved_s3: int,
    allow_reserve_s3: bool,
    rubble_week: bool = False,
    recycler_reserve: int = RECYCLER_TRANSPORT_RESERVE,
    disallow_recycler: bool = False,
    storage_warn_ratio: float = 0.85,
) -> tuple[Resources, int, dict[str, int]] | None:
    """Pack a colony Hub convoy allowing reserve `s3` only while post-load M+K+S stays covered by docked hulls."""
    surp_m, surp_k, surp_s = surp
    _spice_floor, min_load, fuel_resv, miner_spec = limits
    eff_min_load = max(1, min_load)
    surp_tot = surp_m + surp_k + surp_s
    min_primary_cap = min_raw_cap_for_usable(min(eff_min_load, surp_tot), fuel_resv)

    def _cap_of(key: str) -> int:
        return fleet_cargo_capacity({key: 1}, miner_spec_level=miner_spec)

    docked_s3 = max(0, _safe_strategy_int(uncommitted.get("s3", 0), 0))
    res_s3 = min(max(0, int(reserved_s3)), docked_s3)
    unres_s3 = docked_s3 - res_s3
    cur_mks = (
        max(0, _safe_strategy_int(planet.resources.metal, 0))
        + max(0, _safe_strategy_int(planet.resources.kryptonite, 0))
        + max(0, _safe_strategy_int(planet.resources.spice, 0))
    )
    for k in range(res_s3 if allow_reserve_s3 else 0, -1, -1):
        avail_hulls = hub_convoy_hulls_available(
            uncommitted,
            planet.ships,
            rubble_week=rubble_week,
            min_primary_capacity=min_primary_cap,
            cap_of=_cap_of,
            reserved_s3=res_s3 - k,
            recycler_reserve=recycler_reserve,
            disallow_recycler=disallow_recycler,
        )
        if not avail_hulls:
            continue
        usable_cap = convoy_usable_capacity(fleet_cargo_capacity(avail_hulls, miner_spec_level=miner_spec), fuel_resv)
        if usable_cap <= 0:
            continue
        packed = pack_weighted_resource_budget(
            {"pig_iron": 0, "metal": surp_m, "kryptonite": surp_k, "spice": surp_s}, usable_cap, resource_weights
        )
        load_res = Resources(0, packed["metal"], packed["kryptonite"], packed["spice"])
        load_tot = load_res.metal + load_res.kryptonite + load_res.spice
        if load_tot <= 0 or (
            load_tot < eff_min_load and not convoy_relieves_capped_storage(planet, load_res, storage_warn_ratio)
        ):
            continue
        chosen_ships = load_hub_convoy_hulls(avail_hulls, load_tot, _cap_of)
        if not chosen_ships:
            continue
        if max(0, _safe_strategy_int(chosen_ships.get("s3", 0), 0) - unres_s3) > 0:
            left_mks = max(0, cur_mks - load_tot)
            staying_cap = sum(
                max(0, _safe_strategy_int(uncommitted.get(sk, 0), 0) - _safe_strategy_int(chosen_ships.get(sk, 0), 0))
                * _cap_of(sk)
                for sk in _CONVOY_GUARD_HULL_KEYS
            )
            if left_mks > staying_cap:
                continue
        return load_res, load_tot, chosen_ships
    return None


def select_convoy_load_respecting_rubble(
    state: GameState,
    planet: PlanetState,
    uncommitted: Mapping[str, int],
    *,
    norm_orig: str,
    norm_hub: str,
    surp: tuple[int, int, int],
    limits: tuple[int, int, int, int],
    resource_weights: Mapping[str, float] | None,
    reserved_s3: int,
    allow_reserve_s3: bool,
    rubble_week: bool,
    recycler_reserve: int,
    rubble_rph: float,
    storage_warn_ratio: float,
) -> tuple[Resources, int, dict[str, int], float] | None:
    """Pack a convoy load while withholding `s11` only when other docked hulls carry `min_load`."""
    fallback_s11: tuple[Resources, int, dict[str, int], float] | None = None
    eff_min_load = max(1, _safe_strategy_int(limits[1], 1))
    for disallow_rec in (False, True):
        picked = _select_guarded_convoy_load(
            planet,
            uncommitted,
            surp=surp,
            limits=limits,
            resource_weights=resource_weights,
            reserved_s3=reserved_s3,
            allow_reserve_s3=allow_reserve_s3,
            rubble_week=rubble_week,
            recycler_reserve=recycler_reserve,
            disallow_recycler=disallow_rec,
            storage_warn_ratio=storage_warn_ratio,
        )
        if picked is None:
            return fallback_s11
        load_res, load_tot, chosen_ships = picked
        flight_s = estimate_fleet_flight_seconds(
            norm_orig, norm_hub, chosen_ships, researches=state.researches, round_trip=True
        )
        if disallow_rec:
            min_required = min(eff_min_load, fallback_s11[1]) if fallback_s11 is not None else eff_min_load
            return (load_res, load_tot, chosen_ships, flight_s) if load_tot >= min_required else fallback_s11
        convoy_rph = flight_slot_value_per_hour(load_tot, flight_s)
        if chosen_ships.get("s11", 0) <= 0 or rubble_rph <= convoy_rph + 1e-6:
            return load_res, load_tot, chosen_ships, flight_s
        fallback_s11 = (load_res, load_tot, chosen_ships, flight_s)
    return fallback_s11
