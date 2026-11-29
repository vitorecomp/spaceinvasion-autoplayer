"""Guarded operator-only ``inventory_activate`` API command handler."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import sys
from typing import Protocol, runtime_checkable

from selenium.common.exceptions import NoSuchElementException

from backend.core.redaction import redact_text
from backend.parsing._inventory_timers import EcoOverviewTimers
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.handlers._exec_inventory_activate_log import (
    build_dry_run_activate_response,
    build_live_activate_response,
    format_inventory_activate_outcome_message,
    new_activate_state_box,
    populate_box_from_activate_res,
    record_inventory_activate_telemetry,
)
from backend.runtime.api.handlers._exec_inventory_log import (
    GATE_EXCEPTIONS,
    ensure_inventory_allowed,
    run_inventory_finally_cleanup,
    safe_redacted_inventory_html,
)
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.session.client._inventory_activate import InventoryActivateError, InventoryActivateResult
from backend.session.client._missions_cleanup import MissionPageCleanupResult

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class InventoryActivateParams:
    """Parameters for guarded operator ``inventory_activate`` command (``dry_run`` defaults to true)."""

    item: str = field(
        metadata={
            "bounds": FieldBounds(
                description=(
                    "Unique Bonus Inventory item selector (e.g. 'Normal Multi Production x5', "
                    "'Alien Spice Cap +10%', or 'enableProd=195721' / 'enableAlienBonus=2898')."
                ),
            )
        }
    )
    dry_run: bool = True


@runtime_checkable
class _InventoryActivateClient(Protocol):
    """Browser client capability needed for guarded ``inventory_activate``."""

    def activate_bonus_inventory_item(self, *, item: str, dry_run: bool = True) -> InventoryActivateResult: ...


def _validate_item_selector(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ApiRequestError(
            "Command parameter 'item' must identify one Bonus Inventory item.",
            field="item",
            error_code="missing_inventory_item",
        )
    return " ".join(raw.split())


def _finalize_inventory_activate_finally(
    bridge: BrowserBridgeFacade,
    live_client: object,
    *,
    item: str,
    state_box: dict[str, object],
    exc_cur: BaseException | None,
) -> None:
    raw_redacted_html = safe_redacted_inventory_html(str(state_box["raw_after_html"] or ""))
    pref_raw = state_box["preferred_pid"]
    preferred_pid = pref_raw if isinstance(pref_raw, int) and not isinstance(pref_raw, bool) else None
    cleanup_res, cleanup_gate_exc = run_inventory_finally_cleanup(
        bridge, live_client, preferred_pid=preferred_pid, caught_exc=exc_cur
    )
    post_err_str = redact_text(f"{type(exc_cur).__name__}: {exc_cur}") if exc_cur is not None else ""
    cnt_b = state_box["count_before"]
    cnt_a = state_box["count_after"]
    count_before = int(cnt_b) if isinstance(cnt_b, int) and not isinstance(cnt_b, bool) else None
    count_after = int(cnt_a) if isinstance(cnt_a, int) and not isinstance(cnt_a, bool) else None
    eco_b = state_box["eco_before"] if isinstance(state_box["eco_before"], EcoOverviewTimers) else None
    eco_a = state_box["eco_after"] if isinstance(state_box["eco_after"], EcoOverviewTimers) else None
    label = str(state_box["matched_title"] or item)

    severity, summary_msg = format_inventory_activate_outcome_message(
        label=label,
        consumed=bool(state_box["consumed"]),
        timer_started=bool(state_box["timer_started"]),
        count_before=count_before,
        count_after=count_after,
        cleanup_res=cleanup_res,
        post_err_str=post_err_str,
    )
    if severity == "error":
        _LOGGER.critical("%s", summary_msg)
    act_rec, notif_id = record_inventory_activate_telemetry(
        bridge,
        item=item,
        matched_title=label,
        control_text=str(state_box["control_text"] or ""),
        control_target=str(state_box["control_target"] or ""),
        action_param=str(state_box["action_param"] or ""),
        count_before=count_before,
        count_after=count_after,
        consumed=bool(state_box["consumed"]),
        timer_started=bool(state_box["timer_started"]),
        confirm_handled=str(state_box["confirm_handled"] or "none"),
        eco_before=eco_b,
        eco_after=eco_a,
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
        and not isinstance(exc_cur, GATE_EXCEPTIONS)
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


def _execute_live_activate_with_finally(
    bridge: BrowserBridgeFacade, live_client: _InventoryActivateClient, *, item: str
) -> dict[str, object]:
    fallback_pid = bridge.ctx.last_state.active_planet_id if bridge.ctx.last_state is not None else None
    act_res: InventoryActivateResult | None = None
    pre_err: ApiRequestError | None = None
    state_box = new_activate_state_box(item, fallback_pid)
    try:
        act_res = live_client.activate_bonus_inventory_item(item=item, dry_run=False)
    except NoSuchElementException as exc:
        raise ApiRequestError(
            "Visible Navi link for 'internalEconomy' was not found in F_Navi.",
            error_code="economy_menu_link_not_found",
        ) from exc
    except InventoryActivateError as exc:
        if not exc.clicked:
            raise ApiRequestError(str(exc), status_code=exc.status_code, error_code=exc.error_code) from exc
        state_box.update(
            {
                "raw_after_html": exc.after_html,
                "preferred_pid": exc.preferred_planet_id or fallback_pid,
                "matched_title": exc.matched_title or item,
                "control_text": exc.control_text,
                "control_target": exc.control_target,
                "action_param": exc.action_param,
            }
        )
        pre_err = ApiRequestError(str(exc), status_code=exc.status_code, error_code=exc.error_code)

    if act_res is not None:
        populate_box_from_activate_res(state_box, act_res, fallback_pid=fallback_pid)
    try:
        if pre_err is not None:
            raise pre_err
        assert act_res is not None
    finally:
        _finalize_inventory_activate_finally(
            bridge, live_client, item=item, state_box=state_box, exc_cur=sys.exc_info()[1]
        )

    assert act_res is not None
    final_cleanup = state_box["cleanup_res"]
    assert isinstance(final_cleanup, MissionPageCleanupResult)
    return build_live_activate_response(act_res, state_box=state_box, final_cleanup=final_cleanup)


def cmd_inventory_activate(bridge: BrowserBridgeFacade, params: InventoryActivateParams) -> dict[str, object]:
    """Inspect or safely activate one uniquely named Bonus Inventory item on ``internalEconomy``."""
    item = _validate_item_selector(params.item)
    dry_run = bool(params.dry_run)

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        ensure_inventory_allowed(bridge, command_name="inventory_activate")
        live_client = session.get_client()
        if not isinstance(live_client, _InventoryActivateClient):
            raise ApiRequestError(
                "Browser client does not support guarded inventory_activate execution.",
                status_code=502,
                error_code="inventory_activate_unavailable",
            )
        if dry_run:
            try:
                res = live_client.activate_bonus_inventory_item(item=item, dry_run=True)
            except NoSuchElementException as exc:
                raise ApiRequestError(
                    "Visible Navi link for 'internalEconomy' was not found in F_Navi.",
                    error_code="economy_menu_link_not_found",
                ) from exc
            except InventoryActivateError as exc:
                raise ApiRequestError(str(exc), status_code=exc.status_code, error_code=exc.error_code) from exc
            return build_dry_run_activate_response(res)
        return _execute_live_activate_with_finally(bridge, live_client, item=item)

    return run_browser_command(bridge, "inventory_activate", {"dry_run": dry_run}, _run)


def register_inventory_activate_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register guarded operator ``inventory_activate`` command."""
    registry.command(
        "inventory_activate",
        needs_browser=True,
        mutates=True,
        summary=(
            "Inspect or click 'activate' on one uniquely matched Bonus Inventory item in "
            "internalEconomy (#setting-multi; dry_run defaults to true)."
        ),
        params=InventoryActivateParams,
    )(cmd_inventory_activate)


__all__ = ["InventoryActivateParams", "cmd_inventory_activate", "register_inventory_activate_handlers"]
