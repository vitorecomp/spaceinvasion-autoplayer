"""Guarded operator `specialization_status` and `specialization_spend` API command handlers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import time

from backend.core.model import GameState, PlannedAction
from backend.core.page_purpose import RANK_ACTION, page_purpose
from backend.core.specialization import (
    VALID_SPECIALIZATION_PATHS,
    choose_next_specialization_path,
    load_specialization_env,
    normalize_specialization_path,
    specialization_candidate_to_dict,
)
from backend.parsing.specialization import parse_specialization_page
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._helpers import parse_command_int, sanitize_finite_json, sanitize_json_dict
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge.specialization import (
    get_specialization_dashboard_status,
    record_specialization_observed,
    resolve_state_account_points,
)

_PROMOTED_INSPECTION_KEYS: tuple[str, ...] = (
    "target_path",
    "tiers",
    "free_points",
    "before_tier",
    "after_tier",
    "before_free_points",
    "after_free_points",
    "earned_milestones",
    "total_milestones",
    "candidates",
    "denied_candidates",
    "candidate_count",
    "selected_candidate_index",
    "clicked_candidate",
    "confirm_handled",
    "confirm_text",
    "verification_failed",
)
_INTERNAL_INSPECTION_KEYS: tuple[str, ...] = ("parsed_specialization", "alert_reason")


@dataclass(frozen=True)
class SpecializationStatusParams:
    """Parameters for `specialization_status`."""


@dataclass(frozen=True)
class SpecializationSpendParams:
    """Parameters for `specialization_spend`."""

    path: str | None = field(
        default=None,
        metadata={
            "bounds": FieldBounds(
                choices=VALID_SPECIALIZATION_PATHS,
                description="Optional specialization path (miner, fleeter, researcher, alien); defaults to SPACEINVASION_SPECIALIZATION order.",
            )
        },
    )
    candidate_index: int | None = field(
        default=None,
        metadata={
            "bounds": FieldBounds(
                min_val=0,
                max_val=1000,
                description="Optional 0-based index from dry-run candidates list when multiple controls appear.",
            )
        },
    )
    dry_run: bool = True


def _validate_path_arg(raw: object) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ApiRequestError(
            f"Command parameter 'path' must be one of {', '.join(VALID_SPECIALIZATION_PATHS)}.",
            field="path",
        )
    cleaned = raw.strip()
    if not cleaned:
        return None
    norm = normalize_specialization_path(cleaned)
    if norm is None:
        raise ApiRequestError(
            f"Unknown specialization path {cleaned!r}; valid values: {', '.join(VALID_SPECIALIZATION_PATHS)}.",
            field="path",
        )
    return norm


def _cmd_specialization_status(
    bridge: BrowserBridgeFacade,
    _params: SpecializationStatusParams,
) -> dict[str, object]:
    def _run(session: BrowserCommandSession) -> dict[str, object]:
        ctx = bridge.ctx
        env_cfg = load_specialization_env()
        client = session.get_client()
        with page_purpose("specialization_status", rank=RANK_ACTION):
            call_with_optional_priority(client.ensure_in_game, priority="interactive")
            nav_raw = call_with_optional_priority(client.navigate_menu, "internalSpecs", priority="interactive")
        html = nav_raw if isinstance(nav_raw, str) else ""
        parsed = parse_specialization_page(html)
        if parsed is None:
            return sanitize_json_dict(
                {
                    "ok": True,
                    "command": "specialization_status",
                    "enabled": env_cfg.enabled,
                    "invalid_env_tokens": list(env_cfg.invalid_tokens),
                    "specialization": get_specialization_dashboard_status(ctx),
                    "earned_milestones": 0,
                    "total_milestones": 0,
                    "recommended_path": None,
                    "reset_countdown_text": None,
                    "paths": {},
                    "message": "Could not parse internalSpecs page.",
                }
            )
        cur_points = resolve_state_account_points(ctx, ctx.last_state)
        status = record_specialization_observed(
            ctx, parsed, account_points=cur_points, clear_pending=True, ts=time.time()
        )
        bridge.publish_snapshot()
        rec_path = choose_next_specialization_path(env_cfg.configured, parsed.tiers)
        paths_out: dict[str, dict[str, object]] = {
            pkey: {
                "path": block.path,
                "title": block.title,
                "tier": block.tier,
                "candidates": [specialization_candidate_to_dict(c) for c in block.candidates],
                "denied_candidates": [specialization_candidate_to_dict(c) for c in block.denied_candidates],
            }
            for pkey, block in parsed.paths.items()
        }
        tiers_txt = ", ".join(f"{k}={parsed.tiers[k]}" for k in VALID_SPECIALIZATION_PATHS)
        return sanitize_json_dict(
            {
                "ok": True,
                "command": "specialization_status",
                "enabled": env_cfg.enabled,
                "invalid_env_tokens": list(env_cfg.invalid_tokens),
                "specialization": status,
                "earned_milestones": parsed.earned_milestones,
                "total_milestones": parsed.total_milestones,
                "recommended_path": rec_path,
                "reset_countdown_text": parsed.reset_countdown_text,
                "paths": paths_out,
                "message": (
                    f"Specialization status: {tiers_txt}; free_points={parsed.free_points} "
                    f"(milestones {parsed.earned_milestones}/{parsed.total_milestones})."
                ),
            }
        )

    return run_browser_command(bridge, "specialization_status", {}, _run)


def _build_spend_action(
    state: GameState,
    *,
    path: str | None,
    candidate_index: int | None,
) -> PlannedAction:
    active = state.active_planet() or (state.planets[0] if state.planets else None)
    pid = int(active.planet_id) if active is not None else 0
    coords = str(active.coords) if active is not None else ""
    label = path or ""
    idx_txt = f" (candidate_index={candidate_index})" if candidate_index is not None else ""
    return PlannedAction(
        priority="P1",
        kind="SPECIALIZATION_SPEND",
        planet_id=pid,
        planet_coords=coords,
        target_id=candidate_index,
        target_name=label,
        reason=f"Operator specialization_spend {label or 'auto'}{idx_txt}",
        executable_now=True,
    )


def _finalize_spend_response(
    bridge: BrowserBridgeFacade,
    res_out: dict[str, object],
    *,
    dry_run: bool,
) -> dict[str, object]:
    raw_insp = res_out.get("inspection")
    if isinstance(raw_insp, Mapping):
        if isinstance(raw_insp.get("parsed_specialization"), Mapping) or not dry_run:
            bridge.publish_snapshot()
            if bridge.ctx.db is not None:
                res_out["notifications"] = sanitize_finite_json(bridge.lifecycle.get_notifications_summary_locked())
        clean_insp = {k: v for k, v in raw_insp.items() if k not in _INTERNAL_INSPECTION_KEYS}
        res_out["inspection"] = clean_insp
        for key in _PROMOTED_INSPECTION_KEYS:
            if key in clean_insp:
                res_out[key] = clean_insp[key]
    res_out["specialization"] = get_specialization_dashboard_status(bridge.ctx)
    return sanitize_json_dict(res_out)


def _cmd_specialization_spend(
    bridge: BrowserBridgeFacade,
    params: SpecializationSpendParams,
) -> dict[str, object]:
    norm_path = _validate_path_arg(params.path)
    cand_idx = parse_command_int("candidate_index", params.candidate_index, allow_none=True, min_val=0, max_val=1000)

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        state = session.cached_or_fetch(
            include_buildings=False,
            include_research=False,
            include_shipyard=False,
            include_home=False,
        )
        planned = _build_spend_action(state, path=norm_path, candidate_index=cand_idx)
        live_client = session.get_client()
        res_out = bridge.execute_and_summarize_browser(
            "specialization_spend",
            live_client,
            state,
            planned,
            dry_run=params.dry_run,
        )
        return _finalize_spend_response(bridge, res_out, dry_run=params.dry_run)

    return run_browser_command(
        bridge,
        "specialization_spend",
        {"path": norm_path, "candidate_index": cand_idx, "dry_run": params.dry_run, "refresh": False},
        _run,
    )


def register_specialization_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register `specialization_status` and `specialization_spend` operator commands."""
    registry.command(
        "specialization_status",
        needs_browser=True,
        mutates=False,
        summary="Read internalSpecs to inspect specialization tiers, free points, and clickable candidates.",
        params=SpecializationStatusParams,
    )(_cmd_specialization_status)
    registry.command(
        "specialization_spend",
        needs_browser=True,
        mutates=True,
        summary="Inspect or safely spend one free specialization point on internalSpecs (dry_run defaults to true).",
        params=SpecializationSpendParams,
    )(_cmd_specialization_spend)


__all__ = [
    "SpecializationSpendParams",
    "SpecializationStatusParams",
    "register_specialization_handlers",
]
