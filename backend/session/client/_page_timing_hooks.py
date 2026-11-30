"""Client-layer Selenium IPC timing, NavigationTiming extraction, and timed frame-reload helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import cast

from backend.core.bounded_poll import WAIT_FRAME_MAX_TIMEOUT_SECONDS, SyncBudgetTimeoutError, run_bounded_poll
from backend.core.coercion import coerce_int
from backend.core.hostile_fast import is_p0_escape_fast_active
from backend.core.page_timing import (
    begin_page_load,
    dom_ipc_scope,
    nav_wait_scope,
    page_nav_trigger_scope,
    page_timing_now,
    pause_nav_wait_for_dom_read,
)
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._frames_p0_fast import (
    extract_probe_nav_timing,
    frame_html_usable_after_probe,
    frame_ready_for_wait,
    make_poll_sleep_tracker,
    raise_frame_wait_timeout,
    raise_if_frame_sync_budget_low,
    read_live_nav_timing,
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
    safe_positive_timeout,
)
from backend.session.client._state import ClientSessionState
from backend.session.limiter import RateLimitError


def _finalize_nav_wait(
    nav_st: object,
    *,
    slept_box: list[float],
    nav_timing: Mapping[str, object] | None = None,
    page_kind: str | None = None,
    ajax_busy_elapsed_s: float | None = None,
) -> None:
    nav_st.poll_sleep_s = slept_box[0]  # type: ignore[attr-defined]
    if nav_timing is not None:
        nav_st.nav_timing = nav_timing  # type: ignore[attr-defined]
    if page_kind is not None:
        nav_st.page_kind = page_kind  # type: ignore[attr-defined]
    if ajax_busy_elapsed_s is not None:
        nav_st.ajax_busy_elapsed_s = ajax_busy_elapsed_s  # type: ignore[attr-defined]
    nav_st.succeeded = True  # type: ignore[attr-defined]


def _run_tracked_poll(
    step_fn: Callable[[], tuple[bool, object]],
    *,
    timeout_s: float,
    poll_s: float,
    max_timeout_s: float,
    wait_label: str,
    sleep_fn: Callable[[float], None],
    clock_fn: Callable[[], float] | None = None,
    skip_sleep: list[bool] | None = None,
) -> tuple[object, bool]:
    return run_bounded_poll(
        step_fn,
        timeout_s=timeout_s,
        poll_s=poll_s,
        max_timeout_s=max_timeout_s,
        wait_label=wait_label,
        clock_fn=clock_fn or client_monotonic,
        sleep_fn=sleep_fn,
        sleep_step_fn=(lambda _v: not skip_sleep[0]) if skip_sleep is not None else None,
        emit_timeout_event=True,
    )


def run_timed_planets_reload(
    state: ClientSessionState,
    *,
    switch_frame_fn: Callable[[str], None],
    check_guards_fn: Callable[[str], None],
    check_portal_redirect_fn: Callable[..., None],
    frame_src: str,
    wrong_frame_page: bool,
    priority: str,
) -> None:
    """Reload `F_planets` and record `(a)` nav, `(b)` ready wait, `(c)` DOM/IPC, and `(d)` pacing."""
    begin_page_load("F_planets")
    state.pace(priority=priority)
    with state.driver_lock:
        with dom_ipc_scope():
            switch_frame_fn("F_planets")
        with page_nav_trigger_scope("F_planets", clock_fn=client_monotonic):
            if wrong_frame_page:
                state.driver.execute_script(
                    "window.__siReloadPending = 1; location.replace(arguments[0]);",
                    frame_src,
                )
            else:
                state.driver.execute_script("window.__siReloadPending = 1; location.reload();")
    wait_budget = safe_positive_timeout(state.timeout, 12.0, min_val=0.05, max_val=12.0)
    tracked_sleep, slept_box = make_poll_sleep_tracker(client_sleep)

    with nav_wait_scope("F_planets", clock_fn=client_monotonic) as nav_st:

        def _step() -> tuple[bool, bool]:
            html_to_check: str | None = None
            ready_with_json = False
            nav_timing_val: Mapping[str, object] | None = None
            with state.driver_lock:
                switch_frame_fn("F_planets")
                pending = state.driver.execute_script("return Boolean(window.__siReloadPending);")
                ready = state.driver.execute_script("return document.readyState;")
                if not pending and ready == "complete":
                    with pause_nav_wait_for_dom_read():
                        html_to_check = state.driver.page_source or ""
                        ready_with_json = bool(
                            state.driver.execute_script("return Boolean(document.getElementById('json-container'));")
                        )
                        if ready_with_json:
                            nav_timing_val = read_live_nav_timing(state.driver)
            if html_to_check is not None:
                with pause_nav_wait_for_dom_read():
                    check_guards_fn(html_to_check)
                    check_portal_redirect_fn(
                        html_to_check,
                        context_msg="Browser redirected to BitMeUp portal/login while reading planets overview.",
                    )
                if ready_with_json:
                    _finalize_nav_wait(nav_st, slept_box=slept_box, nav_timing=nav_timing_val)
                    return True, True
            return False, False

        _run_tracked_poll(
            _step,
            timeout_s=wait_budget,
            poll_s=0.2,
            max_timeout_s=12.0,
            wait_label="reload_planets_frame",
            sleep_fn=tracked_sleep,
        )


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
    eff_clock = clock_fn or client_monotonic
    eff_sleep = sleep_fn or client_sleep
    wait_budget = safe_positive_timeout(state.timeout, 20.0, min_val=0.05, max_val=WAIT_FRAME_MAX_TIMEOUT_SECONDS)
    if max_wait_seconds is not None:
        wait_budget = min(wait_budget, max(0.05, float(max_wait_seconds)))
    recovered_timeout, skip_sleep = [False], [False]
    tracked_sleep, slept_box = make_poll_sleep_tracker(eff_sleep)
    init_kind = resolve_wait_page_kind(expected_action, "", frame_id)

    with nav_wait_scope(init_kind, clock_fn=eff_clock) as nav_st:

        def _step() -> tuple[bool, str | None]:
            skip_sleep[0] = False
            try:
                ready, href, cur_token, nav_info = probe_with_nav_fn(frame_id)
                p0_fast = is_p0_escape_fast_active() and frame_id == "F_Hauptframe"
                is_ready = frame_ready_for_wait(ready, recovered_timeout=recovered_timeout[0], p0_fast=p0_fast)
                if is_ready and (nav_token is None or cur_token != nav_token):
                    with pause_nav_wait_for_dom_read():
                        html = state.driver.page_source or ""
                        check_guards_fn(html)
                        check_portal_redirect_fn(
                            html, context_msg="Browser redirected to BitMeUp portal/login while waiting for game frame."
                        )
                    if frame_html_usable_after_probe(
                        ready,
                        recovered_timeout=recovered_timeout[0],
                        p0_fast=p0_fast,
                        expected_action=expected_action,
                        href=href,
                        html=html,
                    ) and frame_matches_fn(expected_action, href, html):
                        pk = resolve_wait_page_kind(expected_action, href, frame_id)
                        _finalize_nav_wait(nav_st, slept_box=slept_box, nav_timing=nav_info, page_kind=pk)
                        return True, html
            except (RateLimitError, SpaceInvasionAuthError, SyncBudgetTimeoutError):
                raise
            except SELENIUM_NAV_ERRORS as wait_exc:
                if not is_renderer_timeout(wait_exc):
                    raise
                raise_if_frame_sync_budget_low(frame_id, expected_action, wait_exc)
                if recovered_timeout[0]:
                    raise SpaceInvasionAuthError(
                        f"Renderer timed out waiting for frame {frame_id} ({expected_action or 'ready'})."
                    ) from wait_exc
                recovered_timeout[0] = True
                recover_timeout_fn()
                with pause_nav_wait_for_dom_read():
                    landed = try_landed_fn(frame_id, expected_action, nav_token=nav_token)
                if landed is not None:
                    _finalize_nav_wait(
                        nav_st,
                        slept_box=slept_box,
                        page_kind=resolve_wait_page_kind(expected_action, "", frame_id),
                    )
                    return True, landed
                skip_sleep[0] = True
            return False, None

        html_out, timed_out = _run_tracked_poll(
            _step,
            timeout_s=wait_budget,
            poll_s=resolve_wait_poll_interval(),
            max_timeout_s=WAIT_FRAME_MAX_TIMEOUT_SECONDS,
            wait_label=f"wait_frame_ready:{frame_id}",
            sleep_fn=tracked_sleep,
            clock_fn=eff_clock,
            skip_sleep=skip_sleep,
        )
        if not timed_out and isinstance(html_out, str):
            return html_out
        raise_frame_wait_timeout(frame_id, expected_action)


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
                                check_guards_fn(after_html)
                                check_portal_redirect_fn(
                                    after_html,
                                    context_msg="Browser redirected to BitMeUp portal/login while reloading menu frame.",
                                )
                                nav_timing = read_live_nav_timing(driver)
                            _finalize_nav_wait(nav_st, slept_box=slept_box, nav_timing=nav_timing)
                            return True, after_html
            except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
                raise
            except SELENIUM_NAV_ERRORS as exc:
                if is_renderer_timeout(exc):
                    if recovered_timeout[0]:
                        raise SpaceInvasionAuthError("Renderer timed out while reloading menu frame 'Navi'.") from exc
                    recovered_timeout[0] = True
                    recover_renderer_timeout(state)
                    skip_sleep[0] = True
            return False, None

        html_out, timed_out = _run_tracked_poll(
            _step,
            timeout_s=wait_budget,
            poll_s=0.2,
            max_timeout_s=WAIT_FRAME_MAX_TIMEOUT_SECONDS,
            wait_label="navi_reload_ready",
            sleep_fn=tracked_sleep,
            skip_sleep=skip_sleep,
        )
        if not timed_out and isinstance(html_out, str):
            return html_out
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
    started = client_monotonic()
    t0_perf = page_timing_now()
    busy_seen: list[bool] = [False]
    not_busy_perf: list[float | None] = [None]
    tracked_sleep, slept_box = make_poll_sleep_tracker(client_sleep)
    switch_frame_fn("F_Hauptframe")

    with nav_wait_scope("galaxy_step", clock_fn=client_monotonic) as nav_st:

        def _step_landed() -> tuple[bool, tuple[bool, tuple[int, int] | None]]:
            try:
                status = state.driver.execute_script(wait_js)
            except SELENIUM_NAV_ERRORS:
                try:
                    switch_frame_fn("F_Hauptframe")
                    status = state.driver.execute_script(wait_js)
                except SELENIUM_NAV_ERRORS:
                    return True, (False, None)
            if not isinstance(status, dict):
                return False, (False, None)
            if status.get("throttled"):
                with pause_nav_wait_for_dom_read():
                    check_guards_fn(state.driver.page_source or "")
                raise RateLimitError(
                    "SpaceInvasion 2D Galaxy AJAX per-minute page-view throttle hit.", server_throttle=True
                )
            if status.get("missing"):
                return True, (False, None)
            busy, animating = bool(status.get("busy")), bool(status.get("animating"))
            res_g, res_s = coerce_int(status.get("resG"), 0), coerce_int(status.get("resS"), 0)
            cur_g, cur_s = coerce_int(status.get("g"), 0), coerce_int(status.get("s"), 0)
            if busy:
                busy_seen[0] = True
            elif not_busy_perf[0] is None and (busy_seen[0] or (res_g == expected_galaxy and res_s == expected_system)):
                not_busy_perf[0] = page_timing_now()
            matched = not busy and res_g == expected_galaxy and res_s == expected_system
            wrapped = (
                not busy
                and max_galaxy is not None
                and max_galaxy >= 1
                and expected_galaxy > max_galaxy
                and 1 <= res_g <= max_galaxy
                and res_s == expected_system
            )
            if matched or wrapped:
                busy_s = max(0.0, float(not_busy_perf[0]) - t0_perf) if not_busy_perf[0] is not None else 0.0
                _finalize_nav_wait(nav_st, slept_box=slept_box, ajax_busy_elapsed_s=busy_s)
                return True, (True, (expected_galaxy, expected_system) if matched else (res_g, res_s))
            if bail_if_idle_unchanged and not busy and not animating and (client_monotonic() - started) >= 0.90:
                if before_coords is not None and (cur_g, cur_s) == before_coords and (res_g, res_s) == before_coords:
                    return True, (False, None)
                if res_g > 0 and res_g != expected_galaxy:
                    return True, (False, None)
            return False, (False, None)

        out, timed_out = _run_tracked_poll(
            _step_landed,
            timeout_s=min(4.0, max(0.4, state.timeout * 0.35)),
            poll_s=0.025,
            max_timeout_s=4.0,
            wait_label="galaxy.step_landed",
            sleep_fn=tracked_sleep,
        )
        typed_out = cast(tuple[bool, tuple[int, int] | None] | None, out)
        return typed_out if (not timed_out and typed_out is not None) else (False, None)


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
