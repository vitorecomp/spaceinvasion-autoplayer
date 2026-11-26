"""Public read-only PostgreSQL query API for the hub resource ledger and shared ship inflow series."""

from __future__ import annotations

from sqlalchemy.orm import Session

from backend.db.queries._hub_ledger_inflow import (
    RES_KEYS,
    HubCargoFlightEvent,
    HubShipInflowHour,
    HubShipInflowSeries,
    HubShipOrderEvent,
    HubStockPoint,
    build_hub_ship_inflow_hours,
)
from backend.db.queries._hub_ledger_inflow_db import query_hub_ship_inflow_hourly, resolve_hub_planet
from backend.db.queries._hub_ledger_report import build_full_hub_ledger


def query_hub_ledger(
    session: Session,
    *,
    since_ts: float,
    until_ts: float | None = None,
    hub_planet_id: int | None = None,
) -> dict[str, object]:
    """Query the 5-section hub resource flow, colony residual, starbase-unit, share, and convoy ledger."""
    return build_full_hub_ledger(
        session,
        since_ts=since_ts,
        until_ts=until_ts,
        hub_planet_id=hub_planet_id,
    )


__all__ = [
    "RES_KEYS",
    "HubCargoFlightEvent",
    "HubShipInflowHour",
    "HubShipInflowSeries",
    "HubShipOrderEvent",
    "HubStockPoint",
    "build_hub_ship_inflow_hours",
    "query_hub_ledger",
    "query_hub_ship_inflow_hourly",
    "resolve_hub_planet",
]
