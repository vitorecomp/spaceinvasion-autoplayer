"""Pure constants, action-reason codecs, and command payload builder for `RECALL_FLEET`."""

from __future__ import annotations

from collections.abc import Mapping
import re

from backend.core.coercion import coerce_finite_float
from backend.core.coords import normalize_coords
from backend.core.standing_save import format_escape_ships_note, parse_escape_ships_note

PENDING_ESCAPE_RECALLS_META_KEY: str = "pending_escape_recalls"
ESCAPE_RECALL_CONFIRM_PENDING_META_KEY: str = "escape_recall_confirm_pending"
ESCAPE_RECALL_CONFIRM_HOME_READS: int = 2
ESCAPE_RECALL_CONFIRM_MIN_GAP_SECONDS: float = 30.0
ESCAPE_RECALL_MIN_REMAINING_SECONDS: float = 60.0
ESCAPE_RECALL_REASON_PREFIX: str = "Auto-recall P0 escape:"
RECALL_FLEET_MARKER: str = "[Recall P0 escape]"

_FLIGHT_RE = re.compile(r"\[Flight:\s*(\d{1,20})\]", re.IGNORECASE | re.ASCII)
_ORIGIN_RE = re.compile(r"\[Origin:\s*(\d{1,2}:\d{1,3}:\d{1,2})\]", re.IGNORECASE | re.ASCII)
_DEST_RE = re.compile(r"\[Dest:\s*(\d{1,2}:\d{1,3}:\d{1,2})\]", re.IGNORECASE | re.ASCII)
_MISSION_RE = re.compile(r"\[Mission:\s*([^\]]+)\]", re.IGNORECASE | re.ASCII)
_MIN_REM_RE = re.compile(r"\[MinRem:\s*([0-9]+(?:\.[0-9]+)?)\]", re.IGNORECASE | re.ASCII)
_ALERT_RE = re.compile(r"\[Alert:\s*([^\]]+)\]", re.IGNORECASE | re.ASCII)
_LAUNCHED_RE = re.compile(r"\[Launched:\s*([0-9]+(?:\.[0-9]+)?)\]", re.IGNORECASE | re.ASCII)
_OUTCOME_RE = re.compile(r"\[Outcome:\s*([a-z0-9_-]{1,32})\]", re.IGNORECASE | re.ASCII)
_RECALL_REASON_LABELS: dict[str, str] = {
    "recalled": "hostile alert recalled",
    "landed": "attack landed",
    "expired": "hostile alert expired",
}


def format_recall_fleet_reason(
    *,
    flight_id: str = "",
    origin_coords: str = "",
    dest_coords: str = "",
    ships: Mapping[str, int] | None = None,
    alert_key: str = "",
    launched_ts: float = 0.0,
    clear_reads: int = 0,
    resolved_reason: str = "recalled",
    expected_mission: str | None = "Escape flight",
    min_remaining_seconds: float | None = None,
    prefix: str | None = None,
) -> str:
    """Format a deterministic `RECALL_FLEET` action reason embedding strict verification metadata."""
    clean_out = str(resolved_reason or "recalled").strip().lower()
    if clean_out not in _RECALL_REASON_LABELS:
        clean_out = "recalled"
    out_label = _RECALL_REASON_LABELS[clean_out]
    head = (
        prefix.strip()
        if isinstance(prefix, str) and prefix.strip()
        else f"{ESCAPE_RECALL_REASON_PREFIX} {out_label} ({int(clear_reads)}/{ESCAPE_RECALL_CONFIRM_HOME_READS} clear home reads)"
    )
    parts = [head, RECALL_FLEET_MARKER]
    fid = str(flight_id or "").strip()
    if fid.isdigit():
        parts.append(f"[Flight: {fid}]")
    if expected_mission is not None and str(expected_mission).strip():
        clean_m = str(expected_mission).replace("]", "").strip()[:48]
        parts.append(f"[Mission: {clean_m}]")
    if orig := normalize_coords(origin_coords):
        parts.append(f"[Origin: {orig}]")
    if dest := normalize_coords(dest_coords):
        parts.append(f"[Dest: {dest}]")
    if ships and (ships_note := format_escape_ships_note(ships)):
        parts.append(ships_note)
    if min_remaining_seconds is not None and min_remaining_seconds >= 0.0:
        parts.append(f"[MinRem: {round(float(min_remaining_seconds), 3)}]")
    clean_ak = str(alert_key or "").replace("]", "").strip()[:120]
    if clean_ak:
        parts.append(f"[Alert: {clean_ak}]")
    if launched_ts > 0.0:
        parts.append(f"[Launched: {round(float(launched_ts), 3)}]")
    if prefix is None or not prefix.strip():
        parts.append(f"[Outcome: {clean_out}]")
    return " ".join(parts)


def parse_recall_fleet_meta(reason: object) -> dict[str, object]:
    """Decode strict verification metadata from a `RECALL_FLEET` action reason string."""
    txt = str(reason or "")
    out: dict[str, object] = {}
    if m_f := _FLIGHT_RE.search(txt):
        out["flight_id"] = m_f.group(1)
    if m_m := _MISSION_RE.search(txt):
        out["expected_mission"] = m_m.group(1).strip()
    if m_o := _ORIGIN_RE.search(txt):
        out["origin_coords"] = normalize_coords(m_o.group(1))
    if m_d := _DEST_RE.search(txt):
        out["dest_coords"] = normalize_coords(m_d.group(1))
    if ships := parse_escape_ships_note(txt):
        out["ships"] = ships
    if m_r := _MIN_REM_RE.search(txt):
        rem_v = coerce_finite_float(m_r.group(1), -1.0)
        if rem_v >= 0.0:
            out["min_remaining_seconds"] = rem_v
    if m_a := _ALERT_RE.search(txt):
        out["alert_key"] = m_a.group(1).strip()
    if m_l := _LAUNCHED_RE.search(txt):
        ts_v = coerce_finite_float(m_l.group(1), 0.0)
        if ts_v > 0.0:
            out["launched_ts"] = ts_v
    if m_out := _OUTCOME_RE.search(txt):
        out["resolved_reason"] = m_out.group(1).strip().lower()
    return out


def build_recall_fleet_command_payload(
    reason: object,
    *,
    planet_id: int,
    target_id: int | None,
    planet_coords: str,
    dry_run: bool,
) -> dict[str, object]:
    """Build the `/command` JSON payload for a planned `RECALL_FLEET` action."""
    meta = parse_recall_fleet_meta(reason)
    fid = str(meta.get("flight_id") or "").strip()
    if not fid and target_id is not None and int(target_id) > 0:
        fid = str(int(target_id))
    payload: dict[str, object] = {
        "command": "recall_fleet",
        "expected_mission": str(meta.get("expected_mission") or "Escape flight"),
        "min_remaining_seconds": coerce_finite_float(
            meta.get("min_remaining_seconds"), ESCAPE_RECALL_MIN_REMAINING_SECONDS
        ),
        "dry_run": bool(dry_run),
    }
    if planet_id > 0:
        payload["planet_id"] = int(planet_id)
    if fid:
        payload["flight_id"] = fid
    if orig := str(meta.get("origin_coords") or normalize_coords(planet_coords) or "").strip():
        payload["expected_origin"] = orig
    if dest := str(meta.get("dest_coords") or "").strip():
        payload["expected_dest"] = dest
    raw_ships = meta.get("ships")
    if isinstance(raw_ships, Mapping) and raw_ships:
        payload["expected_ships"] = dict(raw_ships)
    if alert_key := str(meta.get("alert_key") or "").strip():
        payload["alert_key"] = alert_key
    if (lts := coerce_finite_float(meta.get("launched_ts"), 0.0)) > 0.0:
        payload["launched_ts"] = lts
    return payload


__all__ = [
    "ESCAPE_RECALL_CONFIRM_HOME_READS",
    "ESCAPE_RECALL_CONFIRM_MIN_GAP_SECONDS",
    "ESCAPE_RECALL_CONFIRM_PENDING_META_KEY",
    "ESCAPE_RECALL_MIN_REMAINING_SECONDS",
    "ESCAPE_RECALL_REASON_PREFIX",
    "PENDING_ESCAPE_RECALLS_META_KEY",
    "RECALL_FLEET_MARKER",
    "build_recall_fleet_command_payload",
    "format_recall_fleet_reason",
    "parse_recall_fleet_meta",
]
