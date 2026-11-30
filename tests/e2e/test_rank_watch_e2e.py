"""End-to-end verification of guarded UTC-daily ``rank_watch`` crawling and ranking payload delivery."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest import mock

import pytest
import requests

from backend.core.config import StrategyConfig
from backend.core.model import FleetAlert, GameState
from backend.core.page_purpose import PAGE_LEDGER
from backend.runtime.bridge import rank_watch as rank_watch_mod
from backend.runtime.bridge.rank_watch import get_rank_watch_status, sync_rank_watch_if_due
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _make_toplist_pages(day_offset_pts: int) -> dict[int, list[dict[str, object]]]:
    page0: list[dict[str, object]] = [
        {
            "rank": rk,
            "name": f"Top{rk}",
            "alliance": "TOP" if rk <= 10 else "",
            "points": 1_000_000 - rk * 1_000 + day_offset_pts * (3 if rk == 1 else 1),
        }
        for rk in range(1, 101)
    ]
    # Rank 215 puts us on place=200 (ranks 201..300), including 205..214 right above us.
    page200: list[dict[str, object]] = [
        {
            "rank": rk,
            "name": f"Player{rk}",
            "alliance": "MID",
            "points": 500_000 + (300 - rk) * 1_000 + day_offset_pts,
        }
        for rk in range(201, 301)
    ]
    return {0: page0, 200: page200}


@pytest.mark.usefixtures("pg_dsn")
def test_e2e_rank_watch_guards_two_page_views_purpose_and_ranking_payload() -> None:
    """Verify quiet hours / probation / alert / UTC-day dedup guards and 2-page ``rank_watch`` crawl."""
    day1_quiet_ts = datetime(2026, 11, 28, 3, 0, 0, tzinfo=timezone.utc).timestamp()
    day1_open_ts = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    day1_elig_ts = day1_open_ts + 20.0 * 60.0
    day2_open_ts = day1_elig_ts + 86_400.0

    clock = FakeClock(day1_quiet_ts)
    server = FakeSpaceInvasionServer(
        clock=clock,
        account_points=580_000,
        account_rank=215,
        toplist_pages=_make_toplist_pages(day_offset_pts=0),
    )
    cfg = StrategyConfig(
        operator_quiet_hours_utc="01:00-06:00",
        gate_probation_minutes=15,
    )

    PAGE_LEDGER.reset()
    with E2ETestHarness(server=server, clock=clock, config=cfg) as h:
        assert h.bridge is not None
        assert h.bridge.ctx.db is not None
        client_factory = h.bridge.ctx.client_factory
        debug_port = h.bridge.ctx.debug_port

        # 1) Inside boot probation (0m < 10m) & quiet hours (03:00Z): skipped with 0 page views.
        with h.bridge.ctx.tracked_browser_lock:
            with client_factory(debug_port) as client:
                assert (
                    sync_rank_watch_if_due(h.bridge.ctx, client, h.bridge.ctx.last_state, now_ts=clock.time()) is False
                )

        # Advance past boot probation (11m) while STILL inside quiet hours (03:11Z): still blocked.
        clock.advance(11.0 * 60.0)
        with h.bridge.ctx.tracked_browser_lock:
            with client_factory(debug_port) as client:
                assert (
                    sync_rank_watch_if_due(h.bridge.ctx, client, h.bridge.ctx.last_state, now_ts=clock.time()) is False
                )
        assert PAGE_LEDGER.snapshot()["by_purpose"].get("rank_watch", 0) == 0

        # 2) Move outside quiet hours (12:00Z), but open hostile alert blocks sync.
        clock.advance(day1_open_ts - clock.time())
        with h.bridge.ctx.tracked_browser_lock:
            with client_factory(debug_port) as client:
                alert_state = GameState(
                    universe_id=server.universe_id,
                    user_id=server.user_id,
                    nickname=server.nickname,
                    timestamp=day1_open_ts,
                    planets=(),
                    active_planet_id=0,
                    account_points=580_000,
                    account_rank=215,
                    fleet_alerts=(
                        FleetAlert(
                            summary="Incoming Attack",
                            hostile=True,
                            mission="ATTACK",
                            arrival_ts=day1_open_ts + 600.0,
                        ),
                    ),
                )
                assert sync_rank_watch_if_due(h.bridge.ctx, client, alert_state, now_ts=clock.time()) is False
        assert PAGE_LEDGER.snapshot()["by_purpose"].get("rank_watch", 0) == 0

        # 2b) Post-gate probation (< 15m after gate_cleared) blocks sync with 0 views.
        h.bridge.ctx.db.record_runtime_event("gate_cleared", source="test", ts=day1_open_ts - 120.0)
        with h.bridge.ctx.tracked_browser_lock:
            with client_factory(debug_port) as client:
                assert (
                    sync_rank_watch_if_due(h.bridge.ctx, client, h.bridge.ctx.last_state, now_ts=day1_open_ts) is False
                )
        assert PAGE_LEDGER.snapshot()["by_purpose"].get("rank_watch", 0) == 0

        # 3) Eligible tick on Day 1 UTC after post-gate probation clears -> exact 2 page views under `rank_watch`.
        clock.advance(day1_elig_ts - clock.time())
        h.bridge.ctx.db.record_state_snapshot(
            GameState(
                universe_id=server.universe_id,
                user_id=server.user_id,
                nickname=server.nickname,
                timestamp=day1_elig_ts,
                planets=(),
                active_planet_id=0,
                account_points=580_000,
                account_rank=215,
            )
        )
        views_before = len(server.page_view_log)
        with mock.patch.object(rank_watch_mod, "time", clock):
            resp = requests.post(f"{h.base_url}/command", json={"command": "tick_once"}, timeout=15)
        assert resp.status_code == 200
        rw_pages = [v for v in server.page_view_log[views_before:] if "internalToplist" in str(v.get("url") or "")]
        assert len(rw_pages) == 2
        assert "place=200" in str(rw_pages[1]["url"])
        assert PAGE_LEDGER.snapshot()["by_purpose"].get("rank_watch") == 2

        st_d1 = get_rank_watch_status(h.bridge.ctx)
        assert st_d1["day_utc"] == "2026-11-28"
        assert st_d1["pages_read"] == 2
        assert st_d1["targets_stored"] == 200

        # 4) Same UTC day repeat check skips immediately (still 2 views total).
        clock.advance(3600.0)
        with h.bridge.ctx.tracked_browser_lock:
            with client_factory(debug_port) as client:
                assert (
                    sync_rank_watch_if_due(h.bridge.ctx, client, h.bridge.ctx.last_state, now_ts=clock.time()) is False
                )
        assert PAGE_LEDGER.snapshot()["by_purpose"].get("rank_watch") == 2

        # 5) Next UTC day (+24h exact): top1 gained +3,000, bench/ahead gained +1,000, our account gained +5,000!
        clock.advance(day2_open_ts - clock.time())
        server.account_points = 585_000
        server.toplist_pages = _make_toplist_pages(day_offset_pts=1_000)
        with mock.patch.object(rank_watch_mod, "time", clock):
            with h.bridge.ctx.tracked_browser_lock:
                with client_factory(debug_port) as client:
                    snap2 = client.read_full_snapshot(
                        include_buildings=False, include_research=False, include_shipyard=False
                    )
                    h.bridge.ctx.rank_samples = [
                        {
                            "ts": day1_elig_ts,
                            "server_points": 580_000,
                            "server_rank": 215,
                            "estimated_points": 580_000.0,
                        },
                        {
                            "ts": day2_open_ts,
                            "server_points": 585_000,
                            "server_rank": 215,
                            "estimated_points": 585_000.0,
                        },
                    ]
                    assert sync_rank_watch_if_due(h.bridge.ctx, client, snap2, now_ts=day2_open_ts) is True
        assert PAGE_LEDGER.snapshot()["by_purpose"].get("rank_watch") == 4

        h.bridge.ctx.last_state = GameState(
            universe_id=server.universe_id,
            user_id=server.user_id,
            nickname=server.nickname,
            timestamp=day2_open_ts,
            planets=(),
            active_planet_id=0,
            account_points=585_000,
            account_rank=215,
        )
        h.bridge.ctx.invalidate_dashboard_cache()
        h.bridge.publish_snapshot()
        dash = requests.get(f"{h.base_url}/dashboard?refresh=0", timeout=10).json()
        rw = dash["ranking"]["rank_watch"]
        assert rw["our_rank"] == 215
        assert rw["our_gain_per_day"] == 5_000.0
        assert [r["rank"] for r in rw["benchmarks"]] == [1, 10, 50, 100]
        assert [r["rank"] for r in rw["ahead"]] == list(range(205, 215))

        by_rk = {r["rank"]: r for r in rw["targets"]}
        assert by_rk[10]["gain_per_day"] == 1_000.0
        # Gap = 991,000 - 585,000 = 406,000; net = 4,000/d -> 101.5d -> 2027-03-11
        assert by_rk[10]["pass_date"] == "2027-03-11"
        assert by_rk[214]["points"] == 587_000
        assert by_rk[214]["gain_per_day"] == 1_000.0
        # Gap = 587,000 - 585,000 = 2,000; net = 4,000/d -> 0.5d -> 2026-11-30
        assert by_rk[214]["pass_date"] == "2026-11-30"


@pytest.mark.usefixtures("pg_dsn")
def test_e2e_toplist_read_operator_command_categories_and_guards() -> None:
    """E2E ``toplist_read`` uses ordinary GET navigation, honors guards & <=4 views, and stores ``point_type``."""
    PAGE_LEDGER.reset()
    base_ts = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    clock = FakeClock(base_ts - 1_200.0)
    building_p0 = [
        {"rank": rk, "name": f"Builder{rk}", "alliance": "BLD", "points": 900_000 - rk * 500} for rk in range(1, 101)
    ]
    research_p100 = [
        {"rank": rk, "name": f"Scholar{rk}", "alliance": "RES", "points": 400_000 - rk * 200} for rk in range(101, 201)
    ]
    server = FakeSpaceInvasionServer(
        clock=clock,
        toplist_pages=_make_toplist_pages(day_offset_pts=0),
        toplist_pages_by_type={
            "1": _make_toplist_pages(day_offset_pts=0),
            "3": {0: building_p0},
            "4": {100: research_p100},
        },
        account_points=580_000,
        account_rank=215,
    )
    harness = E2ETestHarness(server=server, clock=clock, config=StrategyConfig(gate_probation_minutes=15))
    try:
        with harness as h:
            clock.advance(1_200.0)
            assert h.bridge is not None

            # 1) Dry-run returns preview without browser hits or DB writes.
            views_before_dry = len(server.page_view_log)
            dry_resp = requests.post(
                f"{h.base_url}/command",
                json={"command": "toplist_read", "point_type": 3, "place": 0},
                timeout=15,
            )
            assert dry_resp.status_code == 200
            dry_body = dry_resp.json()
            assert dry_body["dry_run"] is True
            assert dry_body["executed"] is False
            assert dry_body["allowed"] is True
            assert dry_body["point_type"] == "3"
            assert dry_body["point_type_label"] == "Building"
            assert dry_body["place"] == 0
            assert dry_body["page_views_used"] == 0
            assert dry_body["stored_rows"] == 0
            assert len(server.page_view_log) == views_before_dry

            # 2) Live execution (Building, place=0) uses GET with pointType=3&place=0, <=4 page views, stores point_type="3".
            views_before_bld = len(server.page_view_log)
            live_bld = requests.post(
                f"{h.base_url}/command",
                json={"command": "toplist_read", "point_type": 3, "place": 0, "dry_run": False},
                timeout=15,
            )
            assert live_bld.status_code == 200
            bld_body = live_bld.json()
            assert bld_body["executed"] is True
            assert bld_body["point_type"] == "3"
            assert bld_body["stored_rows"] == 100
            assert 1 <= int(bld_body["page_views_used"]) <= 4
            assert bld_body["entries"][0]["name"] == "Builder1"
            bld_urls = [str(v.get("url") or "") for v in server.page_view_log[views_before_bld:]]
            assert any("pointType=3" in u and "place=0" in u for u in bld_urls)

            # 3) Live execution (Research, place=100) uses GET with pointType=4&place=100 on the same UTC day.
            views_before_res = len(server.page_view_log)
            live_res = requests.post(
                f"{h.base_url}/command",
                json={"command": "toplist_read", "point_type": "4", "place": 100, "dry_run": False},
                timeout=15,
            )
            assert live_res.status_code == 200
            res_body = live_res.json()
            assert res_body["point_type"] == "4"
            assert res_body["actual_place"] == 100
            assert res_body["stored_rows"] == 100
            assert 1 <= int(res_body["page_views_used"]) <= 4
            assert res_body["entries"][0]["rank"] == 101
            assert res_body["entries"][0]["name"] == "Scholar101"
            res_urls = [str(v.get("url") or "") for v in server.page_view_log[views_before_res:]]
            assert any("pointType=4" in u and "place=100" in u for u in res_urls)

            # Daily Total watch remains completely independent and still sees zero Total rows for today yet.
            assert h.bridge.ctx.db is not None
            assert h.bridge.ctx.db.get_toplist_latest_day_utc(point_type="1") == ""
            assert h.bridge.ctx.db.get_toplist_latest_day_utc(point_type="3") == "2026-11-29"
            assert h.bridge.ctx.db.get_toplist_latest_day_utc(point_type="4") == "2026-11-29"
            bld_samples = h.bridge.ctx.db.get_toplist_watch_samples(point_type="3", window_days=5, now_ts=clock.time())
            assert len(bld_samples) == 100
            assert bld_samples[0].name == "Builder1"

            # 4) Probation guard blocks live call with HTTP 400/409 and zero page views.
            h.bridge.ctx.db.record_runtime_event("gate_cleared", source="test", ts=clock.time() - 60.0)
            views_before_prob = len(server.page_view_log)
            prob_resp = requests.post(
                f"{h.base_url}/command",
                json={"command": "toplist_read", "point_type": 2, "place": 0, "dry_run": False},
                timeout=15,
            )
            assert prob_resp.status_code == 400
            assert "probation" in str(prob_resp.json().get("error") or "").lower()
            assert len(server.page_view_log) == views_before_prob
    finally:
        PAGE_LEDGER.reset()
