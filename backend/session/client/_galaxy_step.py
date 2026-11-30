"""In-place 2D Galaxy AJAX/arrow stepping collaborator (`GalaxyStepper`)."""

from __future__ import annotations

from collections.abc import Callable

from backend.core.bounded_poll import run_bounded_poll
from backend.core.coercion import coerce_int
from backend.core.page_purpose import note_galaxy_views
from backend.core.page_timing import begin_page_load, dom_ipc_scope, page_nav_trigger_scope
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client._galaxy_dom import GalaxyDomOps
from backend.session.client._galaxy_js import (
    POLL_BUSY_STATE_JS,
    PROBE_STEP_STATE_JS,
    TRIGGER_SI_NAV_JS,
)
from backend.session.client._page_timing_hooks import timed_client_sleep
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, client_monotonic, client_sleep
from backend.session.client._state import ClientSessionState
from backend.session.client.frames import FrameNavigator
from backend.session.client.guards import PageGuardChecker
from backend.session.limiter import RateLimitError


class GalaxyStepper:
    """Executes in-place 2D Galaxy probe, arrow clicks, and `window.si.navigate` steps."""

    def __init__(
        self,
        state: ClientSessionState,
        frames: FrameNavigator,
        guards: PageGuardChecker,
        dom: GalaxyDomOps,
    ) -> None:
        self._state = state
        self._frames = frames
        self._guards = guards
        self._dom = dom

    def probe_ajax_step_state(self) -> tuple[bool, int, int, int, int]:
        cur_g, cur_s, max_sys, max_gal = 0, 0, 400, 0
        try:
            self._frames.switch_frame("F_Hauptframe")
            probe = self._state.driver.execute_script(PROBE_STEP_STATE_JS)
            if probe == "captcha":
                self._guards.check_page_guards(self._state.driver.page_source or "")
            if not (isinstance(probe, dict) and probe.get("ok")):
                return False, cur_g, cur_s, max_sys, max_gal
            cur_g = coerce_int(probe.get("g"), 0)
            cur_s = coerce_int(probe.get("s"), 0)
            max_sys = max(1, min(1000, coerce_int(probe.get("maxS"), 400)))
            raw_max_g = coerce_int(probe.get("maxG"), 0)
            if 1 <= raw_max_g <= 50:
                max_gal = raw_max_g
            self._dom.record_universe_bounds(max_galaxies=max_gal if max_gal > 0 else None, max_system=max_sys)
            if probe.get("busy"):
                coords_box = [cur_g, cur_s]

                def _poll_busy() -> tuple[bool, None]:
                    try:
                        b_probe = self._state.driver.execute_script(POLL_BUSY_STATE_JS)
                    except SELENIUM_NAV_ERRORS:
                        return True, None
                    if isinstance(b_probe, dict) and not b_probe.get("busy"):
                        coords_box[0] = coerce_int(b_probe.get("g"), coords_box[0])
                        coords_box[1] = coerce_int(b_probe.get("s"), coords_box[1])
                        return True, None
                    return False, None

                run_bounded_poll(
                    _poll_busy,
                    timeout_s=min(1.5, max(0.2, self._state.timeout * 0.15)),
                    poll_s=0.06,
                    max_timeout_s=1.5,
                    wait_label="galaxy.probe_busy",
                    clock_fn=client_monotonic,
                    sleep_fn=client_sleep,
                    emit_timeout_event=True,
                )
                cur_g, cur_s = coords_box[0], coords_box[1]
            return True, cur_g, cur_s, max_sys, max_gal
        except (SpaceInvasionAuthError, RateLimitError):
            raise
        except SELENIUM_NAV_ERRORS:
            return False, cur_g, cur_s, max_sys, max_gal

    def step_via_system_arrows(
        self,
        *,
        eff_gal: int,
        cur_s: int,
        sys_arg: int,
        max_sys: int,
        max_gal: int,
        eff_arrow_max: int,
        pace: bool,
        priority: str,
        on_intermediate_page: Callable[[str, int, int], None] | None,
    ) -> tuple[bool, tuple[int, int] | None]:
        fwd_steps = (sys_arg - cur_s) % max_sys
        bwd_steps = (cur_s - sys_arg) % max_sys
        circ_dist = min(fwd_steps, bwd_steps)
        if not (1 <= circ_dist < eff_arrow_max):
            return False, None
        step_dir = 1 if fwd_steps <= bwd_steps else -1
        step_cur_s = cur_s
        for step_i in range(circ_dist):
            begin_page_load("galaxy_step")
            if step_i > 0:
                if pace:
                    self._state.pace(priority=priority)
                elif self._state.min_nav_delay[1] > 0.0:
                    timed_client_sleep(min(0.25, max(0.08, self._state.min_nav_delay[0] * 0.15)))
            exp_s = ((step_cur_s - 1 + step_dir) % max_sys) + 1
            with page_nav_trigger_scope("galaxy_step", clock_fn=client_monotonic):
                arrow_res = self._dom.click_system_arrow(step_dir)
            if arrow_res == "none":
                return False, None
            self._state.last_galaxy_step_clicks += 1
            note_galaxy_views(1)
            if not pace:
                self._state.page_limiter.record_view(1)
            step_ok, _ = self._dom.wait_galaxy_step_landed(
                expected_galaxy=eff_gal,
                expected_system=exp_s,
                before_coords=(eff_gal, step_cur_s),
                bail_if_idle_unchanged=True,
                max_galaxy=max_gal if max_gal > 0 else None,
            )
            if not step_ok:
                return False, None
            step_cur_s = exp_s
            if step_i < circ_dist - 1 and callable(on_intermediate_page):
                with dom_ipc_scope():
                    self._frames.switch_frame("F_Hauptframe")
                    self._dom.sync_galaxy_json_textarea()
                    inter_html = self._state.driver.page_source or ""
                    self._guards.check_page_guards(inter_html)
                on_intermediate_page(inter_html, eff_gal, exp_s)
        self._state.last_galaxy_nav_method = "arrow"
        return True, (eff_gal, sys_arg)

    def step_via_galaxy_arrow(
        self,
        *,
        cur_g: int,
        cur_s: int,
        eff_gal: int,
        sys_arg: int,
        max_gal: int,
        pace: bool = False,
    ) -> tuple[bool, tuple[int, int] | None]:
        begin_page_load("galaxy_step")
        gal_dir = 1 if eff_gal > cur_g else -1
        with page_nav_trigger_scope("galaxy_step", clock_fn=client_monotonic):
            gal_res = self._dom.click_galaxy_arrow(gal_dir)
        if gal_res == "none":
            return False, None
        prior_clicks = self._state.last_galaxy_step_clicks
        self._state.last_galaxy_step_clicks += 1
        note_galaxy_views(1)
        if not pace or prior_clicks > 0:
            self._state.page_limiter.record_view(1)
        gal_ok, gal_coords = self._dom.wait_galaxy_step_landed(
            expected_galaxy=eff_gal,
            expected_system=sys_arg,
            before_coords=(cur_g, cur_s),
            bail_if_idle_unchanged=True,
            max_galaxy=max_gal if max_gal > 0 else None,
        )
        if not gal_ok:
            return False, None
        self._state.last_galaxy_nav_method = "arrow"
        return True, gal_coords or (eff_gal, sys_arg)

    def step_via_si_navigate(
        self,
        *,
        cur_g: int,
        cur_s: int,
        eff_gal: int,
        sys_arg: int,
        max_gal: int,
        pace: bool = False,
    ) -> tuple[bool, tuple[int, int] | None]:
        begin_page_load("galaxy_step")
        with dom_ipc_scope():
            self._frames.switch_frame("F_Hauptframe")
        with page_nav_trigger_scope("galaxy_step", clock_fn=client_monotonic):
            self._state.driver.execute_script(TRIGGER_SI_NAV_JS, eff_gal, sys_arg)
        prior_clicks = self._state.last_galaxy_step_clicks
        self._state.last_galaxy_step_clicks += 1
        note_galaxy_views(1)
        if not pace or prior_clicks > 0:
            self._state.page_limiter.record_view(1)
        landed, landed_coords = self._dom.wait_galaxy_step_landed(
            expected_galaxy=eff_gal,
            expected_system=sys_arg,
            max_galaxy=max_gal if max_gal > 0 else None,
        )
        if landed:
            self._state.last_galaxy_nav_method = (
                "ajax_refresh" if (cur_g == eff_gal and cur_s == sys_arg) else "ajax_navigate"
            )
        return landed, landed_coords
