"""Guarded post-tab daily card click and telemetry helper for `missions_inspect(open_card=...)`."""

from __future__ import annotations

from html import escape as html_escape
import logging
from typing import Protocol, runtime_checkable

from backend.parsing import (
    extract_opened_mission_content,
    parse_daily_missions_counter,
    parse_missions_panel_state,
    redact_mission_panel_content,
)
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, sanitize_json_dict
from backend.session.client._universe_missions import MissionCardClickResult, MissionsCardClickError

_LOGGER = logging.getLogger(__name__)


@runtime_checkable
class _MissionsCardClient(Protocol):
    """Optional card-open probe capability on `GameBrowserClient`."""

    def open_universe_mission_card(self, card_title: str, before_html: str) -> MissionCardClickResult: ...


def _record_card_probe_telemetry(
    bridge: BrowserBridgeFacade,
    *,
    card_target: str,
    before_counter: str,
    after_counter: str,
    opened_detected: bool,
    panel_changed: bool,
    confirm_count: int,
    message: str,
) -> tuple[bool, int | None]:
    ctx = bridge.ctx
    if ctx.db is None:
        return False, None
    details = sanitize_json_dict(
        {
            "command": "missions_inspect",
            "open_card": card_target,
            "daily_counter_before": before_counter,
            "daily_counter_after": after_counter,
            "opened_detected": opened_detected,
            "panel_changed": panel_changed,
            "confirm_controls_count": confirm_count,
        }
    )
    action_recorded = False
    notif_id: int | None = None
    try:
        ctx.db.record_action(
            source="operator",
            command="missions_inspect",
            action={
                "kind": "MISSIONS_INSPECT_CARD",
                "priority": "P2",
                "target_name": card_target,
                "reason": f"Operator missions_inspect open_card={card_target!r}",
            },
            executed=True,
            dry_run=False,
            message=message,
            details=details,
        )
        action_recorded = True
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record MISSIONS_INSPECT_CARD action_history", exc_info=True)
    try:
        rec = ctx.db.create_or_bump_notification(
            title=f"Missions card clicked: {card_target}",
            message=message,
            severity="info",
            category="missions_inspect",
            action_kind="MISSIONS_INSPECT_CARD",
            target_name=card_target,
            dedupe_key=f"missions_inspect:open_card:{card_target}",
            details=details,
        )
        raw_nid = rec.get("id")
        if isinstance(raw_nid, int) and not isinstance(raw_nid, bool):
            notif_id = raw_nid
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record missions_inspect console notification", exc_info=True)
    return action_recorded, notif_id


def _scrub_span_text(raw: str) -> str:
    return redact_mission_panel_content(f"<span>{html_escape(raw)}</span>").text


def _build_opened_audit_fields(
    *,
    card_target: str,
    loaded_html: str,
    after_html: str,
    alert_text: str,
    opened_ext: object,
) -> tuple[dict[str, object], tuple[str, ...], int, str]:
    from backend.parsing import OpenedMissionDialogExtraction

    if not isinstance(opened_ext, OpenedMissionDialogExtraction):
        raise TypeError("Expected OpenedMissionDialogExtraction")
    opened_redacted = redact_mission_panel_content(opened_ext.opened_html)
    alert_red = redact_mission_panel_content(f"<span>{html_escape(alert_text)}</span>") if alert_text else None
    after_panel = parse_missions_panel_state(after_html)
    after_redacted = redact_mission_panel_content(after_panel.panel_html)
    before_counter_str = opened_ext.daily_counter_before.raw_text or parse_daily_missions_counter(loaded_html).raw_text
    after_counter_str = opened_ext.daily_counter_after.raw_text or before_counter_str

    tokens = tuple(
        sorted(
            {
                *opened_redacted.redacted_tokens,
                *(alert_red.redacted_tokens if alert_red else ()),
                *after_redacted.redacted_tokens,
            }
        )
    )
    redacted_delta = (
        opened_redacted.redacted_count + (alert_red.redacted_count if alert_red else 0) + after_redacted.redacted_count
    )
    if alert_red and opened_redacted.text:
        safe_opened_text = f"Alert dialog: {alert_red.text} | {opened_redacted.text}"
    elif alert_red:
        safe_opened_text = f"Alert dialog: {alert_red.text}"
    else:
        safe_opened_text = opened_redacted.text

    controls_out = [
        {
            "tag": ctrl.tag,
            "text": _scrub_span_text(ctrl.text),
            "input_type": ctrl.input_type,
            "safe_target": _scrub_span_text(ctrl.safe_target),
        }
        for ctrl in opened_ext.confirm_controls
    ]
    picked_or_changed = bool(
        opened_ext.panel_changed or before_counter_str != after_counter_str or opened_ext.opened_detected
    )
    ctrl_summary = f", controls={len(controls_out)} (not clicked)" if controls_out else ""
    summary_msg = (
        f"Clicked daily card {card_target!r}; daily counter: {before_counter_str or 'unknown'} -> "
        f"{after_counter_str or 'unknown'}; opened={opened_ext.opened_detected}{ctrl_summary}."
    )
    extra = {
        "open_card": card_target,
        "card_clicked": True,
        "opened_detected": opened_ext.opened_detected,
        "opened_html": opened_redacted.html,
        "opened_text": safe_opened_text,
        "panel_after_html": after_redacted.html,
        "panel_after_text": after_redacted.text,
        "daily_counter_before": before_counter_str,
        "daily_counter_after": after_counter_str,
        "card_picked_or_changed": picked_or_changed,
        "confirm_controls": controls_out,
        "message": summary_msg,
    }
    return extra, tokens, redacted_delta, summary_msg


def open_and_audit_mission_card(
    bridge: BrowserBridgeFacade,
    live_client: object,
    *,
    card_target: str,
    loaded_html: str,
    base_payload: dict[str, object],
    base_tokens: tuple[str, ...],
    base_redacted_count: int,
) -> dict[str, object]:
    """Click whitelisted daily mission card once, verify zero price/Urplasma, redact output, log 1 action + alert."""
    if not isinstance(live_client, _MissionsCardClient):
        raise ApiRequestError(
            "Browser client does not support guarded mission card inspection.",
            status_code=502,
            error_code="missions_card_unavailable",
        )
    try:
        click_res = live_client.open_universe_mission_card(card_target, loaded_html)
    except MissionsCardClickError as exc:
        raise ApiRequestError(str(exc), status_code=exc.status_code, error_code=exc.error_code) from exc

    opened_ext = extract_opened_mission_content(
        loaded_html,
        click_res.after_html,
        card_title=card_target,
        alert_text=click_res.alert_text,
    )
    if opened_ext.has_price_or_currency:
        raise ApiRequestError(
            opened_ext.blocked_reason or "Price or Urplasma marker detected after clicking mission card.",
            status_code=409,
            error_code=opened_ext.blocked_code or "mission_price_or_urplasma_detected",
        )

    extra, new_tokens, redacted_delta, summary_msg = _build_opened_audit_fields(
        card_target=card_target,
        loaded_html=loaded_html,
        after_html=click_res.after_html,
        alert_text=click_res.alert_text,
        opened_ext=opened_ext,
    )
    ctrls = extra["confirm_controls"]
    confirm_count = len(ctrls) if isinstance(ctrls, list) else 0
    action_recorded, notif_id = _record_card_probe_telemetry(
        bridge,
        card_target=card_target,
        before_counter=str(extra["daily_counter_before"]),
        after_counter=str(extra["daily_counter_after"]),
        opened_detected=opened_ext.opened_detected,
        panel_changed=opened_ext.panel_changed,
        confirm_count=confirm_count,
        message=summary_msg,
    )
    return sanitize_json_dict(
        {
            **base_payload,
            **extra,
            "redacted_tokens": sorted({*base_tokens, *new_tokens}),
            "redacted_count": base_redacted_count + redacted_delta,
            "panel_after_html": str(extra["panel_after_html"]) or str(base_payload["panel_html"]),
            "panel_after_text": str(extra["panel_after_text"]) or str(base_payload["panel_text"]),
            "action_recorded": action_recorded,
            "notification_id": notif_id,
        }
    )


__all__ = ["open_and_audit_mission_card"]
