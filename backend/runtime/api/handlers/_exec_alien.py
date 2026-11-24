"""Operator-only Alien Wave browser handlers (`alien_wave_setup`, `alien_explore`)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from backend.core.alien_probe import alien_setup_block_reason
from backend.core.coercion import parse_strict_ascii_int
from backend.core.model import PlannedAction
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.handlers._exec_fleet_helpers import aborted_action_response
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._alien_status import get_alien_status
from backend.runtime.bridge._helpers import redact_api_payload, sanitize_json_dict
from backend.session.executor import (
    ALLOWED_ALIEN_EXPLORE_PAGES,
    execute_alien_explore_impl,
    format_alien_ships_spec,
)


@dataclass(frozen=True)
class AlienWaveSetupParams:
    """Parameters for `alien_wave_setup`."""

    ships: dict[str, int] = field(
        metadata={"bounds": FieldBounds(description="Mapping of ship id -> ship count for the wave fleet")}
    )
    dry_run: bool = True


@dataclass(frozen=True)
class AlienExploreParams:
    """Parameters for `alien_explore`."""

    page: str = field(
        metadata={
            "bounds": FieldBounds(
                choices=ALLOWED_ALIEN_EXPLORE_PAGES,
                allow_empty=False,
                description="Initial alien page to open before matching candidates",
            )
        }
    )
    href_contains: str | None = field(
        default=None,
        metadata={
            "bounds": FieldBounds(
                strip=False,
                allow_empty=False,
                description="Substring that must occur in a link's href or onclick",
            )
        },
    )
    form_id: str | None = field(
        default=None,
        metadata={
            "bounds": FieldBounds(
                allow_empty=False,
                description="Target form id to fill and submit",
            )
        },
    )
    fields: dict[str, object] | None = field(
        default=None,
        metadata={"bounds": FieldBounds(description="Form field name -> value mapping used together with form_id")},
    )
    dry_run: bool = True


def _validate_ships_mapping(raw_ships: Mapping[str, int]) -> dict[int, int]:
    cleaned: dict[int, int] = {}
    for raw_key, raw_count in raw_ships.items():
        if isinstance(raw_key, bool):
            raise ApiRequestError("Ship id key cannot be a boolean.", field="ships")
        try:
            ship_id = parse_strict_ascii_int(raw_key, name="ships", min_val=1)
        except ValueError as exc:
            raise ApiRequestError(f"Invalid ship id in ships mapping: {exc}", field="ships") from exc
        if ship_id is None:
            raise ApiRequestError("Ship id key cannot be null.", field="ships")
        try:
            count = parse_strict_ascii_int(raw_count, name=f"ships[{ship_id}]", min_val=0)
        except ValueError as exc:
            raise ApiRequestError(f"Invalid ship count for id {ship_id}: {exc}", field="ships") from exc
        if count is None:
            raise ApiRequestError(f"Ship count for id {ship_id} cannot be null.", field="ships")
        cleaned[ship_id] = count
    return cleaned


def _validate_explore_fields(raw_fields: Mapping[str, object] | None) -> dict[str, str]:
    if raw_fields is None:
        return {}
    cleaned: dict[str, str] = {}
    for raw_k, raw_v in raw_fields.items():
        if not isinstance(raw_k, str) or not raw_k.strip():
            raise ApiRequestError("Parameter 'fields' keys must be non-empty strings.", field="fields")
        key = raw_k.strip()
        if key.lower() == "sid":
            raise ApiRequestError("Parameter 'fields' cannot override protected 'sid' input.", field="fields")
        if isinstance(raw_v, bool) or not isinstance(raw_v, (str, int, float)):
            raise ApiRequestError(f"Field value for {key!r} must be a string or number.", field="fields")
        cleaned[key] = str(raw_v)
    return cleaned


def _cmd_alien_wave_setup(bridge: BrowserBridgeFacade, params: AlienWaveSetupParams) -> dict[str, object]:
    clean_ships = _validate_ships_mapping(params.ships)

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        state = session.cached_or_fetch(
            include_buildings=False,
            include_research=False,
            include_shipyard=False,
            include_home=False,
        )
        planet_id = state.active_planet_id or (state.planets[0].planet_id if state.planets else 1)
        planet_coords = next((p.coords for p in state.planets if p.planet_id == planet_id), "")
        planned = PlannedAction(
            priority="P1",
            kind="ALIEN_WAVE_SETUP",
            planet_id=planet_id,
            planet_coords=planet_coords,
            target_id=None,
            target_name=format_alien_ships_spec(clean_ships),
            reason="Operator alien_wave_setup",
            executable_now=True,
        )
        block_msg = alien_setup_block_reason(get_alien_status(bridge.ctx))
        if block_msg is not None:
            out = aborted_action_response(
                bridge,
                cmd="alien_wave_setup",
                dry_run=params.dry_run,
                validated=False,
                message=block_msg,
                planned=planned,
                state=state,
            )
            out["validation_error"] = block_msg
            out["planned_counts"] = {str(k): int(v) for k, v in clean_ships.items()}
            return out
        live_client = session.get_client()
        return bridge.execute_and_summarize_browser(
            "alien_wave_setup", live_client, state, planned, dry_run=params.dry_run
        )

    return run_browser_command(bridge, "alien_wave_setup", {"dry_run": params.dry_run, "refresh": False}, _run)


def _cmd_alien_explore(bridge: BrowserBridgeFacade, params: AlienExploreParams) -> dict[str, object]:
    if params.href_contains is not None and params.form_id is not None:
        raise ApiRequestError("Specify either 'href_contains' or 'form_id', not both.", field="href_contains")
    if params.fields is not None and params.form_id is None:
        raise ApiRequestError("Parameter 'fields' requires 'form_id'.", field="fields")
    clean_fields = _validate_explore_fields(params.fields)
    if not params.dry_run and params.href_contains is None and params.form_id is None:
        raise ApiRequestError(
            "Live alien_explore (dry_run=false) requires 'href_contains' or 'form_id'.",
            field="href_contains",
        )

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        live_client = session.get_client()
        raw_result = execute_alien_explore_impl(
            live_client,
            page=params.page,
            href_contains=params.href_contains,
            form_id=params.form_id,
            fields=clean_fields,
            dry_run=params.dry_run,
        )
        redacted = redact_api_payload(raw_result)
        payload = dict(redacted) if isinstance(redacted, Mapping) else {"result": redacted}
        payload["ok"] = True
        payload["command"] = "alien_explore"
        return sanitize_json_dict(payload)

    return run_browser_command(
        bridge,
        "alien_explore",
        {"page": params.page, "dry_run": params.dry_run, "refresh": False},
        _run,
    )


def register_alien_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register operator-only `alien_wave_setup` and `alien_explore` commands."""
    registry.command(
        "alien_wave_setup",
        needs_browser=True,
        mutates=True,
        summary="Validate or compose the weekly Alien Wave fleet on internalAlien (dry_run defaults to true).",
        params=AlienWaveSetupParams,
    )(_cmd_alien_wave_setup)
    registry.command(
        "alien_explore",
        needs_browser=True,
        mutates=True,
        summary="Safely inspect or execute one guarded click/form step across Alien Wave pages (dry_run defaults to true).",
        params=AlienExploreParams,
    )(_cmd_alien_explore)


__all__ = [
    "AlienExploreParams",
    "AlienWaveSetupParams",
    "register_alien_handlers",
]
