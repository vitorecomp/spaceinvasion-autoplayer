"""Guarded post-tab daily card click, finally cleanup/planet-switch verify, and telemetry."""

from __future__ import annotations

from html import escape as html_escape
import logging
import sys
from typing import Protocol, runtime_checkable

from backend.core.redaction import redact_text
from backend.parsing import (
    extract_opened_mission_content,
    parse_daily_missions_counter,
    parse_header_planet_options,
    parse_missions_panel_state,
    redact_mission_panel_content,
    truncate_redacted_html,
)
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._exec_missions_card_log import (
    format_card_outcome_message,
    record_card_probe_telemetry,
)
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._helpers import sanitize_json_dict
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._missions_cleanup import MissionPageCleanupResult
from backend.session.client._universe_missions import MissionCardClickResult, MissionsCardClickError
from backend.session.limiter import RateLimitError

_LOGGER = logging.getLogger(__name__)
_GATE_EXCEPTIONS = (AntiBotChallengeError, SpaceInvasionAuthError, RateLimitError)


@runtime_checkable
class _MissionsCardClient(Protocol):
    """Optional card-open probe capability on `GameBrowserClient`."""

    def open_universe_mission_card(self, card_title: str, before_html: str) -> MissionCardClickResult: ...


@runtime_checkable
class _MissionsCleanupClient(Protocol):
    """Optional post-click dialog/frame cleanup and planet-switch verification surface."""

    def cleanup_universe_mission_page(self, *, preferred_planet_id: int | None = None) -> MissionPageCleanupResult: ...


def _scrub_span_text(raw: str) -> str:
    return redact_mission_panel_content(f"<span>{html_escape(raw)}</span>").text


def _safe_redacted_raw_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    scrubbed = redact_mission_panel_content(raw_html).html
    return truncate_redacted_html(scrubbed, max_chars=32768)


def _build_opened_audit_fields(
    *,
    card_target: str,
    loaded_html: str,
    after_html: str,
    alert_text: str,
    opened_ext: object,
) -> tuple[dict[str, object], tuple[str, ...], int]:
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
    extra: dict[str, object] = {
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
    }
    return extra, tokens, redacted_delta


def _run_finally_cleanup(
    bridge: BrowserBridgeFacade,
    live_client: object,
    *,
    preferred_pid: int | None,
    caught_exc: BaseException | None,
) -> tuple[MissionPageCleanupResult, BaseException | None]:
    if isinstance(caught_exc, _GATE_EXCEPTIONS):
        res = MissionPageCleanupResult(
            False, "skipped_gate", False, False, False, 0, preferred_pid, None, preferred_pid, type(caught_exc).__name__
        )
        return res, None
    if isinstance(live_client, _MissionsCleanupClient):
        try:
            res = live_client.cleanup_universe_mission_page(preferred_planet_id=preferred_pid)
        except _GATE_EXCEPTIONS as gate_exc:
            if bridge.ctx.last_state is not None:
                bridge.state_cache.sync_observed_active_planet_state(
                    bridge.ctx.last_state, obs_pid=preferred_pid, obs_confirmed=False
                )
            res = MissionPageCleanupResult(
                False,
                "cleanup_gate_interrupted",
                False,
                False,
                False,
                0,
                preferred_pid,
                None,
                preferred_pid,
                redact_text(f"{type(gate_exc).__name__}: {gate_exc}"),
            )
            return res, gate_exc
        if bridge.ctx.last_state is not None:
            bridge.state_cache.sync_observed_active_planet_state(
                bridge.ctx.last_state,
                obs_pid=res.final_planet_id,
                obs_confirmed=bool(res.planet_switch_verified),
            )
        return res, None
    res = MissionPageCleanupResult(
        False,
        "cleanup_unavailable",
        False,
        False,
        False,
        0,
        preferred_pid,
        None,
        preferred_pid,
        "Client lacks cleanup_universe_mission_page.",
    )
    return res, None


def _click_card_or_capture(
    live_client: _MissionsCardClient,
    *,
    card_target: str,
    loaded_html: str,
) -> tuple[str, str, ApiRequestError | None]:
    try:
        click_res = live_client.open_universe_mission_card(card_target, loaded_html)
        return click_res.after_html, click_res.alert_text, None
    except MissionsCardClickError as exc:
        if not exc.clicked:
            raise ApiRequestError(str(exc), status_code=exc.status_code, error_code=exc.error_code) from exc
        err = ApiRequestError(str(exc), status_code=exc.status_code, error_code=exc.error_code)
        return exc.after_html, exc.alert_text, err


def _finalize_card_finally(
    bridge: BrowserBridgeFacade,
    live_client: object,
    *,
    card_target: str,
    before_counter: str,
    raw_after_html: str,
    preferred_pid: int | None,
    state_box: dict[str, object],
    exc_cur: BaseException | None,
) -> None:
    raw_redacted_html = _safe_redacted_raw_html(raw_after_html)
    cleanup_res, cleanup_gate_exc = _run_finally_cleanup(
        bridge, live_client, preferred_pid=preferred_pid, caught_exc=exc_cur
    )
    post_err_str = redact_text(f"{type(exc_cur).__name__}: {exc_cur}") if exc_cur is not None else ""
    ctrl_count = int(state_box["confirm_count"]) if isinstance(state_box["confirm_count"], int) else 0
    severity, summary_msg = format_card_outcome_message(
        card_target=card_target,
        before_c=before_counter,
        after_c=str(state_box["after_counter"]),
        opened_det=bool(state_box["opened_detected"]),
        ctrl_count=ctrl_count,
        cleanup_res=cleanup_res,
        post_err_str=post_err_str,
    )
    if severity == "error":
        _LOGGER.error("%s", summary_msg)
    act_rec, notif_id = record_card_probe_telemetry(
        bridge,
        card_target=card_target,
        before_counter=before_counter,
        after_counter=str(state_box["after_counter"]),
        opened_detected=bool(state_box["opened_detected"]),
        panel_changed=bool(state_box["panel_changed"]),
        confirm_count=ctrl_count,
        raw_redacted_html=raw_redacted_html,
        cleanup_res=cleanup_res,
        severity=severity,
        message=summary_msg,
        post_error=post_err_str,
    )
    state_box.update(
        {
            "raw_redacted_html": raw_redacted_html,
            "cleanup_res": cleanup_res,
            "action_recorded": act_rec,
            "notification_id": notif_id,
            "message": summary_msg,
        }
    )
    if cleanup_gate_exc is not None:
        raise cleanup_gate_exc
    if (
        exc_cur is not None
        and not isinstance(exc_cur, _GATE_EXCEPTIONS)
        and (not cleanup_res.cleanup_ok or not cleanup_res.planet_switch_verified)
    ):
        if isinstance(exc_cur, ApiRequestError):
            raise ApiRequestError(
                f"{exc_cur} | {summary_msg}",
                status_code=exc_cur.status_code,
                error_code=exc_cur.error_code,
                field=exc_cur.field,
            ) from exc_cur
        raise RuntimeError(f"{exc_cur} | {summary_msg}") from exc_cur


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
    """Click whitelisted daily card once, clean up + verify planet switch + record click in `finally`."""
    if not isinstance(live_client, _MissionsCardClient):
        raise ApiRequestError(
            "Browser client does not support guarded mission card inspection.",
            status_code=502,
            error_code="missions_card_unavailable",
        )
    hdr_opts = parse_header_planet_options(loaded_html)
    fallback_pid = bridge.ctx.last_state.active_planet_id if bridge.ctx.last_state is not None else None
    preferred_pid = next((o.planet_id for o in hdr_opts if o.selected), None) or fallback_pid
    before_counter = parse_daily_missions_counter(loaded_html).raw_text
    raw_after_html, raw_alert_text, pre_raised_err = _click_card_or_capture(
        live_client, card_target=card_target, loaded_html=loaded_html
    )
    state_box: dict[str, object] = {
        "after_counter": before_counter,
        "opened_detected": False,
        "panel_changed": False,
        "confirm_count": 0,
        "raw_redacted_html": "",
        "cleanup_res": None,
        "action_recorded": False,
        "notification_id": None,
        "message": "",
    }
    extra: dict[str, object] = {}
    new_tokens: tuple[str, ...] = ()
    redacted_delta = 0

    try:
        if pre_raised_err is not None:
            raise pre_raised_err
        opened_ext = extract_opened_mission_content(
            loaded_html, raw_after_html, card_title=card_target, alert_text=raw_alert_text
        )
        state_box["after_counter"] = opened_ext.daily_counter_after.raw_text or before_counter
        state_box["opened_detected"] = opened_ext.opened_detected
        state_box["panel_changed"] = opened_ext.panel_changed
        state_box["confirm_count"] = len(opened_ext.confirm_controls)
        if opened_ext.has_price_or_currency:
            raise ApiRequestError(
                opened_ext.blocked_reason or "Price or Urplasma marker detected after clicking mission card.",
                status_code=409,
                error_code=opened_ext.blocked_code or "mission_price_or_urplasma_detected",
            )
        extra, new_tokens, redacted_delta = _build_opened_audit_fields(
            card_target=card_target,
            loaded_html=loaded_html,
            after_html=raw_after_html,
            alert_text=raw_alert_text,
            opened_ext=opened_ext,
        )
    finally:
        _finalize_card_finally(
            bridge,
            live_client,
            card_target=card_target,
            before_counter=before_counter,
            raw_after_html=raw_after_html,
            preferred_pid=preferred_pid,
            state_box=state_box,
            exc_cur=sys.exc_info()[1],
        )

    final_cleanup = state_box["cleanup_res"]
    assert isinstance(final_cleanup, MissionPageCleanupResult)
    all_ok = bool(final_cleanup.cleanup_ok and final_cleanup.planet_switch_verified)
    return sanitize_json_dict(
        {
            **base_payload,
            **extra,
            "ok": all_ok,
            "redacted_tokens": sorted({*base_tokens, *new_tokens}),
            "redacted_count": base_redacted_count + redacted_delta,
            "panel_after_html": str(extra.get("panel_after_html") or base_payload["panel_html"]),
            "panel_after_text": str(extra.get("panel_after_text") or base_payload["panel_text"]),
            "raw_redacted_html": state_box["raw_redacted_html"],
            "cleanup_ok": final_cleanup.cleanup_ok,
            "cleanup_method": final_cleanup.cleanup_method,
            "planet_switch_verified": final_cleanup.planet_switch_verified,
            "cleanup_error": final_cleanup.cleanup_error,
            "warning": str(state_box["message"]) if not all_ok else "",
            "action_recorded": state_box["action_recorded"],
            "notification_id": state_box["notification_id"],
            "message": state_box["message"],
        }
    )


__all__ = ["open_and_audit_mission_card"]
