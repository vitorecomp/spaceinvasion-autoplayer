"""Hermetic unit + PostgreSQL regressions for `state-fast-2`: caching, token scope, F_Navi, and SQL parity."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import math
from types import SimpleNamespace

from sqlalchemy import event

from backend.combat.debris_targets import select_ranked_debris_indices
from backend.combat.flight import estimate_resource_per_hour
from backend.combat.target_discovery import rank_and_filter_raid_targets
from backend.core.coords import flight_time_factor_parts
from backend.core.model import Resources
from backend.db.models import (
    ActionHistory,
    ColonyCandidateHot,
    PlanEvalSample,
    PlanetSnapshot,
    RankSnapshot,
    SpyReportRecord,
    SpyTarget,
)
from backend.db.queries import query_colony_candidates, query_full_history_summary, query_raid_stats_detailed
from backend.db.queries._blocked_targets import query_blocked_targets_map
from backend.db.queries._colony_escape_reserve import (
    query_colony_escape_reserve_payloads,
    query_colony_peak_mks_24h,
)
from backend.db.queries._hub_lender import query_hub_lender_payloads_24h
from backend.db.queries._shipyard_ledger import query_shipyard_orders_72h
from backend.db.queries._slot_saturation import query_slot_saturation_48h
from backend.db.queries._slot_yardstick import query_slot_yardstick_history_24h
from backend.db.queries._telemetry_summary_parts import (
    summarize_planet_snapshots,
    summarize_rank_snapshots,
    summarize_spy_targets,
)
from backend.db.repos._helpers import spice_equivalent_from_counts
from backend.db.store import DatabaseStore
from backend.parsing.models import InboxMessage, SpyReport
from backend.runtime._lock_timing import (
    format_state_timing_note,
    note_state_cache_stats,
    state_read_timing_scope,
)
from backend.runtime.bridge import merchant_status as merchant_mod
from backend.runtime.bridge._alien_status import sync_alien_status_if_due
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from backend.runtime.bridge._lock_timing import format_state_timing_note as bridge_format_note
from backend.runtime.bridge._state_helpers import refresh_raid_targets_for_ctx
from backend.session.client import GameBrowserClient, PageFramesSnapshot
from backend.session.client._frames_inspect import CapturedFrame
from tests.e2e.harness import E2ETestHarness, FakeClock
from tests.goldens.api_scenario import build_config, build_planets, build_server
from tests.goldens.scenarios import GOLDEN_EPOCH


@contextmanager
def _sql_counter(store: DatabaseStore) -> Iterator[list[int]]:
    counts = [0]

    def _on_exec(*_args: object, **_kwargs: object) -> None:
        counts[0] += 1

    event.listen(store.engine, "before_cursor_execute", _on_exec)
    try:
        yield counts
    finally:
        event.remove(store.engine, "before_cursor_execute", _on_exec)


def test_http_slow_get_split_fields_and_miss_preservation() -> None:
    """`format_state_timing_note` includes split timings/counters and preserves `rs_hit=0` after any miss."""
    assert bridge_format_note is format_state_timing_note
    with state_read_timing_scope() as rec:
        rec.attach_s, rec.rs_sql_s, rec.san_s, rec.enc_s = 0.012, 0.034, 0.005, 0.002
        note_state_cache_stats(rt_hit=True, rs_hit=False, rs_sub_hits=17, rs_sub_misses=2)
        note_state_cache_stats(rs_hit=True)
        note = format_state_timing_note(rec)

    assert "attach_ms=12.0" in note
    assert "rs_sql_ms=34.0" in note
    assert "san_ms=5.0" in note
    assert "enc_ms=2.0" in note
    assert "rt_hit=1 rs_hit=0 rs_sub_hits=17 rs_sub_misses=2" in note


def test_token_scoping_own_xids_and_per_target_raid_stats_parity(pg_dsn: str) -> None:
    """Non-telemetry meta/events/ops/notifications preserve tokens and own PG XIDs stay free of ext bumps."""
    with DatabaseStore.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as store:
        gw = RuntimeDatabaseGateway(store, run_startup_maintenance=False)
        tel0, raid0 = gw.telemetry_change_token(), gw.raid_targets_change_token()

        for key, val in (
            ("hub_truth_hold", {"active": False}),
            ("hub_truth_weight_history", {"samples": []}),
            ("program_phase_latched", True),
            ("universe_research_records", {"u1": {}}),
        ):
            gw.save_meta_json(key, val, ts=1_700_000_000.0)
        assert gw.telemetry_change_token() == tel0 and gw.raid_targets_change_token() == raid0

        ntf = gw.create_or_bump_notification(title="Info", message="ok", category="info", ts=1_700_000_001.0)
        gw.acknowledge_notification(int(str(ntf["id"])))
        gw.record_runtime_event("runtime_stats_sample", message="sample", ts=1_700_000_002.0)
        gw.record_runtime_event("auto_handoff", message="handoff", ts=1_700_000_003.0)
        assert gw.telemetry_change_token() == tel0 and gw.raid_targets_change_token() == raid0

        gw.record_action(
            source="commander",
            command="tick",
            action={"kind": "TRANSPORT", "priority": "P1", "planet_id": 1, "planet_coords": "01:100:01"},
            executed=True,
            dry_run=False,
            ts=1_700_000_004.0,
        )
        gw.record_plan_eval_sample({"total_colonies": 3}, ts=1_700_000_005.0)
        gw.record_config_optimizer_run({"ok": True}, ts=1_700_000_006.0)
        gw.record_ai_planner_run({"ok": True}, ts=1_700_000_007.0)
        raid1 = gw.raid_targets_change_token()
        assert raid1[1] == raid0[1] and raid1[2] == 0

        gw.record_action(
            source="commander",
            command="tick",
            action={
                "kind": "ATTACK",
                "priority": "P2",
                "planet_id": 1,
                "planet_coords": "01:100:01",
                "target_coords": "01:105:05",
            },
            executed=True,
            dry_run=False,
            ts=1_700_000_008.0,
        )
        raid2 = gw.raid_targets_change_token()
        assert raid2[1] > raid1[1] and raid2[2] == 0

        full_pt = gw.get_raid_stats(include_telemetry_summary=False)["per_target"]
        assert gw.get_per_target_raid_stats() == full_pt
        fake_ctx = SimpleNamespace(
            db=gw,
            raid_targets=(),
            target_blocks={},
            last_state=None,
            strategy_config=build_config(),
            raid_targets_cache_key=None,
            plan_eval=SimpleNamespace(debris_query_stats={}),
        )
        assert isinstance(refresh_raid_targets_for_ctx(fake_ctx), tuple)  # type: ignore[arg-type]


def test_single_frame_read_page_frames_and_navi_sync_throttling(pg_dsn: str) -> None:
    """`read_page_frames(frame='F_Navi')` skips other frames and sync helpers throttle `F_Navi` polling."""
    switched: list[str] = []

    class _FakeEl:
        def __init__(self, fid: str, src: str) -> None:
            self._a = {"id": fid, "name": fid, "src": src}

        def get_attribute(self, name: str) -> str:
            return self._a.get(name, "")

    navi_el, main_el = _FakeEl("F_Navi", "https://example.test/navi"), _FakeEl("F_Hauptframe", "https://example.test/m")

    class _FakeSwitch:
        def default_content(self) -> None:
            return None

        def frame(self, target: object) -> None:
            if target is main_el:
                raise AssertionError("F_Hauptframe must not be inspected")
            if target is navi_el:
                switched.append("F_Navi")

    class _FakeDriver:
        window_handles = ["w1"]
        current_url = "https://example.test/navi"
        page_source = '<a href="?action=internalAlien">Alien</a>'
        switch_to = _FakeSwitch()

        def find_elements(self, _b: object, _v: object) -> list[_FakeEl]:
            return [main_el, navi_el]

        def execute_script(self, *_args: object) -> object:
            return []

    client = GameBrowserClient(_FakeDriver(), detach_on_close=True)  # type: ignore[arg-type]
    snap = client.read_page_frames(frame="F_Navi", include_html=True)
    assert switched == ["F_Navi"] and snap.selected_frame == "F_Navi"
    assert [f.name for f in snap.frames] == ["F_Hauptframe", "F_Navi"] and snap.frames[0].html_bytes == 0

    clock = FakeClock(GOLDEN_EPOCH + 20_000.0)
    srv = build_server(clock)
    srv.planets = build_planets()
    with E2ETestHarness(server=srv, clock=clock, config=build_config()) as h:
        calls = [0]

        class _CountingClient:
            def open_alien_page(self) -> None:
                return None

            def navigate_menu(self, *_a: object, **_k: object) -> str:
                return ""

            def read_page_frames(self, *, frame: str | None = None, include_html: bool = False) -> PageFramesSnapshot:
                calls[0] += 1
                html = "<html><body>plain menu</body></html>" if include_html else None
                return PageFramesSnapshot(
                    frames=(CapturedFrame(name=frame or "F_Navi", url="https://example.test/navi", html_bytes=32),),
                    selected_frame=frame,
                    selected_html_bytes=32 if include_html else None,
                    selected_html=html,
                )

        c, t0 = _CountingClient(), clock.monotonic()
        assert sync_alien_status_if_due(h.bridge.ctx, c, None, now_ts=t0) is False  # type: ignore[arg-type]
        assert merchant_mod.sync_merchant_status_if_due(h.bridge.ctx, c, None, now_ts=t0) is False  # type: ignore[arg-type]
        assert calls[0] == 2
        assert sync_alien_status_if_due(h.bridge.ctx, c, None, now_ts=t0 + 60.0) is False  # type: ignore[arg-type]
        assert merchant_mod.sync_merchant_status_if_due(h.bridge.ctx, c, None, now_ts=t0 + 60.0) is False  # type: ignore[arg-type]
        assert calls[0] == 2


def test_combat_target_and_debris_ranking_parity() -> None:
    """Multi-origin raid and debris rankings preserve exact tie-breaks and edge-case bounds."""
    rows = [
        {
            "coords": "01:100:05",
            "status_color": "yellow",
            "is_inactive": True,
            "last_spied_ts": 1000.0,
            "pig_iron": 60_000,
            "metal": 30_000,
            "kryptonite": 10_000,
            "spice": 5_000,
        },
        {"coords": "01:102:09", "status_color": "free", "uninhabited_fields": 330, "owner": ""},
        {"coords": "01:100:01", "is_own_planet": True, "has_debris": True, "debris_total": 12_000},
        {"coords": "02:300:04", "status_color": "red", "has_debris": True, "debris_total": 50_000},
    ]
    res = rank_and_filter_raid_targets(
        rows, origin_coords=("01:100:01", "01:105:01"), raid_ships={"s3": 10}, researches={"r7": 8}
    )
    assert [r["coords"] for r in res] == ["01:100:05", "01:100:01", "02:300:04", "01:102:09"]
    no_orig = rank_and_filter_raid_targets(rows, origin_coords=(), raid_ships={"s3": 10})
    assert [r["coords"] for r in no_orig] == ["01:100:05", "02:300:04", "01:100:01", "01:102:09"]

    deb_rows = [
        SimpleNamespace(coords="01:100:01", is_own_planet=False, last_scanned_ts=900.0),
        SimpleNamespace(coords="01:100:09", is_own_planet=False, last_scanned_ts=950.0),
        SimpleNamespace(coords="01:105:04", is_own_planet=False, last_scanned_ts=960.0),
    ]
    lookup = {"01:100:01": (5000, 5000, 0, 0), "01:100:09": (10_000, 10_000, 0, 0), "01:105:04": (20_000, 0, 0, 0)}
    cands, stats = select_ranked_debris_indices(
        deb_rows, lookup, origin_coords=("01:100:01", "01:106:01"), researches={"r7": 8}
    )
    assert stats.dropped_own == 1 and [c.coords for c in cands] == ["01:100:09", "01:105:04"]
    assert flight_time_factor_parts((1, 100, 1), (1, 100, 9)) > 0.0


def test_colony_tie_breaking_blocked_stability_and_spy_summary_parity(pg_dsn: str) -> None:
    """Colony index ties match distance/coords, `cant_be_attacked` stays monotonic, and spy sum matches."""
    now_f = 1_700_000_000.0
    with DatabaseStore.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as store:
        with store.session() as sess:
            sess.add_all(
                [
                    ColonyCandidateHot(
                        coords="01:110:08",
                        galaxy=1,
                        system=110,
                        position=8,
                        max_fields_est=340,
                        is_probed=1,
                        is_active=1,
                        is_discarded=0,
                    ),
                    ColonyCandidateHot(
                        coords="01:101:08",
                        galaxy=1,
                        system=101,
                        position=8,
                        max_fields_est=340,
                        is_probed=1,
                        is_active=1,
                        is_discarded=0,
                    ),
                    ColonyCandidateHot(
                        coords="01:102:09",
                        galaxy=1,
                        system=102,
                        position=9,
                        max_fields_est=350,
                        is_probed=1,
                        is_active=1,
                        is_discarded=0,
                    ),
                    SpyTarget(
                        coords="01:100:05",
                        is_inactive=1,
                        last_scanned_ts=now_f - 100.0,
                        last_spied_ts=now_f - 50.0,
                        pig_iron=60_000,
                        metal=25_000,
                        kryptonite=30_000,
                        spice=1_000,
                    ),
                    SpyTarget(coords="01:100:06", is_spacia=1, last_scanned_ts=now_f - 100.0, pig_iron=-50, metal=2500),
                    SpyTarget(
                        coords="01:100:07",
                        is_inactive=1,
                        last_scanned_ts=now_f - 100.0,
                        last_blocked_ts=now_f - 10.0,
                        blocked_until_ts=now_f + 3600.0,
                        block_reason="This user can't be attacked!",
                    ),
                ]
            )
        with store.session() as sess:
            ranked_cols = query_colony_candidates(sess, origin_coords="01:100:01", min_fields_target=300)
            assert [c.coords for c in ranked_cols] == ["01:102:09", "01:101:08", "01:110:08"]
            cnt, spy_sum = summarize_spy_targets(sess)
            exp_sp = round(
                spice_equivalent_from_counts(60_000, 25_000, 30_000, 1_000)
                + spice_equivalent_from_counts(0, 2500, 0, 0),
                3,
            )
            assert cnt == 3 and spy_sum["inactive_count"] == 2 and spy_sum["spacia_count"] == 1
            assert spy_sum["spied_count"] == 1 and spy_sum["total_known_resources_spice_eq"] == exp_sp
            b1 = query_blocked_targets_map(sess, now_ts=now_f)
            b2 = query_blocked_targets_map(sess, now_ts=now_f + 5.0)
            assert b1["01:100:07"]["blocked_until_ts"] == b2["01:100:07"]["blocked_until_ts"]


def test_watermark_caches_invalidation_and_advancing_window(pg_dsn: str) -> None:
    """Watermarked telemetry/action caches cut SQL on warm calls, invalidate on writes, and expire windows."""
    now_f = 1_700_000_000.0
    with DatabaseStore.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as store:
        with store.session() as sess:
            sess.add_all(
                [
                    PlanetSnapshot(
                        ts=now_f - 600.0,
                        universe_id=1,
                        planet_id=101,
                        coords="01:100:01",
                        name="Hub",
                        planet_type="normal",
                        temperature=20,
                        fields_used=100,
                        fields_max=300,
                        pig_iron=1000,
                        metal=2000,
                        kryptonite=3000,
                        spice=500,
                        energy_produced=1000,
                        energy_used=500,
                        buildings_json="{}",
                        ships_json="{}",
                        defense_json="{}",
                        economy_rates_json="{}",
                        researches_json="{}",
                    ),
                    RankSnapshot(
                        ts=now_f - 600.0,
                        universe_id=1,
                        nickname="Op",
                        server_points=1000,
                        server_rank=10,
                        estimated_points=1000.0,
                        pts_per_hr=100.0,
                        spice_value=500.0,
                        planets=1,
                    ),
                    PlanEvalSample(sample_bucket=1, ts=now_f - 600.0, empire_json="{}", colonies_json="[]"),
                    ActionHistory(
                        ts=now_f - 300.0,
                        source="commander",
                        command="tick",
                        priority="P1",
                        kind="TRANSPORT",
                        planet_id=101,
                        planet_coords="01:100:01",
                        target_id=102,
                        target_name="01:101:01",
                        executed=1,
                        dry_run=0,
                        reason="Hub loan: test",
                        details_json='{"flight_seconds_round_trip": 600, "cost": {"metal": 5000}}',
                    ),
                ]
            )
        with store.session() as sess:
            p1, r1 = summarize_planet_snapshots(sess), summarize_rank_snapshots(sess)
            l1 = query_hub_lender_payloads_24h(sess, now=now_f)
            assert query_shipyard_orders_72h(sess, now=now_f) == {}
            assert isinstance(query_colony_escape_reserve_payloads(sess, now=now_f), dict)
            assert isinstance(query_slot_yardstick_history_24h(sess, now=now_f), dict)
            assert isinstance(query_slot_saturation_48h(sess, now=now_f), dict)
            rs1 = query_raid_stats_detailed(sess, now=now_f, include_telemetry_summary=True)
            assert int(rs1["hub_lender"]["flights_24h"]) == 1  # type: ignore[index]

            with _sql_counter(store) as sql_cnt:
                assert summarize_planet_snapshots(sess) == p1
                assert summarize_rank_snapshots(sess) == r1
                assert query_hub_lender_payloads_24h(sess, now=now_f + 5.0) == l1
            assert sql_cnt[0] <= 4
            assert query_hub_lender_payloads_24h(sess, now=now_f + 90_000.0)["hub_lender"]["flights_24h"] == 0  # type: ignore[index]

        with store.session() as sess:
            sess.add(
                ActionHistory(
                    ts=now_f - 100.0,
                    source="commander",
                    command="tick",
                    priority="P2",
                    kind="BUILD_SHIP",
                    planet_id=101,
                    planet_coords="01:100:01",
                    target_id=3,
                    target_level=5,
                    executed=1,
                    dry_run=0,
                    message="Ordered 5x s3",
                    details_json='{"ship_id": 3, "quantity": 5}',
                )
            )
        with store.session() as sess:
            assert len(query_shipyard_orders_72h(sess, now=now_f).get(101, ())) == 1


def test_estimate_resource_per_hour_and_multi_origin_debris_parity() -> None:
    """RPH fast-path matches coercion semantics across edge types and multi-origin circular debris ranking."""
    assert estimate_resource_per_hour(7200, 1800) == 14400.0
    assert estimate_resource_per_hour(7200.5, 3600.0) == 7200.5
    assert estimate_resource_per_hour("7200", "1800") == 14400.0
    assert estimate_resource_per_hour(True, 1800) == 0.0
    assert estimate_resource_per_hour(7200, True) == 0.0
    assert estimate_resource_per_hour(float("nan"), 1800) == 0.0
    assert estimate_resource_per_hour(7200, float("inf")) == 0.0
    assert estimate_resource_per_hour(None, 1800) == 0.0
    assert estimate_resource_per_hour(10**500, 1800) == 2e300

    rows = [
        SimpleNamespace(coords="01:100:05", is_own_planet=False, last_scanned_ts=100.0),
        SimpleNamespace(coords="1:5:3", is_own_planet=False, last_scanned_ts=100.0),
        SimpleNamespace(coords="02:010:02", is_own_planet=False, last_scanned_ts=100.0),
        SimpleNamespace(coords="03:010:02", is_own_planet=False, last_scanned_ts=100.0),
        SimpleNamespace(coords="", is_own_planet=False, last_scanned_ts=100.0),
        SimpleNamespace(coords="01:395:09", is_own_planet=False, last_scanned_ts=100.0),
    ]
    lookup = {
        "01:100:05": (0, 0, 0, 50_000),
        "01:005:03": (0, 0, 0, 50_000),
        "01:395:09": (0, 0, 0, 50_000),
        "02:010:02": (0, 0, 0, 50_000),
        "03:010:02": (0, 0, 0, 50_000),
    }
    kept, stats = select_ranked_debris_indices(
        rows,
        lookup,
        origin_coords=("01:395:09", "01:006:01", "02:100:01"),
        limit=10,
        include_own=False,
    )
    assert stats.seen == 5
    assert stats.dropped_own == 1
    assert [c.coords for c in kept] == ["01:005:03", "02:010:02", "01:100:05", "03:010:02"]
    assert all(math.isfinite(c.best_rph) and c.best_rph > 0.0 for c in kept)


def test_incremental_action_window_peak_mks_and_full_history_summary_parity(pg_dsn: str) -> None:
    """Append-only `id >` deltas update action window and 24h peak MKS without full scans."""
    now_f = 1_700_100_000.0
    sql_texts: list[str] = []

    def _capture_sql(_conn: object, _cur: object, statement: str, *_args: object, **_kwargs: object) -> None:
        sql_texts.append(statement)

    with DatabaseStore.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as store:
        with store.session() as sess:
            sess.add_all(
                [
                    PlanetSnapshot(
                        ts=now_f - 600.0,
                        universe_id=1,
                        planet_id=201,
                        coords="01:200:01",
                        name="Hub",
                        planet_type="normal",
                        temperature=20,
                        fields_used=50,
                        fields_max=300,
                        pig_iron=1000,
                        metal=2000,
                        kryptonite=3000,
                        spice=1000,
                        energy_produced=1000,
                        energy_used=500,
                        buildings_json="{}",
                        ships_json="{}",
                        defense_json="{}",
                        economy_rates_json="{}",
                        researches_json="{}",
                    ),
                    ActionHistory(
                        ts=now_f - 500.0,
                        source="commander",
                        command="tick",
                        priority="P1",
                        kind="TRANSPORT",
                        planet_id=201,
                        planet_coords="01:200:01",
                        target_id=202,
                        target_name="01:201:01",
                        executed=1,
                        dry_run=0,
                        reason="Hub loan: init",
                        details_json='{"flight_seconds_round_trip": 300, "cost": {"metal": 2000}}',
                    ),
                    SpyReportRecord(
                        ts=now_f - 400.0,
                        target_coords="01:200:07",
                        owner="target",
                        pig_iron=100,
                        metal=200,
                        kryptonite=300,
                        spice=400,
                    ),
                ]
            )
        with store.session() as sess:
            p0 = query_colony_peak_mks_24h(sess, now=now_f)
            assert p0["201"] == 6000
            l0 = query_hub_lender_payloads_24h(sess, now=now_f)
            assert int(l0["hub_lender"]["flights_24h"]) == 1  # type: ignore[index]
            rs0 = query_raid_stats_detailed(sess, now=now_f, include_telemetry_summary=True)
            assert rs0["telemetry_summary"] == query_full_history_summary(sess)

        with store.session() as sess:
            sess.add_all(
                [
                    PlanetSnapshot(
                        ts=now_f - 100.0,
                        universe_id=1,
                        planet_id=201,
                        coords="01:200:01",
                        name="Hub",
                        planet_type="normal",
                        temperature=20,
                        fields_used=50,
                        fields_max=300,
                        pig_iron=1000,
                        metal=5000,
                        kryptonite=4000,
                        spice=2000,
                        energy_produced=1000,
                        energy_used=500,
                        buildings_json="{}",
                        ships_json="{}",
                        defense_json="{}",
                        economy_rates_json="{}",
                        researches_json="{}",
                    ),
                    ActionHistory(
                        ts=now_f - 650.0,
                        source="commander",
                        command="tick",
                        priority="P1",
                        kind="TRANSPORT",
                        planet_id=201,
                        planet_coords="01:200:01",
                        target_id=202,
                        target_name="01:201:01",
                        executed=1,
                        dry_run=0,
                        reason="Hub loan: out_of_order_append",
                        details_json='{"flight_seconds_round_trip": 300, "cost": {"metal": 3000}}',
                    ),
                    SpyReportRecord(
                        ts=now_f - 100.0,
                        target_coords="01:200:08",
                        owner="target2",
                        pig_iron=100,
                        metal=200,
                        kryptonite=300,
                        spice=400,
                    ),
                ]
            )
        sql_texts.clear()
        event.listen(store.engine, "before_cursor_execute", _capture_sql)
        try:
            with store.session() as sess:
                p1 = query_colony_peak_mks_24h(sess, now=now_f)
                assert p1["201"] == 11000
                l1 = query_hub_lender_payloads_24h(sess, now=now_f)
                assert int(l1["hub_lender"]["flights_24h"]) == 2  # type: ignore[index]
                rs1 = query_raid_stats_detailed(sess, now=now_f, include_telemetry_summary=True)
                assert rs1["telemetry_summary"] == query_full_history_summary(sess)
                assert int(rs1["telemetry_summary"]["spy_reports_count"]) == 2  # type: ignore[index]
        finally:
            event.remove(store.engine, "before_cursor_execute", _capture_sql)
        assert any("action_history.id >" in q for q in sql_texts)
        assert any("planet_snapshots.id >" in q for q in sql_texts)

        # Mutating cached action_history summary must not pollute subsequent query_full_history_summary calls.
        rs1["telemetry_summary"]["action_history"]["by_kind"]["TRANSPORT"]["total"] = 99999  # type: ignore[index]
        with store.session() as sess:
            fresh_hist = query_full_history_summary(sess)
            assert int(fresh_hist["action_history"]["by_kind"]["TRANSPORT"]["total"]) == 2  # type: ignore[index]

        with store.session() as sess:
            sess.add(
                SpyReportRecord(
                    ts=float("nan"),
                    target_coords="01:200:09",
                    owner="nan_owner",
                    pig_iron=1,
                    metal=1,
                    kryptonite=1,
                    spice=1,
                )
            )
        with store.session() as sess:
            rs_nan = query_raid_stats_detailed(sess, now=now_f, include_telemetry_summary=True)
            assert int(rs_nan["telemetry_summary"]["spy_reports_count"]) == 3  # type: ignore[index]

        with store.session() as sess:
            assert query_colony_peak_mks_24h(sess, now=now_f + 90_000.0) == {}
            l_exp = query_hub_lender_payloads_24h(sess, now=now_f + 40_000.0)
            assert int(l_exp["hub_lender"]["flights_24h"]) == 2  # type: ignore[index]


def test_gateway_intel_target_cache_meta_token_and_own_xid_isolation(pg_dsn: str) -> None:
    """Gateway raid/debris target caches reuse `raid_targets_change_token`, isolate clones, and track own XIDs."""
    now_f = 1_700_200_000.0
    with DatabaseStore.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as store:
        gw = RuntimeDatabaseGateway(store, run_startup_maintenance=False)
        gw.record_spy_report(
            SpyReport(
                target_coords="01:150:05",
                owner="raider",
                planet_name="Vault",
                resources=Resources(pig_iron=1000, metal=2000, kryptonite=3000, spice=4000),
                fleet={"s4": 0},
                defense={},
            ),
            is_inactive=True,
            status_color="yellow",
            ts=now_f,
        )
        gw.set_target_debris("01:150:05", True, debris_amounts=(1000, 2000, 3000, 4000))

        raid_tok_before = gw.raid_targets_change_token()
        gw.save_meta_json("galaxy_debris_amounts", {"01:150:05": [2000, 2000, 3000, 4000]}, ts=now_f + 1.0)
        assert gw.raid_targets_change_token() != raid_tok_before

        planner_1 = gw.get_planner_raid_targets()
        debris_1, stats_1 = gw.get_active_debris_targets_with_stats(origin_coords=("01:150:01",), limit=10)
        assert len(planner_1) == 1 and len(debris_1) == 1 and stats_1.kept == 1
        assert int(debris_1[0]["debris_pig_iron"]) == 2000  # type: ignore[arg-type]

        sql_texts: list[str] = []

        def _capture_sql(_conn: object, _cur: object, statement: str, *_args: object, **_kwargs: object) -> None:
            sql_texts.append(statement)

        event.listen(store.engine, "before_cursor_execute", _capture_sql)
        try:
            planner_2 = gw.get_planner_raid_targets()
            debris_2, _stats_2 = gw.get_active_debris_targets_with_stats(origin_coords=("01:150:01",), limit=10)
        finally:
            event.remove(store.engine, "before_cursor_execute", _capture_sql)
        assert len(sql_texts) <= 2 and all("pg_current_snapshot" in q for q in sql_texts)
        assert planner_2 == planner_1 and debris_2 == debris_1

        # Mutating returned copies must not corrupt cached entries.
        planner_2[0]["planet_name"] = "Corrupted"
        planner_2[0]["resources"]["spice"] = 999999  # type: ignore[index]
        debris_2[0]["resources"]["metal"] = 999999  # type: ignore[index]
        planner_3 = gw.get_planner_raid_targets()
        debris_3, _ = gw.get_active_debris_targets_with_stats(origin_coords=("01:150:01",), limit=10)
        assert planner_3[0]["planet_name"] == "Vault"
        assert planner_3[0]["resources"]["spice"] == 4000  # type: ignore[index]
        assert debris_3[0]["resources"]["metal"] == 2000  # type: ignore[index]

        # Extreme ints (>4300 digits) and NaN values in researches must key cleanly without ValueError.
        debris_huge, _ = gw.get_active_debris_targets_with_stats(
            origin_coords=(c for c in ("01:150:01",)),
            researches={"r1": 10**5000, "r_nan": float("nan")},
            limit=10,
        )
        assert len(debris_huge) == 1
        assert not debris_huge[0].get("is_own_planet")

        # Generator origin_coords must not be consumed before cache miss loader runs,
        # and non-finite debris meta strings must coerce to 0 without ValueError/OverflowError.
        gw.save_meta_json(
            "galaxy_debris_amounts",
            {
                "01:150:05": ["nan", "inf", "-inf", "1e5000"],
                "01:150:06": ["10", "20", "30", "40"],
            },
            ts=now_f + 1.5,
        )
        assert gw.get_galaxy_debris_amounts() == {
            "01:150:06": {"pig_iron": 10, "metal": 20, "kryptonite": 30, "spice": 40, "total": 100}
        }
        debris_gen, _ = gw.get_active_debris_targets_with_stats(
            origin_coords=(c for c in ("01:150:05",)),
            limit=10,
            include_own=True,
        )
        assert len(debris_gen) == 1 and debris_gen[0]["is_own_planet"] is True

        # Writing new intel/combat state invalidates target cache cleanly with no spurious external XID leaks.
        gw.record_spy_report(
            SpyReport(
                target_coords="01:150:05",
                owner="raider",
                planet_name="Vault",
                resources=Resources(pig_iron=5000, metal=6000, kryptonite=7000, spice=8000),
                fleet={},
                defense={},
            ),
            is_inactive=True,
            status_color="yellow",
            ts=now_f + 2.0,
        )
        planner_4 = gw.get_planner_raid_targets()
        assert planner_4[0]["resources"]["spice"] == 8000  # type: ignore[index]

        tok_before_muts = gw.telemetry_change_token()
        gw.record_raid("01:150:05", attacked_ts=now_f + 3.0, outcome="win")
        gw.record_target_block("01:150:06", blocked_until_ts=now_f + 3600.0, reason="bash")
        gw.record_game_messages(
            [InboxMessage(msg_uid="uid-1", server_msg_id="srv-1", folder_type="inbox", subject="Test", body_text="hi")],
            ts=now_f + 4.0,
        )
        gw.mark_game_messages_deleted(["uid-1"], ts=now_f + 5.0)
        gw.discard_colony_candidate("01:150:09", ts=now_f + 6.0)
        gw.restore_colony_candidate("01:150:09", ts=now_f + 7.0)
        gw.record_colony_attempt(target_coords="01:150:10", event_type="dispatched", ts=now_f + 8.0)

        tok_after_muts = gw.telemetry_change_token()
        assert tok_after_muts[2] == tok_before_muts[2]
        gw.save_meta_json("program_phase_latched", False, ts=now_f + 9.0)
        assert gw.telemetry_change_token() == tok_after_muts
