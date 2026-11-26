"""Safe browser container restart `@command` handler (`restart_browser`)."""

from __future__ import annotations

from dataclasses import dataclass, field

from backend.runtime.api.handlers._bridge_proto import BridgeApiFacade
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import FieldBounds
from backend.runtime.bridge._helpers import sanitize_json_dict
from backend.runtime.bridge.browser_restart import execute_browser_restart


@dataclass(frozen=True)
class RestartBrowserParams:
    """Parameters for inspecting readiness or executing a safe browser container restart."""

    dry_run: bool = True
    background: bool = False
    reason: str = field(
        default="manual",
        metadata={"bounds": FieldBounds(strip=True, description="Trigger source ('manual' or 'scheduled')")},
    )
    ignore_boot_cooldown: bool = False


def _handle_restart_browser(
    bridge: BridgeApiFacade,
    params: RestartBrowserParams,
) -> dict[str, object]:
    """Check the 4 safety preconditions or safely close/restart the browser container and re-login."""
    res = execute_browser_restart(
        bridge.ctx,
        bridge.state_cache,
        bridge.lifecycle,
        reason=params.reason,
        dry_run=params.dry_run,
        background=params.background,
        ignore_boot_cooldown=params.ignore_boot_cooldown,
        publish_fn=lambda: bridge.publish_snapshot(),
    )
    if not params.dry_run and not params.background:
        bridge.publish_snapshot()
    return sanitize_json_dict(res)


def register_browser_restart_handlers(registry: CommandRegistry[BridgeApiFacade]) -> None:
    """Register the `restart_browser` command handler."""
    registry.command(
        "restart_browser",
        needs_browser=False,
        mutates=True,
        summary="Inspect the 4 preconditions or safely restart the browser container via CDP Browser.close.",
        params=RestartBrowserParams,
    )(_handle_restart_browser)


__all__ = ["RestartBrowserParams", "register_browser_restart_handlers"]
