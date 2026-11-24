"""Shipyard order message parsing, ship ID resolution, and queue-job attribution helpers."""

from __future__ import annotations

from collections.abc import Mapping
import re

from backend.core import catalog
from backend.core._inflight import _resolve_inflight_ship_key, parse_ship_counts_text
from backend.core.coercion import coerce_optional_int, parse_game_int
from backend.core.coords import normalize_coords

_ORDERED_MSG_RE = re.compile(
    r"\bordered\s+([0-9][0-9.,']*)\s*[x×]?\s+(.+?)(?:\s+on\s+\[|\s*[.!]?\s*$)",
    re.IGNORECASE | re.ASCII,
)
_SHIPYARD_QUEUED_RE = re.compile(r"shipyard\s*:\s*([0-9][0-9.,']*)\s*queued", re.IGNORECASE)
_LEAD_QTY_RE = re.compile(r"^\s*([0-9][0-9.,']*)\s*(?:[x×]\s*|\s+)(.+)$")
_TRAIL_QTY_RE = re.compile(r"^(.+?)\s*(?:[x×]\s*([0-9][0-9.,']*)|\(\s*([0-9][0-9.,']*)\s*\))\s*$")
_PREFIX_STRIP_RE = re.compile(r"^\s*(?:shipyard|weapons\s*factory|waffenfabrik)\b\s*(?:[·•:\-|]\s*)?", re.I)


def ship_id_from_key(skey: str | None) -> int | None:
    """Convert canonical `'s16'` key into numeric ID `16` when valid in catalog."""
    if not skey or not skey.startswith("s"):
        return None
    tail = skey[1:]
    if tail.isascii() and tail.isdigit():
        sid = int(tail)
        return sid if sid > 0 and f"s{sid}" in catalog.SHIP_SLUG_BY_KEY else None
    return None


def resolve_ship_name_to_id(raw_name: str) -> int | None:
    """Resolve an English/German/slug ship name to canonical catalog ship ID."""
    cleaned = str(raw_name or "").strip()
    if not cleaned:
        return None
    if (sid := ship_id_from_key(_resolve_inflight_ship_key(cleaned))) is not None:
        return sid
    unit = catalog.resolve_unit("ships", cleaned)
    if isinstance(unit, Mapping):
        if (sid := ship_id_from_key(str(unit.get("id") or ""))) is not None:
            return sid
    low = cleaned.lower()
    for skey, slug in catalog.SHIP_SLUG_BY_KEY.items():
        info = catalog.SHIPS.get(slug) or {}
        if low in (skey.lower(), slug.lower(), str(info.get("name") or "").strip().lower()):
            return ship_id_from_key(skey)
    return None


def parse_ordered_message_qty_ship(message: str) -> tuple[int | None, int | None]:
    """Parse legacy `'Ordered 20x Transmitter on [...].'` messages into `(qty, ship_id)`."""
    txt = str(message or "").strip()
    if not txt:
        return None, None
    m = _ORDERED_MSG_RE.search(txt)
    if not m:
        return None, None
    qty = max(0, parse_game_int(m.group(1)))
    ship_id = resolve_ship_name_to_id(m.group(2))
    return (qty if qty > 0 else None), ship_id


def resolve_ship_id(ship_ref: object = None, *, target_name: str = "", message: str = "") -> int | None:
    """Resolve canonical numeric ship ID from explicit reference, name, or order message."""
    if isinstance(ship_ref, int) and not isinstance(ship_ref, bool) and f"s{ship_ref}" in catalog.SHIP_SLUG_BY_KEY:
        return int(ship_ref)
    if isinstance(ship_ref, str):
        raw = ship_ref.strip()
        if raw.isascii() and raw.isdigit() and f"s{int(raw)}" in catalog.SHIP_SLUG_BY_KEY:
            return int(raw)
        if (sid := resolve_ship_name_to_id(raw)) is not None:
            return sid
    if target_name:
        if (sid := resolve_ship_name_to_id(target_name)) is not None:
            return sid
    if message:
        _qty, msg_sid = parse_ordered_message_qty_ship(message)
        if msg_sid is not None:
            return msg_sid
    return None


def is_shipyard_queue_job(job: object) -> bool:
    """Return True when `job` is a friendly shipyard/Weapons factory `QueueJob`."""
    cat = str(getattr(job, "category", "") or "").strip().lower()
    name_l = str(getattr(job, "name", "") or "").strip().lower()
    detail_l = str(getattr(job, "detail", "") or "").strip().lower()
    comb = f"{name_l} {detail_l}"
    if "hostile" in comb or "enemy" in comb or "feind" in comb:
        return False
    return cat in ("ship", "shipyard") or (cat == "fleet" and detail_l.startswith(("shipyard", "weapons factory")))


def shipyard_job_belongs_to_planet(state: object, planet: object, job: object) -> bool:
    """Return True only when `job` has matching `origin_coords` or active-planet attribution."""
    norm_c = normalize_coords(str(getattr(planet, "coords", "") or ""))
    q_orig = normalize_coords(str(getattr(job, "origin_coords", "") or ""))
    if q_orig:
        return bool(norm_c) and q_orig == norm_c
    active_pid = coerce_optional_int(getattr(state, "active_planet_id", None), None)
    pid = coerce_optional_int(getattr(planet, "planet_id", None), None)
    return active_pid is not None and pid is not None and int(pid) == int(active_pid)


def queue_job_ship_id_and_count(job: object) -> tuple[int | None, int | None]:
    """Extract `(ship_id, explicit_qty_or_None)` from a shipyard `QueueJob`."""
    name = str(getattr(job, "name", "") or "").strip()
    detail = str(getattr(job, "detail", "") or "").strip()
    ship_id: int | None = None
    explicit_qty: int | None = None

    for raw_txt in (detail, name):
        stripped = _PREFIX_STRIP_RE.sub("", raw_txt).strip()
        if not stripped:
            continue
        for skey, cnt in parse_ship_counts_text(stripped).items():
            if cnt > 0 and (sid := ship_id_from_key(skey)) is not None:
                ship_id, explicit_qty = sid, int(cnt)
                break
        if ship_id is not None:
            break

    if m_det := _SHIPYARD_QUEUED_RE.search(detail):
        cnt = max(0, parse_game_int(m_det.group(1)))
        if cnt > 0:
            explicit_qty = cnt

    if ship_id is None:
        raw_sid = coerce_optional_int(getattr(job, "ship_id", None), None)
        cat = str(getattr(job, "category", "") or "").strip().lower()
        bid = coerce_optional_int(getattr(job, "building_id", None), None) if cat in ("ship", "shipyard") else None
        ship_id = resolve_ship_id(raw_sid if raw_sid is not None else bid, target_name=name)

    if ship_id is None:
        clean_name = re.sub(r"\(.*?\)", "", _PREFIX_STRIP_RE.sub("", name)).strip()
        if m_lead := _LEAD_QTY_RE.match(clean_name):
            cnt = max(0, parse_game_int(m_lead.group(1)))
            if (sid := resolve_ship_name_to_id(m_lead.group(2))) is not None:
                ship_id = sid
                explicit_qty = cnt if (cnt > 0 and explicit_qty is None) else explicit_qty
        elif m_trail := _TRAIL_QTY_RE.match(clean_name):
            cnt = max(0, parse_game_int(m_trail.group(2) or m_trail.group(3) or ""))
            if (sid := resolve_ship_name_to_id(m_trail.group(1))) is not None:
                ship_id = sid
                explicit_qty = cnt if (cnt > 0 and explicit_qty is None) else explicit_qty
        elif (sid := resolve_ship_name_to_id(clean_name)) is not None:
            ship_id = sid

    if explicit_qty is None:
        raw_qty = coerce_optional_int(getattr(job, "quantity", None), None)
        if raw_qty is not None and raw_qty > 0:
            explicit_qty = int(raw_qty)
        elif (tlvl := coerce_optional_int(getattr(job, "target_level", None), None)) is not None and tlvl > 0:
            explicit_qty = int(tlvl)
    return ship_id, explicit_qty


__all__ = [
    "is_shipyard_queue_job",
    "parse_ordered_message_qty_ship",
    "queue_job_ship_id_and_count",
    "resolve_ship_id",
    "shipyard_job_belongs_to_planet",
]
