"""Internal in-flight `s3` attribution and Hub reserve-ledger helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from backend.core._inflight import parse_ship_counts_text
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.model import GameState, PlanetState, is_in_flight_fleet_job
from backend.core.ship_timing import ship_unit_build_seconds

COLONY_RESERVE_LEDGER_META_KEY: str = "colony_escape_reserve_orders"
_TRANSMITTER_KEY: str = "s3"
_TRANSMITTER_SLUG: str = "transmitter"


def _station_dest_coords(job: object) -> str:
    name = str(getattr(job, "name", "") or "").strip()
    detail = str(getattr(job, "detail", "") or "").strip().lower()
    if "station" not in name.lower() or "↩" in name or "return" in detail or "rück" in detail or "rueck" in detail:
        return ""
    part = name.split("→", 1)[1] if "→" in name else (name.split("->", 1)[1] if "->" in name else name)
    return extract_coords_from_text(part) or extract_coords_from_text(name)


def _escape_origin_coords(state: GameState, job: object) -> str:
    comb = f"{getattr(job, 'name', '') or ''} {getattr(job, 'detail', '') or ''}".lower()
    if "escape" not in comb and "flucht" not in comb:
        return ""
    orig = normalize_coords(str(getattr(job, "origin_coords", "") or ""))
    if orig:
        return orig
    act = state.active_planet() if hasattr(state, "active_planet") else None
    return normalize_coords(str(getattr(act, "coords", "") or "")) if act is not None else ""


def _convoy_origin_coords(state: GameState, job: object, hub_coords: str) -> str:
    if not hub_coords:
        return ""
    name = str(getattr(job, "name", "") or "").strip()
    detail = str(getattr(job, "detail", "") or "").strip().lower()
    comb = f"{name.lower()} {detail}"
    if "transport" not in comb and "hub convoy" not in comb:
        return ""
    dest_c = normalize_coords(extract_coords_from_text(name) or extract_coords_from_text(detail))
    orig_c = normalize_coords(str(getattr(job, "origin_coords", "") or ""))
    if not orig_c:
        act = state.active_planet() if hasattr(state, "active_planet") else None
        orig_c = normalize_coords(str(getattr(act, "coords", "") or "")) if act is not None else ""
    if orig_c and orig_c != hub_coords and (dest_c == hub_coords or "hub convoy" in comb):
        return orig_c
    return ""


def inflight_s3_maps(
    state: GameState, *, hub_coords: str = ""
) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    """Return `(inbound_station_s3, escape_inflight_s3, hub_convoy_s3)` keyed by normalized colony coords."""
    inbound: dict[str, int] = {}
    escape_out: dict[str, int] = {}
    convoy_out: dict[str, int] = {}
    for job in getattr(state, "active_queues", ()) or ():
        if not is_in_flight_fleet_job(job):
            continue
        parsed = parse_ship_counts_text(str(getattr(job, "detail", "") or ""))
        if (s3_cnt := max(0, coerce_int(parsed.get(_TRANSMITTER_KEY, 0), 0))) <= 0:
            continue
        if dest_c := _station_dest_coords(job):
            inbound[dest_c] = inbound.get(dest_c, 0) + s3_cnt
        if esc_c := _escape_origin_coords(state, job):
            escape_out[esc_c] = escape_out.get(esc_c, 0) + s3_cnt
        if cnv_c := _convoy_origin_coords(state, job, hub_coords):
            convoy_out[cnv_c] = convoy_out.get(cnv_c, 0) + s3_cnt
    return inbound, escape_out, convoy_out


def extract_hub_ledger_stats(
    state: object, hub: PlanetState | None, *, hub_unfinished_s3: int, ref_now: float
) -> tuple[int, int, int, int]:
    """Return `(ordered_1h, ordered_72h, stationed_72h, hub_queued_reserve_s3)` from `raid_stats` ledger."""
    rs = getattr(state, "raid_stats", None)
    raw_ledger = rs.get(COLONY_RESERVE_LEDGER_META_KEY) if isinstance(rs, Mapping) else None
    if not isinstance(raw_ledger, Mapping) or hub is None:
        return 0, 0, 0, 0
    hub_pid = int(hub.planet_id)
    raw_orders = raw_ledger.get("hub_orders")
    parsed_hub: list[tuple[float, int]] = []
    ordered_1h = ordered_72h = 0
    if isinstance(raw_orders, Sequence) and not isinstance(raw_orders, (str, bytes)):
        for row in raw_orders:
            if not isinstance(row, Mapping) or coerce_int(row.get("planet_id"), hub_pid) != hub_pid:
                continue
            ts = coerce_finite_float(row.get("ts"), 0.0)
            qty = max(0, coerce_int(row.get("quantity", row.get("qty")), 0))
            if ts <= 0.0 or qty <= 0 or (ref_now - ts) > 72.0 * 3600.0 or ts > ref_now + 60.0:
                continue
            ordered_72h += qty
            ordered_1h += qty if (ref_now - ts) <= 3600.0 else 0
            parsed_hub.append((ts, qty))
    else:
        ordered_1h = max(0, coerce_int(raw_ledger.get("ordered_1h"), 0))
        ordered_72h = max(0, coerce_int(raw_ledger.get("ordered_72h"), 0))

    stationed_72h = max(0, coerce_int(raw_ledger.get("stationed_72h"), 0))
    cap_open = max(0, ordered_72h - stationed_72h)
    if hub_unfinished_s3 <= 0 or cap_open <= 0:
        return ordered_1h, ordered_72h, stationed_72h, 0
    if not parsed_hub:
        return ordered_1h, ordered_72h, stationed_72h, min(hub_unfinished_s3, cap_open)
    unit_s = ship_unit_build_seconds(
        _TRANSMITTER_SLUG,
        wf_level=min(max(1, hub.building_level(9)), 1_000_000),
        micro_level=max(0, min(60, hub.building_level(17))),
        speedup=max(1.0, coerce_finite_float(getattr(state, "speedup_factor", 1.0), 1.0)),
    )
    if unit_s is None or unit_s <= 0.0:
        return ordered_1h, ordered_72h, stationed_72h, min(hub_unfinished_s3, cap_open)
    cursor, unbuilt = 0.0, 0
    for ts, qty in sorted(parsed_hub, key=lambda item: item[0]):
        end = max(cursor, ts) + float(qty) * float(unit_s)
        cursor = end
        if end > ref_now:
            unbuilt += min(qty, max(0, int(math.ceil(((end - ref_now) / float(unit_s)) - 1e-6))))
    return ordered_1h, ordered_72h, stationed_72h, min(hub_unfinished_s3, cap_open, unbuilt)
