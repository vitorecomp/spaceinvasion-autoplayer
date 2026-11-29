"""ORM query helpers for idempotent Interdimensional Transmitter win-table reconciliation."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.db.models import ActionHistory
from backend.db.repos._helpers import loads_json_dict, sanitize_text, to_float, to_int


def _parse_burst_count_and_prizes(det: dict[str, object]) -> tuple[int, tuple[str, ...]]:
    insp = det.get("inspection")
    srcs = (det, insp) if isinstance(insp, dict) else (det,)
    obs = 0
    for src in srcs:
        obs = max(obs, to_int(src.get("charges_dropped"), 0), to_int(src.get("activation_count"), 0))
    if obs > 0:
        cnt = obs
    else:
        cnt = max(1, *(to_int(src.get("play_count"), 1) for src in srcs))
    prizes: tuple[str, ...] = ()
    for src in srcs:
        raw_prizes = src.get("prizes")
        if isinstance(raw_prizes, list) and raw_prizes:
            prizes = tuple(sanitize_text(p or "", max_len=160) for p in raw_prizes if str(p or "").strip())
            if prizes:
                break
    return cnt, prizes


def query_executed_transmitter_actions_in_window(
    session: Session,
    *,
    since_ts: float,
    until_ts: float,
) -> list[tuple[float, str, str]]:
    """Return `(ts, message, reconcile_key)` for executed `ACTIVATE_TRANSMITTER` rows in window."""
    return [
        (ts, msg, rec_key)
        for ts, msg, rec_key, _cnt, _prizes in query_executed_transmitter_bursts_in_window(
            session, since_ts=since_ts, until_ts=until_ts
        )
    ]


def query_executed_transmitter_bursts_in_window(
    session: Session,
    *,
    since_ts: float,
    until_ts: float,
) -> list[tuple[float, str, str, int, tuple[str, ...]]]:
    """Return `(ts, message, reconcile_key, burst_count, prizes)` for executed `ACTIVATE_TRANSMITTER` rows."""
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
    out: list[tuple[float, str, str, int, tuple[str, ...]]] = []
    for raw_ts, raw_msg, raw_det in rows:
        det = loads_json_dict(raw_det or "")
        rec_key = sanitize_text(det.get("transmitter_reconcile_key") or "", max_len=240)
        cnt, prizes = _parse_burst_count_and_prizes(det)
        out.append((round(to_float(raw_ts, 0.0), 3), sanitize_text(raw_msg or "", max_len=320), rec_key, cnt, prizes))
    return out


__all__ = [
    "query_executed_transmitter_actions_in_window",
    "query_executed_transmitter_bursts_in_window",
]
