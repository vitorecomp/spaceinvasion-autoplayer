"""Database query for 72-hour executed live `BUILD_SHIP` orders per planet."""

from __future__ import annotations

from collections.abc import Mapping
import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.catalog import cap_json_int
from backend.core.shipyard_ledger import (
    SHIPYARD_LEDGER_WINDOW_SECONDS,
    parse_ordered_message_qty_ship,
    resolve_ship_id,
)
from backend.db.models import ActionHistory
from backend.db.repos._helpers import normalize_coords, to_float, to_int

_CLOCK_SKEW_S: float = 60.0


def _parse_details_map(raw_json: str | None) -> dict[str, object]:
    if not raw_json or not raw_json.strip():
        return {}
    try:
        parsed = json.loads(raw_json)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_ship_id_and_qty(
    *,
    details: Mapping[str, object],
    target_id: int | None,
    target_name: str,
    target_level: int | None,
    message: str,
) -> tuple[int | None, int | None]:
    ship_id = resolve_ship_id(details.get("ship_id"))
    if ship_id is None and target_id is not None:
        ship_id = resolve_ship_id(target_id)
    if ship_id is None and target_name:
        ship_id = resolve_ship_id(target_name=target_name)

    raw_qty = to_int(details.get("quantity"), 0)
    qty: int | None = raw_qty if raw_qty > 0 else None
    if qty is None and target_level is not None and to_int(target_level, 0) > 0:
        qty = to_int(target_level, 0)

    if ship_id is None or qty is None:
        msg_qty, msg_sid = parse_ordered_message_qty_ship(message)
        if ship_id is None:
            ship_id = msg_sid
        if qty is None:
            qty = msg_qty
    return ship_id, qty


def query_shipyard_orders_72h(session: Session, *, now: float) -> dict[int, list[dict[str, object]]]:
    """Return `{planet_id: [{ts, ship_id, quantity, planet_coords}]}` for live `BUILD_SHIP` orders in last 72h."""
    since_ts = max(0.0, float(now) - SHIPYARD_LEDGER_WINDOW_SECONDS)
    max_ts = float(now) + _CLOCK_SKEW_S
    rows = session.execute(
        select(
            ActionHistory.ts,
            ActionHistory.planet_id,
            ActionHistory.planet_coords,
            ActionHistory.target_id,
            ActionHistory.target_name,
            ActionHistory.target_level,
            ActionHistory.message,
            ActionHistory.details_json,
        )
        .where(
            ActionHistory.kind == "BUILD_SHIP",
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= since_ts,
        )
        .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
    ).all()

    out: dict[int, list[dict[str, object]]] = {}
    for row in rows:
        m = row._mapping
        ts_val = to_float(m["ts"], 0.0)
        if ts_val <= 0.0 or ts_val < since_ts or ts_val > max_ts:
            continue
        pid = to_int(m["planet_id"], 0)
        coords = normalize_coords(str(m["planet_coords"] or ""))
        if pid <= 0 and not coords:
            continue
        details = _parse_details_map(str(m["details_json"] or ""))
        tid = to_int(m["target_id"], 0) if m["target_id"] is not None else None
        tlvl = to_int(m["target_level"], 0) if m["target_level"] is not None else None
        sid, qty = _extract_ship_id_and_qty(
            details=details,
            target_id=tid,
            target_name=str(m["target_name"] or ""),
            target_level=tlvl,
            message=str(m["message"] or ""),
        )
        if sid is None or sid <= 0 or qty is None or qty <= 0:
            continue
        entry: dict[str, object] = {
            "ts": round(ts_val, 3),
            "ship_id": int(sid),
            "quantity": cap_json_int(int(qty)),
        }
        if coords:
            entry["planet_coords"] = coords
        out.setdefault(max(0, pid), []).append(entry)
    return out


__all__ = ["query_shipyard_orders_72h"]
