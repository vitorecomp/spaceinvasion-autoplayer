"""Unit tests for the guarded operator ``toplist_read`` API command and GET navigation."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import time
from unittest import mock

import pytest

from backend.core.model import FleetAlert, GameState
from backend.core.page_purpose import PAGE_LEDGER
from backend.core.rank_watch import utc_day_key
from backend.db.store import DatabaseStore
from backend.parsing.toplist import ToplistPage
from backend.runtime.api.handlers import build_command_registry
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.rank_watch import (
    DAILY_RETRY_COOLDOWN_SECONDS,
    MAX_DAILY_SYNC_ATTEMPTS,
    get_rank_watch_status,
    is_rank_watch_sync_due,
    store_parsed_toplist_page,
    sync_rank_watch_if_due,
)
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


def _page_with_range_html(*, point_type: str = "1", place: int, start_rank: int, prefix: str) -> str:
    place_opts = "\n".join(
        f'<option value="{p}"{" selected" if p == place else ""}>{p + 1}-{p + 100}</option>' for p in (0, 100, 200)
    )
    pt_opts = "\n".join(
        f'<option value="{c}"{" selected" if c == point_type else ""}>{c}</option>' for c in ("1", "2", "3", "4", "6")
    )
    rows = "\n".join(
        f'<tr><td></td><td>{start_rank + idx}</td><td><div class="usercell"><a class="usercell-link">{prefix}{start_rank + idx}</a></div></td><td>ALLY</td><td>{1_000_000 - (start_rank + idx) * 100}</td></tr>'
        for idx in range(5)
    )
    return f"""
    <html><body>
      <select name="pointType">{pt_opts}</select>
      <select name="place">{place_opts}</select>
      <table>
        <tr><th>Avatar</th><th>Rank</th><th>Name</th><th>Alliance</th><th>Points</th></tr>
        {rows}
      </table>
    </body></html>
    """


def test_toplist_read_out_of_range_clamped_to_page_zero_stores_actual_place(pg_dsn: str, tmp_path: Path) -> None:
    """When server answers an out-of-range ``place`` with page 0, DB stores ``page_place=0``."""
    PAGE_LEDGER.reset()
    registry = build_command_registry()
    client = _MockToplistClient(
        html_by_pt={"1": _page_with_range_html(point_type="1", place=0, start_rank=1, prefix="Leader")},
        views_per_open=1,
    )

    @contextmanager
    def _factory(_port: int):
        yield client

    cfg_path = tmp_path / "cfg_oob.json"
    cfg_path.write_text('{"planner_mode": "priority", "operator_quiet_hours_utc": ""}', encoding="utf-8")
    bridge = GameApiBridge(
        config_path=cfg_path,
        db_path=pg_dsn,
        log_dir=None,
        ensure_session_fn=lambda: None,
        client_factory=_factory,
    )
    bridge.ctx.boot_monotonic = time.monotonic() - 10_000.0
    bridge.ctx.bot_control["paused"] = False
    lock = _TrackingLock()
    day_ts = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    try:
        with mock.patch("time.time", return_value=day_ts):
            res = registry.dispatch(
                bridge._facade,
                {"command": "toplist_read", "point_type": 1, "place": 500, "dry_run": False},
                browser_lock=lock,
            )
        assert res["place"] == 500
        assert res["actual_place"] == 0
        with DatabaseStore.from_dsn(pg_dsn, pool_size=1, max_overflow=0) as store:
            with store.repositories() as repos:
                stored = repos.toplist.list_day_entries(utc_day_key(day_ts), point_type="1")
        assert len(stored) == 5
        assert {row.page_place for row in stored} == {0}
    finally:
        PAGE_LEDGER.reset()
        bridge.close()


def test_rank_watch_daily_coverage_independent_of_manual_reads_and_retries_missing_page2(
    pg_dsn: str,
    tmp_path: Path,
) -> None:
    """Manual Total ``toplist_read`` or partial page-2 failure never blocks daily ``rank_watch`` from fetching missing pages."""
    PAGE_LEDGER.reset()
    registry = build_command_registry()
    html_p0 = _page_with_range_html(point_type="1", place=0, start_rank=1, prefix="Top")
    html_p200 = _page_with_range_html(point_type="1", place=200, start_rank=201, prefix="Near")

    class _PartialFailClient(_MockToplistClient):
        def __init__(self) -> None:
            super().__init__(html_by_pt={"1": html_p0}, views_per_open=1)
            self.nav_calls = 0
            self.fail_page2 = False

        def navigate_menu(self, action: str, *, priority: str = "normal") -> str:
            self.nav_calls += 1
            return super().navigate_menu(action, priority=priority)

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
            PAGE_LEDGER.add(1, "toplist_read" if force_get else "rank_watch")
            if place == 200 and self.fail_page2:
                raise TimeoutError("transient timeout on page 2")
            return html_p200 if int(place) == 200 else html_p0

    client = _PartialFailClient()

    @contextmanager
    def _factory(_port: int):
        yield client

    cfg_path = tmp_path / "cfg_cov.json"
    cfg_path.write_text('{"planner_mode": "priority", "operator_quiet_hours_utc": ""}', encoding="utf-8")
    bridge = GameApiBridge(
        config_path=cfg_path,
        db_path=pg_dsn,
        log_dir=None,
        ensure_session_fn=lambda: None,
        client_factory=_factory,
    )
    bridge.ctx.boot_monotonic = time.monotonic() - 10_000.0
    bridge.ctx.bot_control["paused"] = False
    lock = _TrackingLock()
    day_ts = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    state_215 = GameState(
        universe_id=1,
        user_id=2,
        nickname="Hero",
        planets=(),
        active_planet_id=0,
        timestamp=day_ts,
        account_points=500_000,
        account_rank=215,
    )
    try:
        # 1) Operator reads page 0 of Total (`point_type=1`) manually -> DB latest_day_utc == today, yet daily watch remains due!
        with mock.patch("time.time", return_value=day_ts):
            manual = registry.dispatch(
                bridge._facade,
                {"command": "toplist_read", "point_type": 1, "place": 0, "dry_run": False},
                browser_lock=lock,
            )
        assert manual["stored_rows"] == 5
        assert bridge.ctx.db is not None
        assert bridge.ctx.db.get_toplist_latest_day_utc(point_type="1") == "2026-11-30"
        due1, rsn1, _ = is_rank_watch_sync_due(bridge.ctx, state_215, now_ts=day_ts + 60.0)
        assert due1 is True
        assert rsn1 == "due"

        # 2) Daily watch Attempt 1 succeeds on page 0 and fails on page 200 -> partial status, still due for missing page 200!
        client.fail_page2 = True
        assert sync_rank_watch_if_due(bridge.ctx, client, state_215, now_ts=day_ts + 120.0) is True
        st_partial = get_rank_watch_status(bridge.ctx)
        assert st_partial["day_utc"] == ""
        assert st_partial["pages_read"] == 1
        assert "missing_200" in str(st_partial["last_result"])
        assert client.nav_calls == 1

        # Simulate process restart: cooldown blocks immediate retry; after cooldown only missing page 200 retries.
        bridge.close()
        bridge = GameApiBridge(
            config_path=cfg_path,
            db_path=pg_dsn,
            log_dir=None,
            ensure_session_fn=lambda: None,
            client_factory=_factory,
        )
        bridge.ctx.boot_monotonic = time.monotonic() - 10_000.0
        bridge.ctx.bot_control["paused"] = False

        due_cool, rsn_cool, _ = is_rank_watch_sync_due(bridge.ctx, state_215, now_ts=day_ts + 180.0)
        assert due_cool is False
        assert rsn_cool == "retry_cooldown_active"
        assert sync_rank_watch_if_due(bridge.ctx, client, state_215, now_ts=day_ts + 180.0) is False

        retry_ts = day_ts + 120.0 + DAILY_RETRY_COOLDOWN_SECONDS
        due2, rsn2, _ = is_rank_watch_sync_due(bridge.ctx, state_215, now_ts=retry_ts)
        assert due2 is True
        assert rsn2 == "due_missing_pages"

        client.fail_page2 = False
        assert sync_rank_watch_if_due(bridge.ctx, client, state_215, now_ts=retry_ts) is True
        assert client.nav_calls == 1
        st_done = get_rank_watch_status(bridge.ctx)
        assert st_done["day_utc"] == "2026-11-30"
        assert st_done["pages_read"] == 2
        assert st_done["targets_stored"] == 10
        assert str(st_done["last_result"]).startswith("ok:2p/")

        # 3) Repeat tick on same UTC day skips now that all required pages are covered.
        due3, rsn3, _ = is_rank_watch_sync_due(bridge.ctx, state_215, now_ts=retry_ts + 1200.0)
        assert due3 is False
        assert rsn3 == "already_synced_today_utc"
    finally:
        PAGE_LEDGER.reset()
        bridge.close()


def test_rank_watch_daily_attempt_cap_and_cooldown_prevent_retry_loop(pg_dsn: str, tmp_path: Path) -> None:
    """Permanently failing page 1 or page 2 stops after ``MAX_DAILY_SYNC_ATTEMPTS`` across restarts."""
    PAGE_LEDGER.reset()
    html_p0 = _page_with_range_html(point_type="1", place=0, start_rank=1, prefix="Top")

    class _PermanentFailClient(_MockToplistClient):
        def __init__(self) -> None:
            super().__init__(html_by_pt={"1": ""}, views_per_open=1)
            self.nav_calls = 0
            self.p2_calls = 0
            self.p1_html = ""
            self.p2_html = ""

        def navigate_menu(self, action: str, *, priority: str = "normal") -> str:
            self.nav_calls += 1
            PAGE_LEDGER.add(1, "rank_watch")
            return self.p1_html

        def open_toplist_page(
            self,
            place: int = 0,
            *,
            point_type: str = "1",
            player_type: str = "1",
            priority: str = "interactive",
            force_get: bool = False,
        ) -> str:
            self.p2_calls += 1
            PAGE_LEDGER.add(1, "rank_watch")
            return self.p2_html

    @contextmanager
    def _factory(_port: int):
        yield client

    client = _PermanentFailClient()
    cfg_path = tmp_path / "cfg_cap.json"
    cfg_path.write_text('{"planner_mode": "priority", "operator_quiet_hours_utc": ""}', encoding="utf-8")

    def _new_bridge() -> GameApiBridge:
        br = GameApiBridge(
            config_path=cfg_path,
            db_path=pg_dsn,
            log_dir=None,
            ensure_session_fn=lambda: None,
            client_factory=_factory,
        )
        br.ctx.boot_monotonic = time.monotonic() - 10_000.0
        br.ctx.bot_control["paused"] = False
        return br

    day1_ts = datetime(2026, 11, 30, 8, 0, 0, tzinfo=timezone.utc).timestamp()
    state_215 = GameState(
        universe_id=1,
        user_id=2,
        nickname="Hero",
        planets=(),
        active_planet_id=0,
        timestamp=day1_ts,
        account_points=500_000,
        account_rank=215,
    )
    bridge = _new_bridge()
    try:
        # Empty-page safety check for store_parsed_toplist_page (must never IndexError).
        empty_page = ToplistPage(point_type="1", player_type="1", place=0, place_options=(), entries=())
        assert (
            store_parsed_toplist_page(bridge.ctx, empty_page, day_utc="2026-11-30", fallback_place=200, ts=day1_ts) == 0
        )

        # Case A: Permanently empty page 1 burns at most MAX_DAILY_SYNC_ATTEMPTS (3) per UTC day.
        for idx in range(MAX_DAILY_SYNC_ATTEMPTS):
            ts_try = day1_ts + idx * (DAILY_RETRY_COOLDOWN_SECONDS + 10.0)
            assert sync_rank_watch_if_due(bridge.ctx, client, state_215, now_ts=ts_try) is False
            due_mid, rsn_mid, _ = is_rank_watch_sync_due(bridge.ctx, state_215, now_ts=ts_try + 30.0)
            assert due_mid is False
            assert rsn_mid == (
                "daily_attempt_cap_reached" if idx + 1 >= MAX_DAILY_SYNC_ATTEMPTS else "retry_cooldown_active"
            )
        assert client.nav_calls == MAX_DAILY_SYNC_ATTEMPTS

        # Survives restart and remains capped with zero extra views for the rest of the UTC day.
        bridge.close()
        bridge = _new_bridge()
        after_cap_ts = day1_ts + 5 * (DAILY_RETRY_COOLDOWN_SECONDS + 10.0)
        due_cap, rsn_cap, _ = is_rank_watch_sync_due(bridge.ctx, state_215, now_ts=after_cap_ts)
        assert due_cap is False
        assert rsn_cap == "daily_attempt_cap_reached"
        assert sync_rank_watch_if_due(bridge.ctx, client, state_215, now_ts=after_cap_ts) is False
        assert client.nav_calls == MAX_DAILY_SYNC_ATTEMPTS

        # Case B: Next UTC day resets budget; page 1 succeeds, server clamps page 2 to page 0 -> capped cleanly at 3 total.
        day2_ts = day1_ts + 86_400.0
        client.nav_calls = 0
        client.p2_calls = 0
        client.p1_html = html_p0
        client.p2_html = html_p0  # server returns page 0 instead of 200 (partial: missing 200)
        assert sync_rank_watch_if_due(bridge.ctx, client, state_215, now_ts=day2_ts) is True
        for idx in range(1, MAX_DAILY_SYNC_ATTEMPTS):
            ts_try = day2_ts + idx * (DAILY_RETRY_COOLDOWN_SECONDS + 10.0)
            assert sync_rank_watch_if_due(bridge.ctx, client, state_215, now_ts=ts_try) is True
        assert client.nav_calls == 1
        assert client.p2_calls == MAX_DAILY_SYNC_ATTEMPTS
        due_d2_cap, rsn_d2_cap, _ = is_rank_watch_sync_due(
            bridge.ctx, state_215, now_ts=day2_ts + 4 * (DAILY_RETRY_COOLDOWN_SECONDS + 10.0)
        )
        assert due_d2_cap is False
        assert rsn_d2_cap == "daily_attempt_cap_reached"
        assert (
            sync_rank_watch_if_due(
                bridge.ctx, client, state_215, now_ts=day2_ts + 4 * (DAILY_RETRY_COOLDOWN_SECONDS + 10.0)
            )
            is False
        )
        assert client.p2_calls == MAX_DAILY_SYNC_ATTEMPTS
    finally:
        PAGE_LEDGER.reset()
        bridge.close()
