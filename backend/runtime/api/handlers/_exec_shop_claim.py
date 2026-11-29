"""Guarded operator-only `shop_claim_free` API command handler (`shop-claim-free`)."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import sys
from typing import Protocol, runtime_checkable

from selenium.common.exceptions import NoSuchElementException

from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.redaction import redact_text
from backend.parsing import SUPPORTED_FREE_SHOP_ITEMS, redact_mission_panel_content, truncate_redacted_html
from backend.parsing.shop_free import ShopBalanceSnapshot
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.handlers._exec_shop_claim_log import (
    build_live_shop_claim_response,
    format_shop_claim_outcome_message,
    new_claim_state_box,
    populate_box_from_claim_res,
    record_shop_claim_telemetry,
)
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._helpers import sanitize_json_dict
from backend.runtime.bridge._hostile_lifecycle import get_carried_hostile_alerts, resolve_bridge_now_wall
from backend.runtime.bridge.universe_guard import raise_if_automation_blocked
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._missions_cleanup import MissionPageCleanupResult
from backend.session.client._shop_claim import ShopClaimError, ShopFreeClaimResult
from backend.session.limiter import RateLimitError

_LOGGER = logging.getLogger(__name__)
_GATE_EXCEPTIONS = (AntiBotChallengeError, SpaceInvasionAuthError, RateLimitError)


@dataclass(frozen=True)
class ShopClaimFreeParams:
    """Parameters for guarded `shop_claim_free` operator command (`dry_run` defaults to true)."""

    item: str = field(
        metadata={
            "bounds": FieldBounds(
                description="Free shop offer identifier ('black_friday_gift' or 'expansion_tier_1').",
            )
        }
    )
    dry_run: bool = True


@runtime_checkable
class _ShopClaimClient(Protocol):
    """Browser client capability needed for `shop_claim_free`."""

    def claim_free_shop_offer(self, *, item: str, dry_run: bool = True) -> ShopFreeClaimResult: ...


@runtime_checkable
class _ShopCleanupClient(Protocol):
    """Optional post-claim dialog/frame cleanup and planet-switch verification surface."""

    def cleanup_shop_offer_page(self, *, preferred_planet_id: int | None = None) -> MissionPageCleanupResult: ...


def _validate_free_shop_item(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ApiRequestError(
            "Command parameter 'item' must be 'black_friday_gift' or 'expansion_tier_1'.",
            field="item",
            error_code="unsupported_shop_free_item",
        )
    cleaned = raw.strip()
    if cleaned not in SUPPORTED_FREE_SHOP_ITEMS:
        raise ApiRequestError(
            f"Refused item {cleaned!r}: only free items {', '.join(SUPPORTED_FREE_SHOP_ITEMS)} are supported.",
            field="item",
            error_code="unsupported_shop_free_item",
        )
    return cleaned


def _ensure_shop_claim_allowed(bridge: BrowserBridgeFacade) -> None:
    ctx = bridge.ctx
    raise_if_automation_blocked(ctx)
    if bool(ctx.bot_control.get("login_blocked")):
        msg = str(ctx.bot_control.get("login_message") or "").strip()
        raise SpaceInvasionAuthError(msg or "Login gate is open; resolve authentication in the browser and retry.")
    if bool(ctx.bot_control.get("paused")):
        raise ApiRequestError(
            "Automation is paused; resume before running 'shop_claim_free'.",
            status_code=409,
            error_code="automation_paused",
        )
    now_wall = resolve_bridge_now_wall(ctx, ctx.last_state)
    has_active_attack = ctx.last_state is not None and has_active_hostile_attack(ctx.last_state, now_ts=now_wall)
    if has_active_attack or bool(get_carried_hostile_alerts(ctx, ctx.last_state, now_ts=now_wall)):
        raise ApiRequestError(
            "Hostile attack alert active; 'shop_claim_free' is deferred until the threat clears.",
            status_code=409,
            error_code="hostile_alert_active",
        )


def _safe_redacted_shop_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    scrubbed = redact_mission_panel_content(raw_html).html or redact_text(raw_html)
    return truncate_redacted_html(scrubbed, max_chars=32768)


def _run_shop_finally_cleanup(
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
    if isinstance(live_client, _ShopCleanupClient):
        try:
            res = live_client.cleanup_shop_offer_page(preferred_planet_id=preferred_pid)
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
        "Client lacks cleanup_shop_offer_page.",
    )
    return res, None


def _build_dry_run_shop_response(res: ShopFreeClaimResult) -> dict[str, object]:
    ctrl = res.inspection.control
    ctrl_text = ctrl.text if ctrl is not None else ""
    ctrl_target = ctrl.safe_target if ctrl is not None else ""
    tx_games = int(res.received.transmitter_games)
    received_dict = {"transmitter_games": tx_games, "items": list(res.received.items)}
    msg = f"Dry run: would click {ctrl_text!r} ({ctrl_target}) on '{res.inspection.card_title}'."
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "shop_claim_free",
            "item": res.item,
            "dry_run": True,
            "executed": False,
            "would_click": True,
            "card_title": res.inspection.card_title,
            "contents": list(res.inspection.contents),
            "end_time": res.inspection.end_time,
            "control_text": ctrl_text,
            "control_target": ctrl_target,
            "balances_before": res.balances_before.as_dict(),
            "balances_after": res.balances_after.as_dict(),
            "balance_unchanged": True,
            "claimed_or_gone": False,
            "confirm_handled": "none",
            "confirm_text": "",
            "received": received_dict,
            "action_recorded": False,
            "notification_id": None,
            "critical_alert": False,
            "message": msg,
        }
    )


def _finalize_shop_claim_finally(
    bridge: BrowserBridgeFacade,
    live_client: object,
    *,
    item: str,
    state_box: dict[str, object],
    exc_cur: BaseException | None,
) -> None:
    raw_redacted_html = _safe_redacted_shop_html(str(state_box["raw_after_html"] or ""))
    pref_raw = state_box["preferred_pid"]
    preferred_pid = pref_raw if isinstance(pref_raw, int) and not isinstance(pref_raw, bool) else None
    cleanup_res, cleanup_gate_exc = _run_shop_finally_cleanup(
        bridge, live_client, preferred_pid=preferred_pid, caught_exc=exc_cur
    )
    post_err_str = redact_text(f"{type(exc_cur).__name__}: {exc_cur}") if exc_cur is not None else ""
    bal_before = state_box["balances_before"]
    bal_after = state_box["balances_after"]
    b_before = bal_before if isinstance(bal_before, ShopBalanceSnapshot) else None
    b_after = bal_after if isinstance(bal_after, ShopBalanceSnapshot) else None
    raw_items = state_box["received_items"]
    rec_items = [str(x) for x in raw_items] if isinstance(raw_items, list) else []
    tx_raw = state_box["tx_games"]
    tx_games = int(tx_raw) if isinstance(tx_raw, int) else 0

    severity, summary_msg = format_shop_claim_outcome_message(
        item=item,
        card_title=str(state_box["card_title"] or ""),
        balances_before=b_before,
        balances_after=b_after,
        balance_unchanged=bool(state_box["balance_unchanged"]),
        claimed_or_gone=bool(state_box["claimed_or_gone"]),
        tx_games=tx_games,
        cleanup_res=cleanup_res,
        post_err_str=post_err_str,
    )
    if severity == "error":
        _LOGGER.critical("%s", summary_msg)
    act_rec, notif_id = record_shop_claim_telemetry(
        bridge,
        item=item,
        card_title=str(state_box["card_title"] or ""),
        control_text=str(state_box["control_text"] or ""),
        control_target=str(state_box["control_target"] or ""),
        balances_before=b_before,
        balances_after=b_after,
        balance_unchanged=bool(state_box["balance_unchanged"]),
        claimed_or_gone=bool(state_box["claimed_or_gone"]),
        confirm_handled=str(state_box["confirm_handled"] or "none"),
        tx_games=tx_games,
        received_items=rec_items,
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


def _execute_live_claim_with_finally(
    bridge: BrowserBridgeFacade, live_client: _ShopClaimClient, *, item: str
) -> dict[str, object]:
    fallback_pid = bridge.ctx.last_state.active_planet_id if bridge.ctx.last_state is not None else None
    claim_res: ShopFreeClaimResult | None = None
    pre_err: ApiRequestError | None = None
    state_box = new_claim_state_box(fallback_pid)
    try:
        claim_res = live_client.claim_free_shop_offer(item=item, dry_run=False)
    except NoSuchElementException as exc:
        raise ApiRequestError(
            "Visible Navi link for 'internalShop' was not found in F_Navi.", error_code="shop_menu_link_not_found"
        ) from exc
    except ShopClaimError as exc:
        if not exc.clicked:
            raise ApiRequestError(str(exc), status_code=exc.status_code, error_code=exc.error_code) from exc
        state_box.update(
            {
                "raw_after_html": exc.after_html,
                "preferred_pid": exc.preferred_planet_id or fallback_pid,
                "balances_before": exc.balances_before,
                "card_title": exc.card_title,
                "control_text": exc.control_text,
                "control_target": exc.control_target,
                "received_items": list(exc.contents),
            }
        )
        pre_err = ApiRequestError(str(exc), status_code=exc.status_code, error_code=exc.error_code)

    if claim_res is not None:
        populate_box_from_claim_res(state_box, claim_res, fallback_pid=fallback_pid)
    try:
        if pre_err is not None:
            raise pre_err
        assert claim_res is not None
    finally:
        _finalize_shop_claim_finally(bridge, live_client, item=item, state_box=state_box, exc_cur=sys.exc_info()[1])

    assert claim_res is not None
    tx_games = int(claim_res.received.transmitter_games)
    if bool(claim_res.executed) and bool(claim_res.balance_unchanged) and tx_games > 0:
        from backend.runtime.bridge._ledgers_transmitter import add_transmitter_hold_reserve_spins

        add_transmitter_hold_reserve_spins(bridge.ctx, tx_games)
        bridge.publish_snapshot()
    if bool(claim_res.executed):
        from backend.core.economy_stacking import parse_multi_production_win_text
        from backend.runtime.bridge._stacking_check import note_multi_production_detected

        for candidate in (*claim_res.received.items, str(state_box.get("card_title") or "")):
            matched, fac, hrs = parse_multi_production_win_text(candidate)
            if matched:
                note_multi_production_detected(
                    bridge.ctx,
                    source="shop_claim_free",
                    reward_text=str(candidate),
                    factor=fac,
                    duration_hours=hrs,
                )
                break
    final_cleanup = state_box["cleanup_res"]
    assert isinstance(final_cleanup, MissionPageCleanupResult)
    return build_live_shop_claim_response(claim_res, state_box=state_box, final_cleanup=final_cleanup)


def cmd_shop_claim_free(bridge: BrowserBridgeFacade, params: ShopClaimFreeParams) -> dict[str, object]:
    """Inspect or safely claim one verified free offer (`black_friday_gift` / `expansion_tier_1`)."""
    item = _validate_free_shop_item(params.item)
    dry_run = bool(params.dry_run)

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        _ensure_shop_claim_allowed(bridge)
        live_client = session.get_client()
        if not isinstance(live_client, _ShopClaimClient):
            raise ApiRequestError(
                "Browser client does not support guarded shop_claim_free inspection.",
                status_code=502,
                error_code="shop_claim_unavailable",
            )
        if dry_run:
            try:
                res = live_client.claim_free_shop_offer(item=item, dry_run=True)
            except NoSuchElementException as exc:
                raise ApiRequestError(
                    "Visible Navi link for 'internalShop' was not found in F_Navi.",
                    error_code="shop_menu_link_not_found",
                ) from exc
            except ShopClaimError as exc:
                raise ApiRequestError(str(exc), status_code=exc.status_code, error_code=exc.error_code) from exc
            return _build_dry_run_shop_response(res)
        return _execute_live_claim_with_finally(bridge, live_client, item=item)

    return run_browser_command(bridge, "shop_claim_free", {"dry_run": dry_run}, _run)


def register_shop_claim_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register guarded operator `shop_claim_free` command."""
    registry.command(
        "shop_claim_free",
        needs_browser=True,
        mutates=True,
        summary=(
            "Inspect or claim one strictly free internalShop Offers item ('black_friday_gift' or "
            "'expansion_tier_1'; dry_run defaults to true)."
        ),
        params=ShopClaimFreeParams,
    )(cmd_shop_claim_free)


__all__ = ["ShopClaimFreeParams", "cmd_shop_claim_free", "register_shop_claim_handlers"]
