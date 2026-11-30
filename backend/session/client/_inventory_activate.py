"""Guarded single-item Bonus Inventory activation flow on ``internalEconomy`` (``#setting-multi``)."""

from __future__ import annotations

from collections.abc import Callable

from selenium.common.exceptions import UnexpectedAlertPresentException

from backend.core.bounded_poll import run_bounded_poll
from backend.core.page_timing import begin_page_load, page_nav_trigger_scope
from backend.parsing._inventory_match import match_inventory_activate_target
from backend.parsing._inventory_rows import InventoryItemRow
from backend.parsing.inventory import BonusInventoryPanelState, parse_bonus_inventory_panel
from backend.parsing.missions import parse_header_planet_options
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._inventory_activate_dom import (
    InventoryActivateError,
    InventoryActivateResult,
    build_activate_outcome,
    check_activate_js_confirm,
    find_matching_after_row,
    locate_live_activate_control,
)
from backend.session.client._inventory_inspect import open_economy_bonus_inventory_tab_impl
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    WebElementLike,
    client_monotonic,
    client_sleep,
)
from backend.session.client._shop_claim_modal import scroll_and_click_once
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.client.guards import PageGuardChecker
from backend.session.limiter import RateLimitError


def _raise_blocked(
    msg: str,
    *,
    code: str,
    status_code: int = 409,
    clicked: bool = False,
    after_html: str = "",
    row: InventoryItemRow | None = None,
    preferred_pid: int | None = None,
) -> None:
    raise InventoryActivateError(
        msg,
        error_code=code,
        status_code=status_code,
        clicked=clicked,
        after_html=after_html,
        matched_title=row.title if row is not None else "",
        control_text=row.control_text if row is not None else "",
        control_target=row.control_target if row is not None else "",
        action_param=row.action_param if row is not None else "",
        preferred_planet_id=preferred_pid,
    )


def _wait_activate_settle(
    driver: WebDriverLike,
    frames: FrameNavigator,
    snap_box: dict[str, str],
    *,
    nav_token: str,
    target_row: InventoryItemRow,
    preferred_pid: int | None,
) -> tuple[str, str]:
    def _step() -> tuple[bool, tuple[str, str]]:
        js_hit = check_activate_js_confirm(driver, snap_box, row=target_row, preferred_pid=preferred_pid)
        if js_hit is not None:
            return True, js_hit
        frames.switch_frame("F_Hauptframe")
        cur_html = str(driver.page_source or "")
        if cur_html:
            snap_box["html"] = cur_html
        try:
            cur_tok = driver.execute_script(
                "return (typeof window.__siNavToken === 'string') ? window.__siNavToken : null;"
            )
        except UnexpectedAlertPresentException:
            return False, ("none", "")
        except SELENIUM_NAV_ERRORS:
            cur_tok = None
        if cur_tok != nav_token:
            return True, ("none", "")
        cur_parsed = parse_bonus_inventory_panel(cur_html)
        matched_cur = find_matching_after_row(cur_parsed, target_row) if cur_parsed.has_panel else target_row
        if cur_parsed.has_panel and (matched_cur is None or matched_cur.quantity != target_row.quantity):
            return True, ("none", "")
        return False, ("none", "")

    res, _ = run_bounded_poll(
        _step,
        timeout_s=2.5,
        poll_s=0.1,
        max_timeout_s=2.5,
        wait_label="inventory.activate_settle",
        clock_fn=client_monotonic,
        sleep_fn=client_sleep,
        emit_timeout_event=False,
    )
    return res if res is not None else ("none", "")


def _run_live_activate_click(
    state: ClientSessionState,
    guards: PageGuardChecker,
    frames: FrameNavigator,
    *,
    item: str,
    live_ctrl: WebElementLike,
    target_row: InventoryItemRow,
    before_parsed: BonusInventoryPanelState,
    before_html: str,
    preferred_pid: int | None,
) -> InventoryActivateResult:
    driver = state.driver
    snap_box: dict[str, str] = {"html": before_html, "alert": ""}
    begin_page_load("internalEconomy")
    nav_token = frames.mark_frame_navigation("F_Hauptframe")
    try:
        with page_nav_trigger_scope("internalEconomy", clock_fn=client_monotonic):
            scroll_and_click_once(driver, live_ctrl)
    except UnexpectedAlertPresentException:
        pass
    except SELENIUM_NAV_ERRORS as exc:
        _raise_blocked(
            f"Click on 'activate' for {target_row.title!r} failed: {type(exc).__name__}: {exc}",
            code="inventory_activate_click_failed",
            status_code=502,
            clicked=False,
            after_html=before_html,
            row=target_row,
            preferred_pid=preferred_pid,
        )

    try:
        confirm_handled, confirm_text = _wait_activate_settle(
            driver, frames, snap_box, nav_token=nav_token, target_row=target_row, preferred_pid=preferred_pid
        )
        try:
            frames.switch_frame("F_Hauptframe")
            after_html = frames.wait_frame_ready("F_Hauptframe", expected_action="internalEconomy", nav_token=nav_token)
        except AntiBotChallengeError:
            raise
        except SpaceInvasionAuthError:
            after_html = str(driver.page_source or "")
        if after_html:
            snap_box["html"] = after_html
        guards.check_page_guards(after_html)
        guards.check_portal_redirect(after_html, context_msg="Portal redirect after inventory_activate click.")
        cur_url = str(driver.current_url or "").lower()
        if "internalshop" in cur_url:
            _raise_blocked(
                f"Aborted: inventory_activate navigated unexpectedly to shop URL ({cur_url!r}).",
                code="inventory_unexpected_shop_navigation",
                status_code=502,
                clicked=True,
                after_html=after_html,
                row=target_row,
                preferred_pid=preferred_pid,
            )
        after_parsed = parse_bonus_inventory_panel(after_html)
        if after_parsed.has_panel and (after_parsed.is_collapsed or not after_parsed.tab_active):
            after_html = open_economy_bonus_inventory_tab_impl(state, guards, switch_frame_fn=frames.switch_frame)
            if after_html:
                snap_box["html"] = after_html
            after_parsed = parse_bonus_inventory_panel(after_html)
    except (InventoryActivateError, AntiBotChallengeError, SpaceInvasionAuthError, RateLimitError):
        raise
    except SELENIUM_NAV_ERRORS as exc:
        _raise_blocked(
            f"Failed verifying #setting-multi after activating {target_row.title!r}: {type(exc).__name__}: {exc}",
            code="inventory_activate_post_check_failed",
            status_code=502,
            clicked=True,
            after_html=snap_box["html"],
            row=target_row,
            preferred_pid=preferred_pid,
        )

    return build_activate_outcome(
        item=item,
        target_row=target_row,
        before_parsed=before_parsed,
        after_parsed=after_parsed,
        confirm_handled=confirm_handled,
        confirm_text=confirm_text,
        after_html=after_html,
        preferred_pid=preferred_pid,
    )


def activate_bonus_inventory_item_impl(
    state: ClientSessionState,
    guards: PageGuardChecker,
    frames: FrameNavigator,
    *,
    navigate_menu_fn: Callable[..., str],
    item: str,
    dry_run: bool = True,
) -> InventoryActivateResult:
    """Open ``internalEconomy`` -> ``Bonus Inventory``, match one safe item, and optionally click ``activate`` once."""
    clean_item = " ".join(str(item or "").split())
    if not clean_item:
        _raise_blocked(
            "Command parameter 'item' must identify one Bonus Inventory item.",
            code="missing_inventory_item",
            status_code=400,
        )

    nav_html = str(navigate_menu_fn("internalEconomy", priority="interactive") or "")
    guards.check_page_guards(nav_html)
    guards.check_portal_redirect(nav_html, context_msg="Portal redirect while opening internalEconomy.")
    before_html = open_economy_bonus_inventory_tab_impl(state, guards, switch_frame_fn=frames.switch_frame)
    preferred_pid = next((o.planet_id for o in parse_header_planet_options(before_html) if o.selected), None)
    before_parsed = parse_bonus_inventory_panel(before_html)
    selection = match_inventory_activate_target(before_parsed, clean_item)
    if selection.blocked_code is not None or selection.row is None:
        _raise_blocked(
            selection.blocked_reason or f"No Bonus Inventory item matched {clean_item!r}.",
            code=selection.blocked_code or "inventory_item_not_found",
            status_code=409,
            clicked=False,
            after_html=before_html,
            row=selection.row,
            preferred_pid=preferred_pid,
        )
    assert selection.row is not None
    target_row = selection.row
    live_ctrl = locate_live_activate_control(state.driver, target_row)

    if dry_run:
        return InventoryActivateResult(
            executed=False,
            dry_run=True,
            item=clean_item,
            matched_row=target_row,
            control_text=target_row.control_text,
            control_target=target_row.control_target,
            action_param=target_row.action_param,
            before_parsed=before_parsed,
            after_parsed=before_parsed,
            eco_before=before_parsed.eco_overview,
            eco_after=before_parsed.eco_overview,
            count_before=target_row.quantity,
            count_after=target_row.quantity,
            consumed_or_decremented=False,
            timer_started=False,
            confirm_handled="none",
            confirm_text="",
            preferred_planet_id=preferred_pid,
        )

    return _run_live_activate_click(
        state,
        guards,
        frames,
        item=clean_item,
        live_ctrl=live_ctrl,
        target_row=target_row,
        before_parsed=before_parsed,
        before_html=before_html,
        preferred_pid=preferred_pid,
    )


__all__ = [
    "InventoryActivateError",
    "InventoryActivateResult",
    "activate_bonus_inventory_item_impl",
]
