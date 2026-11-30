"""Inbox navigation, pure-WebDriver report reading, and batched deletion (`MessageInboxOps`)."""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
import logging
import re
import time

from selenium.webdriver.common.by import By

from backend.core.coercion import coerce_int
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._messages_delete import delete_messages_webdriver
from backend.session.client._messages_dom import (
    click_with_scroll_retry,
    close_stray_popup_windows,
    ensure_main_window_focused,
    first_visible_element,
    read_battle_hover,
    read_inpage_message_link,
    read_report_popup,
    resolve_main_window_handle,
)
from backend.session.client._messages_plan import (
    MessageExpandTask,
    merge_captured_bodies_into_list_html,
    plan_message_expansions,
)
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebElementLike
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.client.guards import PageGuardChecker
from backend.session.limiter import RateLimitError

_LOGGER = logging.getLogger(__name__)


class MessageInboxOps:
    """Manages SpaceInvasion `internalMessages` folder opening, pure-WebDriver reading, and deletion."""

    def __init__(
        self,
        state: ClientSessionState,
        frames: FrameNavigator,
        guards: PageGuardChecker | None = None,
    ) -> None:
        self._state = state
        self._frames = frames
        self._guards = guards if guards is not None else PageGuardChecker(state)

    def _open_messages_via_menu_click(self, clean_type: str) -> str:
        nav_token = self._frames.mark_frame_navigation("F_Hauptframe")
        self._frames.switch_frame("F_Navi")
        selectors: tuple[str, ...] = (
            (
                f'a[href*="action=internalMessages"][href*="type={clean_type}"]',
                'a[href*="action=internalMessages"]',
            )
            if (clean_type and clean_type.lower() != "all")
            else ('a[href*="action=internalMessages"]',)
        )
        ok, warn = click_with_scroll_retry(
            self._state.driver,
            lambda: first_visible_element(self._state.driver, *selectors),
            label=f"messages:menu:{clean_type or 'all'}",
        )
        if not ok:
            self._state.last_message_ui_warnings = (warn,)
            raise RuntimeError(warn)
        return self._frames.wait_frame_ready("F_Hauptframe", expected_action="internalMessages", nav_token=nav_token)

    def _select_message_subtype_if_needed(self, clean_type: str, html: str) -> str:
        if not clean_type or clean_type.lower() == "all":
            return html
        try:
            self._frames.switch_frame("F_Hauptframe")
            cur_loc = str(self._state.driver.execute_script("return String(location.href || '');") or "")
            if f"type={clean_type}" in cur_loc:
                return html
            sub_selectors = (
                f'[onclick*="action=internalMessages"][onclick*="type={clean_type}"]',
                f'a[href*="action=internalMessages"][href*="type={clean_type}"]',
            )
            if first_visible_element(self._state.driver, *sub_selectors) is None:
                return html
            sub_tok = self._frames.mark_frame_navigation("F_Hauptframe")
            ok, warn = click_with_scroll_retry(
                self._state.driver,
                lambda: first_visible_element(self._state.driver, *sub_selectors),
                label=f"messages:subtype:{clean_type}",
            )
            if not ok:
                self._state.last_message_ui_warnings = (warn,)
                return html
            return self._frames.wait_frame_ready("F_Hauptframe", expected_action="internalMessages", nav_token=sub_tok)
        except (RateLimitError, SpaceInvasionAuthError):
            raise
        except SELENIUM_NAV_ERRORS as exc:
            _LOGGER.debug("Message subtype click skipped: %s", exc)
            return html

    def _find_pager_offset_anchor(self, clean_type: str, target_s: int) -> WebElementLike | None:
        has_t = bool(clean_type and clean_type.lower() != "all")
        t_flt = f'[href*="type={clean_type}"]' if has_t else ""
        base_sels = (
            f'.msg-top__pager a[href*="start={target_s}"]',
            f'.msg-bot__pager a[href*="start={target_s}"]',
            f'a[href*="action=internalMessages"][href*="start={target_s}"]',
        )
        sels = ([f"{s}{t_flt}" for s in base_sels] if has_t else []) + [*base_sels, f'[onclick*="start={target_s}"]']
        start_re = re.compile(rf"(?:[?&]|['\"])start={target_s}(?:&|$|['\"])")
        type_re = re.compile(rf"(?:[?&]|['\"])type={re.escape(clean_type.lower())}(?:&|$|['\"])") if has_t else None
        for css in sels:
            try:
                els = self._state.driver.find_elements(By.CSS_SELECTOR, css)
            except SELENIUM_NAV_ERRORS:
                continue
            for el in els:
                try:
                    if not el.is_displayed():
                        continue
                    attr = f"{el.get_attribute('href') or ''} {el.get_attribute('onclick') or ''}"
                    low = attr.lower()
                    if start_re.search(attr) and (type_re is None or "type=" not in low or type_re.search(low)):
                        return el
                except SELENIUM_NAV_ERRORS:
                    continue
        return None

    def _is_on_message_folder_frame(self, clean_type: str) -> bool:
        self._frames.switch_frame("F_Hauptframe")
        cur_loc = str(self._state.driver.execute_script("return String(location.href || '');") or "").lower()
        if "action=internalmessages" not in cur_loc:
            return False
        if clean_type and clean_type.lower() != "all":
            return bool(re.search(rf"(?:^|[?&])type={re.escape(clean_type.lower())}(?:&|$)", cur_loc))
        return "type=" not in cur_loc

    def _click_pager_offset_anchor(
        self,
        *,
        clean_type: str,
        target_s: int,
        require_current_folder: bool,
    ) -> str | None:
        try:
            with self._state.driver_lock:
                if require_current_folder:
                    if not self._is_on_message_folder_frame(clean_type):
                        return None
                else:
                    self._frames.switch_frame("F_Hauptframe")
                if self._find_pager_offset_anchor(clean_type, target_s) is None:
                    return None
            tok = self._frames.mark_frame_navigation("F_Hauptframe")
            ok, warn = click_with_scroll_retry(
                self._state.driver,
                lambda: self._find_pager_offset_anchor(clean_type, target_s),
                label=f"messages:pager:{target_s}",
            )
            if not ok:
                if not require_current_folder:
                    self._state.last_message_ui_warnings = (warn,)
                return None
            return self._frames.wait_frame_ready("F_Hauptframe", expected_action="internalMessages", nav_token=tok)
        except (RateLimitError, SpaceInvasionAuthError, AntiBotChallengeError):
            raise
        except SELENIUM_NAV_ERRORS as exc:
            _LOGGER.debug("Message pager click skipped: %s", exc)
            return None

    def _click_pager_offset_if_needed(self, clean_type: str, start: int | None, html: str) -> str:
        if start is None or int(start) <= 0:
            return html
        clicked = self._click_pager_offset_anchor(
            clean_type=clean_type, target_s=int(start), require_current_folder=False
        )
        return clicked if isinstance(clicked, str) and clicked.strip() else html

    def select_messages_page_size(self, page_size: int = 100, *, priority: str = "interactive") -> str | None:
        """Select `page_size` (e.g. 100) in the unnamed inbox page-size `<select>` if present and different."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import Select

        target_str = str(max(10, int(page_size)))
        skip_names = {"todo", "todo_top", "filter_battle_own", "planet"}
        std_opts = {"10", "25", "50", "75", "100"}
        with self._state.driver_lock:
            self._frames.switch_frame("F_Hauptframe")
            target_sel = None
            for cand in self._state.driver.find_elements(By.CSS_SELECTOR, "select"):
                try:
                    nm = str(cand.get_attribute("name") or "").strip().lower()
                    if nm in skip_names or not cand.is_displayed():
                        continue
                    sel_obj = Select(cand)  # type: ignore[arg-type]
                    vals = [str(o.get_attribute("value") or o.text or "").strip() for o in sel_obj.options]
                    if target_str in vals and (std_opts & set(vals)):
                        if any(
                            o.is_selected() and str(o.get_attribute("value") or o.text or "").strip() == target_str
                            for o in sel_obj.options
                        ):
                            return None
                        target_sel = cand
                        break
                except SELENIUM_NAV_ERRORS:
                    continue
            if target_sel is None:
                return None
        self._state.pace(priority=priority)
        nav_tok = self._frames.mark_frame_navigation("F_Hauptframe")
        with self._state.driver_lock:
            self._frames.switch_frame("F_Hauptframe")
            Select(target_sel).select_by_value(target_str)  # type: ignore[arg-type]
        return self._frames.wait_frame_ready("F_Hauptframe", expected_action="internalMessages", nav_token=nav_tok)

    def _finalize_opened_messages(self, html: str, *, page_size: int | None, priority: str) -> str:
        out = html
        if page_size is not None and int(page_size) >= 10:
            resized = self.select_messages_page_size(int(page_size), priority=priority)
            if isinstance(resized, str) and resized.strip():
                out = resized
        resolve_main_window_handle(self._state)
        return out

    def open_messages(
        self,
        msg_type: str = "spio",
        *,
        priority: str = "interactive",
        start: int | None = None,
        page_size: int | None = None,
    ) -> str:
        """Open `internalMessages` (e.g. `type=spio`, optional `&start=<offset>` / page size) in `F_Hauptframe`."""
        self._state.last_message_ui_warnings = ()
        raw_type = str(msg_type) if msg_type is not None else "spio"
        clean_type = re.sub(r"[^a-zA-Z0-9_-]", "", raw_type.strip())
        clean_start = max(0, int(start)) if start is not None else None
        self._state.pace(priority=priority)
        with self._state.driver_lock:
            ensure_main_window_focused(self._state)
        if clean_start is not None and clean_start > 0:
            clicked_html = self._click_pager_offset_anchor(
                clean_type=clean_type, target_s=clean_start, require_current_folder=True
            )
            if isinstance(clicked_html, str) and clicked_html.strip():
                return self._finalize_opened_messages(clicked_html, page_size=page_size, priority=priority)
        sid_query = self._frames.resolve_sid_query()
        if sid_query:
            parts = ["action=internalMessages"]
            if clean_type and clean_type.lower() != "all":
                parts.append(f"type={clean_type}")
            if clean_start is not None:
                parts.append(f"start={clean_start}")
            parts.append(sid_query)
            html = self._frames.open_frame_url_with_retry(
                self._frames.build_internal_url("&".join(parts)),
                expected_action="internalMessages",
            )
            return self._finalize_opened_messages(html, page_size=page_size, priority=priority)
        html = self._open_messages_via_menu_click(clean_type)
        out = self._select_message_subtype_if_needed(clean_type, html)
        if page_size is not None and int(page_size) >= 10:
            resized = self.select_messages_page_size(int(page_size), priority=priority)
            if isinstance(resized, str) and resized.strip():
                out = resized
        out = self._click_pager_offset_if_needed(clean_type, clean_start, out)
        resolve_main_window_handle(self._state)
        return out

    def _compute_expand_read_cap(self, max_fetches: int) -> int:
        raw = coerce_int(max_fetches, 4)
        if raw <= 0:
            return 0
        cap = max(1, min(25, raw))
        try:
            avail = max(1, self._state.page_limiter.available_budget("normal") - 2)
            return max(1, min(cap, avail))
        except SELENIUM_NAV_ERRORS:
            return cap

    def _execute_expand_task(self, task: MessageExpandTask, *, priority: str) -> tuple[str, str]:
        if task.kind in ("spio_popup", "battle_popup"):
            return read_report_popup(self._state, self._frames, self._guards, task=task, priority=priority)
        if task.kind == "battle_hover":
            return read_battle_hover(self._state, self._frames, self._guards, task=task, priority=priority)
        if task.kind == "read_link":
            return read_inpage_message_link(self._state, self._frames, task=task, priority=priority)
        return "", ""

    def expand_collapsed_messages_on_page(
        self,
        *,
        max_fetches: int = 4,
        folder_type: str = "",
        known_server_msg_ids: Collection[str] = (),
        priority: str = "normal",
        deadline_mono: float | None = None,
        clock_fn: Callable[[], float] | None = None,
    ) -> str | None:
        """Read unpersisted collapsed messages via ordinary WebDriver clicks/hovers (zero injected fetch)."""
        now_fn = time.monotonic if clock_fn is None else clock_fn
        self._state.last_message_ui_warnings = ()
        self._state.last_expand_fetch_count = 0
        self._state.last_expand_attempted_server_msg_ids = ()
        self._state.last_expand_failed_server_msg_ids = ()
        cap_reads = self._compute_expand_read_cap(max_fetches)
        if cap_reads <= 0 or (deadline_mono is not None and now_fn() >= deadline_mono):
            return None
        warnings: list[str] = []
        with self._state.driver_lock:
            try:
                main_handle = resolve_main_window_handle(self._state)
                stray_closed = close_stray_popup_windows(self._state, self._frames, main_handle=main_handle)
                if stray_closed > 0:
                    msg = f"messages: closed {stray_closed} stray popup window(s) before read"
                    warnings.append(msg)
                    _LOGGER.warning("%s", msg)
                self._frames.switch_frame("F_Hauptframe")
                list_html = str(self._state.driver.page_source or "")
            except SELENIUM_NAV_ERRORS:
                if warnings:
                    self._state.last_message_ui_warnings = tuple(warnings)
                return None

        tasks = plan_message_expansions(
            list_html,
            folder_type=folder_type,
            known_server_msg_ids=known_server_msg_ids,
            max_reads=cap_reads,
        )
        if not tasks:
            if warnings:
                self._state.last_message_ui_warnings = tuple(warnings)
            return None

        captured: dict[str, str] = {}
        attempted_ids: list[str] = []
        failed_ids: list[str] = []
        fetches_done = 0
        for task in tasks:
            if deadline_mono is not None and now_fn() >= deadline_mono:
                break
            fetches_done += 1
            self._state.last_expand_fetch_count = fetches_done
            sid_key = (task.server_msg_id or task.target_id or "").strip()
            if sid_key:
                attempted_ids.append(sid_key)
            try:
                payload, warn = self._execute_expand_task(task, priority=priority)
            except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
                raise
            except SELENIUM_NAV_ERRORS as exc:
                payload, warn = "", f"messages:{task.kind}:{task.server_msg_id}: {type(exc).__name__}"
            if payload:
                if task.server_msg_id:
                    captured[task.server_msg_id] = payload
                if task.target_id and task.target_id not in captured:
                    captured[task.target_id] = payload
            else:
                if sid_key:
                    failed_ids.append(sid_key)
                if warn:
                    warnings.append(warn)
                    _LOGGER.warning("Message UI control skipped for next read: %s", warn)

        self._state.last_expand_attempted_server_msg_ids = tuple(attempted_ids)
        self._state.last_expand_failed_server_msg_ids = tuple(failed_ids)
        if warnings:
            self._state.last_message_ui_warnings = tuple(warnings)
        if not captured:
            return None
        return merge_captured_bodies_into_list_html(list_html, captured)

    def delete_messages_on_current_page(
        self,
        server_msg_ids: Sequence[str] = (),
        *,
        all_on_page_persisted: bool = False,
        max_checkbox_clicks: int = 20,
        deadline_mono: float | None = None,
        clock_fn: Callable[[], float] | None = None,
        priority: str = "normal",
    ) -> tuple[bool, str]:
        """Delete persisted messages via ordinary WebDriver checkbox/dropdown/submit interaction."""
        deleted, post_html, warnings = delete_messages_webdriver(
            self._state,
            self._frames,
            server_msg_ids=server_msg_ids,
            all_on_page_persisted=all_on_page_persisted,
            max_checkbox_clicks=max_checkbox_clicks,
            deadline_mono=deadline_mono,
            clock_fn=clock_fn,
            priority=priority,
        )
        if warnings:
            self._state.last_message_ui_warnings = (*self._state.last_message_ui_warnings, *warnings)
            _LOGGER.warning("Message delete UI control skipped for next read: %s", "; ".join(warnings))
        return (deleted, post_html)
