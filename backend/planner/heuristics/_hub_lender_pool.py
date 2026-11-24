"""Hub horizon reserve, lendable stock, convoy hysteresis, and dashboard summary for `hub_lender`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.model import GameState, PlanetState, PlannedAction, Resources, is_in_flight_fleet_job
from backend.planner._starbase_counts import WEAPONS_FACTORY_ID, _PlanetProto, select_hub_planet
from backend.planner.heuristics._common import (
    _norm_planet_type,
    _safe_strategy_float,
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._hub_lender_reserve import (
    compute_hub_horizon_reserve as compute_hub_horizon_reserve,
)
from backend.planner.heuristics._hub_lender_reserve import (
    compute_hub_horizon_reserve_details as compute_hub_horizon_reserve_details,
)
from backend.planner.heuristics._hub_lender_reserve import (
    resolve_now_ts as resolve_now_ts,
)
from backend.planner.heuristics._transport_helpers import _collect_p01_reserved_by_planet

HUB_LOAN_PREFIX: str = "Hub loan:"
_RESOURCE_KEYS: tuple[str, ...] = ("pig_iron", "metal", "kryptonite", "spice")


def is_hub_loan_action(act: PlannedAction) -> bool:
    """Return True when `act` is a Hub lender `P1 TRANSPORT` action."""
    return act.kind == "TRANSPORT" and _safe_strategy_str(act.reason).startswith(HUB_LOAN_PREFIX)


def _res_to_dict(res: Resources) -> dict[str, int]:
    return {
        "pig_iron": max(0, int(res.pig_iron)),
        "metal": max(0, int(res.metal)),
        "kryptonite": max(0, int(res.kryptonite)),
        "spice": max(0, int(res.spice)),
    }


def is_hub_lender_qualified(state: GameState | None, cfg: StrategyConfig) -> tuple[PlanetState | None, bool]:
    """Return `(hub, active)` when `hub_lender_enabled` and hub `b9 >= starbase_min_weapons_factory_level`."""
    if state is None or not bool(getattr(cfg, "hub_lender_enabled", True)):
        return None, False
    hub_proto = select_hub_planet(state)
    if hub_proto is None:
        return None, False
    hub = next((p for p in (state.planets or ()) if p.planet_id == int(hub_proto.planet_id)), None)
    if hub is None or _norm_planet_type(hub) in ("raid", "asteroid"):
        return hub, False
    min_wf = max(1, _safe_strategy_int(getattr(cfg, "starbase_min_weapons_factory_level", 13), 13))
    return hub, max(0, hub.building_level(WEAPONS_FACTORY_ID)) >= min_wf


def compute_hub_lendable_resources(
    hub: PlanetState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    horizon_reserve: Resources | None = None,
) -> Resources:
    """Return `stock - P0/P1 needs - horizon_reserve - cushion - fuel` across all 4 resources."""
    filtered_plan = [
        act
        for act in existing_plan
        if not (act.kind == "RESEARCH" and "running" in _safe_strategy_str(act.reason).lower())
    ]
    resv = _collect_p01_reserved_by_planet(filtered_plan).get(hub.planet_id, [0, 0, 0, 0])
    h_resv = horizon_reserve or Resources()
    h_vals = (max(0, h_resv.pig_iron), max(0, h_resv.metal), max(0, h_resv.kryptonite), max(0, h_resv.spice))
    cur_vals = (
        max(0, _safe_strategy_int(hub.resources.pig_iron, 0)),
        max(0, _safe_strategy_int(hub.resources.metal, 0)),
        max(0, _safe_strategy_int(hub.resources.kryptonite, 0)),
        max(0, _safe_strategy_int(hub.resources.spice, 0)),
    )
    sto_vals = (
        max(0, _safe_strategy_int(hub.storage.pig_iron, 0)),
        max(0, _safe_strategy_int(hub.storage.metal, 0)),
        max(0, _safe_strategy_int(hub.storage.kryptonite, 0)),
        max(0, _safe_strategy_int(hub.storage.spice, 0)),
    )
    fuel_reserve = max(500, _safe_strategy_int(getattr(cfg, "fleet_save_fuel_reserve_spice", 500), 500))
    lend: list[int] = []
    for idx in range(4):
        near_cap = sto_vals[idx] > 0 and (cur_vals[idx] * 100) >= (sto_vals[idx] * 85)
        cushion = 0 if near_cap else min(cur_vals[idx] // 10, 5_000)
        extra = fuel_reserve if idx == 3 else 0
        lend.append(max(0, cur_vals[idx] - resv[idx] - h_vals[idx] - cushion - extra))
    return Resources(*lend)


def in_flight_hub_loan_dests(state: GameState, norm_hub: str) -> set[str]:
    """Return normalized destination coords of outbound `TRANSPORT` flights leaving `norm_hub`."""
    if not norm_hub:
        return set()
    active = state.active_planet()
    active_c = normalize_coords(_safe_strategy_str(active.coords)) if active is not None else ""
    dests: set[str] = set()
    for job in state.active_queues or ():
        if not is_in_flight_fleet_job(job):
            continue
        q_name = _safe_strategy_str(getattr(job, "name", ""))
        q_det = _safe_strategy_str(getattr(job, "detail", "")).lower()
        if "return" in q_det or "↩" in q_name or "rück" in q_det or "rueck" in q_det:
            continue
        q_comb = f"{q_name} {q_det}".lower()
        if "transport" not in q_comb and "hub loan" not in q_comb:
            continue
        orig_c = normalize_coords(_safe_strategy_str(getattr(job, "origin_coords", ""))) or active_c
        if orig_c != norm_hub:
            continue
        dest_part = (
            q_name.split("→", 1)[1] if "→" in q_name else (q_name.split("->", 1)[1] if "->" in q_name else q_name)
        )
        dest_c = normalize_coords(extract_coords_from_text(dest_part) or extract_coords_from_text(q_name))
        if dest_c and dest_c != norm_hub:
            dests.add(dest_c)
    return dests


def hub_loan_cooldown_active(
    state: GameState,
    planet: PlanetState,
    cfg: StrategyConfig,
    *,
    hub_id: int,
    p1_transports: Sequence[PlannedAction],
    in_flight_loan_dests: set[str],
    now_ts: float | None = None,
) -> bool:
    """Return True when convoy from `planet` is paused by an inbound, planned, or recent hub loan."""
    norm_c = normalize_coords(_safe_strategy_str(planet.coords))
    if norm_c and norm_c in in_flight_loan_dests:
        return True
    for act in p1_transports:
        if not is_hub_loan_action(act) or act.planet_id != hub_id:
            continue
        if act.target_id == planet.planet_id:
            return True
        if norm_c and normalize_coords(extract_coords_from_text(_safe_strategy_str(act.target_name))) == norm_c:
            return True
    cooldown_s = max(0, _safe_strategy_int(getattr(cfg, "hub_lender_convoy_cooldown_seconds", 3600), 3600))
    if cooldown_s <= 0:
        return False
    rs = getattr(state, "raid_stats", None)
    raw_cd = rs.get("hub_lender_cooldowns") if isinstance(rs, Mapping) else None
    if not isinstance(raw_cd, Mapping):
        return False
    ref_now = resolve_now_ts(state, now_ts)
    for key in (str(planet.planet_id), norm_c):
        if not key or key not in raw_cd:
            continue
        landed_ts = _safe_strategy_float(raw_cd.get(key), 0.0)
        if 0.0 < landed_ts <= ref_now + 60.0 and (ref_now - landed_ts) < float(cooldown_s):
            return True
    return False


def convoy_blocked_by_hub_loan(
    state: GameState,
    cfg: StrategyConfig,
    *,
    hub: _PlanetProto,
    p1_transports: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> set[int]:
    """Return colony `planet_id`s whose hub convoys are paused by inbound, planned, or recent hub loans."""
    norm_hub = normalize_coords(_safe_strategy_str(hub.coords))
    loan_dests = in_flight_hub_loan_dests(state, norm_hub)
    blocked: set[int] = set()
    for planet in state.planets or ():
        if planet.planet_id == hub.planet_id or _norm_planet_type(planet) in ("raid", "asteroid"):
            continue
        if hub_loan_cooldown_active(
            state,
            planet,
            cfg,
            hub_id=int(hub.planet_id),
            p1_transports=p1_transports,
            in_flight_loan_dests=loan_dests,
            now_ts=now_ts,
        ):
            blocked.add(planet.planet_id)
    return blocked


def summarize_hub_lender(
    state: GameState | None,
    config: StrategyConfig | None = None,
    *,
    actions: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> dict[str, object]:
    """Summarize 24h hub loans, 6h convoy churn, live lendable/horizon reserve, and waiting loans."""
    cfg = config or StrategyConfig()
    enabled = bool(getattr(cfg, "hub_lender_enabled", True))
    sent: dict[str, int] = dict.fromkeys(_RESOURCE_KEYS, 0)
    flights_24h = 0
    returned_within_6h = 0
    rs = getattr(state, "raid_stats", None) if state is not None else None
    raw_hl = rs.get("hub_lender") if isinstance(rs, Mapping) else None
    if isinstance(raw_hl, Mapping):
        flights_24h = max(0, _safe_strategy_int(raw_hl.get("flights_24h"), 0))
        returned_within_6h = max(0, _safe_strategy_int(raw_hl.get("returned_within_6h"), 0))
        raw_sent = raw_hl.get("sent_24h")
        if isinstance(raw_sent, Mapping):
            for rk in _RESOURCE_KEYS:
                sent[rk] = max(0, _safe_strategy_int(raw_sent.get(rk), 0))

    lendable = Resources()
    horizon_reserve = Resources()
    reserve_starbases = 0
    reserve_basis = "disabled" if not enabled else "unqualified"
    waiting = 0
    hub, qualified = is_hub_lender_qualified(state, cfg)
    if state is not None and hub is not None and qualified:
        reserve_starbases, horizon_reserve, reserve_basis = compute_hub_horizon_reserve_details(
            state, hub, cfg, existing_plan=actions, now_ts=now_ts
        )
        lendable = compute_hub_lendable_resources(hub, cfg, existing_plan=actions, horizon_reserve=horizon_reserve)
        waiting = sum(1 for a in actions if is_hub_loan_action(a) and not a.executable_now)

    return {
        "enabled": enabled,
        "lendable": _res_to_dict(lendable),
        "horizon_reserve": _res_to_dict(horizon_reserve),
        "reserve_starbases": reserve_starbases,
        "reserve_basis": reserve_basis,
        "flights_24h": flights_24h,
        "sent_24h": sent,
        "waiting": waiting,
        "returned_within_6h": returned_within_6h,
    }


__all__ = [
    "HUB_LOAN_PREFIX",
    "compute_hub_horizon_reserve",
    "compute_hub_lendable_resources",
    "convoy_blocked_by_hub_loan",
    "hub_loan_cooldown_active",
    "in_flight_hub_loan_dests",
    "is_hub_lender_qualified",
    "is_hub_loan_action",
    "resolve_now_ts",
    "summarize_hub_lender",
]
