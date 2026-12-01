"""API command handler for `run_gift_o_mat` (zero-Urplasma Christmas Event Gift-O-Mat runner)."""

from __future__ import annotations

from dataclasses import dataclass, field

from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._christmas import run_gift_o_mat_locked
from backend.runtime.bridge._helpers import parse_command_int


@dataclass(frozen=True)
class RunGiftOMatParams:
    """Parameters for `run_gift_o_mat` (`dry_run` defaults to true)."""

    hours: object = field(
        default=None,
        metadata={
            "bounds": FieldBounds(
                min_val=2,
                max_val=12,
                description="Optional Gift-O-Mat cycle duration in hours (2, 8, or 12); defaults to strategy setting.",
            )
        },
    )
    dry_run: bool = True
    refresh: bool = False
    auto: bool = False


def _cmd_run_gift_o_mat(bridge: BrowserBridgeFacade, params: RunGiftOMatParams) -> dict[str, object]:
    raw_hours = parse_command_int("hours", params.hours, allow_none=True, min_val=2, max_val=12)
    if raw_hours is not None and raw_hours not in {2, 8, 12}:
        raise ApiRequestError("Invalid parameter 'hours': allowed values are 2, 8, or 12.", field="hours")

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        state = session.cached_or_fetch(
            include_buildings=False,
            include_research=False,
            include_shipyard=False,
            include_home=False,
        )
        res = run_gift_o_mat_locked(
            bridge.ctx,
            None,
            state,
            client_provider=session.get_client,
            hours=raw_hours,
            dry_run=bool(params.dry_run),
            auto=bool(params.auto),
            refresh=bool(params.refresh),
        )
        if bool(res.get("executed")) or bool(params.refresh) or not bool(params.dry_run):
            bridge.ctx.invalidate_dashboard_cache()
            bridge.refresh_bot_control_status_snapshot()
        return res

    return run_browser_command(
        bridge,
        "run_gift_o_mat",
        {"hours": raw_hours, "dry_run": bool(params.dry_run), "refresh": bool(params.refresh)},
        _run,
    )


def register_christmas_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register the `run_gift_o_mat` command."""
    registry.command(
        "run_gift_o_mat",
        needs_browser=True,
        mutates=True,
        summary="Inspect Event Shop or collect/start one free Gift-O-Mat cycle on internalEventShop (dry_run defaults to true).",
        params=RunGiftOMatParams,
    )(_cmd_run_gift_o_mat)


__all__ = ["RunGiftOMatParams", "register_christmas_handlers"]
