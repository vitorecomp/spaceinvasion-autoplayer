"""Formatting helpers for planned inter-planet `TRANSPORT` and `Hub loan:` actions."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from backend.combat.cargo import (
    fleet_cargo_capacity,
    pack_transport_cargo,
    select_transport_ships,
    top_up_transport_cargo,
)
from backend.combat.flight import (
    estimate_fleet_flight_seconds,
    estimate_resource_per_hour,
    format_flight_duration,
    format_station_ships_spec,
    normalize_coords,
)
from backend.core import catalog
from backend.core._open_price_missions import gate_station_action_open_price, gate_transport_action_open_price
from backend.core.hub_drain import HUB_SURPLUS_DRAIN_MIN_S11, HUB_SURPLUS_STATION_TAG, resolve_hub_planet
from backend.core.hub_slot_pricing import compute_station_slot_rph
from backend.core.model import GameState, PlanetState, Resources
from backend.core.rubble_withhold import select_p1_rubble_safe_ships, trim_pool_for_p1_rubble
from backend.core.transport_hulls import TRANSPORT_HULL_NAMING_ORDER
from backend.planner.heuristics._common import _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._fleet_slot_limits import fleet_slot_limit
from backend.planner.heuristics._rubble_fleet_avail import should_withhold_recycler_for_rubble, topup_withholds_s11
from backend.planner.heuristics._transport_helpers import _PlannedTrip, _TripCandidate
from backend.planner.heuristics._types import AI_PLAN_ORDER_LOAN_TAG, FLEET_BASE, PlannedAction

HUB_LOAN_PREFIX_TEXT: str = "Hub loan:"
_RES_DISPLAY: tuple[tuple[str, str], ...] = (
    ("pig_iron", "Pig iron"),
    ("metal", "Metal"),
    ("kryptonite", "Kryptonite"),
    ("spice", "Spice"),
)


def fmt_loan_amt(value: int) -> str:
    """Format a hub loan cargo quantity with compact M/k suffixes."""
    val = max(0, int(value))
    if val >= 100_000:
        return f"{val / 1_000_000.0:.2f}M"
    if val >= 1_000:
        return f"{val / 1_000.0:.1f}k"
    return str(val)


def format_loan_action(
    state: GameState,
    hub: PlanetState,
    *,
    dest: PlanetState,
    step_label: str,
    wait_hours: float,
    infinite_wait: bool,
    cargo: Resources,
    chosen_ships: Mapping[str, int],
    flight_s: float,
    reserve_starbases: int,
    prefix: str = HUB_LOAN_PREFIX_TEXT,
) -> PlannedAction:
    """Format a prioritized `P1 TRANSPORT` hub loan action."""
    norm_dest = normalize_coords(dest.coords)
    parts = [f"{fmt_loan_amt(val)} {label}" for rk, label in _RES_DISPLAY if (val := getattr(cargo, rk)) > 0]
    ship_desc = ", ".join(f"{chosen_ships[k]}x {k}" for k in TRANSPORT_HULL_NAMING_ORDER if chosen_ships.get(k, 0) > 0)
    dur_txt = format_flight_duration(flight_s)
    rph_txt = catalog.fmt_compact_int(round(estimate_resource_per_hour(cargo.total(), flight_s)), grouped=True)
    sb_word = "starbase" if reserve_starbases == 1 else "starbases"
    save_txt = (
        "unblocks idle builder"
        if infinite_wait
        else f"saves {max(0.0, wait_hours - flight_s / 7200.0):.1f} h of builder time"
    )
    reason = (
        f"{prefix} {', '.join(parts)} to [{norm_dest}] for {step_label} "
        f"({save_txt}; hub keeps {reserve_starbases} {sb_word} of stock) "
        f"[{ship_desc}] ({dur_txt} RT · {rph_txt} res/h)"
    )
    return PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=hub.planet_id,
        planet_coords=_safe_strategy_str(hub.coords),
        target_id=dest.planet_id,
        target_level=None,
        target_name=f"Transport -> {norm_dest} ({dest.name})",
        cost=cargo,
        missing=Resources(),
        reason=reason,
        executable_now=True,
    )


def format_transport_action(
    state: GameState,
    trip: _PlannedTrip,
    cargo: Resources,
    chosen_ships: Mapping[str, int],
    cargo_tot: int,
    extra_added: int,
    *,
    now_ts: float | None = None,
) -> PlannedAction:
    """Format a finalized inter-planet `TRANSPORT` `PlannedAction`."""
    flight_s = estimate_fleet_flight_seconds(
        trip.donor.coords, trip.dest.coords, chosen_ships, researches=state.researches, round_trip=True
    )
    rph = estimate_resource_per_hour(cargo_tot, flight_s)
    norm_dest = normalize_coords(trip.dest.coords)
    ship_desc = ", ".join(f"{chosen_ships[k]}x {k}" for k in TRANSPORT_HULL_NAMING_ORDER if chosen_ships.get(k, 0) > 0)
    ow_txt, dur_txt = format_flight_duration(flight_s / 2.0), format_flight_duration(flight_s)
    rph_txt = catalog.fmt_compact_int(round(rph), grouped=True)
    res_summary = "/".join(
        f"{catalog.fmt_compact_int(v, grouped=True)}{lbl}"
        for v, lbl in ((cargo.pig_iron, "P"), (cargo.metal, "M"), (cargo.kryptonite, "K"), (cargo.spice, "S"))
        if v > 0
    )
    fill_note = f" (+{catalog.fmt_compact_int(extra_added, grouped=True)} spare fill)" if extra_added > 0 else ""
    loan_note = (
        f" {AI_PLAN_ORDER_LOAN_TAG} lends {catalog.fmt_compact_int(trip.lent_tot, grouped=True)} "
        f"held for its own step #{trip.lender_rank} to step #{trip.borrower_rank}"
        if trip.lent_tot > 0
        else ""
    )
    act = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=trip.donor.planet_id,
        planet_coords=_safe_strategy_str(trip.donor.coords),
        target_id=trip.dest.planet_id,
        target_level=None,
        target_name=f"Transport -> {norm_dest} ({trip.dest.name})",
        cost=cargo,
        missing=Resources(),
        reason=(
            f"Supply {trip.dest.name} [{norm_dest}] ({res_summary} · "
            f"{catalog.fmt_compact_int(cargo_tot, grouped=True)} res"
            f"{fill_note} / 1-way {ow_txt} · RT {dur_txt}, {rph_txt} res/h via {ship_desc}) for {trip.need_label}"
            f"{loan_note}"
        ),
        executable_now=True,
    )
    return gate_transport_action_open_price(state, act, cargo, now_ts=now_ts)


def format_station_action(
    state: GameState,
    donor: PlanetState,
    dest: PlanetState,
    norm_dest: str,
    bundle: Mapping[str, int],
    *,
    force_hub_surplus: bool = False,
    station_tag: str = "",
    has_combat_need: bool = False,
    horizon_hours: float = 2.0,
    now_ts: float | None = None,
) -> PlannedAction:
    """Format a one-way `STATION` action (`P1 [Hub surplus]` when Hub drains surplus `s11`/`s3`, else `P2`)."""
    ship_spec = format_station_ships_spec(bundle)
    flight_s = estimate_fleet_flight_seconds(
        donor.coords,
        norm_dest,
        bundle,
        researches=state.researches,
        round_trip=False,
    )
    dur_txt = format_flight_duration(flight_s)
    dest_slots = fleet_slot_limit(state, dest)
    hub = resolve_hub_planet(state)
    docked_donor_s11 = int((donor.ships or {}).get("s11", 0) or 0)
    is_hub_surplus = bool(
        force_hub_surplus
        or (
            hub is not None
            and int(getattr(hub, "planet_id", 0)) == int(donor.planet_id)
            and int(bundle.get("s11", 0) or 0) > 0
            and docked_donor_s11 >= HUB_SURPLUS_DRAIN_MIN_S11
        )
    )
    miner_spec = _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0)
    per_rec_cap = max(1, fleet_cargo_capacity({"s11": 1}, miner_spec_level=miner_spec))
    station_rph = compute_station_slot_rph(
        deployed_s11=max(0, int(bundle.get("s11", 0) or 0)),
        one_way_seconds=flight_s,
        per_rec_cap=per_rec_cap,
        state=state,
        donor_planet_id=donor.planet_id,
    )
    rph_note = f" · {catalog.fmt_compact_int(round(station_rph), grouped=True)} res/h" if station_rph > 0.0 else ""
    combat_note = " · combat support" if has_combat_need else ""
    eff_tag = station_tag.strip()
    prefix_parts = [p for p in (HUB_SURPLUS_STATION_TAG if is_hub_surplus else "", eff_tag) if p]
    prefix = f"{' '.join(prefix_parts)} " if prefix_parts else ""
    act = PlannedAction(
        priority="P1" if is_hub_surplus else "P2",
        kind="STATION",
        planet_id=donor.planet_id,
        planet_coords=_safe_strategy_str(donor.coords),
        target_id=dest.planet_id,
        target_level=sum(bundle.values()),
        target_name=f"Station -> {norm_dest} ({dest.name}) [{ship_spec}]",
        reason=(
            f"{prefix}One-way deploy {ship_spec} to {dest.name} [{norm_dest}] "
            f"(b10 L{dest.building_level(FLEET_BASE)}, {dest_slots} independent flight slots · "
            f"{dur_txt} one-way{combat_note}{rph_note})"
        ),
        executable_now=True,
    )
    return gate_station_action_open_price(
        state, act, has_combat_need=has_combat_need, horizon_hours=horizon_hours, now_ts=now_ts
    )


def pack_and_select_loan_ships(
    state: GameState,
    hub: PlanetState,
    dest: PlanetState,
    *,
    want: Resources,
    avail: Resources,
    dest_free: Resources,
    ships: Mapping[str, int],
    max_cap: int,
    missing_total: int,
    miner_spec: int,
    min_page_cargo: int,
    prefer_fast_before_recycler: bool,
    raid_s3_reserve: int,
) -> tuple[Resources, int, dict[str, int]] | None:
    """Pack Hub loan cargo and pick rubble-safe ships (re-packing if fast-rubble withholding shrinks hulls)."""
    cargo = pack_transport_cargo(want, avail, dest_free, max_cap)
    cargo_tot = cargo.total()
    if (
        cargo_tot <= 0
        or (min_page_cargo > 0 and cargo_tot < min_page_cargo)
        or (cargo_tot < 500 and cargo_tot < missing_total)
    ):
        return None
    chosen = select_p1_rubble_safe_ships(
        state,
        hub,
        dest.coords,
        ships,
        cargo_tot,
        miner_spec=miner_spec,
        prefer_fast_before_recycler=prefer_fast_before_recycler,
        raid_s3_reserve=raid_s3_reserve,
        select_fn=select_transport_ships,
        researches=state.researches,
        target_id=dest.planet_id,
    )
    if not chosen:
        return None
    eff_cap = fleet_cargo_capacity(chosen, miner_spec_level=miner_spec)
    if eff_cap < cargo_tot:
        cargo = pack_transport_cargo(want, avail, dest_free, eff_cap)
        cargo_tot = cargo.total()
        if cargo_tot <= 0 or (min_page_cargo > 0 and cargo_tot < min_page_cargo):
            return None
    return cargo, cargo_tot, chosen


def _cap_and_buf(ships_m: Mapping[str, int], miner_spec: int, fuel_reserve: int) -> tuple[int, int]:
    cap = fleet_cargo_capacity(ships_m, miner_spec_level=miner_spec)
    return cap, min(cap // 10, max(fuel_reserve, int(cap * 0.03))) if cap > 0 else 0


def solve_transport_topup(
    *,
    cargo: Resources,
    need_res: Resources,
    dest_free: Resources,
    chosen_ships: dict[str, int],
    avail_ships: dict[str, int],
    rem_surp_res: Resources,
    orig_cargo_tot: int,
    miner_spec: int,
    fuel_reserve: int,
    donor: PlanetState,
    dest: PlanetState,
    state: GameState | None,
    ready_rubble_rph: Mapping[int, float] | None,
    is_p01: bool,
    raid_s3_reserve: int = 0,
) -> tuple[Resources, dict[str, int], int]:
    """Solve Pass-2 spare cargo top-up while respecting rubble hull order and `s11` withholding."""
    cur_ships = dict(avail_ships)
    res_map = state.researches if state is not None else None
    prefer_fast = bool(ready_rubble_rph)
    while cur_ships:
        raw_cap, fuel_buf = _cap_and_buf(cur_ships, miner_spec, fuel_reserve)
        max_usable = max(orig_cargo_tot, raw_cap - fuel_buf)
        if max_usable <= orig_cargo_tot:
            return cargo, chosen_ships, orig_cargo_tot
        topped = top_up_transport_cargo(cargo, need_res, rem_surp_res, dest_free, max_usable)
        topped_tot = topped.pig_iron + topped.metal + topped.kryptonite + topped.spice
        if topped_tot <= orig_cargo_tot:
            return cargo, chosen_ships, orig_cargo_tot
        new_ships = select_transport_ships(
            cur_ships,
            topped_tot,
            miner_spec_level=miner_spec,
            prefer_fast_before_recycler=prefer_fast,
            raid_s3_reserve=raid_s3_reserve,
        )
        if not new_ships:
            return cargo, chosen_ships, orig_cargo_tot
        new_cap, new_buf = _cap_and_buf(new_ships, miner_spec, fuel_reserve)
        if topped_tot > max(orig_cargo_tot, new_cap - new_buf):
            if cand_ships := select_transport_ships(
                cur_ships,
                topped_tot + new_buf,
                miner_spec_level=miner_spec,
                prefer_fast_before_recycler=prefer_fast,
                raid_s3_reserve=raid_s3_reserve,
            ):
                new_ships = cand_ships
                new_cap, new_buf = _cap_and_buf(new_ships, miner_spec, fuel_reserve)
            if topped_tot > max(orig_cargo_tot, new_cap - new_buf):
                topped = top_up_transport_cargo(
                    cargo, need_res, rem_surp_res, dest_free, max(orig_cargo_tot, new_cap - new_buf)
                )
                topped_tot = topped.pig_iron + topped.metal + topped.kryptonite + topped.spice
        if topup_withholds_s11(
            ready_rubble_rph, donor, dest, new_ships, topped_tot, researches=res_map, is_p01=is_p01, state=state
        ):
            cur_ships = {k: v for k, v in cur_ships.items() if k != "s11"}
            continue
        return topped, new_ships, topped_tot
    return cargo, chosen_ships, orig_cargo_tot


def check_rubble_or_p1_withhold(
    state: GameState,
    donor: PlanetState,
    dest: PlanetState,
    ships_avail: Mapping[str, int],
    *,
    cand: _TripCandidate,
    urgency: int,
    need_tot: int,
    ready_rubble_rph: Mapping[int, float] | None,
    eval_fn: Callable[[Mapping[str, int]], _TripCandidate | None],
) -> _TripCandidate | None:
    """Apply `(b)` Hub/colony `s11` withhold and ready-rubble fallback onto non-`s11` hulls."""
    p1_trimmed = trim_pool_for_p1_rubble(
        state,
        donor,
        dest.coords,
        ships_avail,
        cand.chosen_ships,
        cand.cargo_tot,
        researches=state.researches,
        target_id=dest.planet_id,
    )
    if p1_trimmed is not None:
        return eval_fn(p1_trimmed) if p1_trimmed else None
    hub_p = resolve_hub_planet(state)
    hub_pid = _safe_strategy_int(getattr(hub_p, "planet_id", None), 0) or None
    if (
        cand.chosen_ships.get("s11", 0) > 0
        and ready_rubble_rph
        and should_withhold_recycler_for_rubble(
            ready_rubble_rph, donor.planet_id, cand.rph, is_p01=(urgency <= 0), hub_planet_id=hub_pid
        )
    ):
        ships_no_s11 = {k: v for k, v in ships_avail.items() if k != "s11"}
        alt = eval_fn(ships_no_s11) if ships_no_s11 else None
        if alt is not None and (alt.cargo_tot >= min(need_tot, cand.cargo_tot) or urgency <= 0):
            return alt
        if hub_pid is None or donor.planet_id != hub_pid:
            return None
    return cand


__all__ = [
    "check_rubble_or_p1_withhold",
    "fmt_loan_amt",
    "format_loan_action",
    "format_station_action",
    "format_transport_action",
    "pack_and_select_loan_ships",
    "solve_transport_topup",
]
