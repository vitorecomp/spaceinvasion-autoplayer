"""Guarded operator inspection and free-reward claiming on `internalSpacePass`."""

from __future__ import annotations

from dataclasses import replace

from selenium.common.exceptions import (
    ElementNotInteractableException,
    StaleElementReferenceException,
    UnexpectedAlertPresentException,
    WebDriverException,
)

from backend.core.model import PlannedAction
from backend.core.page_timing import begin_page_load
from backend.core.redaction import redact_text
from backend.parsing.models import GameState
from backend.parsing.space_pass import (
    SpacePassControl,
    SpacePassData,
    SpacePassTask,
    parse_space_pass_with_blocks,
)
from backend.session.executor._dom import mark_frame_nav, timed_nav_safe_click
from backend.session.executor._planet_state import (
    extract_selected_planet_id,
    pace_client_action,
    read_planets_overview_safe,
    sleep_action_delay,
)
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._space_pass_dom import (
    SECURITY_ERRORS,
    build_space_pass_claim_details,
    find_live_space_pass_control,
    is_safe_space_pass_confirm_text,
    open_space_pass_page,
    poll_space_pass_confirm_or_nav,
    read_after_space_pass_claim_html,
    resolve_space_pass_task,
)
from backend.session.executor._types import ExecutionResult
from backend.session.executor.planet_select import PlanetSelector

SPACE_PASS_HTML_MAX_CHARS: int = 6000


def _same_control(a: SpacePassControl, b: SpacePassControl) -> bool:
    return (a.tag, a.text, a.href, a.onclick, a.row) == (b.tag, b.text, b.href, b.onclick, b.row)


def _match_after_task(after_data: SpacePassData | None, before: SpacePassTask) -> SpacePassTask | None:
    if after_data is None:
        return None
    for task in after_data.tasks:
        if task.period == before.period and task.name == before.name:
            return task
    if 0 <= before.index < len(after_data.tasks) and after_data.tasks[before.index].name == before.name:
        return after_data.tasks[before.index]
    return None


class SpacePassOps:
    """Guarded dry-run inspection and single-control free-reward claiming on `internalSpacePass`."""

    def __init__(self, ctx: ExecutorContext, selector: PlanetSelector) -> None:
        self._ctx = ctx
        self._selector = selector

    def _abort(
        self,
        action: PlannedAction,
        message: str,
        *,
        dry_run: bool,
        details: dict[str, object],
        validated: bool = False,
        validation_error: str | None = None,
    ) -> ExecutionResult:
        return ExecutionResult(
            executed=False,
            dry_run=dry_run,
            action=action,
            message=message,
            validated=validated,
            validation_error=validation_error,
            details=details,
        )

    def _click_and_verify(
        self,
        client: BrowserClientLike,
        state: GameState,
        resolved_act: PlannedAction,
        data: SpacePassData,
        task: SpacePassTask,
        target_ctrl: SpacePassControl,
        *,
        page_pid: int | None,
        task_html: str,
        doc_idx: int,
    ) -> ExecutionResult:
        live_el, dom_err = find_live_space_pass_control(client, target_ctrl, doc_idx=doc_idx)
        if dom_err is not None or live_el is None:
            msg = dom_err or "Aborted: free reward control not found in live DOM."
            return self._abort(
                resolved_act,
                msg,
                dry_run=False,
                validation_error=msg,
                details=build_space_pass_claim_details(data=data, page_pid=page_pid, task=task, task_html=task_html),
            )
        begin_page_load("internalSpacePass")
        pace_client_action(self._ctx, client, priority="interactive")
        nav_token = mark_frame_nav(client)
        sleep_action_delay(self._ctx)
        try:
            timed_nav_safe_click(client, live_el, page_kind="internalSpacePass", clock_fn=self._ctx.clock)
        except UnexpectedAlertPresentException:
            pass
        except SECURITY_ERRORS:
            raise
        except (ElementNotInteractableException, StaleElementReferenceException, WebDriverException) as exc:
            err = f"Aborted: failed to click free reward control ({type(exc).__name__})."
            return self._abort(
                resolved_act,
                err,
                dry_run=False,
                validation_error=err,
                details=build_space_pass_claim_details(data=data, page_pid=page_pid, task=task, task_html=task_html),
            )

        confirm_handled, confirm_text, navigated, confirm_err = poll_space_pass_confirm_or_nav(
            self._ctx, client, nav_token
        )
        if confirm_err is not None:
            err_det = build_space_pass_claim_details(
                data=data,
                page_pid=page_pid,
                task=task,
                task_html=task_html,
                control_disappeared=False,
                confirm_handled=confirm_handled,
                confirm_text=confirm_text,
                clicked_control=target_ctrl,
            )
            return self._abort(resolved_act, confirm_err, dry_run=False, validation_error=confirm_err, details=err_det)

        after_html = read_after_space_pass_claim_html(
            client, nav_token=nav_token, expect_nav=bool(navigated or confirm_handled == "accepted")
        )
        after_data, _, _ = parse_space_pass_with_blocks(after_html)
        after_task = _match_after_task(after_data, task)
        after_free = [c for c in after_task.controls if c.row == "free" and not c.forbidden] if after_task else []
        disappeared = after_data is not None and not any(_same_control(c, target_ctrl) for c in after_free)
        details = build_space_pass_claim_details(
            data=data,
            page_pid=extract_selected_planet_id(after_html, "internalSpacePass") or page_pid,
            task=task,
            task_html=task_html,
            after_data=after_data,
            after_task=after_task,
            control_disappeared=disappeared,
            confirm_handled=confirm_handled,
            confirm_text=confirm_text,
            clicked_control=target_ctrl,
            claimed_task=(task.period, task.name) if disappeared else None,
        )
        if not disappeared:
            msg = f"Clicked free control for {task.name!r}, but the control is still present (no retry)."
            return self._abort(resolved_act, msg, dry_run=False, validation_error=msg, details=details)

        self._ctx.executed_timestamps.append(self._ctx.clock())
        updated_state = self._selector.build_updated_state(
            client, state, resolved_act, read_planets_overview_safe(client), page_html=after_html
        )
        return ExecutionResult(
            executed=True,
            dry_run=False,
            action=resolved_act,
            message=f"Claimed Space Pass free reward for {task.name!r} (confirm={confirm_handled}).",
            updated_state=updated_state,
            validated=True,
            details=details,
        )

    def _resolve_target_task(
        self,
        action: PlannedAction,
        state: GameState,
        data: SpacePassData | None,
        block_htmls: tuple[str, ...],
        page_pid: int | None,
        *,
        dry_run: bool,
    ) -> tuple[SpacePassTask | None, PlannedAction, str, ExecutionResult | None]:
        if data is None:
            msg = "Aborted: no Space Pass block found on internalSpacePass."
            det = build_space_pass_claim_details(data=None, page_pid=page_pid)
            return None, action, "", self._abort(action, msg, dry_run=dry_run, validation_error=msg, details=det)
        query: int | str = action.target_id if action.target_id is not None else action.target_name
        task, resolve_err = resolve_space_pass_task(data, query)
        if resolve_err is not None or task is None:
            msg = resolve_err or "Aborted: Space Pass task not found."
            det = build_space_pass_claim_details(data=data, page_pid=page_pid)
            return None, action, "", self._abort(action, msg, dry_run=dry_run, validation_error=msg, details=det)
        eff_pid = page_pid or action.planet_id
        matched_p = next((p for p in state.planets if p.planet_id == eff_pid), None)
        resolved_act = replace(
            action,
            planet_id=eff_pid,
            planet_coords=(matched_p.coords if matched_p is not None else action.planet_coords),
            target_id=task.index,
            target_name=task.name,
        )
        task_html = redact_text(block_htmls[task.index])[:SPACE_PASS_HTML_MAX_CHARS]
        return task, resolved_act, task_html, None

    def execute_space_pass_claim(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: PlannedAction,
        *,
        dry_run: bool,
    ) -> ExecutionResult:
        """Inspect or claim the single non-forbidden free reward control for one Space Pass task."""
        req_pid = action.planet_id if action.planet_id > 0 else None
        html, page_pid, nav_err = open_space_pass_page(self._ctx, self._selector, client, requested_pid=req_pid)
        data, block_htmls, doc_indices = parse_space_pass_with_blocks(html)
        if nav_err is not None:
            det = build_space_pass_claim_details(data=data, page_pid=page_pid)
            return self._abort(action, nav_err, dry_run=dry_run, validation_error=nav_err, details=det)
        task, resolved_act, task_html, resolve_abort = self._resolve_target_task(
            action, state, data, block_htmls, page_pid, dry_run=dry_run
        )
        if resolve_abort is not None or task is None or data is None:
            assert resolve_abort is not None
            return resolve_abort

        free_allowed = [(i, c) for i, c in enumerate(task.controls) if c.row == "free" and not c.forbidden]
        base_det = build_space_pass_claim_details(data=data, page_pid=page_pid, task=task, task_html=task_html)
        if dry_run:
            prog = f"{task.done}/{task.goal}" if (task.done is not None and task.goal is not None) else "?/?"
            forb_cnt = sum(1 for c in task.controls if c.forbidden)
            msg = (
                f"[DRY-RUN] Space Pass task {task.name!r} ({prog}): "
                f"{len(free_allowed)} eligible free control(s), {forb_cnt} forbidden control(s)."
            )
            return self._abort(resolved_act, msg, dry_run=True, validated=True, details=base_det)

        if task.done is None or task.goal is None or task.goal <= 0 or task.done < task.goal:
            msg = f"Aborted: Space Pass task {task.name!r} is not complete ({task.done}/{task.goal})."
            return self._abort(resolved_act, msg, dry_run=False, validation_error=msg, details=base_det)
        if len(free_allowed) != 1:
            msg = (
                f"Aborted: expected exactly 1 non-forbidden free control for {task.name!r}, "
                f"found {len(free_allowed)} (total controls={len(task.controls)})."
            )
            return self._abort(resolved_act, msg, dry_run=False, validation_error=msg, details=base_det)
        ctrl_pos, target_ctrl = free_allowed[0]
        doc_idx = doc_indices[task.index][ctrl_pos] if ctrl_pos < len(doc_indices[task.index]) else -1
        return self._click_and_verify(
            client,
            state,
            resolved_act,
            data,
            task,
            target_ctrl,
            page_pid=page_pid,
            task_html=task_html,
            doc_idx=doc_idx,
        )


__all__ = [
    "SPACE_PASS_HTML_MAX_CHARS",
    "SpacePassOps",
    "is_safe_space_pass_confirm_text",
    "resolve_space_pass_task",
]
