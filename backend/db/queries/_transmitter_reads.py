"""ORM query helpers for idempotent Interdimensional Transmitter win-table reconciliation."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.db.models import ActionHistory
from backend.db.repos._helpers import loads_json_dict, sanitize_text, to_float


def query_executed_transmitter_actions_in_window(
    session: Session,
    *,
    since_ts: float,
    until_ts: float,
) -> list[tuple[float, str, str]]:
    """Return `(ts, message, reconcile_key)` for executed `ACTIVATE_TRANSMITTER` rows in window."""
    rows = session.execute(
        select(ActionHistory.ts, ActionHistory.message, ActionHistory.details_json)
        .where(
            ActionHistory.kind == "ACTIVATE_TRANSMITTER",
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= to_float(since_ts, 0.0),
            ActionHistory.ts <= to_float(until_ts, 0.0),
        )
        .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
    ).all()
    out: list[tuple[float, str, str]] = []
    for raw_ts, raw_msg, raw_det in rows:
        det = loads_json_dict(raw_det or "")
        rec_key = sanitize_text(det.get("transmitter_reconcile_key") or "", max_len=240)
        out.append((round(to_float(raw_ts, 0.0), 3), sanitize_text(raw_msg or "", max_len=320), rec_key))
    return out


__all__ = ["query_executed_transmitter_actions_in_window"]
