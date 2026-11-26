"""Invariants for safe browser container restarts: never during open gates and pure core coupling."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
import tempfile
import time

import pytest

from backend.core import merchant_status as merchant_mod
from backend.core.browser_restart import evaluate_browser_restart_readiness
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.browser_restart import execute_browser_restart
from backend.session.limiter import PageViewLimiter

pytestmark = pytest.mark.invariants


def _sample_state(*, now_ts: float) -> GameState:
    p1 = PlanetState(
        planet_id=101,
        name="Home",
        coords="01:100:05",
        planet_type="normal",
        resources=Resources(10_000, 10_000, 10_000, 10_000),
        energy=EnergyBalance(500, 200),
        temperature=15,
        fields_used=50,
        fields_max=250,
        storage=Resources(100_000, 100_000, 100_000, 100_000),
    )
    return GameState(
        universe_id=31,
        user_id=999,
        nickname="tester",
        active_planet_id=101,
        planets=(p1,),
        timestamp=now_ts,
    )


class _FailIfClosedClient:
    """Fake browser client proving `Browser.close` is never invoked when a gate blocks restart."""

    def __init__(self) -> None:
        self.close_calls = 0

    def close_browser_via_cdp(self) -> bool:
        self.close_calls += 1
        return True

    def ensure_in_game(self, **_kw: object) -> None:
        return None

    def read_planets_overview(self, **_kw: object) -> GameState:
        return _sample_state(now_ts=time.time())


@pytest.mark.invariants
@pytest.mark.parametrize(
    ("gate_kind", "flags"),
    [
        ("captcha_blocked", {"captcha_blocked": True}),
        ("login_blocked", {"login_blocked": True}),
        ("universe_mismatch", {"universe_mismatch_blocked": True}),
        ("restart_in_progress", {"in_progress": True}),
    ],
)
def test_never_restart_during_any_open_gate(pg_dsn: str, gate_kind: str, flags: dict[str, bool]) -> None:
    """Condition 1 invariant: browser restart must NEVER start when any verification/login/universe gate is open."""
    now = time.time()
    fake_client = _FailIfClosedClient()

    @contextmanager
    def _client_factory(_port: int) -> Generator[_FailIfClosedClient, None, None]:
        yield fake_client

    with tempfile.TemporaryDirectory() as td:
        sessions_dir = Path(td) / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        bridge = GameApiBridge(
            debug_port=0,
            db_path=pg_dsn,
            db_backend="postgres",
            sessions_dir=sessions_dir,
            client_factory=_client_factory,  # type: ignore[arg-type]
            ensure_session_fn=lambda: None,
            page_limiter=PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=1000),
        )
        try:
            bridge.ctx.browser_restart.boot_ts = now - 3600.0
            bridge.ctx.browser_restart.timer_anchor_ts = now - 10 * 3600.0
            bridge.ctx.last_state = _sample_state(now_ts=now)

            if flags.get("captcha_blocked"):
                bridge.ctx.bot_control["captcha_blocked"] = True
                bridge.ctx.bot_control["captcha_message"] = "Turnstile active"
            if flags.get("login_blocked"):
                bridge.ctx.bot_control["login_blocked"] = True
                bridge.ctx.bot_control["login_message"] = "Login required"
            if flags.get("universe_mismatch_blocked"):
                bridge.ctx.bot_control["captcha_blocked"] = True
                bridge.ctx.bot_control["universe_mismatch_blocked"] = True
                bridge.ctx.universe_mismatch_info = {"message": "This database belongs to universe 99"}
            if flags.get("in_progress"):
                bridge.ctx.browser_restart.in_progress = True

            for reason in ("manual", "scheduled"):
                for ignore_boot in (False, True):
                    res = execute_browser_restart(
                        bridge.ctx,
                        bridge.state_cache,
                        bridge.lifecycle,
                        reason=reason,
                        dry_run=False,
                        ignore_boot_cooldown=ignore_boot,
                        now_ts=now,
                    )
                    assert res["started"] is False, f"{gate_kind}/{reason} unexpectedly started"
                    assert res["executed"] is False
                    assert res["conditions"]["no_open_gates"] is False
                    assert fake_client.close_calls == 0
                    assert not list(sessions_dir.glob(".browser_restart_*.req"))
        finally:
            bridge.close()


@pytest.mark.invariants
def test_merchant_final_sweep_uses_merchant_status_constants(monkeypatch: pytest.MonkeyPatch) -> None:
    """Condition 3 delegates to `is_merchant_final_sweep` directly without hardcoded 5400/120 constants."""
    now = 1_750_000_000.0
    monkeypatch.setattr(merchant_mod, "MERCHANT_SWEEP_BEFORE_END_SECONDS", 30.0)
    monkeypatch.setattr(merchant_mod, "MERCHANT_CLOSE_MARGIN_SECONDS", 10.0)

    def _run(ends_ts: float) -> dict[str, object]:
        row = {
            "active": True,
            "navi_has_merchant": True,
            "started_ts": now - 5000.0,
            "ends_ts_estimate": ends_ts,
        }
        return evaluate_browser_restart_readiness(
            now_ts=now,
            boot_ts=now - 3600.0,
            timer_anchor_ts=now - 3600.0,
            last_restart_ts=0.0,
            last_attempt_ts=0.0,
            last_result="",
            interval_hours=8,
            quiet_hours_utc="",
            captcha_blocked=False,
            login_blocked=False,
            universe_mismatch_blocked=False,
            paused=False,
            in_progress=False,
            inflight_browser_other_waiters=0,
            galaxy_sweep_running=False,
            pending_manual_queue_count=0,
            merchant_status=row,
            state=_sample_state(now_ts=now),
        )

    # Remaining=200s would block under hardcoded 5400s, yet stays allowed under patched 30s sweep window.
    not_yet = _run(now + 200.0)
    assert not_yet["conditions"]["no_browser_work_or_sweep"] is True  # type: ignore[index]
    # Remaining=20s would look closed under hardcoded 120s, yet blocks inside patched [now-10s, now+10s).
    in_sweep = _run(now + 20.0)
    assert in_sweep["conditions"]["no_browser_work_or_sweep"] is False  # type: ignore[index]
    assert any("Merchant final sweep" in str(b) for b in in_sweep["blockers"])  # type: ignore[attr-defined]
