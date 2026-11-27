"""Guarded operator-only read-only ``shop_inspect`` command handler (`shop-read`)."""

from __future__ import annotations

from dataclasses import dataclass

from selenium.common.exceptions import NoSuchElementException

from backend.core.hostile_fast import has_active_hostile_attack
from backend.parsing import ShopUpgradeItem, parse_shop_inspect_summary, parse_shop_upgrades
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._helpers import redact_api_payload, sanitize_json_dict
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge._hostile_lifecycle import get_carried_hostile_alerts, resolve_bridge_now_wall
from backend.runtime.bridge.universe_guard import raise_if_automation_blocked
from backend.session.auth import SpaceInvasionAuthError


@dataclass(frozen=True)
class ShopInspectParams:
    """Parameters for read-only operator `shop_inspect` command (clicks nothing inside shop)."""


def _upgrade_item_to_dict(item: ShopUpgradeItem) -> dict[str, object]:
    return {
        "upgrade_id": item.upgrade_id,
        "category": item.category,
        "title": item.title,
        "description": item.description,
        "price": item.price,
        "bought": item.bought,
        "max_limit": item.max_limit,
        "control_href": str(redact_api_payload(item.control_href) or ""),
        "disabled": item.disabled,
    }


def _ensure_shop_inspect_allowed(bridge: BrowserBridgeFacade) -> None:
    ctx = bridge.ctx
    raise_if_automation_blocked(ctx)
    if bool(ctx.bot_control.get("login_blocked")):
        msg = str(ctx.bot_control.get("login_message") or "").strip()
        raise SpaceInvasionAuthError(msg or "Login gate is open; resolve authentication in the browser and retry.")
    if bool(ctx.bot_control.get("paused")):
        raise ApiRequestError(
            "Automation is paused; resume before running 'shop_inspect'.",
            status_code=409,
            error_code="automation_paused",
        )
    now_wall = resolve_bridge_now_wall(ctx, ctx.last_state)
    has_active_attack = ctx.last_state is not None and has_active_hostile_attack(ctx.last_state, now_ts=now_wall)
    if has_active_attack or bool(get_carried_hostile_alerts(ctx, ctx.last_state, now_ts=now_wall)):
        raise ApiRequestError(
            "Hostile attack alert active; 'shop_inspect' is deferred until the threat clears.",
            status_code=409,
            error_code="hostile_alert_active",
        )


def cmd_shop_inspect(bridge: BrowserBridgeFacade, _params: ShopInspectParams) -> dict[str, object]:
    """Open `F_Navi` `internalShop` link by one visible click, read `F_Hauptframe`, and return redacted HTML."""

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        _ensure_shop_inspect_allowed(bridge)
        live_client = session.get_client()
        try:
            raw_html = str(
                call_with_optional_priority(live_client.navigate_menu, "internalShop", priority="interactive") or ""
            )
        except (LookupError, NoSuchElementException) as exc:
            raise ApiRequestError(
                "Visible Navi link for 'internalShop' was not found in F_Navi.",
                error_code="shop_menu_link_not_found",
            ) from exc
        safe_html = str(redact_api_payload(raw_html) or "")
        summary = parse_shop_inspect_summary(safe_html)
        upgrades = [_upgrade_item_to_dict(item) for item in parse_shop_upgrades(safe_html)]
        return sanitize_json_dict(
            {
                "ok": True,
                "command": "shop_inspect",
                "action": "internalShop",
                "title": summary.title,
                "urplasma_shown": summary.urplasma_shown,
                "global_urplasma": summary.global_urplasma,
                "uni_urplasma": summary.uni_urplasma,
                "upgrades": upgrades,
                "html_bytes": len(safe_html),
                "html": safe_html,
            }
        )

    return run_browser_command(bridge, "shop_inspect", {}, _run)


def register_shop_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register operator-only read-only `shop_inspect` command."""
    registry.command(
        "shop_inspect",
        needs_browser=True,
        mutates=False,
        summary="Open Navi internalShop with one click, read main frame once, and return redacted HTML, balance, and upgrades.",
        params=ShopInspectParams,
    )(cmd_shop_inspect)


__all__ = ["ShopInspectParams", "cmd_shop_inspect", "register_shop_handlers"]
