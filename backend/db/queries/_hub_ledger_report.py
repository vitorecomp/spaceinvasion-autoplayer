"""Full 5-section hub resource ledger report assembly (Sections 1 and 3 + top-level assembly)."""

from __future__ import annotations

from collections.abc import Sequence
import math

from sqlalchemy.orm import Session

from backend.db.queries._hub_ledger_actions import SpendEvent, TransportEvent, load_action_ledger_events
from backend.db.queries._hub_ledger_colonies import (
    add_res_into,
    build_colonies_section,
    build_convoy_lane_section,
    build_spend_shares_section,
)
from backend.db.queries._hub_ledger_inflow import (
    RES_KEYS,
    HubCargoFlightEvent,
    HubShipInflowHour,
    HubShipOrderEvent,
    HubStockPoint,
    build_hub_ship_inflow_hours,
    zero_res,
)
from backend.db.queries._hub_ledger_inflow_db import load_hub_cargo_flights, load_latest_state_context
from backend.db.queries._hub_ledger_snaps import (
    LootReturnEvent,
    PlanetSnapRow,
    integrate_planet_mines,
    load_returned_loot_events,
    load_window_snapshots,
)
from backend.db.repos._helpers import round_ts, to_int

_STARBASE_RECIPE_MKS: tuple[tuple[str, float], ...] = (
    ("metal", 3_000_000.0),
    ("kryptonite", 2_000_000.0),
    ("spice", 500_000.0),
)


def _bucket_hub_transports(
    transports: Sequence[TransportEvent], *, hub_pid: int, b_lo: float, b_hi: float
) -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, dict[str, int]]]:
    convoy_in, loan_in, other_in = zero_res(), zero_res(), zero_res()
    t_out = {t: zero_res() for t in ("hub_lender", "plan_transport", "loan", "other")}
    for tr in transports:
        if tr.dest_pid == hub_pid and b_lo <= tr.arr_ts < b_hi:
            target = convoy_in if tr.tag == "hub_convoy" else (loan_in if tr.tag == "loan" else other_in)
            add_res_into(target, tr.cargo)
        if tr.orig_pid == hub_pid and b_lo <= tr.ts < b_hi:
            add_res_into(t_out[tr.tag if tr.tag in t_out else "other"], tr.cargo)
    return convoy_in, loan_in, other_in, t_out


def _bucket_hub_spends(
    spends: Sequence[SpendEvent], *, hub_pid: int, b_lo: float, b_hi: float
) -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, int], dict[str, int]]:
    idt_in, tx_out, ship_other_out, builds_out, res_out = (
        zero_res(),
        zero_res(),
        zero_res(),
        zero_res(),
        zero_res(),
    )
    for sp in spends:
        if sp.planet_id != hub_pid or not (b_lo <= sp.ts < b_hi):
            continue
        if sp.category == "transmitter_win":
            add_res_into(idt_in, sp.spend)
        elif sp.category == "transmitters":
            add_res_into(tx_out, sp.spend)
        elif sp.category == "other_ships":
            add_res_into(ship_other_out, sp.spend)
        elif sp.category == "builds":
            add_res_into(builds_out, sp.spend)
        elif sp.category == "research":
            add_res_into(res_out, sp.spend)
    return idt_in, tx_out, ship_other_out, builds_out, res_out


def _compute_hour_balances(
    hr: HubShipInflowHour, non_mine_in: dict[str, int], mines_est: dict[str, int], total_out: dict[str, int]
) -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, int], dict[str, float]]:
    delta = {rk: hr.stock_end[rk] - hr.stock_start[rk] for rk in RES_KEYS}
    mines_residual = {rk: delta[rk] - non_mine_in[rk] + total_out[rk] for rk in RES_KEYS}
    total_in_est = {rk: non_mine_in[rk] + mines_est[rk] for rk in RES_KEYS}
    unexplained = {rk: delta[rk] - (total_in_est[rk] - total_out[rk]) for rk in RES_KEYS}
    unexpl_pct = {
        rk: round(
            100.0
            * unexplained[rk]
            / max(1, non_mine_in[rk] + max(0, mines_est[rk]), total_out[rk] + max(0, -mines_est[rk])),
            2,
        )
        for rk in RES_KEYS
    }
    return delta, mines_residual, total_in_est, unexplained, unexpl_pct


def _assemble_hour_balance(
    hr: HubShipInflowHour,
    *,
    in_parts: dict[str, dict[str, int]],
    out_parts: dict[str, dict[str, int]],
    t_out: dict[str, dict[str, int]],
) -> dict[str, object]:
    non_mine_in = {
        rk: (
            sum(
                in_parts[k][rk]
                for k in (
                    "raid_loot",
                    "recycle_loot",
                    "hub_convoy_deliveries",
                    "loans_returned",
                    "other_transports_in",
                    "transmitter_wins",
                )
            )
            + hr.save_cargo_in[rk]
        )
        for rk in RES_KEYS
    }
    t_out_tot = {rk: sum(t_out[tag][rk] for tag in t_out) for rk in RES_KEYS}
    total_out = {
        rk: (
            hr.starbases_spend[rk]
            + sum(out_parts[k][rk] for k in ("transmitters", "other_ships", "hub_builds", "hub_research", "fuel"))
            + t_out_tot[rk]
            + hr.save_cargo_out[rk]
        )
        for rk in RES_KEYS
    }
    mines_est = in_parts["own_mines_and_furnace_est"]
    delta, mines_residual, total_in_est, unexplained, unexpl_pct = _compute_hour_balances(
        hr, non_mine_in, mines_est, total_out
    )
    return {
        "bucket_start": hr.bucket_start,
        "bucket_end": hr.bucket_end,
        "complete": hr.complete,
        "stock_start": dict(hr.stock_start),
        "stock_end": dict(hr.stock_end),
        "in_flight_save_cargo_start": dict(hr.in_flight_cargo_start),
        "in_flight_save_cargo_end": dict(hr.in_flight_cargo_end),
        "in_flow": {
            **in_parts,
            "save_cargo_in": dict(hr.save_cargo_in),
            "own_mines_and_furnace_residual": mines_residual,
            "total_with_mines_est": total_in_est,
        },
        "out_flow": {
            "starbases": dict(hr.starbases_spend),
            "starbases_ordered": hr.starbases_ordered,
            **out_parts,
            "transports_out": {**t_out, "total": t_out_tot},
            "standing_save_cargo": dict(hr.save_cargo_out),
            "total": total_out,
        },
        "stock_delta": delta,
        "unexplained": unexplained,
        "unexplained_pct": unexpl_pct,
        "realized_net_for_ships": dict(hr.realized_net_for_ships),
        "realized_net_for_ships_per_hour": dict(hr.realized_net_for_ships_per_hour),
    }


def _bucket_hour_summary(
    hr: HubShipInflowHour,
    hub_pid: int,
    loots: Sequence[LootReturnEvent],
    spends: Sequence[SpendEvent],
    transports: Sequence[TransportEvent],
    hub_fuel: Sequence[tuple[float, int]],
    hub_snaps: Sequence[PlanetSnapRow],
    *,
    default_r1: int,
    speedup: float,
) -> dict[str, object]:
    b_lo, b_hi = hr.bucket_start, hr.bucket_end
    raid_in, recycle_in = zero_res(), zero_res()
    for lt in loots:
        if lt.origin_pid == hub_pid and b_lo <= lt.return_ts < b_hi:
            add_res_into(raid_in if lt.kind == "raid" else recycle_in, lt.resources)
    convoy_in, loan_in, other_in, t_out = _bucket_hub_transports(transports, hub_pid=hub_pid, b_lo=b_lo, b_hi=b_hi)
    idt_in, tx_out, ship_other_out, builds_out, res_out = _bucket_hub_spends(
        spends, hub_pid=hub_pid, b_lo=b_lo, b_hi=b_hi
    )
    fuel_out = {
        "pig_iron": 0,
        "metal": 0,
        "kryptonite": 0,
        "spice": sum(amt for ts_f, amt in hub_fuel if b_lo <= ts_f < b_hi),
    }
    mines_f = integrate_planet_mines(hub_snaps, t_lo=b_lo, t_hi=b_hi, default_r1=default_r1, speedup=speedup)
    mines_est = {rk: int(round(mines_f[rk])) for rk in RES_KEYS}
    in_parts = {
        "raid_loot": raid_in,
        "recycle_loot": recycle_in,
        "hub_convoy_deliveries": convoy_in,
        "loans_returned": loan_in,
        "other_transports_in": other_in,
        "transmitter_wins": idt_in,
        "own_mines_and_furnace_est": mines_est,
    }
    out_parts = {
        "transmitters": tx_out,
        "other_ships": ship_other_out,
        "hub_builds": builds_out,
        "hub_research": res_out,
        "fuel": fuel_out,
    }
    return _assemble_hour_balance(hr, in_parts=in_parts, out_parts=out_parts, t_out=t_out)


def _hub_starbase_units_row(hr: HubShipInflowHour) -> dict[str, object]:
    eff = hr.effective_stock_end
    units = {rk: round(eff[rk] / req, 3) for rk, req in _STARBASE_RECIPE_MKS}
    pairable = min(units.values())
    short_rk = min(_STARBASE_RECIPE_MKS, key=lambda item: units[item[0]])[0]
    idle_res = {rk: max(0, int(round(eff[rk] - pairable * req))) for rk, req in _STARBASE_RECIPE_MKS}
    idle_units = {rk: round(units[rk] - pairable, 3) for rk, _req in _STARBASE_RECIPE_MKS}
    return {
        "bucket_start": hr.bucket_start,
        "bucket_end": hr.bucket_end,
        "complete": hr.complete,
        "effective_stock_end": {rk: eff[rk] for rk, _ in _STARBASE_RECIPE_MKS},
        "units": units,
        "pairable_units": round(pairable, 3),
        "short_resource": short_rk,
        "idle_resources": idle_res,
        "idle_units": idle_units,
        "starbases_ordered": hr.starbases_ordered,
    }


def _empty_hub_ledger_report(eff_pid: int | None, coords: str, eff_since: float, eff_until: float) -> dict[str, object]:
    return {
        "hub_planet_id": eff_pid,
        "hub_coords": coords,
        "since_ts": eff_since,
        "until_ts": eff_until,
        "hours_duration": 0.0,
        "hub": {"hours": [], "totals": {}},
        "colonies": {"totals": {}, "by_colony": []},
        "hub_starbase_units_hourly": [],
        "spend_shares": {"by_category": {}, "builds_split": {}, "total_spent": {}, "shares_pct": {}},
        "convoy_lane": {"convoy_count": 0, "convoys": []},
    }


def _summarize_hub_hours(
    *,
    eff_pid: int,
    eff_since: float,
    eff_until: float,
    hub_snaps: Sequence[PlanetSnapRow],
    loots: Sequence[LootReturnEvent],
    spends: Sequence[SpendEvent],
    transports: Sequence[TransportEvent],
    hub_fuel: Sequence[tuple[float, int]],
    cargo_flights: Sequence[HubCargoFlightEvent],
    default_r1: int,
    speedup: float,
) -> tuple[list[dict[str, object]], dict[str, object], list[dict[str, object]]]:
    stock_pts = [HubStockPoint(ts=s.ts, stocks=s.stocks) for s in hub_snaps]
    hub_ships = [
        HubShipOrderEvent(ts=sp.ts, spend=sp.spend, starbase_count=sp.ship_count if sp.category == "starbases" else 0)
        for sp in spends
        if sp.planet_id == eff_pid and sp.category in ("starbases", "transmitters", "other_ships")
    ]
    inflow_hours = build_hub_ship_inflow_hours(
        stock_pts, hub_ships, cargo_flights, since_ts=eff_since, until_ts=eff_until, bucket_seconds=3600
    )
    whole_hours = build_hub_ship_inflow_hours(
        stock_pts,
        hub_ships,
        cargo_flights,
        since_ts=eff_since,
        until_ts=eff_until,
        bucket_seconds=max(60, int(math.ceil(eff_until - eff_since)) + 2),
    )
    hour_dicts = [
        _bucket_hour_summary(
            hr, eff_pid, loots, spends, transports, hub_fuel, hub_snaps, default_r1=default_r1, speedup=speedup
        )
        for hr in inflow_hours
    ]
    hub_totals = (
        _bucket_hour_summary(
            whole_hours[0],
            eff_pid,
            loots,
            spends,
            transports,
            hub_fuel,
            hub_snaps,
            default_r1=default_r1,
            speedup=speedup,
        )
        if whole_hours
        else {}
    )
    return hour_dicts, hub_totals, [_hub_starbase_units_row(hr) for hr in inflow_hours]


def build_full_hub_ledger(
    session: Session, *, since_ts: float, until_ts: float | None = None, hub_planet_id: int | None = None
) -> dict[str, object]:
    """Assemble the complete 5-section hub resource ledger report."""
    eff_since, eff_until = float(since_ts), round_ts(until_ts)
    resolved_pid, resolved_coords, gs = load_latest_state_context(session)
    eff_pid = int(hub_planet_id) if hub_planet_id is not None else resolved_pid
    default_r1 = max(0, to_int((gs.researches or {}).get("r1", 0), 0)) if gs else 0
    speedup = max(1.0, float(gs.speedup_factor or 1.0)) if gs and gs.speedup_factor else 1.0

    by_pid, meta, coords_to_pid = load_window_snapshots(session, since_ts=eff_since, until_ts=eff_until)
    if eff_pid is None or eff_until <= eff_since:
        return _empty_hub_ledger_report(eff_pid, resolved_coords, eff_since, eff_until)

    eff_coords = resolved_coords or meta.get(eff_pid, ("", ""))[0]
    hub_snaps = by_pid.get(eff_pid, ())
    loots = load_returned_loot_events(session, since_ts=eff_since, until_ts=eff_until, coords_to_pid=coords_to_pid)
    spends, transports, fuel_by_pid = load_action_ledger_events(
        session, since_ts=eff_since, until_ts=eff_until, coords_to_pid=coords_to_pid, meta=meta, game_state=gs
    )
    cargo_flights = load_hub_cargo_flights(
        session, hub_pid=eff_pid, hub_coords=eff_coords, since_ts=eff_since, until_ts=eff_until
    )
    hour_dicts, hub_totals, unit_rows = _summarize_hub_hours(
        eff_pid=eff_pid,
        eff_since=eff_since,
        eff_until=eff_until,
        hub_snaps=hub_snaps,
        loots=loots,
        spends=spends,
        transports=transports,
        hub_fuel=fuel_by_pid.get(eff_pid, ()),
        cargo_flights=cargo_flights,
        default_r1=default_r1,
        speedup=speedup,
    )
    return {
        "hub_planet_id": eff_pid,
        "hub_coords": eff_coords,
        "since_ts": eff_since,
        "until_ts": eff_until,
        "hours_duration": round((eff_until - eff_since) / 3600.0, 4),
        "hub": {"hours": hour_dicts, "totals": hub_totals},
        "colonies": build_colonies_section(
            hub_pid=eff_pid,
            since_ts=eff_since,
            until_ts=eff_until,
            by_pid=by_pid,
            meta=meta,
            loots=loots,
            spends=spends,
            transports=transports,
            fuel_by_pid=fuel_by_pid,
            default_r1=default_r1,
            speedup=speedup,
        ),
        "hub_starbase_units_hourly": unit_rows,
        "spend_shares": build_spend_shares_section(spends, hub_pid=eff_pid),
        "convoy_lane": build_convoy_lane_section(
            hub_pid=eff_pid, since_ts=eff_since, until_ts=eff_until, transports=transports, by_pid=by_pid, meta=meta
        ),
    }


__all__ = ["build_full_hub_ledger"]
