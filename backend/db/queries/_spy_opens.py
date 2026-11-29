"""Focused ORM query counting live `SPY` `internalFleet` opens in `action_history`."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.db.models import ActionHistory
from backend.db.repos._helpers import sanitize_text, to_float

_PRE_PAGE_SPY_ABORT_MARKERS: tuple[str, ...] = (
    "blocked preflight",
    "aborted before",
    "cooled down",
    "protected",
    "bashed",
    "no spy probes",
    "fleet slots",
    "no free fleet slot",
    "fleet slot reserved",
    "slot busy",
    "quiet hours",
    "probation",
    "via galaxy",
)


def query_spy_fleet_opens_since(
    session: Session,
    *,
    since_ts: float,
    until_ts: float | None = None,
) -> int:
    """Count `action_history` `SPY` rows in `[since_ts, until_ts]` that opened `internalFleet`."""
    lo = to_float(since_ts, 0.0)
    stmt = select(ActionHistory.executed, ActionHistory.message).where(
        ActionHistory.kind == "SPY",
        ActionHistory.dry_run == 0,
        ActionHistory.ts >= lo,
    )
    if until_ts is not None:
        stmt = stmt.where(ActionHistory.ts <= to_float(until_ts, 0.0))
    rows = session.execute(stmt).all()
    count = 0
    for executed, raw_msg in rows:
        msg_l = sanitize_text(raw_msg or "", max_len=240).lower()
        if "via galaxy" in msg_l or "quick-spy" in msg_l:
            continue
        if int(executed or 0) == 1:
            count += 1
            continue
        if any(m in msg_l for m in _PRE_PAGE_SPY_ABORT_MARKERS):
            continue
        if msg_l:
            count += 1
    return count


__all__ = ["query_spy_fleet_opens_since"]
