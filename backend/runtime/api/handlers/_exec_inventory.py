"""Guarded operator-only read-only ``inventory_inspect`` API command handler."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import sys
from typing import Protocol, runtime_checkable

from selenium.common.exceptions import NoSuchElementException

from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.redaction import redact_text
from backend.parsing import (
    BonusInventoryPanelState,
    parse_bonus_inventory_panel,
    redact_mission_panel_content,
    truncate_redacted_html,
)
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.handlers._exec_inventory_log import (
    build_inventory_inspect_response,
    format_inventory_outcome_message,
    record_inventory_inspect_telemetry,
)
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._hostile_lifecycle import get_carried_hostile_alerts, resolve_bridge_now_wall
from backend.runtime.bridge.universe_guard import raise_if_automation_blocked
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import extract_selected_planet_id
from backend.session.client._inventory_inspect import INVENTORY_WAIT_TIMEOUT_SECONDS, InventoryInspectError
from backend.session.client._missions_cleanup import MissionPageCleanupResult
from backend.session.limiter import RateLimitError

_LOGGER = logging.getLogger(__name__)
_GATE_EXCEPTIONS = (AntiBotChallengeError, SpaceInvasionAuthError, RateLimitError)


@dataclass(frozen=True)
class InventoryInspectParams:
    """Parameters for strictly read-only ``inventory_inspect`` (opens no item, clicks only the tab)."""


@runtime_checkable
class _InventoryInspectClient(Protocol):
    """Browser client capability needed for read-only ``inventory_inspect``."""

    def navigate_menu(self, action: str, *, priority: str = "normal") -> str: ...

    def open_economy_bonus_inventory_tab(self, *, timeout_seconds: float = INVENTORY_WAIT_TIMEOUT_SECONDS) -> str: ...


@runtime_checkable
class _InventoryCleanupClient(Protocol):
    """Optional post-inspect cleanup and planet-switch verification surface."""

    def cleanup_economy_inventory_page(self, *, preferred_planet_id: int | None = None) -> MissionPageCleanupResult: ...


def _ensure_inventory_inspect_allowed(bridge: BrowserBridgeFacade) -> None:
    ctx = bridge.ctx
    raise_if_automation_blocked(ctx)
    if bool(ctx.bot_control.get("login_blocked")):
        msg = str(ctx.bot_control.get("login_message") or "").strip()
        raise SpaceInvasionAuthError(msg or "Login gate is open; resolve authentication in the browser and retry.")
    if bool(ctx.bot_control.get("paused")):
        raise ApiRequestError(
            "Automation is paused; resume before running 'inventory_inspect'.",
            status_code=409,
            error_code="automation_paused",
        )
    now_wall = resolve_bridge_now_wall(ctx, ctx.last_state)
    has_active_attack = ctx.last_state is not None and has_active_hostile_attack(ctx.last_state, now_ts=now_wall)
    if has_active_attack or bool(get_carried_hostile_alerts(ctx, ctx.last_state, now_ts=now_wall)):
        raise ApiRequestError(
            "Hostile attack alert active; 'inventory_inspect' is deferred until the threat clears.",
            status_code=409,
            error_code="hostile_alert_active",
        )


def _safe_redacted_inventory_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    scrubbed = redact_mission_panel_content(raw_html).html or redact_text(raw_html)
    return truncate_redacted_html(scrubbed, max_chars=32768)


def _run_inventory_finally_cleanup(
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
    if isinstance(live_client, _InventoryCleanupClient):
        try:
            res = live_client.cleanup_economy_inventory_page(preferred_planet_id=preferred_pid)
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
        "Client lacks cleanup_economy_inventory_page.",
    )
    return res, None


def _finalize_inventory_finally(
    bridge: BrowserBridgeFacade,
    live_client: object,
    *,
    state_box: dict[str, object],
    exc_cur: BaseException | None,
) -> None:
    raw_redacted_html = _safe_redacted_inventory_html(str(state_box["raw_html"] or ""))
    pref_raw = state_box["preferred_pid"]
    preferred_pid = pref_raw if isinstance(pref_raw, int) and not isinstance(pref_raw, bool) else None
    cleanup_res, cleanup_gate_exc = _run_inventory_finally_cleanup(
        bridge, live_client, preferred_pid=preferred_pid, caught_exc=exc_cur
    )
    post_err_str = redact_text(f"{type(exc_cur).__name__}: {exc_cur}") if exc_cur is not None else ""
    parsed_obj = state_box["parsed"]
    parsed = parsed_obj if isinstance(parsed_obj, BonusInventoryPanelState) else None
    row_count = len(parsed.rows) if parsed is not None else 0
    multi_count = len(parsed.multi_production_stock.rows) if parsed is not None else 0
    alien_count = len(parsed.alien_bonus_stock.rows) if parsed is not None else 0
    red_cnt_raw = state_box["redacted_count"]
    redacted_count = int(red_cnt_raw) if isinstance(red_cnt_raw, int) else 0

    severity, summary_msg = format_inventory_outcome_message(
        row_count=row_count,
        multi_count=multi_count,
        alien_count=alien_count,
        cleanup_res=cleanup_res,
        post_err_str=post_err_str,
    )
    if severity == "error":
        _LOGGER.critical("%s", summary_msg)
    act_rec, notif_id = record_inventory_inspect_telemetry(
        bridge,
        parsed=parsed,
        redacted_count=redacted_count,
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
            "severity": severity,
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


def _execute_inventory_with_finally(
    bridge: BrowserBridgeFacade, live_client: _InventoryInspectClient
) -> dict[str, object]:
    fallback_pid = bridge.ctx.last_state.active_planet_id if bridge.ctx.last_state is not None else None
    try:
        nav_html = str(live_client.navigate_menu("internalEconomy", priority="interactive") or "")
    except NoSuchElementException as exc:
        raise ApiRequestError(
            "Visible Navi link for 'internalEconomy' was not found in F_Navi.",
            error_code="economy_menu_link_not_found",
        ) from exc

    preferred_pid = extract_selected_planet_id(nav_html) or fallback_pid
    state_box: dict[str, object] = {
        "raw_html": nav_html,
        "preferred_pid": preferred_pid,
        "parsed": None,
        "redacted_count": 0,
        "raw_redacted_html": "",
        "cleanup_res": None,
        "action_recorded": False,
        "notification_id": None,
        "severity": "info",
        "message": "",
    }
    parsed: BonusInventoryPanelState | None = None
    redacted_html = ""
    redacted_text = ""
    redacted_tokens: list[str] = []
    redacted_count = 0
    full_html = nav_html

    try:
        try:
            full_html = str(
                live_client.open_economy_bonus_inventory_tab(timeout_seconds=INVENTORY_WAIT_TIMEOUT_SECONDS) or ""
            )
        except InventoryInspectError as exc:
            if exc.after_html:
                state_box["raw_html"] = exc.after_html
            raise ApiRequestError(str(exc), status_code=exc.status_code, error_code=exc.error_code) from exc

        state_box["raw_html"] = full_html
        parsed = parse_bonus_inventory_panel(full_html)
        if not parsed.has_panel:
            raise ApiRequestError(
                "Missing #setting-multi Bonus Inventory panel on internalEconomy.",
                status_code=502,
                error_code="inventory_panel_missing",
            )
        redacted = redact_mission_panel_content(parsed.panel_html)
        redacted_html = redacted.html
        redacted_text = redacted.text or parsed.panel_text
        redacted_tokens = list(redacted.redacted_tokens)
        redacted_count = int(redacted.redacted_count)
        state_box["parsed"] = parsed
        state_box["redacted_count"] = redacted_count
    finally:
        _finalize_inventory_finally(bridge, live_client, state_box=state_box, exc_cur=sys.exc_info()[1])

    assert parsed is not None
    final_cleanup = state_box["cleanup_res"]
    assert isinstance(final_cleanup, MissionPageCleanupResult)
    return build_inventory_inspect_response(
        parsed=parsed,
        html_bytes=len(full_html.encode("utf-8")),
        panel_html=redacted_html,
        panel_text=redacted_text,
        redacted_tokens=redacted_tokens,
        redacted_count=redacted_count,
        raw_redacted_html=str(state_box["raw_redacted_html"] or ""),
        cleanup_res=final_cleanup,
        state_box=state_box,
    )


def cmd_inventory_inspect(bridge: BrowserBridgeFacade, _params: InventoryInspectParams) -> dict[str, object]:
    """Read-only inspect of ``internalEconomy`` Bonus Inventory (``#setting-multi`` + ``SI_TPL.ecoOverview``)."""

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        _ensure_inventory_inspect_allowed(bridge)
        live_client = session.get_client()
        if not isinstance(live_client, _InventoryInspectClient):
            raise ApiRequestError(
                "Browser client does not support internalEconomy Bonus Inventory inspection.",
                status_code=502,
                error_code="inventory_inspect_unavailable",
            )
        return _execute_inventory_with_finally(bridge, live_client)

    return run_browser_command(bridge, "inventory_inspect", {}, _run)


def register_inventory_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register strictly read-only operator ``inventory_inspect`` command."""
    registry.command(
        "inventory_inspect",
        needs_browser=True,
        mutates=False,
        summary=(
            "Read-only operator inspection of internalEconomy Bonus Inventory (#setting-multi "
            "stock & SI_TPL.ecoOverview timers; never clicks activation/conversion/use controls)."
        ),
        params=InventoryInspectParams,
    )(cmd_inventory_inspect)


__all__ = ["InventoryInspectParams", "cmd_inventory_inspect", "register_inventory_handlers"]
