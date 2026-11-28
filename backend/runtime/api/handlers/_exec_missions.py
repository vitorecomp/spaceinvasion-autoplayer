"""Guarded operator-only read-only ``missions_inspect`` command handler (`missions-read`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from selenium.common.exceptions import NoSuchElementException

from backend.core.hostile_fast import has_active_hostile_attack
from backend.parsing import (
    PioneerPathInfo,
    parse_missions_panel_state,
    parse_pioneer_path,
    redact_mission_panel_content,
    validate_missions_open_card_param,
)
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.handlers._exec_missions_card import open_and_audit_mission_card
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._helpers import sanitize_json_dict
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge._hostile_lifecycle import get_carried_hostile_alerts, resolve_bridge_now_wall
from backend.runtime.bridge._ledgers_universe import ingest_universe_page_for_ctx
from backend.runtime.bridge.universe_guard import raise_if_automation_blocked
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client._universe_missions import (
    MISSIONS_WAIT_TIMEOUT_SECONDS,
    MissionsPanelTimeoutError,
    MissionsTabNotFoundError,
)
from backend.session.limiter import is_server_rate_limit_html


@dataclass(frozen=True)
class MissionsInspectParams:
    """Parameters for `missions_inspect` (`open_card` defaults off/None and clicks no mission card)."""

    open_card: str | None = field(
        default=None,
        metadata={
            "bounds": FieldBounds(
                max_len=80,
                allow_empty=True,
                strip=True,
                description=(
                    "Optional daily card title to open once after reading Missions tab "
                    "(whitelist: 'Debris Harvest'). Default omitted/empty clicks no card."
                ),
            )
        },
    )


@runtime_checkable
class _MissionsInspectClient(Protocol):
    """Browser client surface needed by `missions_inspect`."""

    def open_universe_missions_tab(self, *, timeout_seconds: float = MISSIONS_WAIT_TIMEOUT_SECONDS) -> str: ...


def _pioneer_path_to_dict(info: PioneerPathInfo | None) -> dict[str, object]:
    if info is None or not info.present:
        return {
            "present": False,
            "title": "",
            "subtitle": "",
            "universe": "",
            "ends_in": "",
            "starts_at": None,
            "ends_at": None,
            "active": False,
            "tiers": [],
        }
    return {
        "present": True,
        "title": info.title,
        "subtitle": info.subtitle,
        "universe": info.universe,
        "ends_in": info.ends_in,
        "starts_at": info.starts_at,
        "ends_at": info.ends_at,
        "active": info.active,
        "tiers": [
            {
                "tier": tier.tier,
                "key": tier.key,
                "name": tier.name,
                "state": tier.state,
                "locked": tier.locked,
                "running": tier.running,
                "completed": tier.completed,
                "claimable": tier.claimable,
                "tasks": [
                    {
                        "key": task.key,
                        "label": task.label,
                        "goal": task.goal,
                        "value": task.value,
                        "done": task.done,
                    }
                    for task in tier.tasks
                ],
                "rewards": list(tier.rewards),
            }
            for tier in info.tiers
        ],
    }


def _ensure_missions_inspect_allowed(bridge: BrowserBridgeFacade) -> None:
    ctx = bridge.ctx
    raise_if_automation_blocked(ctx)
    if bool(ctx.bot_control.get("login_blocked")):
        msg = str(ctx.bot_control.get("login_message") or "").strip()
        raise SpaceInvasionAuthError(msg or "Login gate is open; resolve authentication in the browser and retry.")
    if bool(ctx.bot_control.get("paused")):
        raise ApiRequestError(
            "Automation is paused; resume before running 'missions_inspect'.",
            status_code=409,
            error_code="automation_paused",
        )
    now_wall = resolve_bridge_now_wall(ctx, ctx.last_state)
    has_active_attack = ctx.last_state is not None and has_active_hostile_attack(ctx.last_state, now_ts=now_wall)
    if has_active_attack or bool(get_carried_hostile_alerts(ctx, ctx.last_state, now_ts=now_wall)):
        raise ApiRequestError(
            "Hostile attack alert active; 'missions_inspect' is deferred until the threat clears.",
            status_code=409,
            error_code="hostile_alert_active",
        )


def cmd_missions_inspect(bridge: BrowserBridgeFacade, params: MissionsInspectParams) -> dict[str, object]:
    """Open `internalUniverse` + visible `Missions` tab; optionally click whitelisted `Debris Harvest` once."""
    card_target, err_code, err_msg = validate_missions_open_card_param(params.open_card)
    if err_code is not None:
        raise ApiRequestError(
            err_msg or "Invalid open_card parameter.", status_code=400, error_code=err_code, field="open_card"
        )

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        _ensure_missions_inspect_allowed(bridge)
        live_client = session.get_client()
        try:
            initial_html = str(
                call_with_optional_priority(live_client.navigate_menu, "internalUniverse", priority="interactive") or ""
            )
        except (LookupError, NoSuchElementException) as exc:
            raise ApiRequestError(
                "Visible Navi link for 'internalUniverse' was not found in F_Navi.",
                error_code="universe_menu_link_not_found",
            ) from exc

        ctx = bridge.ctx
        if initial_html and not is_server_rate_limit_html(initial_html):
            ingest_universe_page_for_ctx(ctx, initial_html, state=ctx.last_state, source="cmd:missions_inspect")

        if not isinstance(live_client, _MissionsInspectClient):
            raise ApiRequestError(
                "Browser client does not support opening the internalUniverse Missions tab.",
                status_code=502,
                error_code="missions_tab_unavailable",
            )
        try:
            loaded_html = str(
                live_client.open_universe_missions_tab(timeout_seconds=MISSIONS_WAIT_TIMEOUT_SECONDS) or ""
            )
        except MissionsTabNotFoundError as exc:
            raise ApiRequestError(str(exc), status_code=502, error_code="missions_tab_not_found") from exc
        except MissionsPanelTimeoutError as exc:
            raise ApiRequestError(str(exc), status_code=504, error_code="missions_load_timeout") from exc

        panel_state = parse_missions_panel_state(loaded_html)
        if panel_state.is_loading:
            raise ApiRequestError(
                "Timed out after 15.0s waiting for #uni-quests missions panel to finish loading.",
                status_code=504,
                error_code="missions_load_timeout",
            )
        redacted = redact_mission_panel_content(panel_state.panel_html)
        pioneer_info = parse_pioneer_path(initial_html) or parse_pioneer_path(loaded_html)
        base_payload: dict[str, object] = {
            "ok": True,
            "command": "missions_inspect",
            "action": "internalUniverse",
            "tab": "Missions",
            "title": panel_state.panel_title,
            "timed_out": False,
            "html_bytes": len(redacted.html),
            "panel_html": redacted.html,
            "panel_text": redacted.text,
            "redacted_tokens": list(redacted.redacted_tokens),
            "redacted_count": redacted.redacted_count,
            "pioneer_path": _pioneer_path_to_dict(pioneer_info),
        }
        if not card_target:
            return sanitize_json_dict(base_payload)
        return open_and_audit_mission_card(
            bridge,
            live_client,
            card_target=card_target,
            loaded_html=loaded_html,
            base_payload=base_payload,
            base_tokens=redacted.redacted_tokens,
            base_redacted_count=redacted.redacted_count,
        )

    cmd_payload: dict[str, object] = {"dry_run": (not card_target)}
    if card_target:
        cmd_payload["open_card"] = card_target
    return run_browser_command(bridge, "missions_inspect", cmd_payload, _run)


def register_missions_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register operator-only `missions_inspect` command (default read-only, optional whitelisted card probe)."""
    registry.command(
        "missions_inspect",
        needs_browser=True,
        mutates=False,
        summary=(
            "Open internalUniverse by Navi menu, click Missions tab once, wait up to 15s for #uni-quests, "
            "and return redacted panel HTML/text plus Events Pioneer Path data (optional open_card='Debris Harvest')."
        ),
        params=MissionsInspectParams,
    )(cmd_missions_inspect)


__all__ = ["MissionsInspectParams", "cmd_missions_inspect", "register_missions_handlers"]
