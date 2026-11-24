"""Hub-as-lender P1 supply loans: colony candidate selection, ranking, and dispatch."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import re

from backend.combat.cargo import fleet_cargo_capacity, pack_transport_cargo, select_transport_ships
from backend.combat.flight import (
    estimate_fleet_flight_seconds,
    estimate_resource_per_hour,
    format_flight_duration,
    normalize_coords,
)
from backend.core import catalog
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.core.transport_hulls import TRANSPORT_HULL_NAMING_ORDER, transport_hulls_available
from backend.planner._starbase_capacity import STARBASE_CAPACITY_PREFIX
from backend.planner._starbase_counts import is_active_construction_status, job_on_planet
from backend.planner.eta import compute_action_eta
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_str
from backend.planner.heuristics._hub_lender_pool import (
    HUB_LOAN_PREFIX as HUB_LOAN_PREFIX,
)
from backend.planner.heuristics._hub_lender_pool import (
    compute_hub_horizon_reserve as compute_hub_horizon_reserve,
)
from backend.planner.heuristics._hub_lender_pool import (
    compute_hub_lendable_resources as compute_hub_lendable_resources,
)
from backend.planner.heuristics._hub_lender_pool import (
    hub_loan_cooldown_active as hub_loan_cooldown_active,
)
from backend.planner.heuristics._hub_lender_pool import (
    in_flight_hub_loan_dests as in_flight_hub_loan_dests,
)
from backend.planner.heuristics._hub_lender_pool import (
    is_hub_lender_qualified as is_hub_lender_qualified,
)
from backend.planner.heuristics._hub_lender_pool import (
    is_hub_loan_action as is_hub_loan_action,
)
from backend.planner.heuristics._hub_lender_pool import (
    resolve_now_ts,
)
from backend.planner.heuristics._hub_lender_pool import (
    summarize_hub_lender as summarize_hub_lender,
)
from backend.planner.heuristics._transport_helpers import _DonorPools

_LOAN_BUFFER_MULT: float = 1.03
_BUILDER_READY_WINDOW_S: float = 600.0
_PAYBACK_DAYS_RE = re.compile(r"\(payback\s+([0-9]+(?:\.[0-9]+)?)d\)", re.IGNORECASE | re.ASCII)
_RES_DISPLAY: tuple[tuple[str, str], ...] = (
    ("pig_iron", "Pig iron"),
    ("metal", "Metal"),
    ("kryptonite", "Kryptonite"),
    ("spice", "Spice"),
)


@dataclass(frozen=True)
class _LenderCandidate:
    dest: PlanetState
    step: PlannedAction
    is_capacity: bool
    payback_days: float | None
    step_label: str
    want: Resources
    dest_free: Resources
    wait_hours: float
    infinite_wait: bool
    saved_hours: float
    cargo_tot: int


def _fmt_loan_amt(value: int) -> str:
    val = max(0, int(value))
    if val >= 100_000:
        return f"{val / 1_000_000.0:.2f}M"
    if val >= 1_000:
        return f"{val / 1_000.0:.1f}k"
    return str(val)


def _builder_ready_within(
    state: GameState,
    dest: PlanetState,
    existing_plan: Sequence[PlannedAction],
    ref_now: float,
) -> bool:
    for act in existing_plan:
        if act.planet_id == dest.planet_id and act.priority in ("P0", "P1") and act.kind == "BUILD":
            if act.executable_now:
                return False
    seen_finite_job = False
    for job in state.active_queues or ():
        if _safe_strategy_str(getattr(job, "category", "")).strip().lower() != "building":
            continue
        if not job_on_planet(state, dest, job):
            continue
        rem = getattr(job, "remaining_seconds", None)
        rem_s: float | None
        if rem is not None and math.isfinite(float(rem)):
            rem_s = max(0.0, float(rem))
        else:
            fin = _safe_strategy_float(getattr(job, "finish_ts", 0.0), 0.0)
            rem_s = max(0.0, fin - ref_now) if fin > 0.0 else None
        if rem_s is None or rem_s > _BUILDER_READY_WINDOW_S:
            return False
        seen_finite_job = True
    is_active = state.active_planet_id is None or dest.planet_id == state.active_planet_id
    if is_active and not seen_finite_job:
        for off in dest.building_offers or ():
            if is_active_construction_status(getattr(off, "status_text", "")):
                return False
    return True


def _eligible_colony_step(
    dest: PlanetState,
    existing_plan: Sequence[PlannedAction],
    *,
    max_payback_days: float,
) -> tuple[PlannedAction, bool, float | None, str] | None:
    best: tuple[PlannedAction, bool, float | None, str] | None = None
    for act in existing_plan:
        if act.planet_id != dest.planet_id or act.priority != "P1":
            continue
        if act.kind not in ("BUILD", "WAIT_RESOURCES") or act.executable_now or act.missing.is_zero():
            continue
        rsn = _safe_strategy_str(act.reason)
        is_cap = rsn.startswith(STARBASE_CAPACITY_PREFIX)
        m_pb = _PAYBACK_DAYS_RE.search(rsn)
        pb_days = float(m_pb.group(1)) if m_pb else None
        if not is_cap and max_payback_days > 0.0 and pb_days is not None and pb_days > max_payback_days:
            continue
        base_name = _safe_strategy_str(act.target_name).strip() or "Upgrade"
        label = f"{base_name} {int(act.target_level)}" if act.target_level else base_name
        cand = (act, is_cap, pb_days, label)
        if is_cap:
            return cand
        if best is None:
            best = cand
    return best


def _dest_free_storage(dest: PlanetState, step: PlannedAction) -> Resources:
    cap_ratio = 0.85
    cost_vals = (step.cost.pig_iron, step.cost.metal, step.cost.kryptonite, step.cost.spice)
    sto_vals = (dest.storage.pig_iron, dest.storage.metal, dest.storage.kryptonite, dest.storage.spice)
    cur_vals = (dest.resources.pig_iron, dest.resources.metal, dest.resources.kryptonite, dest.resources.spice)
    for pos in range(4):
        cap = max(0, sto_vals[pos])
        if cap > 0 and cost_vals[pos] > cap * 0.85 and cost_vals[pos] <= cap:
            cap_ratio = max(cap_ratio, min(0.98, (cost_vals[pos] / float(cap)) + 0.02))
    miss_vals = (step.missing.pig_iron, step.missing.metal, step.missing.kryptonite, step.missing.spice)
    free: list[int] = []
    for pos in range(4):
        if sto_vals[pos] > 0:
            free.append(max(0, int(sto_vals[pos] * cap_ratio) - max(0, cur_vals[pos])))
        else:
            free.append(max(0, math.ceil(miss_vals[pos] * _LOAN_BUFFER_MULT)))
    return Resources(*free)


def _loan_want(missing: Resources) -> Resources:
    return Resources(
        pig_iron=math.ceil(missing.pig_iron * _LOAN_BUFFER_MULT) if missing.pig_iron > 0 else 0,
        metal=math.ceil(missing.metal * _LOAN_BUFFER_MULT) if missing.metal > 0 else 0,
        kryptonite=math.ceil(missing.kryptonite * _LOAN_BUFFER_MULT) if missing.kryptonite > 0 else 0,
        spice=math.ceil(missing.spice * _LOAN_BUFFER_MULT) if missing.spice > 0 else 0,
    )


def _evaluate_lender_candidate(
    state: GameState,
    hub: PlanetState,
    dest: PlanetState,
    lendable: Resources,
    hub_ships: Mapping[str, int],
    max_cap: int,
    found: tuple[PlannedAction, bool, float | None, str],
    *,
    miner_spec: int,
) -> _LenderCandidate | None:
    step, is_cap, pb_days, step_label = found
    want = _loan_want(step.missing)
    dest_free = _dest_free_storage(dest, step)
    cargo_c = pack_transport_cargo(want, lendable, dest_free, max_cap)
    cargo_tot = cargo_c.pig_iron + cargo_c.metal + cargo_c.kryptonite + cargo_c.spice
    if cargo_tot <= 0 or (cargo_tot < 500 and cargo_tot < step.missing.total()):
        return None
    ships_c = select_transport_ships(hub_ships, cargo_tot, miner_spec_level=miner_spec)
    if not ships_c:
        return None
    eta = compute_action_eta(state, step)
    raw_wait = eta.get("wait_hours")
    infinite_wait = (
        raw_wait is None
        or isinstance(raw_wait, bool)
        or not isinstance(raw_wait, (int, float))
        or not math.isfinite(float(raw_wait))
    )
    wait_h = float("inf") if infinite_wait else max(0.0, float(raw_wait))  # type: ignore[arg-type]
    if not infinite_wait and wait_h <= 0.0:
        return None
    flight_s = estimate_fleet_flight_seconds(
        hub.coords, dest.coords, ships_c, researches=state.researches, round_trip=True
    )
    if not infinite_wait and (flight_s / 3600.0) >= wait_h - 1e-6:
        return None
    saved_h = 999.0 if infinite_wait else max(0.0, wait_h - (flight_s / 7200.0))
    return _LenderCandidate(
        dest=dest,
        step=step,
        is_capacity=is_cap,
        payback_days=pb_days,
        step_label=step_label,
        want=want,
        dest_free=dest_free,
        wait_hours=wait_h,
        infinite_wait=infinite_wait,
        saved_hours=saved_h,
        cargo_tot=cargo_tot,
    )


def _format_loan_action(
    state: GameState,
    hub: PlanetState,
    cand: _LenderCandidate,
    cargo: Resources,
    chosen_ships: Mapping[str, int],
    *,
    flight_s: float,
    reserve_starbases: int,
) -> PlannedAction:
    norm_dest = normalize_coords(cand.dest.coords)
    parts = [f"{_fmt_loan_amt(val)} {label}" for rk, label in _RES_DISPLAY if (val := getattr(cargo, rk)) > 0]
    ship_desc = ", ".join(f"{chosen_ships[k]}x {k}" for k in TRANSPORT_HULL_NAMING_ORDER if chosen_ships.get(k, 0) > 0)
    cargo_tot = cargo.total()
    dur_txt = format_flight_duration(flight_s)
    rph_txt = catalog.fmt_compact_int(round(estimate_resource_per_hour(cargo_tot, flight_s)), grouped=True)
    sb_word = "starbase" if reserve_starbases == 1 else "starbases"
    if cand.infinite_wait:
        save_txt = "unblocks idle builder"
    else:
        saved_h = max(0.0, cand.wait_hours - flight_s / 7200.0)
        save_txt = f"saves {saved_h:.1f} h of builder time"
    reason = (
        f"{HUB_LOAN_PREFIX} {', '.join(parts)} to [{norm_dest}] for {cand.step_label} "
        f"({save_txt}; hub keeps {reserve_starbases} {sb_word} of stock) "
        f"[{ship_desc}] ({dur_txt} RT · {rph_txt} res/h)"
    )
    return PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=hub.planet_id,
        planet_coords=_safe_strategy_str(hub.coords),
        target_id=cand.dest.planet_id,
        target_level=None,
        target_name=f"Transport -> {norm_dest} ({cand.dest.name})",
        cost=cargo,
        missing=Resources(),
        reason=reason,
        executable_now=True,
    )


def plan_hub_lender_loans(
    state: GameState,
    cfg: StrategyConfig,
    hub: PlanetState,
    normal_planets: Sequence[PlanetState],
    existing_plan: Sequence[PlannedAction],
    pools: _DonorPools,
    *,
    inbound_coords: set[str],
    exclude_pids: set[int] | frozenset[int],
    miner_spec: int,
    now_ts: float | None = None,
) -> tuple[list[PlannedAction], set[int]]:
    """Plan prioritized `P1 TRANSPORT` hub loans and deduct used cargo/hulls from `pools`."""
    reserve_s16, horizon_reserve = compute_hub_horizon_reserve(
        state, hub, cfg, existing_plan=existing_plan, now_ts=now_ts
    )
    lendable = compute_hub_lendable_resources(hub, cfg, existing_plan=existing_plan, horizon_reserve=horizon_reserve)
    hub_ships = transport_hulls_available(hub.ships)
    pools.lend_rem.pop(hub.planet_id, None)
    if hub_ships and not lendable.is_zero():
        pools.ships_rem[hub.planet_id] = dict(hub_ships)
        pools.surplus_rem[hub.planet_id] = [lendable.pig_iron, lendable.metal, lendable.kryptonite, lendable.spice]
    else:
        pools.ships_rem.pop(hub.planet_id, None)
        pools.surplus_rem.pop(hub.planet_id, None)
        return [], set()

    max_cap = fleet_cargo_capacity(hub_ships, miner_spec_level=miner_spec)
    max_pb = max(0.0, _safe_strategy_float(getattr(cfg, "payback_window_days", 14.0), 14.0))
    ref_now = resolve_now_ts(state, now_ts)
    candidates: list[_LenderCandidate] = []
    for dest in normal_planets:
        if dest.planet_id == hub.planet_id or dest.planet_id in exclude_pids:
            continue
        norm_dest = normalize_coords(dest.coords)
        if (
            not norm_dest
            or norm_dest in inbound_coords
            or not _builder_ready_within(state, dest, existing_plan, ref_now)
        ):
            continue
        found = _eligible_colony_step(dest, existing_plan, max_payback_days=max_pb)
        if found is not None:
            cand = _evaluate_lender_candidate(
                state, hub, dest, lendable, hub_ships, max_cap, found, miner_spec=miner_spec
            )
            if cand is not None:
                candidates.append(cand)

    candidates.sort(
        key=lambda c: (
            0 if c.is_capacity else 1,
            c.payback_days if c.payback_days is not None else float("inf"),
            -(c.saved_hours / max(1, c.cargo_tot)),
            -c.cargo_tot,
            c.dest.planet_id,
        )
    )
    loans: list[PlannedAction] = []
    served_pids: set[int] = set()
    for cand in candidates:
        rem_ships = pools.ships_rem.get(hub.planet_id, {})
        rem_surp = pools.surplus_rem.get(hub.planet_id, [0, 0, 0, 0])
        rem_cap = fleet_cargo_capacity(rem_ships, miner_spec_level=miner_spec)
        if rem_cap <= 0 or sum(rem_surp) <= 0:
            break
        cargo = pack_transport_cargo(cand.want, Resources(*rem_surp), cand.dest_free, rem_cap)
        cargo_tot = cargo.total()
        if cargo_tot <= 0 or (cargo_tot < 500 and cargo_tot < cand.step.missing.total()):
            continue
        chosen_ships = select_transport_ships(rem_ships, cargo_tot, miner_spec_level=miner_spec)
        if not chosen_ships:
            continue
        flight_s = estimate_fleet_flight_seconds(
            hub.coords, cand.dest.coords, chosen_ships, researches=state.researches, round_trip=True
        )
        if not cand.infinite_wait and (flight_s / 3600.0) >= cand.wait_hours - 1e-6:
            continue
        for sk, qty in chosen_ships.items():
            left = max(0, rem_ships.get(sk, 0) - qty)
            if left > 0:
                rem_ships[sk] = left
            else:
                rem_ships.pop(sk, None)
        rem_surp[0] = max(0, rem_surp[0] - cargo.pig_iron)
        rem_surp[1] = max(0, rem_surp[1] - cargo.metal)
        rem_surp[2] = max(0, rem_surp[2] - cargo.kryptonite)
        rem_surp[3] = max(0, rem_surp[3] - cargo.spice)
        loans.append(
            _format_loan_action(state, hub, cand, cargo, chosen_ships, flight_s=flight_s, reserve_starbases=reserve_s16)
        )
        served_pids.add(cand.dest.planet_id)
    return loans, served_pids


__all__ = [
    "HUB_LOAN_PREFIX",
    "compute_hub_horizon_reserve",
    "compute_hub_lendable_resources",
    "hub_loan_cooldown_active",
    "in_flight_hub_loan_dests",
    "is_hub_lender_qualified",
    "is_hub_loan_action",
    "plan_hub_lender_loans",
    "summarize_hub_lender",
]
