"""Unit tests for `alien_wave_setup` and `alien_explore` session executors."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from backend.core.model import PlannedAction
from backend.parsing.models import EnergyBalance, GameState, PlanetState, Resources
from backend.session.client import GameBrowserClient
from backend.session.executor import (
    ActionExecutor,
    execute_alien_explore_impl,
    execute_alien_wave_setup_impl,
    format_alien_ships_spec,
)
from backend.session.executor._protocols import ExecutorContext
from backend.session.limiter import PageViewLimiter
from tests.e2e.harness import FakeAlert, FakeDriver, FakeSpaceInvasionServer


class _StubAlienDriver(FakeDriver):
    """Extends `FakeDriver` with controllable `app.*` and dynamic link click hooks for tests."""

    def __init__(self, server: FakeSpaceInvasionServer, *, app_behavior: str = "normal") -> None:
        super().__init__(server)
        self.app_behavior = app_behavior
        self.setup_calls = 0
        self.send_calls = 0
        self.custom_click_hooks: dict[str, Callable[[Any, _StubAlienDriver], None]] = {}

    def execute_script(self, script: str, *args: Any) -> Any:
        text = " ".join(script.split())
        frame = self._frames[self._current_frame] if self._current_frame else None

        if "app.setShip(" in text and frame is not None:
            if self.app_behavior == "readback_mismatch":
                # Simulate silent game clamping / mismatch on ship-1.
                inp = frame.soup.find(id="ship-1")
                if inp is not None:
                    inp["value"] = "1"
                return None
            return super().execute_script(script, *args)

        if "app.setup()" in text and frame is not None:
            self.setup_calls += 1
            if self.app_behavior == "confirm_hidden":
                return None
            super().execute_script(script, *args)
            if self.app_behavior == "confirm_mismatch":
                miss = frame.soup.find(id="miss-dmg")
                if miss is not None:
                    miss.string = "999999"
            return None

        if "app.send()" in text and frame is not None:
            self.send_calls += 1
            if self.app_behavior == "still_unassembled":
                # Keep pre-setup HTML when form posts without failing readiness.
                self._navigate_frame("F_Hauptframe", "indexInternal.es?action=internalAlien")
                return None
            return super().execute_script(script, *args)

        return super().execute_script(script, *args)

    def _wrap_elements(self, els: list[Any]) -> list[Any]:
        for el in els:
            orig_click = el.click
            orig_find_elements = el.find_elements

            def _wrapped_click(bound_el: Any = el, prev: Callable[[], None] = orig_click) -> None:
                tag_id = str(bound_el._tag.get("id") or "")
                hook = self.custom_click_hooks.get(tag_id)
                if hook is not None:
                    hook(bound_el, self)
                    return
                prev()

            def _wrapped_find(
                by: str,
                value: str,
                orig: Callable[[str, str], list[Any]] = orig_find_elements,
            ) -> list[Any]:
                return self._wrap_elements(list(orig(by, value)))

            el.click = _wrapped_click
            el.find_elements = _wrapped_find
        return els

    def find_elements(self, by: str, value: str) -> list[Any]:
        return self._wrap_elements(super().find_elements(by, value))


def _sample_state() -> GameState:
    return GameState(
        timestamp=100.0,
        universe_id=1,
        user_id=1,
        nickname="tester",
        planets=(
            PlanetState(
                planet_id=101,
                name="Home",
                coords="02:380:12",
                planet_type="normal",
                temperature=15,
                fields_used=50,
                fields_max=250,
                resources=Resources(1000, 1000, 1000, 1000),
                storage=Resources(100_000, 100_000, 100_000, 100_000),
                energy=EnergyBalance(produced=500, used=200),
            ),
        ),
        active_planet_id=101,
    )


def _setup_action(ships: dict[int, int]) -> PlannedAction:
    return PlannedAction(
        priority="P1",
        kind="ALIEN_WAVE_SETUP",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=None,
        target_name=format_alien_ships_spec(ships),
        reason="Test alien_wave_setup",
        executable_now=True,
    )


def _make_client_and_ctx(
    server: FakeSpaceInvasionServer,
    *,
    app_behavior: str = "normal",
) -> tuple[_StubAlienDriver, GameBrowserClient, ExecutorContext]:
    driver = _StubAlienDriver(server, app_behavior=app_behavior)
    limiter = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=10_000)
    client = GameBrowserClient(driver, page_limiter=limiter)
    ctx = ExecutorContext(page_limiter=limiter, action_delay_range=(0.0, 0.0))
    return (driver, client, ctx)


def test_alien_wave_setup_validation_and_dry_run() -> None:
    server = FakeSpaceInvasionServer()
    driver, client, ctx = _make_client_and_ctx(server)
    state = _sample_state()

    # Valid dry run checks parsed, counts, power, catalog cargo room, unused power.
    res_ok = execute_alien_wave_setup_impl(
        ctx, client, state, _setup_action({1: 10, 4: 5}), {1: 10, 4: 5}, dry_run=True
    )
    assert res_ok.executed is False
    assert res_ok.dry_run is True
    assert res_ok.validated is True
    assert res_ok.details is not None
    assert res_ok.details["planned_counts"] == {"1": 10, "4": 5}
    assert res_ok.details["total_power"] == 10 * 2 + 5 * 50  # 270
    assert res_ok.details["total_cargo_room"] == 10 * 6000 + 5 * 60  # 60300
    assert res_ok.details["unused_power"] == 10168.0 - 270
    assert res_ok.details["parsed"]["mypower"] == 10168.0
    assert server.alien_fleet_assembled is False

    # Too much power (145 * 50 = 7250 + ... or set lower mypower on custom page; wait: 47*2 + 104*5 + 145*50 = 7864 < 10168,
    # so test exceeding available FIRST, and test too much power on custom server HTML below).
    res_avail = execute_alien_wave_setup_impl(ctx, client, state, _setup_action({1: 48}), {1: 48}, dry_run=False)
    assert res_avail.executed is False
    assert res_avail.validated is False
    assert "exceeds available" in res_avail.message
    assert driver.setup_calls == 0

    # Unknown ship id.
    res_unk = execute_alien_wave_setup_impl(ctx, client, state, _setup_action({999: 1}), {999: 1}, dry_run=False)
    assert res_unk.executed is False
    assert res_unk.validated is False
    assert "unknown alien ship id 999" in res_unk.message.lower()
    assert driver.setup_calls == 0

    # Negative count rejected.
    res_neg = execute_alien_wave_setup_impl(ctx, client, state, _setup_action({1: -1}), {1: -1}, dry_run=False)
    assert res_neg.executed is False
    assert res_neg.validated is False
    assert driver.setup_calls == 0

    # Too much power (> float mypower) and fractional dry/live comparison.
    orig_render = server._render_alien_html
    server._render_alien_html = lambda action, sq_amp, **kw: (
        orig_render(action, sq_amp, **kw).replace("mypower:10168", "mypower:101.5")
        if action == "internalAlien"
        else orig_render(action, sq_amp, **kw)
    )
    res_pow = execute_alien_wave_setup_impl(
        ctx, client, state, _setup_action({1: 1, 4: 2}), {1: 1, 4: 2}, dry_run=False
    )
    assert res_pow.executed is False
    assert res_pow.validated is False
    assert "planned power 102 exceeds mypower 101.5" in res_pow.message
    assert driver.setup_calls == 0

    server._render_alien_html = lambda action, sq_amp, **kw: (
        orig_render(action, sq_amp, **kw).replace("mypower:10168", "mypower:10167.5").replace("10.168", "10.167")
        if action == "internalAlien"
        else orig_render(action, sq_amp, **kw)
    )
    res_frac_dry = execute_alien_wave_setup_impl(ctx, client, state, _setup_action({4: 96}), {4: 96}, dry_run=True)
    assert res_frac_dry.validated is True
    assert res_frac_dry.details is not None
    assert res_frac_dry.details["parsed"]["mypower"] == 10167.5
    assert res_frac_dry.details["parsed"]["available_fleet_strength_text"] == "10.167"
    assert res_frac_dry.details["total_power"] == 4800
    assert res_frac_dry.details["unused_power"] == 5367.5

    # Already assembled fleet rejected (must not call app.setup).
    server._render_alien_html = orig_render
    server.alien_fleet_assembled = True
    res_asm = execute_alien_wave_setup_impl(ctx, client, state, _setup_action({1: 5}), {1: 5}, dry_run=False)
    assert res_asm.executed is False
    assert res_asm.validated is False
    assert "already assembled" in res_asm.message
    assert driver.setup_calls == 0

    # Fractional mypower live setup checks #miss-dmg == Math.floor(unused_power).
    server.alien_fleet_assembled = False
    server._render_alien_html = lambda action, sq_amp, **kw: (
        orig_render(action, sq_amp, **kw).replace("mypower:10168", "mypower:10167.5").replace("10.168", "10.167")
        if action == "internalAlien"
        else orig_render(action, sq_amp, **kw)
    )
    res_frac_live = execute_alien_wave_setup_impl(ctx, client, state, _setup_action({4: 96}), {4: 96}, dry_run=False)
    assert res_frac_live.executed is True
    assert res_frac_live.validated is True


def test_alien_wave_setup_real_run_and_stub_app_failure_guards() -> None:
    state = _sample_state()

    # 1) Read-back mismatch stops BEFORE app.setup / app.send.
    srv1 = FakeSpaceInvasionServer()
    drv1, cli1, ctx1 = _make_client_and_ctx(srv1, app_behavior="readback_mismatch")
    r_rb = execute_alien_wave_setup_impl(ctx1, cli1, state, _setup_action({1: 10}), {1: 10}, dry_run=False)
    assert r_rb.executed is False
    assert r_rb.validated is False
    assert "read-back" in r_rb.message
    assert drv1.setup_calls == 0
    assert drv1.send_calls == 0

    # 2) Confirm unused-power mismatch stops BEFORE app.send.
    srv2 = FakeSpaceInvasionServer()
    drv2, cli2, ctx2 = _make_client_and_ctx(srv2, app_behavior="confirm_mismatch")
    r_cm = execute_alien_wave_setup_impl(ctx2, cli2, state, _setup_action({1: 10}), {1: 10}, dry_run=False)
    assert r_cm.executed is False
    assert r_cm.validated is False
    assert "#miss-dmg" in r_cm.message
    assert drv2.setup_calls == 1
    assert drv2.send_calls == 0

    # 3) Confirm hidden stops BEFORE app.send.
    srv3 = FakeSpaceInvasionServer()
    drv3, cli3, ctx3 = _make_client_and_ctx(srv3, app_behavior="confirm_hidden")
    r_ch = execute_alien_wave_setup_impl(ctx3, cli3, state, _setup_action({1: 10}), {1: 10}, dry_run=False)
    assert r_ch.executed is False
    assert r_ch.validated is False
    assert "not visible" in r_ch.message
    assert drv3.send_calls == 0

    # 4) Still unassembled after app.send fails with NO retry and returns redacted HTML.
    srv4 = FakeSpaceInvasionServer(sid="SECRET_SID_444")
    drv4, cli4, ctx4 = _make_client_and_ctx(srv4, app_behavior="still_unassembled")
    r_nr = execute_alien_wave_setup_impl(ctx4, cli4, state, _setup_action({1: 10}), {1: 10}, dry_run=False)
    assert r_nr.executed is False
    assert r_nr.validated is False
    assert drv4.send_calls == 1
    assert r_nr.details is not None
    assert "SECRET_SID_444" not in str(r_nr.details["html"])

    # 5) Successful live run via ActionExecutor + redacted HTML returned.
    srv5 = FakeSpaceInvasionServer(sid="SECRET_SID_555")
    drv5, cli5, _ = _make_client_and_ctx(srv5, app_behavior="normal")
    executor = ActionExecutor(
        dry_run=False,
        action_delay_range=(0.0, 0.0),
        page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=10_000),
    )
    r_ok = executor.execute_action(cli5, state, _setup_action({1: 10, 4: 2}))
    assert r_ok.executed is True
    assert r_ok.validated is True
    assert srv5.alien_fleet_assembled is True
    assert drv5.setup_calls == 1
    assert drv5.send_calls == 1
    assert r_ok.details is not None
    assert r_ok.details["parsed"]["fleet_assembled"] is True
    assert "SECRET_SID_555" not in str(r_ok.details["html"])
    assert len(ctx1.executed_timestamps) == 0


def test_alien_explore_candidates_refusals_matches_and_confirm() -> None:
    server = FakeSpaceInvasionServer(sid="EXPSID999")
    driver, client, _ = _make_client_and_ctx(server)

    # Custom page testing: 1 valid match, 2 matches, EVERY refusal keyword, urplasma class, non-alien action, confirm, fleet dispatch.
    refusal_words = ("urplasma", "shop", "buy", "premium", "vip", "extended", "invisible", "abort", "delete")

    def _custom_render(action: str, sq_amp: str, **kw: Any) -> str:
        if action == "internalAlien":
            bad_links = "".join(
                f'<a href="indexInternal.es?action=internalAlienScan&amp;w={w}{sq_amp}">Action {w}</a>'
                for w in refusal_words
            )
            return (
                '<html><body><div class="page-content">'
                f'<a id="safe-scan" href="indexInternal.es?action=internalAlienScan&amp;safelink=1{sq_amp}">Safe scan</a>'
                f'<a id="dup-a" href="indexInternal.es?action=internalAlienBossRanking&amp;dup=1{sq_amp}">Dup 1</a>'
                f'<a id="dup-b" href="indexInternal.es?action=internalAlienBossRanking&amp;dup=1{sq_amp}">Dup 2</a>'
                f'<a id="cls-bad" href="indexInternal.es?action=internalAlienScan&amp;clstest=1{sq_amp}"><span class="urplasma-icon-30"></span>Click</a>'
                f'<a id="other-bad" href="indexInternal.es?action=internalBuildings{sq_amp}">Buildings</a>'
                f'<a id="urplasma-confirm" href="indexInternal.es?action=internalAlienScan&amp;c=u{sq_amp}">Confirm action</a>'
                f'<a id="ok-confirm" href="indexInternal.es?action=internalAlienScan&amp;c=ok{sq_amp}">Normal confirm</a>'
                f'<a id="go-fleet" href="indexInternal.es?action=internalSendFleet&amp;target=bh{sq_amp}">Launch wave</a>'
                f"{bad_links}"
                f'<form id="safe-form" action="indexInternal.es?action=internalAlienScan{sq_amp}" method="POST">'
                f'<input type="hidden" name="sid" value="{server.sid}">'
                '<input type="text" name="sector" value="1">'
                '<input type="submit" value="Go">'
                "</form>"
                '<button type="button" style="display:none;">Hidden btn</button>'
                '<button type="button" onclick="location.href=\'indexInternal.es?action=internalAlienScan\'">Visible btn</button>'
                "</div></body></html>"
            )
        if action == "internalAlienScan":
            return '<html><body><div class="page-content"><div>Scanner Result Ok</div></div></body></html>'
        if action == "internalSendFleet":
            return (
                '<html><body><div class="page-content">'
                '<form id="send-fleet"><input name="gal" value="2">Send Fleet Dispatch</form>'
                "</div></body></html>"
            )
        return f'<html><body><div class="page-content">Page {action}</div></body></html>'

    server._render_alien_html = _custom_render

    # 1) Dry-run checks candidates, hidden button excluded, sid redacted, every refusal word & class marked refused.
    dry = execute_alien_explore_impl(client, page="internalAlien", href_contains="c=ok", dry_run=True)
    assert dry["executed"] is False
    assert dry["dry_run"] is True
    assert dry["matched_count"] == 1
    assert "EXPSID999" not in str(dry)
    assert dry["forms"][0]["inputs"]["sid"] == "[REDACTED]"
    assert len(dry["buttons"]) == 2  # submit + visible button; hidden excluded

    by_href = {lnk["href"]: lnk for lnk in dry["links"]}
    for word in refusal_words:
        matching = [lnk for h, lnk in by_href.items() if f"w={word}" in h]
        assert len(matching) == 1
        assert matching[0]["refused"] is True
        assert word in str(matching[0]["refuse_reason"]).lower()

    cls_bad = [lnk for h, lnk in by_href.items() if "clstest=1" in h][0]
    assert cls_bad["refused"] is True
    assert "urplasma" in str(cls_bad["refuse_reason"]).lower()

    other_bad = [lnk for h, lnk in by_href.items() if "internalBuildings" in h][0]
    assert other_bad["refused"] is True

    # Real run blocks each refusal word & class & non-alien target.
    for word in refusal_words:
        r_ref = execute_alien_explore_impl(client, page="internalAlien", href_contains=f"w={word}", dry_run=False)
        assert r_ref["executed"] is False
        assert "Refused" in str(r_ref["message"])

    # 2) Two matches refused.
    r_two = execute_alien_explore_impl(client, page="internalAlien", href_contains="dup=1", dry_run=False)
    assert r_two["executed"] is False
    assert "expected exactly 1 match" in str(r_two["message"])

    # 3) One match clicked cleanly (both href_contains link click and form_id submit).
    r_one = execute_alien_explore_impl(client, page="internalAlien", href_contains="safelink=1", dry_run=False)
    assert r_one["executed"] is True
    assert "Scanner Result Ok" in str(r_one["page_text"])

    r_exact = execute_alien_explore_impl(
        client, page="internalAlien", form_id="safe-form", fields={"sector": "42"}, dry_run=False
    )
    assert r_exact["executed"] is True
    assert "Scanner Result Ok" in str(r_exact["page_text"])
    assert "EXPSID999" not in str(r_exact["html"])

    # 4) confirm() mentioning Urplasma is DISMISSED and aborted.
    def _raise_urplasma_confirm(_el: Any, drv: _StubAlienDriver) -> None:
        drv._pending_alert = FakeAlert(
            drv,
            "Spend 10 Urplasma for extended scan?",
            lambda: drv._navigate_frame("F_Hauptframe", "indexInternal.es?action=internalAlienScan"),
        )

    driver.custom_click_hooks["urplasma-confirm"] = _raise_urplasma_confirm
    r_uconf = execute_alien_explore_impl(client, page="internalAlien", href_contains="c=u", dry_run=False)
    assert r_uconf["executed"] is False
    assert r_uconf.get("confirm_dismissed") is True
    assert driver._pending_alert is None

    # 5) confirm() NOT mentioning Urplasma is accepted.
    def _raise_safe_confirm(el: Any, drv: _StubAlienDriver) -> None:
        href = str(el._tag.get("href") or "")
        drv._pending_alert = FakeAlert(
            drv,
            "Open black hole scanner?",
            lambda: drv._navigate_frame("F_Hauptframe", href),
        )

    driver.custom_click_hooks["ok-confirm"] = _raise_safe_confirm
    r_okconf = execute_alien_explore_impl(client, page="internalAlien", href_contains="c=ok", dry_run=False)
    assert r_okconf["executed"] is True
    assert r_okconf["confirm_accepted"] is True
    assert "Scanner Result Ok" in str(r_okconf["page_text"])

    # 6) Landing on fleet-dispatch page stops immediately and returns that page.
    r_fleet = execute_alien_explore_impl(client, page="internalAlien", href_contains="target=bh", dry_run=False)
    assert r_fleet["executed"] is True
    assert r_fleet["is_fleet_dispatch"] is True
    assert "internalSendFleet" in str(r_fleet["url"])
    assert "Escape flight" in str(r_fleet["page_text"])
