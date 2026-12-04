"""Client-layer Selenium IPC timing, NavigationTiming extraction, and timed frame-reload helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import cast

from backend.core.bounded_poll import WAIT_FRAME_MAX_TIMEOUT_SECONDS, SyncBudgetTimeoutError, run_bounded_poll
from backend.core.coercion import coerce_int
from backend.core.hostile_fast import is_p0_escape_fast_active
from backend.core.page_timing import (
    NavWaitState,
    begin_page_load,
    dom_ipc_scope,
    nav_wait_scope,
    page_nav_trigger_scope,
    page_timing_now,
    pause_nav_wait_for_dom_read,
)
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import _frame_wait_diag as _fwd
from backend.session.client._frames_p0_fast import (
    PLANETS_RELOAD_PROBE_JS,
    can_accept_interactive_early,
    check_frame_guards_paused,
    extract_probe_nav_timing,
    frame_html_usable_after_probe,
    frame_ready_for_wait,
    is_frame_switch_recovery_error,
    is_planets_interactive_html_usable,
    log_slow_frame_timing_if_needed,
    make_poll_sleep_tracker,
    mark_tracked_frame,
    raise_frame_wait_timeout,
    raise_if_frame_sync_budget_low,
    read_live_nav_timing,
    resolve_interactive_wait_action,
    resolve_wait_page_kind,
    resolve_wait_poll_interval,
    timed_client_sleep,
)
from backend.session.client._guards_diag import is_renderer_timeout, recover_renderer_timeout
from backend.session.client._protocols import (
    SELENIUM_NAV_ERRORS,
    WebDriverLike,
    client_monotonic,
    client_sleep,
    is_real_selenium_driver,
    safe_positive_timeout,
)
from backend.session.client._state import ClientSessionState
from backend.session.limiter import RateLimitError


def finalize_nav_wait(
    nav_st: NavWaitState,
    *,
    slept_box: list[float],
    nav_timing: Mapping[str, object] | None = None,
    page_kind: str | None = None,
    ajax_busy_elapsed_s: float | None = None,
) -> None:
    nav_st.poll_sleep_s, nav_st.succeeded = slept_box[0], True
    nav_st.nav_timing = nav_st.nav_timing if nav_timing is None else nav_timing
    nav_st.page_kind = nav_st.page_kind if page_kind is None else page_kind
    if ajax_busy_elapsed_s is not None:
        nav_st.ajax_busy_elapsed_s = ajax_busy_elapsed_s


def _run_tracked_poll(
    step_fn: Callable[[], tuple[bool, object]],
    budget_s: float,
    poll_s: float,
    label: str,
    sleep_fn: Callable[[float], None],
    *,
    max_t: float = WAIT_FRAME_MAX_TIMEOUT_SECONDS,
    clock_fn: Callable[[], float] | None = None,
    skip_sleep: list[bool] | None = None,
) -> tuple[object, bool]:
    return run_bounded_poll(
        step_fn,
        timeout_s=budget_s,
        poll_s=poll_s,
        max_timeout_s=max_t,
        wait_label=label,
        clock_fn=clock_fn or client_monotonic,
        sleep_fn=sleep_fn,
        sleep_step_fn=(lambda _v: not skip_sleep[0]) if skip_sleep is not None else None,
        emit_timeout_event=True,
    )


def _probe_planets_once(
    state: ClientSessionState, switch_frame_fn: Callable[[str], None]
) -> tuple[str | None, bool, Mapping[str, object] | None]:
    with state.driver_lock:
        switch_frame_fn("F_planets")
        if is_real_selenium_driver(state.driver):
            probe: object = None
            for attempt in range(2):
                try:
                    probe = state.driver.execute_script(PLANETS_RELOAD_PROBE_JS)
                except SELENIUM_NAV_ERRORS as exc:
                    if not is_frame_switch_recovery_error(exc):
                        raise
                    mark_tracked_frame(state, None)
                    return None, False, None
                if attempt == 0 and isinstance(probe, Mapping):
                    fid = probe.get("fid")
                    if isinstance(fid, str) and fid and fid != "F_planets":
                        mark_tracked_frame(state, None)
                        switch_frame_fn("F_planets")
                        continue
                break
            if isinstance(probe, Mapping) and "has_json" in probe:
                pending, ready, has_json = bool(probe.get("pending")), probe.get("ready"), bool(probe.get("has_json"))
                html_s = raw_h if isinstance(raw_h := probe.get("html"), str) else ""
                ok_ready = ready == "complete" or (
                    ready == "interactive" and is_planets_interactive_html_usable(has_json=has_json, html=html_s)
                )
                if not pending and ok_ready:
                    if not html_s:
                        with pause_nav_wait_for_dom_read():
                            html_s = state.driver.page_source or ""
                    return html_s, has_json, (extract_probe_nav_timing(probe) if has_json else None)
                return None, False, None
        if not state.driver.execute_script("return Boolean(window.__siReloadPending);") and (
            state.driver.execute_script("return document.readyState;") == "complete"
        ):
            with pause_nav_wait_for_dom_read():
                html_s = state.driver.page_source or ""
                has_json = bool(
                    state.driver.execute_script("return Boolean(document.getElementById('json-container'));")
                )
                return html_s, has_json, (read_live_nav_timing(state.driver) if has_json else None)
    return None, False, None


def run_timed_planets_reload(
    state: ClientSessionState,
    *,
    switch_frame_fn: Callable[[str], None],
    check_guards_fn: Callable[[str], None],
    check_portal_redirect_fn: Callable[..., None],
    frame_src: str,
    wrong_frame_page: bool,
    priority: str,
) -> str | None:
    """Reload `F_planets` and record `(a)` nav, `(b)` ready wait, `(c)` DOM/IPC, and `(d)` pacing."""
    begin_page_load("F_planets")
    state.pace(priority=priority)
    with state.driver_lock:
        with dom_ipc_scope():
            switch_frame_fn("F_planets")
        with page_nav_trigger_scope("F_planets", clock_fn=client_monotonic):
            loc_js = "location.replace(arguments[0]);" if wrong_frame_page else "location.reload();"
            state.driver.execute_script(
                f"window.__siReloadPending = 1; {loc_js}", *([frame_src] if wrong_frame_page else [])
            )
    wait_budget = safe_positive_timeout(state.timeout, 12.0, min_val=0.05, max_val=12.0)
    tracked_sleep, slept_box = make_poll_sleep_tracker(client_sleep)

    with nav_wait_scope("F_planets", clock_fn=client_monotonic) as nav_st:

        def _step() -> tuple[bool, str | None]:
            try:
                html_to_check, ready_with_json, nav_timing_val = _probe_planets_once(state, switch_frame_fn)
                if html_to_check is not None:
                    r_msg = "Browser redirected to BitMeUp portal/login while reading planets overview."
                    check_frame_guards_paused(html_to_check, check_guards_fn, check_portal_redirect_fn, r_msg)
                    if ready_with_json:
                        finalize_nav_wait(nav_st, slept_box=slept_box, nav_timing=nav_timing_val)
                        return True, html_to_check
                return False, None
            except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError, SyncBudgetTimeoutError):
                mark_tracked_frame(state, None)
                raise

        out, timed_out = _run_tracked_poll(_step, wait_budget, 0.05, "reload_planets_frame", tracked_sleep, max_t=12.0)
        if timed_out or not isinstance(out, str) or not out:
            mark_tracked_frame(state, None)
            return None
        return out


def run_timed_frame_wait(
    state: ClientSessionState,
    *,
    frame_id: str,
    expected_action: str | None,
    nav_token: str | None,
    max_wait_seconds: float | None,
    probe_with_nav_fn: Callable[[str], tuple[object, str, object, Mapping[str, object] | None]],
    frame_matches_fn: Callable[[str | None, str, str], bool],
    check_guards_fn: Callable[[str], None],
    check_portal_redirect_fn: Callable[..., None],
    recover_timeout_fn: Callable[[], None],
    try_landed_fn: Callable[..., str | None],
    clock_fn: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> str:
    """Wait until `frame_id` satisfies ready guards while recording `(a)`/`(b)`/`(c)` timings."""
    eff_clock, eff_sleep, t0_perf = clock_fn or client_monotonic, sleep_fn or client_sleep, page_timing_now()
    wait_budget = safe_positive_timeout(state.timeout, 20.0, min_val=0.05, max_val=WAIT_FRAME_MAX_TIMEOUT_SECONDS)
    if max_wait_seconds is not None:
        wait_budget = min(wait_budget, max(0.05, float(max_wait_seconds)))
    recovered_timeout, skip_sleep, wait_diag = [False], [False], _fwd.init_frame_wait_diag()
    tracked_sleep, slept_box = make_poll_sleep_tracker(eff_sleep)
    t0_clk = eff_clock()
    with nav_wait_scope(resolve_wait_page_kind(expected_action, "", frame_id), clock_fn=eff_clock) as nav_st:

        def _step() -> tuple[bool, str | None]:
            skip_sleep[0] = False
            try:
                ready, href, cur_token, nav_info = probe_with_nav_fn(frame_id)
                p0_fast = is_p0_escape_fast_active() and frame_id == "F_Hauptframe"
                eff_act = resolve_interactive_wait_action(expected_action, href, nav_st.page_kind)
                allow_ok = (frame_id == "F_Hauptframe") and can_accept_interactive_early(eff_act, href)
                is_ready = frame_ready_for_wait(
                    ready, recovered_timeout=recovered_timeout[0], p0_fast=p0_fast, allow_interactive=allow_ok
                )
                if _fwd.probe_frame_wait_ready(wait_diag, nav_token, cur_token, ready, href, allow_ok, is_ready):
                    with pause_nav_wait_for_dom_read():
                        html = state.driver.page_source or ""
                    r_msg = "Browser redirected to BitMeUp portal/login while waiting for game frame."
                    check_frame_guards_paused(html, check_guards_fn, check_portal_redirect_fn, r_msg)
                    ok_use = frame_html_usable_after_probe(
                        ready,
                        recovered_timeout=recovered_timeout[0],
                        p0_fast=p0_fast,
                        expected_action=eff_act,
                        href=href,
                        html=html,
                    )
                    if ok_use and frame_matches_fn(expected_action, href, html):
                        pk = resolve_wait_page_kind(eff_act, href, frame_id)
                        finalize_nav_wait(nav_st, slept_box=slept_box, nav_timing=nav_info, page_kind=pk)
                        dt = max(0.0, page_timing_now() - t0_perf, eff_clock() - t0_clk)
                        log_slow_frame_timing_if_needed(state.driver, pk, ready, allow_ok, nav_info, dt, slept_box[0])
                        return True, html
                    _fwd.note_frame_wait_html_rejected(wait_diag, ok_use, html)
            except (RateLimitError, SpaceInvasionAuthError, SyncBudgetTimeoutError):
                mark_tracked_frame(state, None)
                raise
            except SELENIUM_NAV_ERRORS as wait_exc:
                mark_tracked_frame(state, None)
                _fwd.note_frame_wait_nav_error(wait_diag, wait_exc)
                if not is_renderer_timeout(wait_exc):
                    raise
                raise_if_frame_sync_budget_low(frame_id, expected_action, wait_exc)
                if recovered_timeout[0]:
                    msg = f"Renderer timed out waiting for frame {frame_id} ({expected_action or 'ready'})."
                    raise SpaceInvasionAuthError(msg) from wait_exc
                recovered_timeout[0] = True
                wait_diag["recovered_timeout"] = True
                recover_timeout_fn()
                with pause_nav_wait_for_dom_read():
                    landed = try_landed_fn(frame_id, expected_action, nav_token=nav_token)
                if landed is not None:
                    pk_fb = resolve_wait_page_kind(expected_action, "", frame_id)
                    finalize_nav_wait(nav_st, slept_box=slept_box, page_kind=pk_fb)
                    return True, landed
                skip_sleep[0] = True
            return False, None

        poll_args = (_step, wait_budget, resolve_wait_poll_interval(), f"wait_frame_ready:{frame_id}", tracked_sleep)
        html_out, timed_out = _run_tracked_poll(*poll_args, clock_fn=eff_clock, skip_sleep=skip_sleep)
        if not timed_out and isinstance(html_out, str):
            return html_out
        raise_frame_wait_timeout(frame_id, expected_action, state=state, diag=wait_diag)


def run_timed_navi_reload(
    state: ClientSessionState,
    *,
    nav_token: str,
    switch_navi_fn: Callable[[WebDriverLike], bool],
    probe_navi_fn: Callable[[WebDriverLike], tuple[object, object]],
    check_guards_fn: Callable[[str], None],
    check_portal_redirect_fn: Callable[..., None],
) -> str:
    """Wait until `Navi` frame reload finishes while capturing `(a)`, `(b)`, and `(c)` timings."""
    driver = state.driver
    wait_budget = safe_positive_timeout(state.timeout, 20.0, min_val=0.05, max_val=WAIT_FRAME_MAX_TIMEOUT_SECONDS)
    recovered_timeout, skip_sleep = [False], [False]
    tracked_sleep, slept_box = make_poll_sleep_tracker(client_sleep)

    with nav_wait_scope("menu_refresh", clock_fn=client_monotonic) as nav_st:

        def _step() -> tuple[bool, str | None]:
            skip_sleep[0] = False
            try:
                with state.driver_lock:
                    if switch_navi_fn(driver):
                        ready, cur_token = probe_navi_fn(driver)
                        is_ready = ready == "complete" or (recovered_timeout[0] and ready == "interactive")
                        if is_ready and cur_token != nav_token:
                            with pause_nav_wait_for_dom_read():
                                after_html = str(driver.page_source or "")
                                nav_timing = read_live_nav_timing(driver)
                            r_msg = "Browser redirected to BitMeUp portal/login while reloading menu frame."
                            check_frame_guards_paused(after_html, check_guards_fn, check_portal_redirect_fn, r_msg)
                            finalize_nav_wait(nav_st, slept_box=slept_box, nav_timing=nav_timing)
                            return True, after_html
            except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError, SyncBudgetTimeoutError):
                mark_tracked_frame(state, None)
                raise
            except SELENIUM_NAV_ERRORS as exc:
                if is_renderer_timeout(exc):
                    if recovered_timeout[0]:
                        mark_tracked_frame(state, None)
                        raise SpaceInvasionAuthError("Renderer timed out while reloading menu frame 'Navi'.") from exc
                    recovered_timeout[0] = True
                    recover_renderer_timeout(state)
                    skip_sleep[0] = True
            return False, None

        out, timed_out = _run_tracked_poll(
            _step, wait_budget, 0.05, "navi_reload_ready", tracked_sleep, skip_sleep=skip_sleep
        )
        if not timed_out and isinstance(out, str):
            return out
        mark_tracked_frame(state, None)
        raise SpaceInvasionAuthError("Timed out waiting for menu frame 'Navi' reload.")


def run_timed_galaxy_step_wait(
    state: ClientSessionState,
    *,
    switch_frame_fn: Callable[[str], None],
    check_guards_fn: Callable[[str], None],
    wait_js: str,
    expected_galaxy: int,
    expected_system: int,
    before_coords: tuple[int, int] | None = None,
    bail_if_idle_unchanged: bool = False,
    max_galaxy: int | None = None,
) -> tuple[bool, tuple[int, int] | None]:
    """Poll `window.si` inside `F_Hauptframe` and record XHR/animation split into `(a)`/`(b)`."""
    started, t0_perf = client_monotonic(), page_timing_now()
    busy_seen, not_busy_perf = [False], [cast(float | None, None)]
    tracked_sleep, slept_box = make_poll_sleep_tracker(client_sleep)
    switch_frame_fn("F_Hauptframe")

    with nav_wait_scope("galaxy_step", clock_fn=client_monotonic) as nav_st:

        def _step_landed() -> tuple[bool, tuple[bool, tuple[int, int] | None]]:
            try:
                status = state.driver.execute_script(wait_js)
            except SELENIUM_NAV_ERRORS:
                try:
                    mark_tracked_frame(state, None)
                    switch_frame_fn("F_Hauptframe")
                    status = state.driver.execute_script(wait_js)
                except SELENIUM_NAV_ERRORS:
                    return True, (False, None)
            if not isinstance(status, dict):
                return False, (False, None)
            if status.get("throttled"):
                with pause_nav_wait_for_dom_read():
                    check_guards_fn(state.driver.page_source or "")
                msg = "SpaceInvasion 2D Galaxy AJAX per-minute page-view throttle hit."
                raise RateLimitError(msg, server_throttle=True)
            if status.get("missing"):
                return True, (False, None)
            busy, animating = bool(status.get("busy")), bool(status.get("animating"))
            res_g, res_s = coerce_int(status.get("resG"), 0), coerce_int(status.get("resS"), 0)
            cur_g, cur_s = coerce_int(status.get("g"), 0), coerce_int(status.get("s"), 0)
            if busy:
                busy_seen[0] = True
            elif not_busy_perf[0] is None and (busy_seen[0] or (res_g == expected_galaxy and res_s == expected_system)):
                not_busy_perf[0] = page_timing_now()
            in_wrap = max_galaxy is not None and 1 <= res_g <= max_galaxy < expected_galaxy
            if not busy and res_s == expected_system and (res_g == expected_galaxy or in_wrap):
                busy_s = max(0.0, float(not_busy_perf[0]) - t0_perf) if not_busy_perf[0] is not None else 0.0
                finalize_nav_wait(nav_st, slept_box=slept_box, ajax_busy_elapsed_s=busy_s)
                return True, (True, (res_g, res_s))
            if bail_if_idle_unchanged and not busy and not animating and (client_monotonic() - started) >= 0.90:
                same = before_coords is not None and (cur_g, cur_s) == before_coords == (res_g, res_s)
                if same or 0 < res_g != expected_galaxy:
                    return True, (False, None)
            return False, (False, None)

        wait_s = min(4.0, max(0.4, state.timeout * 0.35))
        out, timed_out = _run_tracked_poll(_step_landed, wait_s, 0.025, "galaxy.step_landed", tracked_sleep, max_t=4.0)
        return cast(tuple[bool, tuple[int, int] | None], out) if (not timed_out and out is not None) else (False, None)


__all__ = [
    "extract_probe_nav_timing",
    "make_poll_sleep_tracker",
    "read_live_nav_timing",
    "resolve_wait_page_kind",
    "run_timed_frame_wait",
    "run_timed_galaxy_step_wait",
    "run_timed_navi_reload",
    "run_timed_planets_reload",
    "timed_client_sleep",
]
