"""Safe inspection and cancellation of the running research on `internalResearch`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
import re

from backend.core import catalog
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.model import PlannedAction
from backend.parsing.models import GameState, RunningResearchRow
from backend.parsing.pages import ABORT_HREF_PREFIX, parse_running_research_row
from backend.session.executor._cancel_research_dom import (
    ABORT_CONFIRM_BUTTON_SELECTOR,
    CancelClickOutcome,
    build_cancel_inspection,
    click_and_confirm_cancel_anchor,
    switch_to_research_planet,
)
from backend.session.executor._cancel_research_inspect import AbortHandlerInfo, inspect_abort_handler
from backend.session.executor._planet_state import (
    confirmed_planet_mismatch_id,
    extract_selected_planet_id,
    read_planets_overview_safe,
    record_observed_planet,
)
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import ExecutionResult, call_with_interactive_priority, safe_str
from backend.session.executor.planet_select import PlanetSelector

_NEWPLANET_RE: re.Pattern[str] = re.compile(r"newplanet=(\d+)", re.IGNORECASE | re.ASCII)
_GENERIC_RESEARCH_NAME_RE: re.Pattern[str] = re.compile(r"research\s+\d+", re.IGNORECASE | re.ASCII)

__all__ = [
    "ABORT_CONFIRM_BUTTON_SELECTOR",
    "execute_cancel_research_impl",
    "resolve_research_planet_id_from_state",
]


def resolve_research_planet_id_from_state(state: GameState) -> int | None:
    """Return the planet_id named by `state.active_queues` for an active research job, if any."""
    planets_by_coords = {normalize_coords(p.coords): p.planet_id for p in state.planets if normalize_coords(p.coords)}
    planet_ids = {p.planet_id for p in state.planets}
    for job in state.active_queues:
        if job.category != "research":
            continue
        for candidate in (
            normalize_coords(job.origin_coords),
            extract_coords_from_text(job.name),
            extract_coords_from_text(job.detail),
        ):
            if candidate and candidate in planets_by_coords:
                return planets_by_coords[candidate]
        for text in (job.name, job.detail):
            match = _NEWPLANET_RE.search(text or "")
            if match:
                pid = int(match.group(1))
                if pid in planet_ids:
                    return pid
    return None


def _expected_research_identity(
    state: GameState,
    research_id: int,
    fallback_name: str,
) -> tuple[str, frozenset[str]]:
    rkey = f"r{research_id}"
    cat_info = catalog.RESEARCH_BY_ID.get(rkey)
    cat_name = str(cat_info.get("name") or "").strip() if isinstance(cat_info, Mapping) else ""
    state_name = str(state.research_names.get(rkey) or "").strip()
    clean_fallback = fallback_name.strip()
    display = state_name or cat_name or clean_fallback or f"Research {research_id}"
    names = [n for n in (cat_name, state_name) if n]
    if not names and clean_fallback and not _GENERIC_RESEARCH_NAME_RE.fullmatch(clean_fallback):
        names.append(clean_fallback)
    return display, frozenset(catalog.normalize_unit_key(n) for n in names if n)


def _check_row_matches(
    row: RunningResearchRow,
    *,
    research_id: int,
    expected_level: int,
    expected_display: str,
    expected_norm_names: frozenset[str],
) -> str | None:
    if not expected_norm_names:
        return f"Aborted: unknown research_id={research_id}; cannot verify running research name."
    found_norm = catalog.normalize_unit_key(row.name) if row.name else ""
    if not found_norm or found_norm not in expected_norm_names:
        return (
            f"Aborted: running research is {row.name or '<unknown>'!r} (Level {row.level}), "
            f"expected {expected_display!r} (Level {expected_level})."
        )
    if row.research_id is not None and row.research_id != research_id:
        return (
            f"Aborted: running research id is {row.research_id} ({row.name!r}, Level {row.level}), "
            f"expected research_id={research_id} ({expected_display!r}, Level {expected_level})."
        )
    if row.level != expected_level:
        return f"Aborted: running research {row.name!r} is Level {row.level}, expected Level {expected_level}."
    return None


def _resolve_action_planet(
    state: GameState,
    action: PlannedAction,
    *,
    display_name: str,
    row: RunningResearchRow | None,
    page_pid: int | None,
) -> PlannedAction:
    target_pid = (row.planet_id if row is not None else None) or page_pid or action.planet_id
    matched_p = next((p for p in state.planets if p.planet_id == target_pid), None)
    coords = (
        (row.planet_coords if row is not None and row.planet_coords else "")
        or (matched_p.coords if matched_p is not None else "")
        or action.planet_coords
    )
    return replace(action, planet_id=target_pid, planet_coords=coords, target_name=display_name)


def _open_target_research_page(
    ctx: ExecutorContext,
    selector: PlanetSelector,
    client: BrowserClientLike,
    state: GameState,
    *,
    research_id: int,
    expected_level: int,
    expected_display: str,
    expected_norm_names: frozenset[str],
) -> tuple[RunningResearchRow | None, int | None, str | None]:
    queue_pid = resolve_research_planet_id_from_state(state)
    page_pid: int | None
    if queue_pid is not None:
        html = selector.navigate_and_select_planet(client, state, "internalResearch", queue_pid)
        mismatch_pid = confirmed_planet_mismatch_id(ctx, queue_pid)
        if mismatch_pid is not None:
            return None, mismatch_pid, f"Aborted: active planet is {mismatch_pid}, not research planet {queue_pid}."
        page_pid = extract_selected_planet_id(html, "internalResearch") or ctx.observed_active_planet_id or queue_pid
    else:
        call_with_interactive_priority(client.ensure_in_game)
        nav_raw = call_with_interactive_priority(client.navigate_menu, "internalResearch")
        html = nav_raw if isinstance(nav_raw, str) else ""
        page_pid = extract_selected_planet_id(html, "internalResearch")
        if page_pid is not None:
            record_observed_planet(ctx, page_pid, confirmed=True)

    row = parse_running_research_row(html)
    if row is None:
        return None, page_pid, None
    # Stop on mismatch before spending an extra page load switching planets.
    if (
        _check_row_matches(
            row,
            research_id=research_id,
            expected_level=expected_level,
            expected_display=expected_display,
            expected_norm_names=expected_norm_names,
        )
        is not None
    ):
        return row, page_pid, None

    needs_switch = row.planet_id is not None and (
        (page_pid is not None and page_pid != row.planet_id) or (page_pid is None and not row.has_cancel_anchor)
    )
    if needs_switch and row.planet_id is not None:
        target_pid = row.planet_id
        html, switched = switch_to_research_planet(ctx, selector, client, target_pid, html)
        page_pid = extract_selected_planet_id(html, "internalResearch") or ctx.observed_active_planet_id
        if confirmed_planet_mismatch_id(ctx, target_pid) is not None or not switched:
            return (
                parse_running_research_row(html),
                page_pid,
                f"Aborted: failed to open internalResearch on running planet {target_pid} (observed={page_pid}).",
            )
        row = parse_running_research_row(html)
    return row, page_pid, None


def _abort_result(
    action: PlannedAction,
    message: str,
    *,
    dry_run: bool,
    row: RunningResearchRow | None = None,
    page_pid: int | None = None,
    matches_expected: bool = False,
    validated: bool = False,
    validation_error: str | None = None,
    outcome: CancelClickOutcome | None = None,
    observed_after_click: Sequence[str] = (),
    abort_handler: AbortHandlerInfo | None = None,
) -> ExecutionResult:
    obs = observed_after_click or (outcome.observed_after_click if outcome is not None else ())
    return ExecutionResult(
        executed=False,
        dry_run=dry_run,
        action=action,
        message=message,
        validated=validated,
        validation_error=validation_error,
        details=build_cancel_inspection(
            row,
            page_pid=page_pid,
            matches_expected=matches_expected,
            confirmation_kind=outcome.confirmation_kind if outcome is not None else None,
            confirmation_detail=outcome.confirmation_detail if outcome is not None else None,
            observed_after_click=obs,
            abort_handler=abort_handler,
        ),
    )


def _execute_live_cancel(
    ctx: ExecutorContext,
    selector: PlanetSelector,
    client: BrowserClientLike,
    state: GameState,
    resolved_act: PlannedAction,
    row: RunningResearchRow,
    page_pid: int | None,
) -> ExecutionResult:
    if not row.has_cancel_anchor:
        msg = (
            f"Aborted: no cancel anchor ({ABORT_HREF_PREFIX}...) found in running research row "
            f"for {row.name} (Level {row.level})."
        )
        return _abort_result(
            resolved_act, msg, dry_run=False, row=row, page_pid=page_pid, matches_expected=True, validation_error=msg
        )

    outcome: CancelClickOutcome = click_and_confirm_cancel_anchor(ctx, client)
    if outcome.error is not None:
        return _abort_result(
            resolved_act,
            outcome.error,
            dry_run=False,
            row=row,
            page_pid=page_pid,
            matches_expected=True,
            validation_error=outcome.error,
            outcome=outcome,
        )

    client._wait_frame_ready("F_Hauptframe", nav_token=outcome.nav_token)
    verify_raw = call_with_interactive_priority(client.navigate_menu, "internalResearch")
    verify_html = verify_raw if isinstance(verify_raw, str) else ""
    if not verify_html.strip():
        empty_msg = "Cancel research verification returned empty internalResearch HTML; stopping without retry."
        return _abort_result(
            resolved_act,
            empty_msg,
            dry_run=False,
            row=row,
            page_pid=page_pid,
            matches_expected=True,
            validation_error=empty_msg,
            outcome=outcome,
            observed_after_click=("empty_verify_html",),
        )
    still_running = parse_running_research_row(verify_html)
    if still_running is not None:
        fail_msg = f"Cancel research did not clear running research (still seeing: {still_running.row_text})."
        return _abort_result(
            resolved_act,
            fail_msg,
            dry_run=False,
            row=still_running,
            page_pid=extract_selected_planet_id(verify_html, "internalResearch") or page_pid,
            matches_expected=True,
            validation_error=fail_msg,
            outcome=outcome,
            observed_after_click=(f"still_running: {still_running.row_text}",),
        )

    ctx.executed_timestamps.append(ctx.clock())
    updated = read_planets_overview_safe(client)
    updated_state = selector.build_updated_state(
        client,
        state,
        resolved_act,
        updated,
        page_html=verify_html,
        include_research=True,
    )
    return ExecutionResult(
        executed=True,
        dry_run=False,
        action=resolved_act,
        message=(
            f"Cancelled running research {row.name} (Level {row.level}) "
            f"on [{safe_str(resolved_act.planet_coords) or 'unknown'}] (confirmation={outcome.confirmation_kind})."
        ),
        updated_state=updated_state,
        validated=True,
        details=build_cancel_inspection(
            row,
            page_pid=page_pid,
            matches_expected=True,
            confirmation_kind=outcome.confirmation_kind,
            confirmation_detail=outcome.confirmation_detail,
        ),
    )


def execute_cancel_research_impl(
    ctx: ExecutorContext,
    selector: PlanetSelector,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    dry_run: bool,
) -> ExecutionResult:
    """Inspect or safely cancel the running research matching `(action.target_id, action.target_level)`."""
    research_id = catalog.cap_json_int(catalog.safe_int(action.target_id, 0))
    expected_level = catalog.cap_json_int(catalog.safe_int(action.target_level, 0))
    if research_id < 1 or expected_level < 1:
        msg = "Aborted: cancel_research requires positive research_id and level."
        return _abort_result(action, msg, dry_run=dry_run, validation_error="Invalid research_id or level.")

    expected_display, expected_norm_names = _expected_research_identity(
        state, research_id, safe_str(action.target_name)
    )
    row, page_pid, nav_err = _open_target_research_page(
        ctx,
        selector,
        client,
        state,
        research_id=research_id,
        expected_level=expected_level,
        expected_display=expected_display,
        expected_norm_names=expected_norm_names,
    )
    resolved_act = _resolve_action_planet(state, action, display_name=expected_display, row=row, page_pid=page_pid)
    if nav_err is not None:
        return _abort_result(
            resolved_act, nav_err, dry_run=dry_run, row=row, page_pid=page_pid, validation_error=nav_err
        )
    abort_handler = inspect_abort_handler(client) if dry_run else None
    if row is None:
        msg = "No research is currently running on internalResearch."
        return _abort_result(
            resolved_act,
            msg,
            dry_run=dry_run,
            page_pid=page_pid,
            validated=dry_run,
            validation_error=None if dry_run else msg,
            abort_handler=abort_handler,
        )

    mismatch_msg = _check_row_matches(
        row,
        research_id=research_id,
        expected_level=expected_level,
        expected_display=expected_display,
        expected_norm_names=expected_norm_names,
    )
    if mismatch_msg is not None:
        return _abort_result(
            resolved_act,
            mismatch_msg,
            dry_run=dry_run,
            row=row,
            page_pid=page_pid,
            validation_error=mismatch_msg,
            abort_handler=abort_handler,
        )

    if dry_run:
        anchor_note = (
            f"cancel anchor found ({row.cancel_text!r})"
            if row.has_cancel_anchor
            else "no cancel anchor found on this page"
        )
        return _abort_result(
            resolved_act,
            (
                f"[DRY-RUN] Found running research {row.name} (Level {row.level}) "
                f"on [{safe_str(resolved_act.planet_coords) or 'unknown'}]; {anchor_note}."
            ),
            dry_run=True,
            row=row,
            page_pid=page_pid,
            matches_expected=True,
            validated=True,
            abort_handler=abort_handler,
        )

    return _execute_live_cancel(ctx, selector, client, state, resolved_act, row, page_pid)
