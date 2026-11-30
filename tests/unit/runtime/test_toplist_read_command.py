"""Unit tests for the guarded operator ``toplist_read`` API command and GET navigation."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import time
from unittest import mock

import pytest

from backend.core.model import FleetAlert, GameState
from backend.core.page_purpose import PAGE_LEDGER
from backend.runtime.api.handlers import build_command_registry
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.rank_watch import sync_rank_watch_if_due
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, PageViewLimiter, RateLimitError

_FIXTURE_PATH: Path = Path(__file__).resolve().parents[2] / "fixtures" / "toplist_29nov.html"


class _TrackingLock:
    def __init__(self) -> None:
        self.acquired = 0

    def __enter__(self) -> _TrackingLock:
        self.acquired += 1
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


class _MockToplistClient:
    def __init__(self, *, html_by_pt: dict[str, str] | None = None, views_per_open: int = 1) -> None:
        self.driver = None
        self.calls: list[dict[str, object]] = []
        self.ensure_calls = 0
        self.html_by_pt = dict(html_by_pt or {})
        self.views_per_open = views_per_open

    def ensure_in_game(self, *, priority: str = "interactive") -> None:
        self.ensure_calls += 1

    def open_toplist_page(
        self,
        place: int = 0,
        *,
        point_type: str = "1",
        player_type: str = "1",
        priority: str = "interactive",
        force_get: bool = False,
    ) -> str:
        self.calls.append(
            {
                "place": place,
                "point_type": point_type,
                "player_type": player_type,
                "priority": priority,
                "force_get": force_get,
            }
        )
        PAGE_LEDGER.add(self.views_per_open, "toplist_read")
        return self.html_by_pt.get(str(point_type), "")

    def navigate_menu(self, action: str, *, priority: str = "normal") -> str:
        PAGE_LEDGER.add(1, "rank_watch")
        return self.html_by_pt.get("1", "")


def _make_bridge(tmp_path: Path, pg_dsn: str, client_factory: object) -> GameApiBridge:
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text('{"planner_mode": "priority", "operator_quiet_hours_utc": "00:00-23:59"}', encoding="utf-8")
    bridge = GameApiBridge(
        config_path=cfg_path,
        db_path=pg_dsn,
        log_dir=None,
        ensure_session_fn=lambda: None,
        client_factory=client_factory,
    )
    bridge.ctx.boot_monotonic = time.monotonic() - 10_000.0
    bridge.ctx.bot_control["paused"] = False
    return bridge


def _sample_toplist_html(*, point_type: str, place: int, name: str, points: str) -> str:
    opts = "\n".join(
        f'<option value="{c}"{" selected" if c == point_type else ""}>{c}</option>' for c in ("1", "2", "3", "4", "6")
    )
    return f"""
    <html><body>
      <select name="pointType">{opts}</select>
      <select name="place"><option value="{place}" selected>{place + 1}-{place + 100}</option></select>
      <table>
        <tr><th>Avatar</th><th>Rank</th><th>Name</th><th>Alliance</th><th>Points</th></tr>
        <tr><td></td><td>{place + 1}</td><td><div class="usercell"><a class="usercell-link">{name}</a></div></td><td>ALLY</td><td>{points}</td></tr>
      </table>
    </body></html>
    """


def test_toplist_read_validation_dry_run_and_browser_lock(pg_dsn: str, tmp_path: Path) -> None:
    """Validate parameter bounds and ensure ``dry_run=True`` avoids browser locking and DB writes."""
    registry = build_command_registry()
    client = _MockToplistClient()

    @contextmanager
    def _factory(_port: int):
        yield client

    bridge = _make_bridge(tmp_path, pg_dsn, _factory)
    lock = _TrackingLock()
    try:
        # Boot probation initially blocks dry-run readiness with 0 lock acquisitions.
        boot_dry = registry.dispatch(bridge._facade, {"command": "toplist_read"}, browser_lock=lock)
        assert boot_dry["allowed"] is False
        assert boot_dry["blocked_reason"] == "probation_active"
        assert lock.acquired == 0

        for bad in (
            {"command": "toplist_read", "point_type": 5},
            {"command": "toplist_read", "point_type": "7"},
            {"command": "toplist_read", "point_type": True},
            {"command": "toplist_read", "point_type": ""},
            {"command": "toplist_read", "place": 50},
            {"command": "toplist_read", "place": -100},
            {"command": "toplist_read", "dry_run": "yes"},
        ):
            with pytest.raises(ApiRequestError):
                registry.dispatch(bridge._facade, bad, browser_lock=lock)

        assert lock.acquired == 0
        after_boot = time.time() + 1_200.0
        with mock.patch("time.time", return_value=after_boot):
            dry = registry.dispatch(
                bridge._facade,
                {"command": "toplist_read", "point_type": 3, "place": 100},
                browser_lock=lock,
            )
        assert lock.acquired == 0
        assert client.calls == []
        assert dry["ok"] is True
        assert dry["dry_run"] is True
        assert dry["executed"] is False
        assert dry["allowed"] is True
        assert dry["point_type"] == "3"
        assert dry["point_type_label"] == "Building"
        assert dry["place"] == 100
        assert dry["max_page_views"] == 4
        assert dry["page_views_used"] == 0
        assert dry["stored_rows"] == 0
    finally:
        bridge.close()


def test_toplist_read_enforces_guards_and_page_view_limit_before_store(pg_dsn: str, tmp_path: Path) -> None:
    """Live ``toplist_read`` enforces gate/paused, probation, alert guards, and max 4 views/call."""
    PAGE_LEDGER.reset()
    registry = build_command_registry()
    client = _MockToplistClient(
        html_by_pt={"3": _sample_toplist_html(point_type="3", place=0, name="BuilderOne", points="123.456.789")},
        views_per_open=1,
    )

    @contextmanager
    def _factory(_port: int):
        yield client

    bridge = _make_bridge(tmp_path, pg_dsn, _factory)
    lock = _TrackingLock()
    after_boot = time.time() + 1_200.0
    try:
        with mock.patch("time.time", return_value=after_boot):
            # 1) Captcha / Login / Paused guards yield with 0 browser navs.
            bridge.ctx.bot_control["captcha_blocked"] = True
            with pytest.raises(AntiBotChallengeError):
                registry.dispatch(bridge._facade, {"command": "toplist_read", "dry_run": False}, browser_lock=lock)
            bridge.ctx.bot_control["captcha_blocked"] = False

            bridge.ctx.bot_control["login_blocked"] = True
            with pytest.raises(SpaceInvasionAuthError):
                registry.dispatch(bridge._facade, {"command": "toplist_read", "dry_run": False}, browser_lock=lock)
            bridge.ctx.bot_control["login_blocked"] = False

            bridge.ctx.bot_control["paused"] = True
            with pytest.raises(ApiRequestError) as exc_paused:
                registry.dispatch(bridge._facade, {"command": "toplist_read", "dry_run": False}, browser_lock=lock)
            assert exc_paused.value.error_code == "automation_paused"
            bridge.ctx.bot_control["paused"] = False

            # 2) Probation guard blocks live call.
            assert bridge.ctx.db is not None
            bridge.ctx.db.record_runtime_event("gate_cleared", source="test", ts=after_boot - 60.0)
            with pytest.raises(ApiRequestError) as exc_prob:
                registry.dispatch(bridge._facade, {"command": "toplist_read", "dry_run": False}, browser_lock=lock)
            assert exc_prob.value.error_code == "probation_active"

        # Advance wall clock past post-gate probation & check open attack alert.
        after_prob = after_boot + 3_600.0
        with mock.patch("time.time", return_value=after_prob):
            bridge.ctx.last_state = GameState(
                universe_id=1,
                user_id=2,
                nickname="Hero",
                planets=(),
                active_planet_id=0,
                timestamp=after_prob,
                fleet_alerts=(
                    FleetAlert(summary="Attack!", hostile=True, mission="ATTACK", arrival_ts=after_prob + 300.0),
                ),
            )
            with pytest.raises(ApiRequestError) as exc_alert:
                registry.dispatch(bridge._facade, {"command": "toplist_read", "dry_run": False}, browser_lock=lock)
            assert exc_alert.value.error_code == "hostile_alert_active"
            assert client.calls == []

            # Clear alert, test rate-limit cooldown guard.
            bridge.ctx.last_state = None
            bridge.ctx.record_rate_limit(30.0)
            with pytest.raises(RateLimitError):
                registry.dispatch(bridge._facade, {"command": "toplist_read", "dry_run": False}, browser_lock=lock)
            bridge.ctx.page_limiter.reset()

            # 3) Over-budget page views (>4) abort before storing into PostgreSQL.
            client.views_per_open = 5
            with pytest.raises(ApiRequestError) as exc_views:
                registry.dispatch(
                    bridge._facade,
                    {"command": "toplist_read", "point_type": 3, "place": 0, "dry_run": False},
                    browser_lock=lock,
                )
            assert exc_views.value.error_code == "page_view_budget_exceeded"
            assert bridge.ctx.db.get_toplist_latest_day_utc(point_type="3") == ""

            # 4) Point-type mismatch in returned HTML aborts without corrupting DB.
            client.views_per_open = 1
            client.html_by_pt["3"] = _sample_toplist_html(point_type="1", place=0, name="WrongCat", points="999")
            with pytest.raises(ApiRequestError) as exc_mm:
                registry.dispatch(
                    bridge._facade,
                    {"command": "toplist_read", "point_type": 3, "place": 0, "dry_run": False},
                    browser_lock=lock,
                )
            assert exc_mm.value.error_code == "toplist_point_type_mismatch"
            assert bridge.ctx.db.get_toplist_latest_day_utc(point_type="3") == ""

            # 5) Successful Building read bypasses quiet_hours (operator manual read!) and stays isolated from daily Total.
            client.html_by_pt["3"] = _sample_toplist_html(
                point_type="3", place=0, name="BuilderOne", points="123.456.789"
            )
            res = registry.dispatch(
                bridge._facade,
                {"command": "toplist_read", "point_type": 3, "place": 0, "dry_run": False},
                browser_lock=lock,
            )
            assert res["executed"] is True
            assert res["point_type"] == "3"
            assert res["stored_rows"] == 1
            assert res["entries"] == [{"rank": 1, "name": "BuilderOne", "alliance": "ALLY", "points": 123_456_789}]
            assert client.calls[-1]["force_get"] is True
            assert bridge.ctx.db.get_toplist_latest_day_utc(point_type="1") == ""

            # 6) Daily Total crawler runs independently on point_type="1" once quiet hours pass.
            open_ts = after_prob + 86_400.0
            bridge.ctx.strategy_config = bridge.ctx.strategy_config.__class__(operator_quiet_hours_utc="")
            client.html_by_pt["1"] = _FIXTURE_PATH.read_text(encoding="utf-8")
            assert sync_rank_watch_if_due(bridge.ctx, client, None, priority="normal", now_ts=open_ts) is True
            assert len(bridge.ctx.db.get_toplist_watch_samples(point_type="1", window_days=5, now_ts=open_ts)) == 100
    finally:
        PAGE_LEDGER.reset()
        bridge.close()


def test_toplist_nav_uses_get_url_when_point_type_non_default_and_place_zero() -> None:
    """``open_toplist_page(..., force_get=True)`` with ``point_type='3', place=0`` uses GET URL, not menu click."""
    opened_urls: list[str] = []
    menu_clicks: list[str] = []
    paced: list[str] = []

    limiter = PageViewLimiter(max_views_per_minute=0, min_delay_range=(0.0, 0.0))
    limiter.acquire = lambda *, cost=1, priority="normal", **kw: paced.append(priority) or 0.0  # type: ignore[method-assign]
    client = GameBrowserClient(object(), page_limiter=limiter)  # type: ignore[arg-type]
    client._resolve_sid_query = lambda: "sid=abc123"  # type: ignore[method-assign]
    client._build_internal_url = lambda query: f"https://unit.example/indexInternal.es?{query}"  # type: ignore[method-assign]
    client._open_frame_url_with_retry = lambda target_url, *, expected_action, frame_id="F_Hauptframe": (  # type: ignore[method-assign]
        opened_urls.append(target_url) or f"<html>{expected_action}</html>"
    )
    client._frames.navigate_menu = lambda action, **kw: menu_clicks.append(action) or f"<html>{action}</html>"  # type: ignore[method-assign]

    out = client.open_toplist_page(place=0, point_type="3", player_type="1", priority="interactive", force_get=True)
    assert out == "<html>internalToplist</html>"
    assert menu_clicks == []
    assert paced == ["interactive"]
    assert opened_urls == [
        "https://unit.example/indexInternal.es?action=internalToplist&playerType=1&pointType=3&place=0&sid=abc123"
    ]
