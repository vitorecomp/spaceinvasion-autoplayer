"""One-shot phone alerts for non-rotation special events parsed from `internalUniverse`."""

from __future__ import annotations

from collections.abc import Mapping

from backend.core.event_rules import (
    SPECIAL_EVENT_MAX_TRACKED,
    SPECIAL_EVENT_RETENTION_SECONDS,
    extract_special_events,
    format_special_event_dates,
)
from backend.core.model import SpeedBonusStatus
from backend.core.redaction import redact_text
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float
from backend.runtime.bridge._operator_alerts_hostile import step_hostile_fleet_alerts
from backend.runtime.bridge._operator_alerts_speed_bonus import step_speed_bonus_alert
from backend.runtime.bridge._operator_alerts_text import (
    AlertRuntimeState,
    format_alert_utc_time,
    resolve_alert_universe_label,
    serialize_alert_runtime_state,
)
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked


def _trim_tracked_events(tracked: dict[str, float]) -> bool:
    if len(tracked) <= SPECIAL_EVENT_MAX_TRACKED:
        return False
    keep = sorted(tracked.items(), key=lambda kv: kv[1], reverse=True)[:SPECIAL_EVENT_MAX_TRACKED]
    tracked.clear()
    tracked.update(keep)
    return True


def hydrate_special_event_alert_state(rt: AlertRuntimeState, raw: Mapping[str, object]) -> None:
    """Restore persisted sent non-rotation event keys from `meta['operator_alerts_state']`."""
    raw_map = raw.get("special_event_alerted")
    restored: dict[str, float] = {}
    if isinstance(raw_map, Mapping):
        for raw_k, raw_v in raw_map.items():
            key_s = str(raw_k or "").strip()[:160]
            ts_v = safe_api_float(raw_v, 0.0)
            if key_s and ts_v > 0.0:
                restored[key_s] = round(ts_v, 3)
    _trim_tracked_events(restored)
    rt.special_event_alerted = restored


def build_special_event_alert_text(
    event: Mapping[str, object],
    *,
    uni_label: str,
    utc_str: str,
) -> tuple[str, str]:
    """Build `(title, body)` for a single non-rotation special event alert."""
    name = redact_text(str(event.get("name") or "").strip())[:100] or "Unknown event"
    dates_str = redact_text(
        format_special_event_dates(event.get("start_date"), event.get("end_date"), event.get("dates_text"))
    )[:80]
    status_word = "Active" if bool(event.get("active")) else "Upcoming"
    title = f"SpaceInvasion special event: {name[:60]}"
    body = (
        f"{status_word} non-rotation event on internalUniverse: {name} ({dates_str}). "
        f"No bot action taken. ({uni_label}, {utc_str})"
    )
    return title, body


def step_special_event_alerts(
    rt: AlertRuntimeState,
    *,
    event_calendar: object,
    configured: bool,
    eff_now: float,
    uni_label: str,
    utc_str: str,
    outgoing: list[tuple[str, str]],
) -> bool:
    """Emit at most ONE phone alert per non-rotation event under `rt.lock`."""
    changed = False
    for ev_key, sent_ts in list(rt.special_event_alerted.items()):
        age = eff_now - safe_api_float(sent_ts, 0.0)
        if age > SPECIAL_EVENT_RETENTION_SECONDS:
            rt.special_event_alerted.pop(ev_key, None)
            changed = True
    if not configured:
        return changed
    events = extract_special_events(event_calendar, now_ts=eff_now, include_past=False)
    for event in events:
        ev_key = str(event.get("key") or "").strip()[:160]
        if not ev_key or ev_key in rt.special_event_alerted:
            continue
        rt.special_event_alerted[ev_key] = round(eff_now, 3)
        outgoing.append(build_special_event_alert_text(event, uni_label=uni_label, utc_str=utc_str))
        changed = True
    if _trim_tracked_events(rt.special_event_alerted):
        changed = True
    return changed


def collect_special_event_alert_updates(
    ctx: BridgeContext,
    rt: AlertRuntimeState,
    *,
    event_calendar: object,
    eff_now: float,
) -> tuple[dict[str, object] | None, list[tuple[str, str]]]:
    """Run one locked non-rotation event alert evaluation and return `(persist_snapshot, outgoing)`."""
    uni_label, utc_str = resolve_alert_universe_label(ctx), format_alert_utc_time(eff_now)
    skip_db_persist = is_universe_mismatch_blocked(ctx) or bool(ctx.bot_control.get("universe_mismatch_blocked"))
    outgoing: list[tuple[str, str]] = []
    persist_snapshot: dict[str, object] | None = None
    with rt.lock:
        changed = step_special_event_alerts(
            rt,
            event_calendar=event_calendar,
            configured=True,
            eff_now=eff_now,
            uni_label=uni_label,
            utc_str=utc_str,
            outgoing=outgoing,
        )
        if changed and not skip_db_persist:
            persist_snapshot = serialize_alert_runtime_state(rt)
            rt.has_persisted_state = True
    return persist_snapshot, outgoing


def step_secondary_operator_alerts(
    ctx: BridgeContext,
    rt: AlertRuntimeState,
    *,
    speed_bonus: SpeedBonusStatus | None,
    configured: bool,
    repeat_min: int,
    eff_now: float,
    uni_label: str,
    utc_str: str,
    outgoing: list[tuple[str, str]],
) -> bool:
    """Advance speed-bonus, hostile-fleet, and non-rotation special-event alerts under `rt.lock`."""
    changed = step_speed_bonus_alert(
        rt,
        speed_bonus=speed_bonus,
        configured=configured,
        repeat_min=repeat_min,
        eff_now=eff_now,
        uni_label=uni_label,
        utc_str=utc_str,
        outgoing=outgoing,
    )
    if step_hostile_fleet_alerts(
        ctx,
        rt,
        state=ctx.last_state,
        configured=configured,
        repeat_min=repeat_min,
        eff_now=eff_now,
        uni_label=uni_label,
        utc_str=utc_str,
        outgoing=outgoing,
    ):
        changed = True
    ev_cal = ctx.universe_status.get("event_calendar") if isinstance(ctx.universe_status, Mapping) else None
    if bool(ctx.strategy_config.event_calendar_enabled) and step_special_event_alerts(
        rt,
        event_calendar=ev_cal,
        configured=configured,
        eff_now=eff_now,
        uni_label=uni_label,
        utc_str=utc_str,
        outgoing=outgoing,
    ):
        changed = True
    return changed


__all__ = [
    "build_special_event_alert_text",
    "collect_special_event_alert_updates",
    "hydrate_special_event_alert_state",
    "step_secondary_operator_alerts",
    "step_special_event_alerts",
]
