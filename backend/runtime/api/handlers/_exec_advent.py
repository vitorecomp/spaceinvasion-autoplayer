"""API command handler for `open_advent_door` (zero-Urplasma Advent Calendar door opener)."""

from __future__ import annotations

from dataclasses import dataclass, field

from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import FieldBounds
from backend.runtime.bridge._advent import run_open_advent_door_locked
from backend.runtime.bridge._helpers import parse_command_int


@dataclass(frozen=True)
class OpenAdventDoorParams:
    """Parameters for `open_advent_door` (`dry_run` defaults to true)."""

    door: object = field(
        default=None,
        metadata={
            "bounds": FieldBounds(
                min_val=1,
                max_val=24,
                description="Optional specific Advent door number (1..24); defaults to the next unopened door.",
            )
        },
    )
    planet_id: object = None
    dry_run: bool = True
    refresh: bool = False
    auto: bool = False


def _cmd_open_advent_door(bridge: BrowserBridgeFacade, params: OpenAdventDoorParams) -> dict[str, object]:
    door_i = parse_command_int("door", params.door, allow_none=True, min_val=1, max_val=24)
    pid_i = parse_command_int("planet_id", params.planet_id, allow_none=True, min_val=1, max_val=2**63 - 1)

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        state = session.cached_or_fetch(
            include_buildings=False,
            include_research=False,
            include_shipyard=False,
            include_home=False,
        )
        res = run_open_advent_door_locked(
            bridge.ctx,
            bridge.state_cache,
            None,
            state,
            client_provider=session.get_client,
            door=door_i,
            planet_id=pid_i,
            dry_run=bool(params.dry_run),
            auto=bool(params.auto),
            refresh=bool(params.refresh),
        )
        if bool(res.get("opened")) or not bool(params.dry_run):
            bridge.ctx.invalidate_dashboard_cache()
            bridge.refresh_bot_control_status_snapshot()
        return res

    return run_browser_command(
        bridge,
        "open_advent_door",
        {"door": door_i, "planet_id": pid_i, "dry_run": bool(params.dry_run), "refresh": bool(params.refresh)},
        _run,
    )


def register_advent_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register the `open_advent_door` command."""
    registry.command(
        "open_advent_door",
        needs_browser=True,
        mutates=True,
        summary="Inspect or open one free Advent Calendar door on internalHome (dry_run defaults to true).",
        params=OpenAdventDoorParams,
    )(_cmd_open_advent_door)


__all__ = ["OpenAdventDoorParams", "register_advent_handlers"]
