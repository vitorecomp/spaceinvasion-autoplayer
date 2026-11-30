"""Scoreboard query, unpacker, and per-day line formatter for `inbox_sweep_done` runtime events."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json

from backend.core.coercion import coerce_finite_float, coerce_int


@dataclass(frozen=True)
class InboxSweepEventRow:
    """Normalized `inbox_sweep_done` event row from PostgreSQL `runtime_events`."""

    ts: float
    folders: tuple[str, ...]
    pages: int
    stored: int
    deleted: int
    left: int
    seconds: float
    reason: str


def inbox_sweep_query(span: Sequence[object]) -> tuple[str, Sequence[object]]:
    """Return `(sql, params)` reading `inbox_sweep_done` runtime events within `[lo, hi)`."""
    sql = (
        "SELECT ts, details_json::text FROM runtime_events "
        "WHERE kind = 'inbox_sweep_done' AND ts >= %s AND ts < %s ORDER BY ts, id"
    )
    return sql, tuple(span)


def _parse_details(raw: object) -> dict[str, object]:
    if isinstance(raw, Mapping):
        return {str(k): v for k, v in raw.items()}
    if isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if isinstance(loaded, Mapping):
            return {str(k): v for k, v in loaded.items()}
    return {}


def unpack_inbox_sweep_events(raw_rows: Sequence[tuple[object, ...]]) -> list[InboxSweepEventRow]:
    """Decode raw `(ts, details_json)` rows into typed `InboxSweepEventRow` objects."""
    out: list[InboxSweepEventRow] = []
    for row in raw_rows or ():
        if not row:
            continue
        ts = coerce_finite_float(row[0], 0.0)
        det = _parse_details(row[1] if len(row) > 1 else None)
        raw_folders = det.get("folders")
        folders = (
            tuple(str(f).strip() for f in raw_folders if str(f).strip())
            if isinstance(raw_folders, Sequence) and not isinstance(raw_folders, (str, bytes, bytearray))
            else ()
        )
        out.append(
            InboxSweepEventRow(
                ts=ts,
                folders=folders,
                pages=max(0, coerce_int(det.get("pages"), 0)),
                stored=max(0, coerce_int(det.get("stored"), 0)),
                deleted=max(0, coerce_int(det.get("deleted"), 0)),
                left=max(0, coerce_int(det.get("left"), 0)),
                seconds=max(0.0, coerce_finite_float(det.get("seconds"), 0.0)),
                reason=str(det.get("reason") or "completed"),
            )
        )
    return out


def inbox_sweep_for_day(events: Sequence[InboxSweepEventRow], day_start: float, day_end: float) -> dict[str, object]:
    """Aggregate completed `inbox_sweep_done` runs inside `[day_start, day_end)`."""
    day_ev = [e for e in events if day_start <= e.ts < day_end]
    if not day_ev:
        return {"runs": 0, "folders": [], "pages": 0, "stored": 0, "deleted": 0, "left": None, "seconds": 0.0}
    seen_folders: list[str] = []
    for ev in day_ev:
        for f in ev.folders:
            if f not in seen_folders:
                seen_folders.append(f)
    return {
        "runs": len(day_ev),
        "folders": seen_folders,
        "pages": sum(e.pages for e in day_ev),
        "stored": sum(e.stored for e in day_ev),
        "deleted": sum(e.deleted for e in day_ev),
        "left": day_ev[-1].left,
        "seconds": round(sum(e.seconds for e in day_ev), 2),
        "reason": day_ev[-1].reason,
    }


def format_inbox_sweep_day_line(data: Mapping[str, object]) -> str:
    """Format one aligned scoreboard line summarizing a day's `inbox_sweep` runs."""
    runs = max(0, coerce_int(data.get("runs"), 0))
    if runs <= 0:
        return "  inbox sweep                  -"
    raw_folders = data.get("folders")
    folders_txt = (
        ",".join(str(f) for f in raw_folders if str(f).strip())
        if isinstance(raw_folders, Sequence) and not isinstance(raw_folders, (str, bytes, bytearray))
        else "-"
    ) or "-"
    pages = max(0, coerce_int(data.get("pages"), 0))
    stored = max(0, coerce_int(data.get("stored"), 0))
    deleted = max(0, coerce_int(data.get("deleted"), 0))
    left = data.get("left")
    left_txt = str(coerce_int(left, 0)) if left is not None else "-"
    secs = max(0.0, coerce_finite_float(data.get("seconds"), 0.0))
    return (
        f"  inbox sweep                  {runs} run(s) ({folders_txt}): "
        f"{pages} pages, +{stored} stored, {deleted} deleted, {left_txt} left ({secs:.1f}s)"
    )


__all__ = [
    "InboxSweepEventRow",
    "format_inbox_sweep_day_line",
    "inbox_sweep_for_day",
    "inbox_sweep_query",
    "unpack_inbox_sweep_events",
]
