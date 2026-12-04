"""Unit tests for b51: Full Boost zero action delays, 50ms frame polling, interactive early accept, and 1s wakeup."""

from __future__ import annotations

from collections.abc import Callable
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from bs4 import BeautifulSoup
import pytest

from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.hostile_fast import p0_escape_fast_scope
from backend.core.model import GameState, PlannedAction, Resources
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._context_locks import (
    DEFAULT_EXECUTOR_ACTION_DELAY_RANGE,
    resolve_executor_action_delay_range,
    sync_executor_action_delay_range,
)
from backend.runtime.commander.wakeup import compute_next_wakeup_seconds, resolve_wake_bounds
from backend.session.client import PageViewLimiter
from backend.session.client._frames_p0_fast import (
    can_accept_interactive_early,
    is_interactive_dom_usable,
    log_slow_frame_timing_if_needed,
    resolve_wait_poll_interval,
)
from backend.session.client._page_timing_hooks import run_timed_frame_wait
from backend.session.client._state import ClientSessionState
from backend.session.executor._build_helpers import submit_tutorial_complete_dom
from backend.session.executor._fleet_step2 import submit_step2_launch
from backend.session.executor._fleet_step2_escape import fill_escape_step2_cargo
from backend.session.executor._protocols import ExecutorContext


class _RecordingLimiter(PageViewLimiter):
    def __init__(
        self,
        *,
        min_delay_range: tuple[float, float],
        clock_fn: Callable[[], float],
        sleeper_fn: Callable[[float], None],
    ):
        super().__init__(
            max_views_per_minute=10_000,
            min_delay_range=min_delay_range,
            clock=clock_fn,
            sleeper=sleeper_fn,
        )
        self.acquire_delay_ranges: list[tuple[float, float] | None] = []

    def acquire(
        self,
        *,
        cost: int = 1,
        priority: str = "normal",
        delay_range: tuple[float, float] | None = None,
        max_wait: float | None = None,
    ) -> float:
        self.acquire_delay_ranges.append(delay_range)
        return super().acquire(
            cost=cost,
            priority=priority,
            delay_range=delay_range,
            max_wait=max_wait,
        )


class _DummyElement:
    def __init__(
        self,
        *,
        tag: str = "input",
        attrs: dict[str, str] | None = None,
        displayed: bool = True,
        selected: bool = False,
        on_click: Callable[[], None] | None = None,
    ) -> None:
        self.tag_name = tag
        self._attrs = dict(attrs or {})
        self._displayed = displayed
        self._selected = selected
        self._on_click = on_click
        self.clicks = 0

    def get_attribute(self, name: str) -> str | None:
        return self._attrs.get(name)

    def is_displayed(self) -> bool:
        return self._displayed

    def is_selected(self) -> bool:
        return self._selected

    def click(self) -> None:
        self.clicks += 1
        if self._attrs.get("type") == "radio":
            self._selected = True
        if self._on_click is not None:
            self._on_click()

    def clear(self) -> None:
        self._attrs["value"] = ""

    def send_keys(self, value: str) -> None:
        self._attrs["value"] = f"{self._attrs.get('value', '')}{value}"


class _Step2FakeDriver:
    def __init__(self, radio: _DummyElement, launch: _DummyElement, cargo_inputs: list[_DummyElement]) -> None:
        self._radio = radio
        self._launch = launch
        self._cargo_inputs = cargo_inputs
        self.page_source = ""

    def find_elements(self, _by: str, value: str) -> list[_DummyElement]:
        if 'input[type="radio"]' in value:
            return [self._radio]
        if "input" in value:
            return list(self._cargo_inputs)
        return []

    def find_element(self, _by: str, value: str) -> _DummyElement:
        if "submit" in value or "goButton" in value or "button" in value:
            return self._launch
        return self._radio

    def execute_script(self, *_args: object) -> object:
        return None


class _Step2FakeClient:
    def __init__(self, driver: object, limiter: PageViewLimiter) -> None:
        self.driver = driver
        self.page_limiter = limiter
        self.nav_marks = 0

    def _switch_frame(self, _frame_id: str) -> None:
        return None

    def mark_frame_nav(self, _frame_id: str = "F_Hauptframe") -> str:
        self.nav_marks += 1
        return f"tok-{self.nav_marks}"


class _TutorialFakeDriver:
    def __init__(self) -> None:
        self.tut_div = _DummyElement(tag="div", attrs={"id": "tutorial.text"}, displayed=False)
        self.show_btn = _DummyElement(
            tag="a",
            attrs={"id": "tutorial.show"},
            on_click=self._reveal_tut,
        )
        self.submit_btn = _DummyElement(tag="input", attrs={"name": "tutorialComplete", "type": "submit"})

    def _reveal_tut(self) -> None:
        self.tut_div._displayed = True

    def find_element(self, _by: str, value: str) -> _DummyElement:
        if value == "tutorial.text":
            return self.tut_div
        if value == "tutorial.show":
            return self.show_btn
        return self.submit_btn

    def execute_script(self, *_args: object) -> object:
        return None


def _make_bridge(tmp_path: Path, *, full_boost_enabled: bool, db_url: str | None = None) -> GameApiBridge:
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "strategy.json"
    save_strategy_config(StrategyConfig(full_boost_enabled=full_boost_enabled), cfg_path)
    return GameApiBridge(
        debug_port=19999,
        novnc_url="http://127.0.0.1:19999",
        env_file=tmp_path / "no.env",
        config_path=cfg_path,
        db_path=db_url,
        db_url=db_url,
        sessions_dir=tmp_path / "sessions",
        log_dir=None,
        ensure_session_fn=lambda: None,
        defer_initial_snapshot=True,
    )


def test_full_boost_propagates_zero_action_delay_on_boot_and_live_toggle(tmp_path: Path) -> None:
    """Booting and toggling Full Boost updates both live and dry executor action_delay_range cleanly."""
    assert resolve_executor_action_delay_range(StrategyConfig(full_boost_enabled=True)) == (0.0, 0.0)
    assert resolve_executor_action_delay_range(StrategyConfig(full_boost_enabled=False)) == (
        DEFAULT_EXECUTOR_ACTION_DELAY_RANGE
    )

    bridge_on = _make_bridge(tmp_path / "boot_on", full_boost_enabled=True)
    assert bridge_on.ctx.live_executor.action_delay_range == (0.0, 0.0)
    assert bridge_on.ctx.dry_executor.action_delay_range == (0.0, 0.0)

    bridge = _make_bridge(tmp_path / "toggle", full_boost_enabled=False)
    assert bridge.ctx.live_executor.action_delay_range == (0.4, 0.9)
    assert bridge.ctx.dry_executor.action_delay_range == (0.4, 0.9)

    # Custom test override on live_executor is preserved across unrelated config updates / persists.
    bridge.ctx.live_executor.action_delay_range = (0.6, 0.8)
    bridge.handle_command({"command": "update_config", "config": {"allow_raids": False}})
    assert bridge.ctx.live_executor.action_delay_range == (0.6, 0.8)

    # Toggling Full Boost ON immediately zeroes both live and dry executors (even without DB).
    bridge.handle_command({"command": "update_config", "config": {"full_boost_enabled": True}})
    assert bridge.ctx.live_executor.action_delay_range == (0.0, 0.0)
    assert bridge.ctx.dry_executor.action_delay_range == (0.0, 0.0)

    # Toggling Full Boost OFF immediately restores (0.4, 0.9) on both executors.
    bridge.handle_command({"command": "update_config", "config": {"full_boost_enabled": False}})
    assert bridge.ctx.live_executor.action_delay_range == (0.4, 0.9)
    assert bridge.ctx.dry_executor.action_delay_range == (0.4, 0.9)

    # Explicit force sync always enforces the resolved range.
    bridge.ctx.live_executor.action_delay_range = (0.25, 0.25)
    sync_executor_action_delay_range(bridge.ctx, force=True)
    assert bridge.ctx.live_executor.action_delay_range == (0.4, 0.9)
    bridge_on.close()
    bridge.close()


def test_executor_context_pace_action_zeroes_delay_when_limiter_min_delay_is_zero() -> None:
    """`ExecutorContext.pace_action` passes `(0.0, 0.0)` when `limiter.min_delay_range == (0.0, 0.0)`."""
    now = [100.0]

    def _clock() -> float:
        return now[0]

    sleeps_zero: list[float] = []
    lim_zero = _RecordingLimiter(min_delay_range=(0.0, 0.0), clock_fn=_clock, sleeper_fn=sleeps_zero.append)
    ctx_zero = ExecutorContext(
        action_delay_range=(0.4, 0.9),
        page_limiter=lim_zero,
        sleeper=sleeps_zero.append,
        clock=_clock,
    )
    client_zero = SimpleNamespace(page_limiter=lim_zero)
    ctx_zero.pace_action(client_zero, priority="interactive")
    ctx_zero.pace_action(client_zero, priority="interactive")
    assert lim_zero.acquire_delay_ranges == [(0.0, 0.0), (0.0, 0.0)]
    assert sleeps_zero == []

    sleeps_norm: list[float] = []

    def _adv_sleep(secs: float) -> None:
        sleeps_norm.append(secs)
        now[0] += secs

    lim_norm = _RecordingLimiter(min_delay_range=(0.9, 1.8), clock_fn=_clock, sleeper_fn=_adv_sleep)
    ctx_norm = ExecutorContext(
        action_delay_range=(0.4, 0.9),
        page_limiter=lim_norm,
        sleeper=_adv_sleep,
        clock=_clock,
    )
    client_norm = SimpleNamespace(page_limiter=lim_norm)
    ctx_norm.pace_action(client_norm, priority="interactive")
    ctx_norm.pace_action(client_norm, priority="interactive")
    assert lim_norm.acquire_delay_ranges == [(0.4, 0.9), (0.4, 0.9)]
    assert 0.4 <= sum(sleeps_norm) <= 0.9


def test_step2_and_tutorial_hardcoded_sleeps_skipped_only_when_action_delay_zero() -> None:
    """Hardcoded 0.15s/0.3s deliberate sleeps are skipped at `(0.0, 0.0)` and kept at `(0.4, 0.9)`."""
    send_html = (
        '<form id="fleet" action="indexInternal.es?action=internalSendFleetFinish">'
        '<input type="radio" name="todo" value="TRANSPORT">'
        '<input id="goButton" type="submit" value="Start">'
        "</form>"
    )
    action = PlannedAction(
        kind="TRANSPORT",
        planet_id=1,
        planet_coords="1:1:1",
        target_name="Colony",
        reason="move metal",
        priority="P2",
    )

    for delay_range, expect_step2_sleep in (((0.0, 0.0), False), ((0.4, 0.9), True)):
        sleeps: list[float] = []
        now = [10.0]

        def _sleep(sec: float, _s: list[float] = sleeps, _n: list[float] = now) -> None:
            _s.append(sec)
            _n[0] += sec

        lim = PageViewLimiter(max_views_per_minute=10_000, min_delay_range=(0.0, 0.0), clock=lambda: now[0])
        ctx = ExecutorContext(action_delay_range=delay_range, page_limiter=lim, sleeper=_sleep, clock=lambda: now[0])
        radio = _DummyElement(attrs={"type": "radio", "name": "todo", "value": "TRANSPORT"})
        launch = _DummyElement(attrs={"id": "goButton", "type": "submit"})
        metal_in = _DummyElement(attrs={"type": "text", "name": "metal", "value": ""})
        client = _Step2FakeClient(_Step2FakeDriver(radio, launch, [metal_in]), lim)

        _tok, err = submit_step2_launch(
            ctx,
            client,  # type: ignore[arg-type]
            action=action,
            send_html=send_html,
            send_soup=BeautifulSoup(send_html, "html.parser"),
            form_css="form#fleet",
            mission_kind="TRANSPORT",
            tname_s="Colony",
            cargo_resources=Resources(metal=500),
        )
        assert err is None
        assert launch.clicks == 1
        assert (0.15 in sleeps) is expect_step2_sleep

    # Escape Step 2 cargo sleep (`_fleet_step2_escape.py`).
    for delay_range, expect_escape_sleep in (((0.0, 0.0), False), ((0.4, 0.9), True)):
        sleeps = []
        ctx = ExecutorContext(action_delay_range=delay_range, sleeper=sleeps.append, clock=lambda: 50.0)
        client_stub = SimpleNamespace(driver=SimpleNamespace())
        fill_escape_step2_cargo(
            ctx,
            client_stub,  # type: ignore[arg-type]
            form_css="form#fleet",
            tname_s="Safe",
            cargo_resources=Resources(spice=250),
            available_inputs={"spice": "spice"},
            fill_fn=lambda *_a, **_kw: (True, ["spice"]),
        )
        assert (0.15 in sleeps) is expect_escape_sleep

    # Tutorial expand 0.3s sleep (`_build_helpers.py`).
    tut_action = PlannedAction(
        kind="TUTORIAL_COMPLETE",
        planet_id=1,
        planet_coords="1:1:1",
        target_name="Tutorial",
        reason="finish tutorial",
        priority="P1",
    )
    for delay_range, expect_tut_sleep in (((0.0, 0.0), False), ((0.4, 0.9), True)):
        sleeps = []
        now = [20.0]

        def _sleep_t(sec: float, _s: list[float] = sleeps, _n: list[float] = now) -> None:
            _s.append(sec)
            _n[0] += sec

        lim = PageViewLimiter(max_views_per_minute=10_000, min_delay_range=(0.0, 0.0), clock=lambda: now[0])
        ctx = ExecutorContext(action_delay_range=delay_range, page_limiter=lim, sleeper=_sleep_t, clock=lambda: now[0])
        drv = _TutorialFakeDriver()
        client = _Step2FakeClient(drv, lim)
        _tok, err = submit_tutorial_complete_dom(
            ctx,
            client,  # type: ignore[arg-type]
            tut_action,
            'input[name="tutorialComplete"]',
            has_tut_div=True,
            has_complete=True,
        )
        assert err is None
        assert drv.show_btn.clicks == 1
        assert drv.submit_btn.clicks == 1
        assert (0.3 in sleeps) is expect_tut_sleep


def test_frame_wait_poll_interval_and_interactive_early_acceptance() -> None:
    """Poll interval is 50ms everywhere and `interactive` accepts `</body>`/`</form>` + anchors incl. EventShop."""
    assert resolve_wait_poll_interval() == pytest.approx(0.05)
    with p0_escape_fast_scope(True):
        assert resolve_wait_poll_interval() == pytest.approx(0.05)

    assert can_accept_interactive_early("internalEventShop", "") is True
    assert (
        can_accept_interactive_early(
            None,
            "https://uni.test/indexInternal.es?action=internalEventShop&autoevent=1&sid=abc",
        )
        is True
    )
    assert can_accept_interactive_early("internalMessages", "") is False

    pad = "<!-- " + ("x" * 70) + " -->"
    # Accept </body> or </form> closing tags before </html> arrives when page anchor is present.
    cases = [
        ("internalHome", f"<html><body><div class='planet-chooser'>Home</div>{pad}</body>"),
        ("internalBuildings", f"<html><body><div class='buildings-panel'>Bld</div>{pad}</body>"),
        ("internalEconomy", f'<html><body><div id="ress">Eco</div>{pad}</body>'),
        (
            "internalSendFleet",
            f"<html><body><form name='fleet'><input name='todo' value='ATTACK'><input id='goButton' type='submit'>{pad}</form>",
        ),
        ("internalSendFleetFinish", f"<html><body><div class='success'>Sent</div>{pad}</body>"),
        (
            "internalEventShop",
            f"<html><body><div id='gold-amount-2'><input onclick=\"buy_pack('4h',5,2,'x')\"></div>{pad}</body>",
        ),
        ("internalEventShop", f'<html><body><form><input id="robot" name="hrobot">{pad}</form>'),
    ]
    for action, html in cases:
        assert is_interactive_dom_usable(action, "", html) is True, f"Expected usable for {action}"

    # Truncated fragment without </body>/</form>/</html> and anchorless skeletons must still be rejected.
    assert is_interactive_dom_usable("internalEventShop", "", f"<div id='gold-amount-2'>{pad}") is False
    assert is_interactive_dom_usable("internalEventShop", "", f"<html><body><div>loading</div>{pad}</body>") is False
    assert is_interactive_dom_usable("internalHome", "", f"<html><body><div>loading</div>{pad}</body>") is False


def test_slow_frame_wait_logs_warning_at_2s_and_info_at_1_5s(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Slow Chrome frame waits log WARNING at >=2.0s and INFO for [1.5s, 2.0s) with timing fields."""
    monkeypatch.setattr("backend.session.client._frames_p0_fast.is_real_selenium_driver", lambda _d: True)
    driver = SimpleNamespace(page_source="")

    with caplog.at_level(logging.INFO, logger="backend.session.client._frames_p0_fast"):
        log_slow_frame_timing_if_needed(
            driver, "internalHome", "interactive", True, {"re": 110, "di": 210, "dc": 0}, 1.49, 0.05
        )
        assert not caplog.records

        log_slow_frame_timing_if_needed(
            driver, "internalHome", "interactive", True, {"re": 120, "di": 400, "dc": 0}, 1.75, 0.10
        )
        assert len(caplog.records) == 1
        assert caplog.records[0].levelno == logging.INFO
        assert "frame_wait.slow page=internalHome" in caplog.records[0].message

        log_slow_frame_timing_if_needed(
            driver, "internalBuildings", "complete", True, {"re": 330, "di": 2510, "dc": 2540}, 2.55, 0.25
        )
        assert len(caplog.records) == 2
        assert caplog.records[1].levelno == logging.WARNING
        msg = caplog.records[1].message
        assert "frame_wait.slow page=internalBuildings" in msg
        assert "wall_ms=2550" in msg
        assert "re_ms=330" in msg
        assert "di_ms=2510" in msg
        assert "dc_ms=2540" in msg
        assert "sleep_ms=250" in msg


def test_run_timed_frame_wait_polls_at_50ms_and_emits_warning_on_slow_wait(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """`run_timed_frame_wait` sleeps 50ms between probes, accepts `</body>` interactive HTML, and warns at >=2.0s."""
    monkeypatch.setattr("backend.session.client._frames_p0_fast.is_real_selenium_driver", lambda _d: True)

    pad = "<!-- " + ("x" * 70) + " -->"
    html_ready = f"<html><body><div class='planet-chooser'>Home</div>{pad}</body>"
    drv = SimpleNamespace(page_source=html_ready)
    state = ClientSessionState(
        driver=drv,  # type: ignore[arg-type]
        timeout=10.0,
        detach_on_close=True,
        page_limiter=PageViewLimiter(max_views_per_minute=10_000, min_delay_range=(0.0, 0.0)),
        min_nav_delay_override=False,
        min_nav_delay=(0.0, 0.0),
        max_limiter_wait=10.0,
    )

    now = [1000.0]
    sleeps: list[float] = []
    probes = [
        ("loading", "https://uni.test/indexInternal.es?action=internalHome", "tok-1", {"re": 50, "di": 0, "dc": 0}),
        (
            "interactive",
            "https://uni.test/indexInternal.es?action=internalHome",
            "tok-2",
            {"re": 310, "di": 2200, "dc": 0},
        ),
    ]
    probe_idx = [0]

    def _probe(_fid: str) -> tuple[object, str, object, dict[str, int]]:
        idx = min(probe_idx[0], len(probes) - 1)
        probe_idx[0] += 1
        if idx == 1:
            now[0] += 2.25
        return probes[idx]

    def _sleep(sec: float) -> None:
        sleeps.append(sec)
        now[0] += sec

    with caplog.at_level(logging.WARNING, logger="backend.session.client._frames_p0_fast"):
        out = run_timed_frame_wait(
            state,
            frame_id="F_Hauptframe",
            expected_action="internalHome",
            nav_token="tok-1",
            max_wait_seconds=5.0,
            probe_with_nav_fn=_probe,
            frame_matches_fn=lambda _a, _h, _html: True,
            check_guards_fn=lambda _html: None,
            check_portal_redirect_fn=lambda *_a, **_kw: None,
            recover_timeout_fn=lambda: None,
            try_landed_fn=lambda *_a, **_kw: None,
            clock_fn=lambda: now[0],
            sleep_fn=_sleep,
        )

    assert out == html_ready
    assert sleeps == [pytest.approx(0.05)]
    assert any(
        rec.levelno == logging.WARNING and "frame_wait.slow page=internalHome" in rec.message for rec in caplog.records
    )


def test_commander_wakeup_full_boost_uses_1s_floor_and_preserves_non_boost_guards() -> None:
    """Full Boost lowers batch wake floor to 1.0s while keeping non-Full-Boost >= 5.0s, quiet, probation, and P0 intact."""
    boost_cfg: Any = StrategyConfig(full_boost_enabled=True, action_batch_interval_seconds=120)
    assert resolve_wake_bounds(boost_cfg, has_cli_interval=False, cli_interval_s=0.0) == (1.0, 30.0)

    normal_cfg: Any = StrategyConfig(full_boost_enabled=False, action_batch_interval_seconds=120)
    assert resolve_wake_bounds(normal_cfg, has_cli_interval=False, cli_interval_s=0.0) == (120.0, 900.0)

    low_normal_cfg: Any = StrategyConfig(full_boost_enabled=False, action_batch_interval_seconds=1)
    assert resolve_wake_bounds(low_normal_cfg, has_cli_interval=False, cli_interval_s=0.0) == (5.0, 900.0)

    high_act = PlannedAction(
        kind="ATTACK",
        planet_id=1,
        planet_coords="1:1:1",
        target_name="RaidTarget",
        reason="raid inactive",
        priority="P2",
        executable_now=True,
    )
    filler_act = PlannedAction(
        kind="SPY",
        planet_id=1,
        planet_coords="1:1:1",
        target_name="ScoutTarget",
        reason="discovery spy",
        priority="P3",
        executable_now=True,
    )

    min_b, cap_b = resolve_wake_bounds(boost_cfg, has_cli_interval=False, cli_interval_s=0.0)
    w_high, _ = compute_next_wakeup_seconds(None, high_act, min_interval_s=min_b, max_idle_s=cap_b)
    w_fill, _ = compute_next_wakeup_seconds(None, filler_act, min_interval_s=min_b, max_idle_s=cap_b)
    w_idle, _ = compute_next_wakeup_seconds(None, None, min_interval_s=min_b, max_idle_s=cap_b)
    assert w_high == pytest.approx(1.0)
    assert w_fill == pytest.approx(1.0)
    assert w_idle == pytest.approx(30.0)

    # Non-Full-Boost preserves 30s high-value, 60s filler, 300s quiet/probation, and <=30s P0 escape recall confirm.
    min_n, cap_n = resolve_wake_bounds(normal_cfg, has_cli_interval=False, cli_interval_s=0.0)
    assert compute_next_wakeup_seconds(None, high_act, min_interval_s=min_n, max_idle_s=cap_n)[0] == pytest.approx(30.0)
    assert compute_next_wakeup_seconds(None, filler_act, min_interval_s=min_n, max_idle_s=cap_n)[0] == pytest.approx(
        60.0
    )
    assert compute_next_wakeup_seconds(
        None, filler_act, min_interval_s=min_n, max_idle_s=cap_n, quiet_hours_active=True
    )[0] == pytest.approx(300.0)
    assert compute_next_wakeup_seconds(
        None, filler_act, min_interval_s=min_n, max_idle_s=cap_n, gate_probation_active=True
    )[0] == pytest.approx(300.0)

    p0_state = GameState(
        universe_id=1,
        user_id=1,
        nickname="tester",
        timestamp=1000.0,
        planets=(),
        raid_stats={"escape_recall_confirm_pending": True},
    )
    p0_wake, _ = compute_next_wakeup_seconds(p0_state, None, min_interval_s=min_n, max_idle_s=cap_n)
    assert p0_wake == pytest.approx(30.0)
