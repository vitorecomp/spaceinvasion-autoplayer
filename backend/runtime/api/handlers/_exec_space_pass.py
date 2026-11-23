"""Guarded operator `space_pass_claim` API command handler."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from backend.core.model import GameState, PlannedAction
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._helpers import sanitize_finite_json, sanitize_json_dict
from backend.runtime.bridge._space_pass import record_space_pass_observed

_PROMOTED_INSPECTION_KEYS: tuple[str, ...] = (
    "page_planet_id",
    "runtime",
    "task",
    "controls",
    "eligible_free_control_count",
    "task_html",
    "after_task",
    "control_disappeared",
    "confirm_handled",
    "confirm_text",
    "clicked_control",
)
_INTERNAL_INSPECTION_KEYS: tuple[str, ...] = ("parsed_space_pass", "claimed_period", "claimed_name")


@dataclass(frozen=True)
class SpacePassClaimParams:
    """Parameters for `space_pass_claim`."""

    task: int | str = field(
        metadata={
            "bounds": FieldBounds(
                description="Task name substring or 0-based index on internalSpacePass.",
            )
        }
    )
    planet_id: int | None = field(
        default=None,
        metadata={
            "bounds": FieldBounds(
                min_val=1,
                max_val=2**63 - 1,
                description="Optional planet ID to select first because rewards land on the selected planet.",
            )
        },
    )
    dry_run: bool = True


def _validate_task_selector(raw: object) -> tuple[int | None, str]:
    if isinstance(raw, bool):
        raise ApiRequestError("Command parameter 'task' must be a non-negative integer or string.", field="task")
    if isinstance(raw, int):
        if raw < 0 or raw > 10_000:
            raise ApiRequestError("Command parameter 'task' index must be between 0 and 10000.", field="task")
        return raw, f"#{raw}"
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned or len(cleaned) > 120:
            raise ApiRequestError(
                "Command parameter 'task' must be a non-empty string (<= 120 chars) or integer index.",
                field="task",
            )
        return None, cleaned
    raise ApiRequestError("Command parameter 'task' must be a task name substring or 0-based index.", field="task")


def _build_space_pass_claim_action(
    bridge: BrowserBridgeFacade,
    state: GameState,
    *,
    target_id: int | None,
    target_name: str,
    planet_id: int | None,
) -> PlannedAction:
    if planet_id is not None:
        planet = bridge.ctx.resolve_planet(state, planet_id)
        eff_pid = planet.planet_id
        eff_coords = planet.coords
    else:
        eff_pid = 0
        eff_coords = ""
    return PlannedAction(
        priority="P2",
        kind="SPACE_PASS_CLAIM",
        planet_id=eff_pid,
        planet_coords=eff_coords,
        target_id=target_id,
        target_name=target_name,
        reason=f"Operator space_pass_claim {target_name}",
        executable_now=True,
    )


def _finalize_space_pass_response(
    bridge: BrowserBridgeFacade,
    res_out: dict[str, object],
    *,
    dry_run: bool,
) -> dict[str, object]:
    raw_insp = res_out.get("inspection")
    if not isinstance(raw_insp, Mapping):
        return sanitize_json_dict(res_out)
    parsed_page = raw_insp.get("parsed_space_pass")
    if isinstance(parsed_page, Mapping):
        claimed_period = ""
        claimed_name = ""
        if not dry_run and bool(res_out.get("executed")) and raw_insp.get("control_disappeared") is True:
            claimed_period = str(raw_insp.get("claimed_period") or "")
            claimed_name = str(raw_insp.get("claimed_name") or "")
        record_space_pass_observed(
            bridge.ctx,
            parsed_page,
            claimed_period=claimed_period,
            claimed_name=claimed_name,
        )
        bridge.publish_snapshot()
        if bridge.ctx.db is not None:
            res_out["notifications"] = sanitize_finite_json(bridge.lifecycle.get_notifications_summary_locked())

    clean_insp = {k: v for k, v in raw_insp.items() if k not in _INTERNAL_INSPECTION_KEYS}
    res_out["inspection"] = clean_insp
    for key in _PROMOTED_INSPECTION_KEYS:
        if key in clean_insp:
            res_out[key] = clean_insp[key]
    return sanitize_json_dict(res_out)


def _cmd_space_pass_claim(bridge: BrowserBridgeFacade, params: SpacePassClaimParams) -> dict[str, object]:
    target_id, target_name = _validate_task_selector(params.task)

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        state = session.cached_or_fetch(
            include_buildings=False,
            include_research=False,
            include_shipyard=False,
            include_home=False,
        )
        planned = _build_space_pass_claim_action(
            bridge,
            state,
            target_id=target_id,
            target_name=target_name,
            planet_id=params.planet_id,
        )
        live_client = session.get_client()
        res_out = bridge.execute_and_summarize_browser(
            "space_pass_claim",
            live_client,
            state,
            planned,
            dry_run=params.dry_run,
        )
        return _finalize_space_pass_response(bridge, res_out, dry_run=params.dry_run)

    return run_browser_command(bridge, "space_pass_claim", {"dry_run": params.dry_run, "refresh": False}, _run)


def register_space_pass_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register the guarded `space_pass_claim` operator command."""
    registry.command(
        "space_pass_claim",
        needs_browser=True,
        mutates=True,
        summary="Inspect or safely claim one completed Space Pass free reward (dry_run defaults to true).",
        params=SpacePassClaimParams,
    )(_cmd_space_pass_claim)
