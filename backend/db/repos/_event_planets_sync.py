"""Meta-table sync helpers for `galaxy_debris_amounts` and `event_planets_state` (zero migrations)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.coercion import coerce_finite_float
from backend.db.models.settings import MetaEntry
from backend.db.repos._helpers import normalize_coords, sanitize_text
from backend.db.repos.settings import SettingsRepository

EVENT_PLANETS_META_KEY: str = "event_planets_state"
EVENT_PLANET_PRUNE_AGE_SECONDS: float = 48.0 * 3600.0


class _EventSlotLike(Protocol):
    @property
    def coords(self) -> str: ...
    @property
    def has_debris(self) -> bool: ...
    @property
    def is_event_planet(self) -> bool: ...
    @property
    def event_planet_image(self) -> str: ...
    @property
    def is_special_rubble(self) -> bool: ...


def _decode_json_dict(raw_val: object) -> dict[str, object]:
    if isinstance(raw_val, str) and raw_val:
        try:
            parsed = json.loads(raw_val)
            return dict(parsed) if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return dict(raw_val) if isinstance(raw_val, dict) else {}


def _apply_debris_updates(
    settings: SettingsRepository,
    raw_map: object,
    debris_updates: Mapping[str, list[object] | None],
    now_ts: float,
) -> None:
    deb_map: dict[str, object] = dict(raw_map) if isinstance(raw_map, dict) else {}
    changed = False
    for dc, dval in debris_updates.items():
        if dval is None:
            if dc in deb_map:
                deb_map.pop(dc, None)
                changed = True
        elif deb_map.get(dc) != dval:
            deb_map[dc] = dval
            changed = True
    if changed:
        settings.upsert_meta_json("galaxy_debris_amounts", deb_map, ts=now_ts)


def sync_debris_meta(
    session: Session,
    debris_updates: Mapping[str, list[object] | None],
    now_ts: float,
) -> None:
    """Batch-sync scanned debris amounts into `meta['galaxy_debris_amounts']`."""
    settings = SettingsRepository(session)
    _apply_debris_updates(settings, settings.get_meta_json("galaxy_debris_amounts"), debris_updates, now_ts)


def _prune_stale_event_entries(ev_map: dict[str, dict[str, object]], now_ts: float) -> bool:
    if now_ts <= 0.0:
        return False
    stale = [
        coords
        for coords, row in ev_map.items()
        if (last_seen := coerce_finite_float(row.get("last_seen_ts"), 0.0)) > 0.0
        and (now_ts - last_seen) > EVENT_PLANET_PRUNE_AGE_SECONDS
    ]
    for coords in stale:
        ev_map.pop(coords, None)
    return bool(stale)


def _normalize_event_planets_dict(raw: object) -> dict[str, dict[str, object]]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, dict[str, object]] = {}
    for raw_k, raw_v in raw.items():
        nc = normalize_coords(str(raw_k or ""))
        if nc and isinstance(raw_v, Mapping):
            out[nc] = dict(raw_v)
    return out


def _load_event_planets_dict(settings: SettingsRepository) -> dict[str, dict[str, object]]:
    return _normalize_event_planets_dict(settings.get_meta_json(EVENT_PLANETS_META_KEY))


def _apply_event_planets_updates(
    settings: SettingsRepository,
    raw_ev: object,
    slots: Sequence[_EventSlotLike],
    now_ts: float,
) -> dict[str, dict[str, object]]:
    ev_map = _normalize_event_planets_dict(raw_ev)
    changed = _prune_stale_event_entries(ev_map, now_ts)
    for sl in slots:
        nc = normalize_coords(sl.coords)
        if not nc:
            continue
        is_ev = bool(getattr(sl, "is_event_planet", False))
        is_spec = bool(getattr(sl, "has_debris", False) and getattr(sl, "is_special_rubble", False))
        if is_ev or is_spec:
            prev = ev_map.get(nc) or {}
            entry: dict[str, object] = {
                "coords": nc,
                "is_event_planet": is_ev,
                "is_special_rubble": is_spec,
                "image": sanitize_text(str(getattr(sl, "event_planet_image", "") or prev.get("image") or "")),
                "last_seen_ts": float(now_ts),
                "last_launched_ts": coerce_finite_float(prev.get("last_launched_ts"), 0.0),
                "cooldown_until_ts": coerce_finite_float(prev.get("cooldown_until_ts"), 0.0),
            }
            if ev_map.get(nc) != entry:
                ev_map[nc] = entry
                changed = True
        elif nc in ev_map:
            ev_map.pop(nc, None)
            changed = True
    if changed:
        settings.upsert_meta_json(EVENT_PLANETS_META_KEY, ev_map, ts=now_ts)
    return ev_map


def sync_event_planets_from_slots(
    session: Session,
    slots: Sequence[_EventSlotLike],
    now_ts: float,
) -> dict[str, dict[str, object]]:
    """Sync scanned event planets and special glowing rubble into `meta['event_planets_state']`."""
    if not slots:
        return {}
    settings = SettingsRepository(session)
    return _apply_event_planets_updates(settings, settings.get_meta_json(EVENT_PLANETS_META_KEY), slots, now_ts)


def sync_debris_and_event_planets_meta(
    session: Session,
    debris_updates: Mapping[str, list[object] | None],
    slots: Sequence[_EventSlotLike],
    now_ts: float,
) -> None:
    """Batch-read `galaxy_debris_amounts` and `event_planets_state` in one SQL SELECT and sync updates."""
    keys: list[str] = []
    if debris_updates:
        keys.append("galaxy_debris_amounts")
    if slots:
        keys.append(EVENT_PLANETS_META_KEY)
    if not keys:
        return
    rows = {
        k: _decode_json_dict(v)
        for k, v in session.execute(select(MetaEntry.key, MetaEntry.value).where(MetaEntry.key.in_(keys)))
    }
    settings = SettingsRepository(session)
    if debris_updates:
        _apply_debris_updates(settings, rows.get("galaxy_debris_amounts"), debris_updates, now_ts)
    if slots:
        _apply_event_planets_updates(settings, rows.get(EVENT_PLANETS_META_KEY), slots, now_ts)


def clear_special_rubble_in_meta(session: Session, norm_coords: str, *, now_ts: float) -> None:
    """Clear `is_special_rubble` for `norm_coords` in `meta['event_planets_state']` (popping if not event planet)."""
    nc = normalize_coords(norm_coords)
    if not nc:
        return
    settings = SettingsRepository(session)
    ev_map = _load_event_planets_dict(settings)
    prev = ev_map.get(nc)
    if prev is None or not bool(prev.get("is_special_rubble")):
        return
    if bool(prev.get("is_event_planet")):
        ev_map[nc] = {**prev, "is_special_rubble": False}
    else:
        ev_map.pop(nc, None)
    settings.upsert_meta_json(EVENT_PLANETS_META_KEY, ev_map, ts=now_ts)


__all__ = [
    "EVENT_PLANETS_META_KEY",
    "EVENT_PLANET_PRUNE_AGE_SECONDS",
    "clear_special_rubble_in_meta",
    "sync_debris_and_event_planets_meta",
    "sync_debris_meta",
    "sync_event_planets_from_slots",
]
