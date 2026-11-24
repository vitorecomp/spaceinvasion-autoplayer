"""Starbase hub surplus convoy (`P2 TRANSPORT` from non-hub colonies to the lab/hub planet)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re

from backend.combat.cargo import _pack_resource_budget, fleet_cargo_capacity
from backend.combat.flight import (
    estimate_fleet_flight_seconds,
    flight_slot_value_per_hour,
    format_flight_duration,
    normalize_coords,
)
from backend.core import catalog
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, PlannedAction, Resources, is_in_flight_fleet_job
from backend.core.transport_hulls import TRANSPORT_HULL_NAMING_ORDER, hub_convoy_hulls_available, load_hub_convoy_hulls
from backend.planner._starbase_counts import program_unlock_active, select_hub_planet
from backend.planner._starbase_gather import idle_colony_shipyard_pids
from backend.planner._starbase_prices import STARBASE_RECIPE
from backend.planner.heuristics._common import _norm_planet_type, _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._hub_lender_pool import convoy_blocked_by_hub_loan
from backend.planner.heuristics._raid_cargo import _planet_next_build_reserve

HUB_CONVOY_PREFIX: str = "Hub convoy:"
_COORDS_TRIPLE_RE = re.compile(r"(\d{1,2}:\d{1,3}:\d{1,2})", re.ASCII)
_SHIP_TOKEN_RE = re.compile(r"\b(\d{1,9})\s*x\s*(s\d{1,3})\b", re.IGNORECASE | re.ASCII)
_RESOURCE_KEYS: tuple[str, ...] = ("pig_iron", "metal", "kryptonite", "spice")
_ALLOWED_HULL_KEYS: frozenset[str] = frozenset({"s1", "s2", "s3", "s11"})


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
    if val >= 100_000:
        return f"{val / 1_000_000.0:.1f}M"
    if val >= 1_000:
        return f"{val / 1_000.0:.1f}k"
    return str(val)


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


def _in_flight_convoy_origins(state: GameState, norm_hub: str) -> set[str]:
    active = state.active_planet()
    active_coords = normalize_coords(_safe_strategy_str(active.coords)) if active is not None else ""
    origins: set[str] = set()
    for job in state.active_queues or ():
        if not is_in_flight_fleet_job(job):
            continue
        q_name = _safe_strategy_str(getattr(job, "name", ""))
        q_det = _safe_strategy_str(getattr(job, "detail", "")).lower()
        if "return" in q_det or "↩" in q_name:
            continue
        q_comb_low = f"{q_name} {q_det}".lower()
        if "transport" not in q_comb_low and "hub convoy" not in q_comb_low:
            continue
        m_dest = _COORDS_TRIPLE_RE.search(q_name) or _COORDS_TRIPLE_RE.search(q_det)
        if m_dest is None or normalize_coords(m_dest.group(1)) != norm_hub:
            continue
        orig_c = normalize_coords(_safe_strategy_str(getattr(job, "origin_coords", ""))) or active_coords
        if orig_c:
            origins.add(orig_c)
    return origins


def _collect_p1_transport_commitments(
    p1_transports: Sequence[PlannedAction],
) -> tuple[dict[int, dict[str, int]], dict[int, list[int]]]:
    ships_by_pid: dict[int, dict[str, int]] = {}
    res_by_pid: dict[int, list[int]] = {}
    for act in p1_transports:
        if act.kind != "TRANSPORT" or act.planet_id <= 0:
            continue
        buf = res_by_pid.setdefault(act.planet_id, [0, 0, 0, 0])
        buf[0] += max(0, _safe_strategy_int(act.cost.pig_iron, 0))
        buf[1] += max(0, _safe_strategy_int(act.cost.metal, 0))
        buf[2] += max(0, _safe_strategy_int(act.cost.kryptonite, 0))
        buf[3] += max(0, _safe_strategy_int(act.cost.spice, 0))
        parsed_ships = hub_convoy_reason_ships(act.reason)
        if parsed_ships:
            s_buf = ships_by_pid.setdefault(act.planet_id, {})
            for sk, qty in parsed_ships.items():
                s_buf[sk] = s_buf.get(sk, 0) + qty
    return ships_by_pid, res_by_pid


def _uncommitted_colony_ships(
    planet: PlanetState,
    p1_ships: Mapping[str, int],
    raid_ships: Mapping[str, int],
) -> dict[str, int]:
    out: dict[str, int] = {}
    for sk, raw_cnt in (planet.ships or {}).items():
        cnt = max(0, _safe_strategy_int(raw_cnt, 0))
        left = cnt - max(0, p1_ships.get(sk, 0)) - max(0, raid_ships.get(sk, 0))
        if left > 0:
            out[sk] = left
    return out


def _colony_surplus_and_reserve(
    planet: PlanetState,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
    p1_res_used: Sequence[int],
    spice_floor: int,
    *,
    reserve_local_starbase: bool = False,
) -> tuple[int, int, int, int, str]:
    resv = _planet_next_build_reserve(planet, existing_plan, priority_resource_need)
    label = _planet_next_build_label(planet, existing_plan, priority_resource_need)
    resv_m = max(0, resv.metal)
    resv_k = max(0, resv.kryptonite)
    resv_s = max(0, resv.spice)
    if reserve_local_starbase:
        resv_m += int(STARBASE_RECIPE[1])
        resv_k += int(STARBASE_RECIPE[2])
        resv_s += int(STARBASE_RECIPE[3])
        label = f"{label} + s16" if label else "Imperial starbase"
    avail_m = max(0, _safe_strategy_int(planet.resources.metal, 0)) - max(0, p1_res_used[1])
    avail_k = max(0, _safe_strategy_int(planet.resources.kryptonite, 0)) - max(0, p1_res_used[2])
    avail_s = max(0, _safe_strategy_int(planet.resources.spice, 0)) - max(0, p1_res_used[3])
    surp_m = max(0, avail_m - resv_m)
    surp_k = max(0, avail_k - resv_k)
    surp_s = max(0, avail_s - resv_s - spice_floor)
    kept_total = resv_m + resv_k + resv_s + spice_floor
    return surp_m, surp_k, surp_s, kept_total, label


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
    parts: list[str] = []
    if load_res.metal > 0:
        parts.append(f"{_fmt_convoy_amt(load_res.metal)} Metal")
    if load_res.kryptonite > 0:
        parts.append(f"{_fmt_convoy_amt(load_res.kryptonite)} Kryptonite")
    if load_res.spice > 0:
        parts.append(f"{_fmt_convoy_amt(load_res.spice)} Spice")
    keep_note = (
        f", keeps {_fmt_convoy_amt(kept_total)} for {build_label}"
        if build_label
        else f", keeps {_fmt_convoy_amt(spice_floor)} Spice floor"
    )
    ship_desc = ", ".join(f"{chosen_ships[k]}x {k}" for k in TRANSPORT_HULL_NAMING_ORDER if chosen_ships.get(k, 0) > 0)
    rph_note = ""
    if flight_s > 0.0 and rph > 0.0:
        dur_txt = format_flight_duration(flight_s)
        rph_txt = catalog.fmt_compact_int(round(rph), grouped=True)
        rph_note = f" ({dur_txt} RT · {rph_txt} res/h)"
    return (
        f"{HUB_CONVOY_PREFIX} {_fmt_convoy_amt(load_tot)} ({', '.join(parts)}) "
        f"from [{norm_orig}]{keep_note} [{ship_desc}]{rph_note}"
    )


def _build_colony_convoy(
    state: GameState,
    planet: PlanetState,
    hub_id: int,
    hub_name: str,
    norm_hub: str,
    existing_plan: Sequence[PlannedAction],
    priority_resource_need: Mapping[int, object] | None,
    p1_res_used: Sequence[int],
    p1_ships: Mapping[str, int],
    raid_ships: Mapping[str, int],
    limits: tuple[int, int, int, int],
    *,
    reserve_local_starbase: bool = False,
) -> PlannedAction | None:
    spice_floor, min_load, fuel_resv, miner_spec = limits
    norm_orig = normalize_coords(_safe_strategy_str(planet.coords))
    if not norm_orig:
        return None
    surp_m, surp_k, surp_s, kept_total, build_label = _colony_surplus_and_reserve(
        planet,
        existing_plan,
        priority_resource_need,
        p1_res_used,
        spice_floor,
        reserve_local_starbase=reserve_local_starbase,
    )
    if surp_m + surp_k + surp_s < max(1, min_load):
        return None
    rem_ships = _uncommitted_colony_ships(planet, p1_ships, raid_ships)
    avail_hulls = hub_convoy_hulls_available(rem_ships, planet.ships)
    if not avail_hulls:
        return None
    max_cap = fleet_cargo_capacity(avail_hulls, miner_spec_level=miner_spec)
    hold_fuel_buf = min(max_cap // 10, max(fuel_resv, int(max_cap * 0.03))) if max_cap > 0 else 0
    usable_cap = max(0, max_cap - hold_fuel_buf)
    if usable_cap <= 0:
        return None
    packed = _pack_resource_budget({"pig_iron": 0, "metal": surp_m, "kryptonite": surp_k, "spice": surp_s}, usable_cap)
    load_res = Resources(0, packed["metal"], packed["kryptonite"], packed["spice"])
    load_tot = load_res.metal + load_res.kryptonite + load_res.spice
    if load_tot <= 0:
        return None
    chosen_ships = load_hub_convoy_hulls(
        avail_hulls, load_tot, lambda key: fleet_cargo_capacity({key: 1}, miner_spec_level=miner_spec)
    )
    if not chosen_ships:
        return None
    flight_s = estimate_fleet_flight_seconds(
        norm_orig, norm_hub, chosen_ships, researches=state.researches, round_trip=True
    )
    rph = flight_slot_value_per_hour(load_tot, flight_s)
    reason = _build_convoy_reason(
        load_res, load_tot, norm_orig, kept_total, build_label, spice_floor, chosen_ships, flight_s=flight_s, rph=rph
    )
    return PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=planet.planet_id,
        planet_coords=norm_orig,
        target_id=hub_id,
        target_level=None,
        target_name=f"Transport -> {norm_hub} ({hub_name})",
        cost=load_res,
        missing=Resources(),
        reason=reason,
        executable_now=True,
    )


def plan_hub_convoys(
    state: GameState,
    cfg: StrategyConfig,
    existing_plan: Sequence[PlannedAction] = (),
    *,
    priority_resource_need: Mapping[int, object] | None = None,
    p1_transports: Sequence[PlannedAction] = (),
    raid_ships_by_pid: Mapping[int, Mapping[str, int]] | None = None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Plan `P2 TRANSPORT` convoys carrying excess Metal, Kryptonite, and Spice to the hub."""
    if not bool(getattr(cfg, "hub_convoy_enabled", True)) or not bool(getattr(cfg, "allow_transport", False)):
        return []
    if not bool(getattr(cfg, "allow_multi_planet", True)) or not program_unlock_active(state, cfg):
        return []
    hub = select_hub_planet(state)
    norm_hub = normalize_coords(_safe_strategy_str(hub.coords)) if hub is not None else ""
    if hub is None or not norm_hub:
        return []
    limits = (
        max(0, _safe_strategy_int(getattr(cfg, "hub_convoy_spice_floor", 100_000), 100_000)),
        max(0, _safe_strategy_int(getattr(cfg, "hub_convoy_min_load", 400_000), 400_000)),
        max(500, _safe_strategy_int(getattr(cfg, "fleet_save_fuel_reserve_spice", 500), 500)),
        _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0),
    )
    hub_name = _safe_strategy_str(getattr(hub, "name", "Hub")) or "Hub"
    inflight_origins = _in_flight_convoy_origins(state, norm_hub)
    loan_blocked = convoy_blocked_by_hub_loan(state, cfg, hub=hub, p1_transports=p1_transports, now_ts=now_ts)
    p1_ships_map, p1_res_map = _collect_p1_transport_commitments(p1_transports)
    raid_map = raid_ships_by_pid or {}
    local_s16_pids = idle_colony_shipyard_pids(state, cfg, hub_pid=hub.planet_id)
    out: list[PlannedAction] = []
    for planet in state.planets or ():
        if planet.planet_id == hub.planet_id or _norm_planet_type(planet) in ("raid", "asteroid"):
            continue
        if planet.planet_id in loan_blocked or normalize_coords(_safe_strategy_str(planet.coords)) in inflight_origins:
            continue
        act = _build_colony_convoy(
            state,
            planet,
            hub.planet_id,
            hub_name,
            norm_hub,
            existing_plan,
            priority_resource_need,
            p1_res_map.get(planet.planet_id, (0, 0, 0, 0)),
            p1_ships_map.get(planet.planet_id, {}),
            raid_map.get(planet.planet_id, {}),
            limits,
            reserve_local_starbase=planet.planet_id in local_s16_pids,
        )
        if act is not None:
            out.append(act)
    return out


def summarize_hub_convoy(
    state: GameState | None,
    config: StrategyConfig | None = None,
    *,
    actions: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> dict[str, object]:
    """Summarize 24h executed hub convoys and non-hub colonies currently waiting to ship surplus."""
    sent: dict[str, int] = dict.fromkeys(_RESOURCE_KEYS, 0)
    flights_24h = 0
    rs = getattr(state, "raid_stats", None) if state is not None else None
    raw_hc = rs.get("hub_convoy") if isinstance(rs, Mapping) else None
    if isinstance(raw_hc, Mapping):
        flights_24h = max(0, _safe_strategy_int(raw_hc.get("flights_24h"), 0))
        raw_sent = raw_hc.get("sent_24h")
        if isinstance(raw_sent, Mapping):
            for rk in _RESOURCE_KEYS:
                sent[rk] = max(0, _safe_strategy_int(raw_sent.get(rk), 0))

    cfg = config or StrategyConfig()
    waiting_colonies = 0
    if state is not None and bool(getattr(cfg, "hub_convoy_enabled", True)) and program_unlock_active(state, cfg):
        hub = select_hub_planet(state)
        if hub is not None:
            spice_floor = max(0, _safe_strategy_int(getattr(cfg, "hub_convoy_spice_floor", 100_000), 100_000))
            min_load = max(0, _safe_strategy_int(getattr(cfg, "hub_convoy_min_load", 400_000), 400_000))
            convoy_by_pid = {act.planet_id: act for act in actions if is_hub_convoy_action(act)}
            p1_tr = [act for act in actions if act.kind == "TRANSPORT" and not is_hub_convoy_action(act)]
            _, p1_res_map = _collect_p1_transport_commitments(p1_tr)
            local_s16_pids = idle_colony_shipyard_pids(state, cfg, hub_pid=hub.planet_id)
            loan_blocked = convoy_blocked_by_hub_loan(state, cfg, hub=hub, p1_transports=p1_tr, now_ts=now_ts)
            for planet in state.planets or ():
                if (
                    planet.planet_id == hub.planet_id
                    or planet.planet_id in loan_blocked
                    or _norm_planet_type(planet) in ("raid", "asteroid")
                ):
                    continue
                surp_m, surp_k, surp_s, _kept, _lbl = _colony_surplus_and_reserve(
                    planet,
                    actions,
                    None,
                    p1_res_map.get(planet.planet_id, (0, 0, 0, 0)),
                    spice_floor,
                    reserve_local_starbase=planet.planet_id in local_s16_pids,
                )
                surp_tot = surp_m + surp_k + surp_s
                if surp_tot < min_load:
                    continue
                planned_act = convoy_by_pid.get(planet.planet_id)
                if planned_act is None or not planned_act.executable_now:
                    waiting_colonies += 1
                    continue
                planned_load = planned_act.cost.metal + planned_act.cost.kryptonite + planned_act.cost.spice
                if (surp_tot - planned_load) >= min_load:
                    waiting_colonies += 1

    return {"flights_24h": flights_24h, "sent_24h": sent, "waiting_colonies": waiting_colonies}


__all__ = [
    "HUB_CONVOY_PREFIX",
    "hub_convoy_reason_ships",
    "is_hub_convoy_action",
    "plan_hub_convoys",
    "summarize_hub_convoy",
]
