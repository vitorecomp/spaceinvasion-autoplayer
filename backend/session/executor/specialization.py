"""Guarded `internalSpecs` executor (`SPECIALIZATION_SPEND`): native click only, strict deny-list & verify."""

from __future__ import annotations

import contextlib

from selenium.common.exceptions import (
    ElementClickInterceptedException,
    StaleElementReferenceException,
    UnexpectedAlertPresentException,
    WebDriverException,
)

from backend.core.model import GameState, PlannedAction
from backend.core.page_timing import begin_page_load, page_nav_trigger_scope
from backend.core.specialization import (
    SPECIALIZATION_MAX_TIER,
    SpecializationCandidate,
    SpecializationPageData,
    choose_next_specialization_path,
    load_specialization_env,
    normalize_specialization_path,
)
from backend.parsing.specialization import parse_specialization_page
from backend.session.client._protocols import SELENIUM_NAV_ERRORS
from backend.session.executor._dom import mark_frame_nav
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._specialization_dom import (
    SECURITY_ERRORS,
    build_specialization_details,
    find_live_specialization_control,
    poll_specialization_confirm_or_nav,
    read_after_specialization_click,
)
from backend.session.executor._types import ExecutionResult, call_with_interactive_priority


def _select_candidate(
    candidates: tuple[SpecializationCandidate, ...],
    candidate_index: int | None,
    target_path: str,
) -> tuple[SpecializationCandidate | None, str | None, str | None]:
    if candidate_index is not None:
        if 0 <= candidate_index < len(candidates):
            return candidates[candidate_index], None, None
        return (
            None,
            "candidate_index_out_of_range",
            f"Aborted: candidate_index={candidate_index} out of range for {target_path} "
            f"(found {len(candidates)} safe candidate(s)).",
        )
    if len(candidates) == 0:
        return (
            None,
            "zero_candidates",
            f"Aborted: no safe clickable unlock candidate found in {target_path} block on internalSpecs.",
        )
    if len(candidates) > 1:
        return (
            None,
            "multiple_candidates",
            f"Aborted: {len(candidates)} clickable candidates found in {target_path} block; "
            "refusing to guess (use specialization_spend with candidate_index).",
        )
    return candidates[0], None, None


def _abort_result(
    action: PlannedAction,
    *,
    dry_run: bool,
    message: str,
    validation_error: str | None,
    validated: bool = False,
    details: dict[str, object],
) -> ExecutionResult:
    return ExecutionResult(
        False, dry_run, action, message, validated=validated, validation_error=validation_error, details=details
    )


def _perform_native_click(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    action: PlannedAction,
    data: SpecializationPageData,
    target_path: str,
    candidates: tuple[SpecializationCandidate, ...],
    denied: tuple[SpecializationCandidate, ...],
    selected: SpecializationCandidate,
) -> tuple[str | None, str, str | None, bool, ExecutionResult | None]:
    live_el, find_err = find_live_specialization_control(client, selected)
    if live_el is None:
        return (
            None,
            "none",
            None,
            False,
            _abort_result(
                action,
                dry_run=False,
                message=find_err or "Aborted: specialization control not found in live DOM.",
                validation_error="live_control_not_found",
                details=build_specialization_details(
                    data=data,
                    target_path=target_path,
                    candidates=candidates,
                    denied_candidates=denied,
                    selected_index=selected.index,
                ),
            ),
        )

    begin_page_load("internalSpecs")
    ctx.pace_action(client, cost=1, priority="interactive")
    nav_token = mark_frame_nav(client, "F_Hauptframe")
    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
        client.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", live_el)
    try:
        with page_nav_trigger_scope("internalSpecs", clock_fn=ctx.clock):
            live_el.click()
    except UnexpectedAlertPresentException:
        pass
    except SECURITY_ERRORS:
        raise
    except (ElementClickInterceptedException, StaleElementReferenceException, WebDriverException) as exc:
        return (
            nav_token,
            "none",
            None,
            False,
            _abort_result(
                action,
                dry_run=False,
                message=(
                    f"Aborted: native click failed on {target_path} candidate ({type(exc).__name__}); no JS click used."
                ),
                validation_error=f"native_click_failed:{type(exc).__name__}",
                details=build_specialization_details(
                    data=data,
                    target_path=target_path,
                    candidates=candidates,
                    denied_candidates=denied,
                    selected_index=selected.index,
                ),
            ),
        )

    confirm_handled, confirm_text, nav_happened, confirm_err = poll_specialization_confirm_or_nav(
        ctx, client, nav_token
    )
    if confirm_err is not None:
        return (
            nav_token,
            confirm_handled,
            confirm_text,
            nav_happened,
            _abort_result(
                action,
                dry_run=False,
                message=confirm_err,
                validation_error="unsafe_confirm_dismissed",
                details=build_specialization_details(
                    data=data,
                    target_path=target_path,
                    candidates=candidates,
                    denied_candidates=denied,
                    selected_index=selected.index,
                    clicked_candidate=selected,
                    confirm_handled=confirm_handled,
                    confirm_text=confirm_text,
                ),
            ),
        )
    return nav_token, confirm_handled, confirm_text, nav_happened, None


def _verify_after_click(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    action: PlannedAction,
    data: SpecializationPageData,
    target_path: str,
    candidates: tuple[SpecializationCandidate, ...],
    denied: tuple[SpecializationCandidate, ...],
    selected: SpecializationCandidate,
    *,
    nav_token: str | None,
    confirm_handled: str,
    confirm_text: str | None,
    nav_happened: bool,
) -> ExecutionResult:
    before_tier = data.tiers[target_path]
    before_free = data.free_points
    after_data = read_after_specialization_click(
        client,
        nav_token=nav_token,
        expect_nav=bool(nav_happened or confirm_handled == "accepted" or selected.tag in ("a", "button", "input")),
        target_path=target_path,
        before_tier=before_tier,
        before_free=before_free,
    )
    verified = (
        after_data is not None
        and after_data.tiers.get(target_path) == before_tier + 1
        and after_data.free_points == before_free - 1
    )
    if verified and after_data is not None:
        ctx.executed_timestamps.append(ctx.clock())
        return ExecutionResult(
            executed=True,
            dry_run=False,
            action=action,
            message=(
                f"Spent 1 specialization point on {target_path} "
                f"(Tier {before_tier} -> Tier {before_tier + 1}; "
                f"free points {before_free} -> {after_data.free_points})."
            ),
            validated=True,
            details=build_specialization_details(
                data=data,
                target_path=target_path,
                candidates=candidates,
                denied_candidates=denied,
                selected_index=selected.index,
                clicked_candidate=selected,
                after_data=after_data,
                confirm_handled=confirm_handled,
                confirm_text=confirm_text,
            ),
        )

    obs_tier = after_data.tiers.get(target_path) if after_data is not None else None
    obs_free = after_data.free_points if after_data is not None else None
    err_txt = (
        f"Specialization spend verification failed for {target_path}: "
        f"expected Tier {before_tier + 1} and free_points {before_free - 1}, "
        f"observed Tier {obs_tier} and free_points {obs_free}. Paused for 24h."
    )
    return ExecutionResult(
        executed=True,
        dry_run=False,
        action=action,
        message=err_txt,
        validated=False,
        validation_error=err_txt,
        details=build_specialization_details(
            data=data,
            target_path=target_path,
            candidates=candidates,
            denied_candidates=denied,
            selected_index=selected.index,
            clicked_candidate=selected,
            after_data=after_data,
            confirm_handled=confirm_handled,
            confirm_text=confirm_text,
            alert_reason="verification_failed",
            verification_failed=True,
        ),
    )


def _execute_live_spend(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    action: PlannedAction,
    data: SpecializationPageData,
    target_path: str,
    cand_idx: int | None,
) -> ExecutionResult:
    block = data.paths[target_path]
    candidates, denied = block.candidates, block.denied_candidates
    if data.free_points <= 0:
        return _abort_result(
            action,
            dry_run=False,
            message=f"No free specialization points available (free_points=0, {target_path} Tier {block.tier}).",
            validation_error="no_free_points",
            details=build_specialization_details(
                data=data, target_path=target_path, candidates=candidates, denied_candidates=denied
            ),
        )
    if block.tier >= SPECIALIZATION_MAX_TIER:
        return _abort_result(
            action,
            dry_run=False,
            message=f"Specialization path {target_path} is already at max Tier {SPECIALIZATION_MAX_TIER}.",
            validation_error="path_max_tier",
            details=build_specialization_details(
                data=data, target_path=target_path, candidates=candidates, denied_candidates=denied
            ),
        )
    selected, err_code, err_msg = _select_candidate(candidates, cand_idx, target_path)
    if selected is None:
        alert_kind = err_code if err_code in ("zero_candidates", "multiple_candidates") else None
        return _abort_result(
            action,
            dry_run=False,
            message=err_msg or "Aborted: no selectable specialization candidate.",
            validation_error=err_code,
            details=build_specialization_details(
                data=data,
                target_path=target_path,
                candidates=candidates,
                denied_candidates=denied,
                selected_index=cand_idx,
                alert_reason=alert_kind,
            ),
        )
    nav_token, confirm_handled, confirm_text, nav_happened, click_abort = _perform_native_click(
        ctx, client, action, data, target_path, candidates, denied, selected
    )
    if click_abort is not None:
        return click_abort
    return _verify_after_click(
        ctx,
        client,
        action,
        data,
        target_path,
        candidates,
        denied,
        selected,
        nav_token=nav_token,
        confirm_handled=confirm_handled,
        confirm_text=confirm_text,
        nav_happened=nav_happened,
    )


def execute_specialization_spend(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedAction,
    *,
    dry_run: bool,
) -> ExecutionResult:
    """Open `internalSpecs`, inspect candidates, and on live runs natively click the unique safe candidate."""
    _ = state
    call_with_interactive_priority(client.ensure_in_game)
    nav_raw = call_with_interactive_priority(client.navigate_menu, "internalSpecs")
    html = nav_raw if isinstance(nav_raw, str) else ""
    data = parse_specialization_page(html)
    if data is None:
        return _abort_result(
            action,
            dry_run=dry_run,
            message="Failed to parse internalSpecs page.",
            validation_error="internalSpecs_parse_failed",
            details=build_specialization_details(data=None),
        )

    target_path = normalize_specialization_path(action.target_name)
    if target_path is None:
        target_path = choose_next_specialization_path(load_specialization_env().configured, data.tiers)
    if target_path is None:
        msg = "No eligible specialization path below Tier 4 (set SPACEINVASION_SPECIALIZATION or pass path)."
        return _abort_result(
            action,
            dry_run=dry_run,
            message=f"[DRY-RUN] {msg}" if dry_run else msg,
            validation_error=None if dry_run else "no_eligible_path",
            validated=dry_run,
            details=build_specialization_details(data=data, target_path=None),
        )

    block = data.paths[target_path]
    cand_idx = (
        action.target_id if isinstance(action.target_id, int) and not isinstance(action.target_id, bool) else None
    )
    if dry_run:
        sel_idx = cand_idx if cand_idx is not None else (0 if len(block.candidates) == 1 else None)
        return _abort_result(
            action,
            dry_run=True,
            message=(
                f"[DRY-RUN] internalSpecs {target_path}: Tier {block.tier}/{SPECIALIZATION_MAX_TIER}, "
                f"free_points={data.free_points}, safe_candidates={len(block.candidates)}, "
                f"denied={len(block.denied_candidates)}."
            ),
            validation_error=None,
            validated=True,
            details=build_specialization_details(
                data=data,
                target_path=target_path,
                candidates=block.candidates,
                denied_candidates=block.denied_candidates,
                selected_index=sel_idx,
            ),
        )
    return _execute_live_spend(ctx, client, action, data, target_path, cand_idx)


__all__ = ["execute_specialization_spend"]
