"""Standing-save hub surplus cargo: working reserve, packing order, and reason codec (`save-cargo`, #771/#776).

A standing starbase SAVE flight from the hub carries what the hub will not spend before the fleet
is back. The working reserve kept on the planet for a flight of ``T`` seconds is

    n_s16   = max(2, ceil(s16_per_hour * T_h * 1.25))
    reserve = n_s16 * cost(s16) + cost(planned hub builds / research / ships inside the flight)
              + 500,000 Spice fuel buffer (the P0 escape of the hulls left behind needs fuel too)

Pig iron is never loaded. Above the reserve, the hold (live capacity minus live fuel) is filled
Kryptonite -> Metal -> Spice. The live fuel itself is never cargo.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import math
import re

from backend.core import catalog
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.model import Resources

SAVE_CARGO_SAFETY_FACTOR: float = 1.25
SAVE_CARGO_MIN_STARBASES: int = 2
SAVE_CARGO_SPICE_FUEL_BUFFER: int = 500_000
SAVE_CARGO_PACK_ORDER: tuple[str, ...] = ("kryptonite", "metal", "spice")

_RESERVE_NOTE_RE = re.compile(r"\[Reserve:\s*M=(\d{1,15})\s+K=(\d{1,15})\s+S=(\d{1,15})\]", re.ASCII)
_RT_NOTE_RE = re.compile(r"\[RT:\s*(\d{1,7})s\]", re.ASCII)


def starbase_unit_cost() -> Resources:
    """Return the catalog base cost of one Imperial starbase (`s16`)."""
    raw = catalog.SHIPS.get("imperial-starbase", {}).get("base_cost", {})
    cost = raw if isinstance(raw, Mapping) else {}
    return Resources(
        pig_iron=max(0, coerce_int(cost.get("pig_iron", 0), 0)),
        metal=max(0, coerce_int(cost.get("metal", 0), 0)),
        kryptonite=max(0, coerce_int(cost.get("kryptonite", 0), 0)),
        spice=max(0, coerce_int(cost.get("spice", 0), 0)),
    )


def expected_starbases_during_flight(s16_per_hour: float, flight_seconds: float) -> int:
    """Starbases the hub expects to order while the save is out (forecast x flight x 1.25, floor 2)."""
    rate = max(0.0, coerce_finite_float(s16_per_hour, 0.0))
    hours = max(0.0, coerce_finite_float(flight_seconds, 0.0)) / 3600.0
    return max(SAVE_CARGO_MIN_STARBASES, math.ceil(rate * hours * SAVE_CARGO_SAFETY_FACTOR))


def compute_save_cargo_reserve(
    *,
    s16_per_hour: float,
    flight_seconds: float,
    planned_costs: Iterable[Resources] = (),
) -> Resources:
    """Working stock kept on the hub for the flight (Pig iron is reported as 0: it is never loaded)."""
    n_s16 = expected_starbases_during_flight(s16_per_hour, flight_seconds)
    unit = starbase_unit_cost()
    metal = n_s16 * unit.metal
    kryptonite = n_s16 * unit.kryptonite
    spice = n_s16 * unit.spice + SAVE_CARGO_SPICE_FUEL_BUFFER
    for cost in planned_costs:
        metal += max(0, coerce_int(cost.metal, 0))
        kryptonite += max(0, coerce_int(cost.kryptonite, 0))
        spice += max(0, coerce_int(cost.spice, 0))
    return Resources(pig_iron=0, metal=metal, kryptonite=kryptonite, spice=spice)


def pack_save_surplus_cargo(
    stock: Resources,
    reserve: Resources,
    capacity: int,
    *,
    fuel_spice: int = 0,
) -> Resources:
    """Fill the hold with stock above ``reserve``: Kryptonite -> Metal -> Spice, Pig iron never.

    The live fuel takes hold space and is never cargo; a smaller hold than planned simply packs less.
    """
    fuel = max(0, coerce_int(fuel_spice, 0))
    room = max(0, coerce_int(capacity, 0) - fuel)
    avail = {
        "metal": max(0, coerce_int(stock.metal, 0) - max(0, coerce_int(reserve.metal, 0))),
        "kryptonite": max(0, coerce_int(stock.kryptonite, 0) - max(0, coerce_int(reserve.kryptonite, 0))),
        "spice": max(0, coerce_int(stock.spice, 0) - fuel - max(0, coerce_int(reserve.spice, 0))),
    }
    takes = {"metal": 0, "kryptonite": 0, "spice": 0}
    for rkey in SAVE_CARGO_PACK_ORDER:
        take = min(avail[rkey], room)
        takes[rkey] = take
        room -= take
    return Resources(pig_iron=0, metal=takes["metal"], kryptonite=takes["kryptonite"], spice=takes["spice"])


def format_save_reserve_note(reserve: Resources) -> str:
    """Encode the hub working reserve into a standing-save reason note."""
    return (
        f"[Reserve: M={max(0, int(reserve.metal))} K={max(0, int(reserve.kryptonite))} S={max(0, int(reserve.spice))}]"
    )


def parse_save_reserve_note(text: object) -> Resources | None:
    """Decode a `[Reserve: M=.. K=.. S=..]` note; ``None`` means fuel only (no surplus cargo)."""
    m_res = _RESERVE_NOTE_RE.search(str(text or ""))
    if m_res is None:
        return None
    return Resources(
        pig_iron=0,
        metal=int(m_res.group(1)),
        kryptonite=int(m_res.group(2)),
        spice=int(m_res.group(3)),
    )


def format_save_rt_note(round_trip_seconds: float) -> str:
    """Encode the planned standing-save round trip (seconds) into a reason note."""
    return f"[RT: {max(0, int(round(coerce_finite_float(round_trip_seconds, 0.0))))}s]"


def parse_save_rt_note(text: object) -> float | None:
    """Decode a `[RT: NNNs]` note into seconds."""
    m_rt = _RT_NOTE_RE.search(str(text or ""))
    return float(m_rt.group(1)) if m_rt is not None else None


def resources_to_dict(res: Resources) -> dict[str, int]:
    """Plain `{pig_iron, metal, kryptonite, spice}` integer mapping for telemetry."""
    return {
        "pig_iron": max(0, int(res.pig_iron)),
        "metal": max(0, int(res.metal)),
        "kryptonite": max(0, int(res.kryptonite)),
        "spice": max(0, int(res.spice)),
    }


__all__ = [
    "SAVE_CARGO_MIN_STARBASES",
    "SAVE_CARGO_PACK_ORDER",
    "SAVE_CARGO_SAFETY_FACTOR",
    "SAVE_CARGO_SPICE_FUEL_BUFFER",
    "compute_save_cargo_reserve",
    "expected_starbases_during_flight",
    "format_save_reserve_note",
    "format_save_rt_note",
    "pack_save_surplus_cargo",
    "parse_save_reserve_note",
    "parse_save_rt_note",
    "resources_to_dict",
    "starbase_unit_cost",
]
