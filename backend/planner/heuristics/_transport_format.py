"""Formatting helpers for planned inter-planet `TRANSPORT` and `Hub loan:` actions."""

from __future__ import annotations

from collections.abc import Mapping

from backend.combat.flight import (
    estimate_fleet_flight_seconds,
    estimate_resource_per_hour,
    format_flight_duration,
    normalize_coords,
)
from backend.core import catalog
from backend.core.model import GameState, PlanetState, Resources
from backend.core.transport_hulls import TRANSPORT_HULL_NAMING_ORDER
from backend.planner.heuristics._common import _safe_strategy_str
from backend.planner.heuristics._transport_helpers import _PlannedTrip
from backend.planner.heuristics._types import AI_PLAN_ORDER_LOAN_TAG, PlannedAction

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
    return PlannedAction(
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


__all__ = ["fmt_loan_amt", "format_loan_action", "format_transport_action"]
