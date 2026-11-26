"""Quiet one-shot phone alert for newly created colony field-capacity conflicts (max 1/planet/day)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone, tzinfo
import logging
import weakref
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend.core.redaction import redact_text
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_int
from backend.runtime.bridge._operator_alerts_text import (
    AlertRuntimeState,
    format_alert_utc_time,
    resolve_alert_universe_label,
)
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked

_LOGGER = logging.getLogger(__name__)
FIELD_CONFLICT_ALERTS_META_KEY: str = "operator_alerts_field_conflict_state"
_MAX_TRACKED_CONFLICT_KEYS: int = 200
_MAX_TRACKED_PLANETS: int = 64


@dataclass
class _FieldConflictAlertLedger:
    """Per-bridge daily throttle & one-shot conflict dedupe state (persisted in ``meta``)."""

    hydrated: bool = False
    last_day_by_planet: dict[str, str] = field(default_factory=dict)
    alerted_conflict_keys: list[str] = field(default_factory=list)


_LEDGER_BY_CTX: weakref.WeakKeyDictionary[BridgeContext, _FieldConflictAlertLedger] = weakref.WeakKeyDictionary()


def _berlin_tz() -> tzinfo:
    try:
        return ZoneInfo("Europe/Berlin")
    except ZoneInfoNotFoundError:
        return timezone.utc


def _berlin_day_str(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=_berlin_tz()).strftime("%Y-%m-%d")


def _get_ledger(ctx: BridgeContext) -> _FieldConflictAlertLedger:
    ledger = _LEDGER_BY_CTX.get(ctx)
    if ledger is None:
        ledger = _FieldConflictAlertLedger()
        _LEDGER_BY_CTX[ctx] = ledger
    if not ledger.hydrated and ctx.db is not None:
        ledger.hydrated = True
        try:
            raw = ctx.db.load_meta_json(FIELD_CONFLICT_ALERTS_META_KEY)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to load %s from meta", FIELD_CONFLICT_ALERTS_META_KEY, exc_info=True)
            return ledger
        if isinstance(raw, Mapping):
            raw_days = raw.get("last_day_by_planet")
            if isinstance(raw_days, Mapping):
                for pk, day_val in raw_days.items():
                    pk_s = str(pk).strip()[:64]
                    day_s = str(day_val).strip()[:16]
                    if pk_s and day_s:
                        ledger.last_day_by_planet[pk_s] = day_s
            raw_keys = raw.get("alerted_conflict_keys")
            if isinstance(raw_keys, list):
                ledger.alerted_conflict_keys = [str(k).strip()[:128] for k in raw_keys if str(k).strip()][
                    -_MAX_TRACKED_CONFLICT_KEYS:
                ]
    return ledger


def _persist_ledger(ctx: BridgeContext, ledger: _FieldConflictAlertLedger, *, ts: float) -> None:
    if ctx.db is None or is_universe_mismatch_blocked(ctx) or bool(ctx.bot_control.get("universe_mismatch_blocked")):
        return
    if len(ledger.last_day_by_planet) > _MAX_TRACKED_PLANETS:
        trimmed = sorted(ledger.last_day_by_planet.items(), key=lambda kv: kv[1])[-_MAX_TRACKED_PLANETS:]
        ledger.last_day_by_planet = dict(trimmed)
    payload: dict[str, object] = {
        "last_day_by_planet": dict(ledger.last_day_by_planet),
        "alerted_conflict_keys": list(ledger.alerted_conflict_keys[-_MAX_TRACKED_CONFLICT_KEYS:]),
    }
    try:
        ctx.db.save_meta_json(FIELD_CONFLICT_ALERTS_META_KEY, payload, ts=ts)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to persist %s", FIELD_CONFLICT_ALERTS_META_KEY, exc_info=True)


def _planet_throttle_key(conflict: Mapping[str, object]) -> str:
    pid = safe_api_int(conflict.get("planet_id"), 0)
    if pid > 0:
        return f"pid:{pid}"
    coords = bounded_api_str(conflict.get("planet_coords") or "", default="").strip()
    if coords:
        return f"coords:{coords}"
    ck = bounded_api_str(conflict.get("conflict_key") or "", default="").strip()
    return f"key:{ck}" if ck else "unknown"


def _build_field_conflict_alert_text(
    ctx: BridgeContext,
    conflict: Mapping[str, object],
    *,
    eff_now: float,
) -> tuple[str, str]:
    pid = safe_api_int(conflict.get("planet_id"), 0)
    p_coords = redact_text(bounded_api_str(conflict.get("planet_coords") or "", default="")).strip()[:32]
    p_name = ""
    if pid > 0 and ctx.custom_planet_names.get(str(pid)):
        p_name = redact_text(ctx.custom_planet_names[str(pid)])[:48]
    elif conflict.get("planet_name"):
        p_name = redact_text(bounded_api_str(conflict.get("planet_name"), default=""))[:48]
    p_label = f"{p_name} [{p_coords}]" if (p_name and p_coords) else (f"[{p_coords}]" if p_coords else f"planet {pid}")
    raw_detail = conflict.get("detail")
    detail: Mapping[str, object] = raw_detail if isinstance(raw_detail, Mapping) else {}
    b_name = redact_text(
        bounded_api_str(
            conflict.get("blocked_building_name")
            or detail.get("blocked_building_name")
            or conflict.get("blocked_building_key")
            or "Building",
            default="Building",
        )
    )[:48]
    b_lvl = max(0, safe_api_int(conflict.get("blocked_target_level"), 0))
    cand_k = redact_text(bounded_api_str(conflict.get("candidate_building_key") or "", default=""))[:16]
    cand_l = max(0, safe_api_int(conflict.get("candidate_level"), 0))
    cand_hint = f" (candidate: {cand_k} L{cand_l})" if cand_k else ""
    uni_label = resolve_alert_universe_label(ctx)
    utc_str = format_alert_utc_time(eff_now)
    title = f"Field limit reached on {p_label}"
    body = (
        f"New field conflict on {p_label}: 0 free fields for {b_name} L{b_lvl}{cand_hint}. "
        f"Bot paused builds on this slot and will not auto-demolish — open Action Graph to choose "
        f"Demolish or Keep & Reserve. ({uni_label}, {utc_str})"
    )
    return title, body


def _collect_field_conflict_alert(
    ctx: BridgeContext,
    rt: AlertRuntimeState,
    conflict: Mapping[str, object],
    *,
    eff_now: float,
) -> tuple[dict[str, object] | None, list[tuple[str, str]]]:
    ck = bounded_api_str(conflict.get("conflict_key") or "", default="").strip()[:128]
    if not ck or str(conflict.get("status", "pending")).strip().lower() != "pending":
        return None, []
    planet_key = _planet_throttle_key(conflict)
    day_str = _berlin_day_str(eff_now)
    with rt.lock:
        ledger = _get_ledger(ctx)
        if ck in ledger.alerted_conflict_keys:
            return None, []
        if ledger.last_day_by_planet.get(planet_key) == day_str:
            return None, []
        ledger.last_day_by_planet[planet_key] = day_str
        ledger.alerted_conflict_keys.append(ck)
        if len(ledger.alerted_conflict_keys) > _MAX_TRACKED_CONFLICT_KEYS:
            ledger.alerted_conflict_keys = ledger.alerted_conflict_keys[-_MAX_TRACKED_CONFLICT_KEYS:]
        _persist_ledger(ctx, ledger, ts=eff_now)
    title, body = _build_field_conflict_alert_text(ctx, conflict, eff_now=eff_now)
    return None, [(title, body)]


def notify_field_conflict_created(
    ctx: BridgeContext,
    conflict: Mapping[str, object],
    *,
    now_ts: float | None = None,
) -> int:
    """Send at most one quiet phone note per planet per Berlin day for a newly created field conflict."""
    from backend.runtime.bridge.operator_alerts import dispatch_scoped_updates

    return dispatch_scoped_updates(
        ctx,
        lambda rt, eff_now: _collect_field_conflict_alert(ctx, rt, conflict, eff_now=eff_now),
        now_ts=now_ts,
    )


__all__ = ["FIELD_CONFLICT_ALERTS_META_KEY", "notify_field_conflict_created"]
