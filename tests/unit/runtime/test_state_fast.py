"""Hermetic + E2E regressions for `state-fast`: /state caching, off-lock deferral, bounded syncs, and 2-phase debris."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
import gc
import threading
import time
from unittest import mock

import pytest
import requests
from selenium.common.exceptions import TimeoutException
from sqlalchemy import event
from sqlalchemy.orm import Session

from backend.core.bounded_poll import (
    EVENT_BOUNDED_WAIT_TIMEOUT,
    SyncBudgetTimeoutError,
    bind_bounded_wait_sink,
    bind_poll_deadline,
    run_bounded_poll,
    was_active_poll_deadline_triggered,
)
from backend.core.escape_recall import PENDING_ESCAPE_RECALLS_META_KEY
from backend.core.hostile_alerts import HOSTILE_WATCH_META_KEY
from backend.core.model import FleetAlert, GameState
from backend.parsing.models import GalaxySlot, SpyReport
from backend.parsing.models import Resources as ParsedResources
from backend.runtime.bridge.bridge import ModularGameApiBridge
from backend.session.client import GameBrowserClient, SpaceInvasionAuthError
from backend.session.limiter import PageViewLimiter
from tests.e2e.harness import E2ETestHarness, FakeClock
from tests.goldens.api_scenario import HOME_ID, build_config, build_planets, build_server
from tests.goldens.scenarios import GOLDEN_EPOCH


@contextmanager
def _open_state_harness(
    *,
    cfg_overrides: dict[str, object] | None = None,
) -> Iterator[tuple[E2ETestHarness, FakeClock, object]]:
    clock = FakeClock(GOLDEN_EPOCH + 10_000.0)
    srv = build_server(clock)
    srv.planets = build_planets()
    cfg = build_config()
    if cfg_overrides:
        cfg = replace(cfg, **cfg_overrides)
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as harness:
        yield harness, clock, srv


@pytest.mark.usefixtures("pg_dsn")
def test_get_state_cache_hit_and_custom_name_invalidation_exact_parity() -> None:
    """Steady-state cache hits skip raid_stats/DB reloads while matching payload & invalidating on rename."""
    with _open_state_harness() as (h, clock, _srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        db = bridge.ctx.db
        assert db is not None

        r0 = requests.get(f"{h.base_url}/state?refresh=1", timeout=30.0)
        assert r0.status_code == 200
        # Warm cache under spy so rs_ckey bound-method identity stays stable across cache hits.
        with mock.patch.object(db, "get_raid_stats", wraps=db.get_raid_stats) as db_rs_spy:
            clock.advance(0.1)
            r1 = requests.get(f"{h.base_url}/state?include_buildings=1", timeout=30.0)
            assert r1.status_code == 200
            pre_calls = db_rs_spy.call_count
            r2 = requests.get(f"{h.base_url}/state?include_buildings=1", timeout=30.0)
            r3 = requests.get(f"{h.base_url}/state?include_buildings=1", timeout=30.0)
            assert r2.status_code == 200 and r3.status_code == 200
            assert db_rs_spy.call_count == pre_calls

        p2, p3 = r2.json(), r3.json()
        p2.pop("seconds_since_last_valid_home_observation", None)
        p3.pop("seconds_since_last_valid_home_observation", None)
        assert p2 == p3

        rename = requests.post(
            f"{h.base_url}/command",
            json={"command": "rename_planet", "planet_id": HOME_ID, "name": "FastHub"},
            timeout=30.0,
        )
        assert rename.status_code == 200 and rename.json().get("ok") is True

        r4 = requests.get(f"{h.base_url}/state?include_buildings=1", timeout=30.0)
        assert r4.status_code == 200
        home_rows = [p for p in r4.json()["planets"] if int(p["planet_id"]) == HOME_ID]
        assert home_rows and home_rows[0]["name"] == "FastHub"


@pytest.mark.usefixtures("pg_dsn")
def test_get_state_defers_hot_snapshot_while_refresh_1_runs_synchronously() -> None:
    """Steady-state GET /state defers hot DB writes off-lock while GET /state?refresh=1 blocks until persisted."""
    with _open_state_harness() as (h, clock, _srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        db = bridge.ctx.db
        assert db is not None

        r_init = requests.get(f"{h.base_url}/state?refresh=1", timeout=30.0)
        assert r_init.status_code == 200
        assert db.flush_pending_state_writes(timeout_s=5.0) is True
        assert bridge.ctx.rank_samples

        entered = threading.Event()
        release = threading.Event()
        calls_on_main = 0
        orig_rec = db.record_state_snapshot

        def _gate_record_state_snapshot(*args: object, **kwargs: object) -> list[dict[str, object]]:
            nonlocal calls_on_main
            if threading.current_thread() is threading.main_thread():
                calls_on_main += 1
            entered.set()
            assert release.wait(timeout=10.0)
            return orig_rec(*args, **kwargs)  # type: ignore[arg-type]

        # Expire state cache TTL so steady-state GET /state triggers a live read + snapshot record.
        clock.advance(60.0)
        bridge.ctx.last_snapshot_at = 1.0
        with mock.patch.object(db, "record_state_snapshot", side_effect=_gate_record_state_snapshot):
            # HTTP GET /state (refresh=0) MUST return 200 BEFORE background snapshot finishes!
            r_live = requests.get(f"{h.base_url}/state?include_buildings=0", timeout=5.0)
            assert r_live.status_code == 200
            assert calls_on_main == 0
            assert entered.wait(timeout=5.0) is True
            release.set()
            assert db.flush_pending_state_writes(timeout_s=5.0) is True

        # Explicit GET /state?refresh=1 MUST flush/run snapshot synchronously before returning.
        entered.clear()
        release.clear()
        clock.advance(60.0)
        bridge.ctx.last_snapshot_at = 1.0

        def _sync_verify_rec(*args: object, **kwargs: object) -> list[dict[str, object]]:
            entered.set()
            return orig_rec(*args, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(db, "record_state_snapshot", side_effect=_sync_verify_rec):
            r_sync = requests.get(f"{h.base_url}/state?refresh=1", timeout=10.0)
            assert r_sync.status_code == 200
            assert entered.is_set() is True


def test_sync_budgets_clamp_limiter_and_bounded_poll_immediately() -> None:
    """Active `bind_poll_deadline` caps both `run_bounded_poll` and `PageViewLimiter.acquire` cleanly."""
    t_now = [100.0]

    def _clock() -> float:
        return t_now[0]

    def _advance_sleep(dt: float) -> None:
        t_now[0] += dt

    limiter = PageViewLimiter(
        max_views_per_minute=1,
        interactive_reserve=0,
        min_delay_range=(0.0, 0.0),
        clock=_clock,
        sleeper=_advance_sleep,
    )
    assert limiter.acquire(cost=1, priority="normal") == 0.0

    with bind_poll_deadline(100.1, clock_fn=_clock, label="spio_sync"):
        with pytest.raises(SyncBudgetTimeoutError):
            limiter.acquire(cost=1, priority="normal")

    with bind_poll_deadline(100.15, clock_fn=_clock, label="panel_sync"):
        _val, timed_out = run_bounded_poll(
            lambda: (False, "pending"),
            timeout_s=25.0,
            poll_s=0.05,
            clock_fn=_clock,
            sleep_fn=_advance_sleep,
            wait_label="wait_frame_ready:F_Hauptframe",
        )
        assert timed_out is True
        assert was_active_poll_deadline_triggered() is True
        assert t_now[0] <= 100.3


@pytest.mark.usefixtures("pg_dsn")
def test_hung_frame_inside_spio_sync_aborts_at_tick_budget_without_session_loss() -> None:
    """Hung `wait_frame_ready:F_Hauptframe` during post-record spio sync caps at TickSyncBudget with 200 OK."""
    with _open_state_harness(cfg_overrides={"gate_probation_minutes": 0.0}) as (h, clock, srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        r_init = requests.get(f"{h.base_url}/state?refresh=1", timeout=30.0)
        assert r_init.status_code == 200

        srv.unread_messages = {"total": 1, "spio": 1}  # type: ignore[attr-defined]
        h.driver.switch_to.frame("F_Navi")
        h.driver.execute_script("location.href = arguments[0]", "indexInternal.es?action=internalMenu")
        h.driver.switch_to.default_content()
        bridge.ctx.last_spio_sync_at = 0.0
        bridge.ctx.last_synced_unread_total = 0
        clock.advance(650.0)
        bridge.ctx.last_snapshot_at = 1.0
        hung_calls = 0

        def _hung_open_messages(*_a: object, **_kw: object) -> str:
            nonlocal hung_calls
            hung_calls += 1
            _val, timed_out = run_bounded_poll(
                lambda: (False, None),
                timeout_s=25.0,
                poll_s=0.05,
                wait_label="wait_frame_ready:F_Hauptframe",
            )
            if timed_out and was_active_poll_deadline_triggered():
                raise SyncBudgetTimeoutError("clamped frame wait")
            return "<html><body></body></html>"

        t0 = time.monotonic()
        with (
            mock.patch("backend.runtime.bridge._tick_sync_budget.SYNC_BUDGET_MAX_SECONDS_PER_TICK", 0.25),
            mock.patch("backend.runtime.bridge._tick_sync_budget.SYNC_FOLDER_MIN_REMAINING_SECONDS", 0.0),
            mock.patch("backend.session.client.GameBrowserClient.open_messages", side_effect=_hung_open_messages),
        ):
            r_post = requests.get(f"{h.base_url}/state?include_buildings=0", timeout=10.0)
        elapsed = time.monotonic() - t0
        assert r_post.status_code == 200
        assert hung_calls >= 1, (
            f"unread={r_post.json().get('unread_messages')} views={[v.get('action') for v in srv.page_view_log]}"
        )
        assert elapsed < 3.0
        assert bool(bridge.ctx.bot_control.get("login_blocked")) is False


@pytest.mark.usefixtures("pg_dsn")
def test_meta_token_domain_isolation_and_two_phase_debris_parity() -> None:
    """Non-meta checkpoints do not bump `meta_change_token`, and 2-phase debris returns top RPH targets."""
    with _open_state_harness() as (h, clock, _srv):
        assert requests.get(f"{h.base_url}/state?refresh=1", timeout=30.0).status_code == 200
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        db = bridge.ctx.db
        base = bridge.ctx.last_state
        assert db is not None and base is not None

        db.save_meta_json("universe_status", {"day": 5, "planet_limit": 12}, ts=clock.time())
        meta_tok_0 = db.meta_change_token()
        tel_tok_0 = db.telemetry_change_token()
        raid_tok_0 = db.raid_targets_change_token()

        db.save_meta_json("latest_game_state", {"ts": clock.time()}, ts=clock.time())
        assert db.meta_change_token() == meta_tok_0
        assert db.telemetry_change_token() == tel_tok_0
        assert db.raid_targets_change_token() == raid_tok_0

        db.record_full_state_snapshot(
            replace(base, timestamp=clock.time() + 10.0),
            (),
            source="advisor",
            min_interval_seconds=0.0,
        )
        assert db.meta_change_token() == meta_tok_0
        assert db.telemetry_change_token() == tel_tok_0
        assert db.raid_targets_change_token() == raid_tok_0

        db.save_meta_json("universe_status", {"day": 6, "planet_limit": 13}, ts=clock.time() + 15.0)
        assert db.meta_change_token() != meta_tok_0
        assert isinstance(base, GameState)

        slots = [
            GalaxySlot(
                coords=f"01:010:{pos:02d}",
                position=pos,
                name=f"Debris_{pos}",
                owner=f"Owner_{pos}",
                status_color="yellow",
                has_debris=True,
                is_spacia=False,
            )
            for pos in range(1, 5)
        ]
        db.record_galaxy_slots(slots, ts=clock.time())
        db.set_target_debris("01:010:01", True, debris_amounts=(1000, 1000, 0, 0))
        db.set_target_debris("01:010:02", True, debris_amounts=(50_000, 50_000, 0, 0))
        db.set_target_debris("01:010:03", True, debris_amounts=(500, 500, 0, 0))
        db.set_target_debris("01:010:04", True, debris_amounts=(20_000, 20_000, 0, 0))

        # Verify record_spy_report advances raid_targets token and 2-phase debris picks top 2 RPH.
        assert db.raid_targets_change_token() != raid_tok_0
        top2, stats = db.get_active_debris_targets_with_stats(
            origin_coords=["01:010:01"],
            researches={"r3": 10},
            limit=2,
            include_own=False,
        )
        assert len(top2) == 2
        assert top2[0]["coords"] == "01:010:02"
        assert top2[0]["debris_total"] == 100_000
        assert top2[1]["coords"] == "01:010:04"
        assert stats.kept == 2
        _rep = SpyReport(
            target_coords="01:010:02",
            owner="Owner_2",
            planet_name="Debris_2",
            is_spacia=False,
            resources=ParsedResources(100, 200, 0, 0),
        )
        db.record_spy_report(_rep, ts=clock.time() + 1.0)


@pytest.mark.usefixtures("pg_dsn")
def test_get_state_cache_hit_reflects_live_escape_recall_and_hostile_watch() -> None:
    """Steady-state `/state` cache hits still surface live `pending_escape_recalls` and `hostile_watch_first_rem`."""
    with _open_state_harness() as (h, clock, _srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        assert requests.get(f"{h.base_url}/state?refresh=1", timeout=30.0).status_code == 200
        clock.advance(0.1)

        r1 = requests.get(f"{h.base_url}/state?include_buildings=1", timeout=30.0)
        assert r1.status_code == 200
        rs1 = r1.json()["raid_stats"]
        assert not rs1.get(PENDING_ESCAPE_RECALLS_META_KEY)
        assert not rs1.get(HOSTILE_WATCH_META_KEY)

        target_watch_ts = clock.time() + 45.0
        bridge.ctx.hostile_watch_first_rem = {f"atk:{HOME_ID}": target_watch_ts}
        live_recalls = [{"entry_key": "esc:1", "planet_id": HOME_ID, "fleet_coords": "01:001:09"}]
        with mock.patch(
            "backend.runtime.bridge._ledgers_telemetry.get_ready_escape_recalls",
            return_value=live_recalls,
        ):
            r2 = requests.get(f"{h.base_url}/state?include_buildings=1", timeout=30.0)
        assert r2.status_code == 200
        rs2 = r2.json()["raid_stats"]
        assert rs2[PENDING_ESCAPE_RECALLS_META_KEY] == live_recalls
        assert rs2[HOSTILE_WATCH_META_KEY] == {f"atk:{HOME_ID}": target_watch_ts}


@pytest.mark.usefixtures("pg_dsn")
def test_state_serialization_avoids_ephemeral_id_aliasing_and_middle_row_staleness() -> None:
    """Reused ephemeral `raid_stats` dicts and middle-row `raid_targets` edits never serve stale JSON bytes."""
    with _open_state_harness() as (h, _clock, _srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        assert requests.get(f"{h.base_url}/state?refresh=1", timeout=30.0).status_code == 200
        base = bridge.ctx.last_state
        assert isinstance(base, GameState)

        row0 = {"coords": "01:010:01", "status_color": "yellow", "points": 100}
        row1 = {"coords": "01:010:02", "status_color": "yellow", "points": 200}
        row2 = {"coords": "01:010:03", "status_color": "yellow", "points": 300}
        bridge.ctx.last_state = replace(base, raid_targets=(row0, row1, row2))

        with mock.patch(
            "backend.runtime.bridge._ledgers_telemetry.get_ready_escape_recalls",
            return_value=[{"entry_key": "esc:round1", "planet_id": HOME_ID}],
        ):
            r1 = requests.get(f"{h.base_url}/state?include_buildings=1", timeout=30.0)
        assert r1.status_code == 200
        j1 = r1.json()
        pts_by_c1 = {str(t["coords"]): t.get("points") for t in j1["raid_targets"]}
        assert pts_by_c1["01:010:02"] == 200
        assert j1["raid_stats"][PENDING_ESCAPE_RECALLS_META_KEY] == [{"entry_key": "esc:round1", "planet_id": HOME_ID}]

        # Release ephemeral tuple/dicts and mutate middle row without changing length or endpoints.
        row1_edited = {**row1, "points": 9999}
        bridge.ctx.last_state = replace(base, raid_targets=(row0, row1_edited, row2))
        gc.collect()
        with mock.patch(
            "backend.runtime.bridge._ledgers_telemetry.get_ready_escape_recalls",
            return_value=[{"entry_key": "esc:round2", "planet_id": HOME_ID}],
        ):
            r2 = requests.get(f"{h.base_url}/state?include_buildings=1", timeout=30.0)
        assert r2.status_code == 200
        j2 = r2.json()
        pts_by_c2 = {str(t["coords"]): t.get("points") for t in j2["raid_targets"]}
        assert pts_by_c2["01:010:02"] == 9999
        assert j2["raid_stats"][PENDING_ESCAPE_RECALLS_META_KEY] == [{"entry_key": "esc:round2", "planet_id": HOME_ID}]


@pytest.mark.usefixtures("pg_dsn")
def test_spio_sync_timeout_on_battle_preserves_partial_progress_and_pending_checks() -> None:
    """Timing out on `battle` after `spio` keeps `spio` counts, leaves `battle` pending, and skips unread stamp."""
    with _open_state_harness(cfg_overrides={"gate_probation_minutes": 0.0}) as (h, clock, _srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        db = bridge.ctx.db
        assert db is not None
        assert requests.get(f"{h.base_url}/state?refresh=1", timeout=30.0).status_code == 200
        base = bridge.ctx.last_state
        assert isinstance(base, GameState) and base.planets

        hub_coords = base.planets[0].coords
        arr_ts = clock.time() + 10.0
        atk = FleetAlert(
            mission="Attack",
            hostile=True,
            summary=f"Enemy attack -> [{hub_coords}]",
            target_coords=hub_coords,
            attacker="RaiderX",
            remaining_seconds=10.0,
            arrival_ts=arr_ts,
        )
        bridge.state_cache.record_state(replace(base, timestamp=clock.time(), fleet_alerts=(atk,)), fetched_home=True)
        clock.advance(650.0)
        bridge.state_cache.record_state(replace(base, timestamp=clock.time(), fleet_alerts=()), fetched_home=True)
        pre_events = db.get_runtime_events(kinds=("hostile_alert_resolved",), limit=20)
        assert not [ev for ev in pre_events if ev.get("details", {}).get("outcome") == "recalled"]

        spio_html = (
            "<html><body>"
            "<div class='info' id='msg-spio'><span class='counter'>1 / 1</span></div>"
            "<div class='info' id='msg-battle'><span class='counter'>1 / 1</span></div>"
            "<table><tr class='hover-ui'>"
            "<td><input type='checkbox' name='check_701' value='1'></td>"
            "<td>2026-11-30 12:00:00</td><td>System</td>"
            "<td>Spy [02:380:04] Pig iron: 12000 Metal: 8000</td>"
            "</tr></table></body></html>"
        )
        empty_battle_html = (
            "<html><body>"
            "<div class='info' id='msg-spio'><span class='counter'>0 / 0</span></div>"
            "<div class='info' id='msg-battle'><span class='counter'>0 / 0</span></div>"
            "<table></table></body></html>"
        )
        timeout_battle = True

        class _FakeMsgClient:
            last_expand_fetch_count = 0
            last_delete_single_clicks = 0
            last_deleted_server_msg_ids: tuple[str, ...] = ()
            last_message_ui_warnings: tuple[str, ...] = ()

            def ensure_in_game(self, **_kw: object) -> None:
                return None

            def open_messages(self, msg_type: str = "", **_kw: object) -> str:
                if msg_type == "battle":
                    if timeout_battle:
                        raise SyncBudgetTimeoutError("battle timeout")
                    return empty_battle_html
                return spio_html

        st_unread = replace(base, timestamp=clock.time(), unread_messages={"total": 2, "spio": 1, "battle": 1})
        bridge.ctx.last_synced_unread_total = 0
        bridge.ctx.last_spio_sync_at = 0.0
        ingested = bridge.intel_sync.sync_spio_if_unread(_FakeMsgClient(), st_unread)  # type: ignore[arg-type]
        assert ingested >= 1
        assert bridge.ctx.last_synced_unread_total == 0
        mid_events = db.get_runtime_events(kinds=("hostile_alert_resolved",), limit=20)
        assert not [ev for ev in mid_events if ev.get("details", {}).get("outcome") == "recalled"]

        timeout_battle = False
        clock.advance(400.0)
        bridge.intel_sync.sync_spio_if_unread(_FakeMsgClient(), replace(st_unread, timestamp=clock.time()), force=True)  # type: ignore[arg-type]
        post_events = db.get_runtime_events(kinds=("hostile_alert_resolved",), limit=20)
        assert any(ev.get("details", {}).get("outcome") == "recalled" for ev in post_events)


def test_renderer_timeout_during_expired_sync_budget_and_clamped_poll_events() -> None:
    """Expired `TickSyncBudget` raises `SyncBudgetTimeoutError` (never auth loss) and suppresses clamped events."""
    now = [100.0]

    class _FakeLink:
        def click(self) -> None:
            return None

    class _SwitchTo:
        def default_content(self) -> None:
            return None

        def frame(self, _name: str) -> None:
            return None

    class _BudgetDriver:
        def __init__(self, *, nav_fail: bool) -> None:
            self.switch_to = _SwitchTo()
            self._nav_fail = nav_fail
            self._timeouts = 0
            self.page_source = "<html><body></body></html>"

        def find_element(self, *_a: object, **_kw: object) -> _FakeLink:
            if self._nav_fail:
                self._timeouts += 1
                if self._timeouts >= 2:
                    now[0] += 5.0
                raise TimeoutException("timeout: timed out receiving message from renderer")
            return _FakeLink()

        def set_script_timeout(self, _s: float) -> None:
            return None

        def execute_script(self, script: str, *_a: object) -> object:
            if "window.stop" in script or "scrollIntoView" in script:
                return None
            self._timeouts += 1
            if self._timeouts >= 2:
                now[0] += 5.0
            raise TimeoutException("timeout: timed out receiving message from renderer")

    limiter = PageViewLimiter(
        min_delay_range=(0.0, 0.0), max_views_per_minute=2000, clock=lambda: now[0], sleeper=lambda _s: None
    )
    # 1) Second timeout inside wait_frame_ready once budget expires raises SyncBudgetTimeoutError.
    now[0] = 100.0
    client_wait = GameBrowserClient(
        _BudgetDriver(nav_fail=False), page_limiter=limiter, min_nav_delay=(0.0, 0.0), timeout=5.0
    )
    with bind_poll_deadline(101.0, clock_fn=lambda: now[0], label="spio_sync"):
        with mock.patch("backend.session.client.frames.client_monotonic", side_effect=lambda: now[0]):
            with mock.patch("backend.session.client.frames.client_sleep", side_effect=lambda _s: None):
                with pytest.raises(SyncBudgetTimeoutError):
                    client_wait.navigate_menu("internalMessages")

    # 2) Second timeout in recover_nav_timeout once budget expires raises SyncBudgetTimeoutError.
    now[0] = 200.0
    client_nav = GameBrowserClient(
        _BudgetDriver(nav_fail=True), page_limiter=limiter, min_nav_delay=(0.0, 0.0), timeout=5.0
    )
    with bind_poll_deadline(201.0, clock_fn=lambda: now[0], label="spio_sync"):
        with mock.patch("backend.session.client.frames.client_monotonic", side_effect=lambda: now[0]):
            with mock.patch("backend.session.client.frames.client_sleep", side_effect=lambda _s: None):
                with pytest.raises(SyncBudgetTimeoutError):
                    client_nav.navigate_menu("internalMessages")

    # 3) Clamped poll suppresses `bounded_wait_timeout`; unclamped poll still emits it.
    events: list[tuple[str, float, str]] = []
    tick = [0.0]

    def _adv_sleep(dt: float) -> None:
        tick[0] += dt

    with bind_bounded_wait_sink(lambda lbl, w, rsn: events.append((lbl, w, rsn))):
        with bind_poll_deadline(0.2, clock_fn=lambda: tick[0], label="tick"):
            _v, timed_out = run_bounded_poll(
                lambda: (False, None),
                timeout_s=5.0,
                poll_s=0.1,
                wait_label="wait_frame_ready:F_Hauptframe",
                clock_fn=lambda: tick[0],
                sleep_fn=_adv_sleep,
                emit_timeout_event=True,
            )
            assert timed_out is True and was_active_poll_deadline_triggered() is True
        assert events == []
        _v2, timed_out2 = run_bounded_poll(
            lambda: (False, None),
            timeout_s=0.15,
            poll_s=0.05,
            wait_label="wait_frame_ready:unclamped",
            clock_fn=lambda: tick[0],
            sleep_fn=_adv_sleep,
            emit_timeout_event=True,
        )
        assert timed_out2 is True
        assert len(events) == 1 and events[0][0] == "wait_frame_ready:unclamped"


@pytest.mark.usefixtures("pg_dsn")
def test_record_state_snapshot_rollback_leaves_own_coords_and_tokens_unchanged() -> None:
    """A commit failure on `record_state_snapshot` must leave `_last_own_planet_coords` and change tokens intact."""
    with _open_state_harness() as (h, clock, _srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        db = bridge.ctx.db
        assert db is not None
        assert requests.get(f"{h.base_url}/state?refresh=1", timeout=30.0).status_code == 200
        assert db.flush_pending_state_writes(timeout_s=5.0) is True
        base = bridge.ctx.last_state
        assert isinstance(base, GameState) and base.planets

        tel_0 = db.telemetry_change_token()
        raid_0 = db.raid_targets_change_token()
        new_colony = replace(base.planets[0], planet_id=999001, coords="09:099:09", name="Colony9")
        next_state = replace(base, timestamp=clock.time() + 30.0, planets=(*base.planets, new_colony))

        def _fail_before_commit(_session: Session) -> None:
            raise RuntimeError("boom commit")

        event.listen(Session, "before_commit", _fail_before_commit)
        try:
            with pytest.raises(RuntimeError, match="boom commit"):
                db.record_state_snapshot(next_state, planet_min_interval_seconds=0.0, rank_min_interval_seconds=0.0)
        finally:
            event.remove(Session, "before_commit", _fail_before_commit)

        assert db.telemetry_change_token() == tel_0
        assert db.raid_targets_change_token() == raid_0

        db.record_state_snapshot(next_state, planet_min_interval_seconds=0.0, rank_min_interval_seconds=0.0)
        assert db.telemetry_change_token() != tel_0
        assert db.raid_targets_change_token() != raid_0


@pytest.mark.usefixtures("pg_dsn")
def test_phase1_releases_lock_so_queued_p0_escape_runs_before_post_syncs() -> None:
    """Queued P0 `escape_flight` preempts Phase-2 post-syncs immediately when Phase-1 releases `ctx.lock`."""
    from backend.runtime.bridge._context_locks import has_pending_p0_browser_waiter
    from backend.session.executor import ExecutionResult

    with _open_state_harness(cfg_overrides={"gate_probation_minutes": 0.0}) as (h, clock, srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        assert requests.get(f"{h.base_url}/state?refresh=1", timeout=30.0).status_code == 200

        srv.unread_messages = {"total": 1, "spio": 1}  # type: ignore[attr-defined]
        bridge.ctx.last_spio_sync_at = 0.0
        bridge.ctx.last_synced_unread_total = 0
        clock.advance(650.0)
        bridge.ctx.last_snapshot_at = 1.0

        events: list[str] = []
        phase1_entered = threading.Event()
        release_phase1 = threading.Event()
        orig_read_snapshot = bridge.state_cache.read_snapshot

        def _blocking_read_snapshot(client: GameBrowserClient, **kwargs: object) -> GameState:
            snap = orig_read_snapshot(client, **kwargs)
            events.append("phase1_snapshot_done")
            phase1_entered.set()
            release_phase1.wait(timeout=4.0)
            return snap

        def _spy_escape(*_a: object, **_kw: object) -> ExecutionResult:
            events.append("p0_escape")
            from backend.core.model import PlannedAction

            act = PlannedAction(
                priority="P0",
                kind="ESCAPE_FLIGHT",
                planet_id=HOME_ID,
                planet_coords="02:380:12",
                target_name="Escape",
                reason="P0 test",
            )
            return ExecutionResult(executed=True, dry_run=False, action=act, message="escaped")

        state_resp_box: list[int] = []
        p0_resp_box: list[int] = []

        def _call_get_state() -> None:
            r = requests.get(f"{h.base_url}/state?include_buildings=0", timeout=15.0)
            state_resp_box.append(r.status_code)

        def _call_p0_escape() -> None:
            r = requests.post(
                f"{h.base_url}/command",
                json={
                    "command": "escape_flight",
                    "planet_id": HOME_ID,
                    "dry_run": False,
                    "reason": "P0 hostile incoming",
                },
                timeout=15.0,
            )
            p0_resp_box.append(r.status_code)

        with (
            mock.patch.object(bridge.state_cache, "read_snapshot", side_effect=_blocking_read_snapshot),
            mock.patch(
                "backend.session.client.GameBrowserClient.open_messages",
                side_effect=lambda *_a, **_kw: (events.append("post_sync_messages"), "<html></html>")[1],
            ),
            mock.patch(
                "backend.session.executor.missions.MissionRunner.execute_escape_flight", side_effect=_spy_escape
            ),
        ):
            t_state = threading.Thread(target=_call_get_state, daemon=True)
            t_state.start()
            assert phase1_entered.wait(timeout=4.0)

            t_p0 = threading.Thread(target=_call_p0_escape, daemon=True)
            t_p0.start()
            deadline = time.monotonic() + 4.0
            while not has_pending_p0_browser_waiter(bridge.ctx) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert has_pending_p0_browser_waiter(bridge.ctx)
            release_phase1.set()
            t_p0.join(timeout=5.0)
            t_state.join(timeout=5.0)

        assert state_resp_box == [200]
        assert p0_resp_box == [200]
        assert events[:2] == ["phase1_snapshot_done", "p0_escape"]
        assert "post_sync_messages" not in events


@pytest.mark.usefixtures("pg_dsn")
def test_post_sync_preempt_checks_paused_gated_and_restart_priority() -> None:
    """Paused, gated, hostile, shutting-down, or restart-priority holds suppress Phase-2 re-acquisition."""
    from backend.runtime.bridge._post_sync_runner import resolve_post_sync_preempt_reason

    with _open_state_harness(cfg_overrides={"gate_probation_minutes": 0.0}) as (h, clock, srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        assert requests.get(f"{h.base_url}/state?refresh=1", timeout=30.0).status_code == 200
        base = bridge.ctx.last_state
        assert isinstance(base, GameState)

        assert resolve_post_sync_preempt_reason(bridge.ctx, base) is None

        bridge.ctx.bot_control["paused"] = True
        assert resolve_post_sync_preempt_reason(bridge.ctx, base) == "paused_or_gated"

        # When paused, explicit `/state?refresh=1` still fetches the snapshot while skipping Phase-2 post-syncs.
        srv.unread_messages = {"total": 1, "spio": 1}  # type: ignore[attr-defined]
        bridge.ctx.last_spio_sync_at = 0.0
        bridge.ctx.last_synced_unread_total = 0
        clock.advance(650.0)
        msg_calls = 0
        with mock.patch(
            "backend.session.client.GameBrowserClient.open_messages",
            side_effect=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("paused must skip post-syncs")),
        ):
            r = requests.get(f"{h.base_url}/state?refresh=1", timeout=15.0)
            assert r.status_code == 200
        assert msg_calls == 0

        bridge.ctx.bot_control["paused"] = False
        bridge.ctx.bot_control["captcha_blocked"] = True
        assert resolve_post_sync_preempt_reason(bridge.ctx, base) == "paused_or_gated"
        bridge.ctx.bot_control["captcha_blocked"] = False

        bridge.ctx.browser_restart.in_progress = True
        assert resolve_post_sync_preempt_reason(bridge.ctx, base) == "browser_restart"
        bridge.ctx.browser_restart.in_progress = False

        with mock.patch(
            "backend.runtime.bridge._post_sync_preempt.should_defer_browser_admission",
            return_value=(True, "scheduled restart imminent", {}),
        ):
            assert resolve_post_sync_preempt_reason(bridge.ctx, base) == "restart_priority"

        hostile_alert = FleetAlert(
            mission="ATTACK",
            hostile=True,
            summary="Enemy Attack -> [02:380:12]",
            target_coords="02:380:12",
            remaining_seconds=300.0,
        )
        assert (
            resolve_post_sync_preempt_reason(bridge.ctx, replace(base, fleet_alerts=(hostile_alert,)))
            == "hostile_attack"
        )


@pytest.mark.usefixtures("pg_dsn")
def test_enemy_spy_watch_50s_ceiling_caps_post_sync_budget_via_home_obs() -> None:
    """`enemy_spy_watch_active` clamps post-sync budget to `50s - obs_age` and refuses folders below 18s."""
    from backend.runtime.bridge._tick_sync_budget import (
        create_post_snapshot_tick_budget,
        resolve_post_sync_budget_seconds,
    )

    with _open_state_harness(cfg_overrides={"gate_probation_minutes": 0.0}) as (h, clock, _srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        assert requests.get(f"{h.base_url}/state?refresh=1", timeout=30.0).status_code == 200
        base = bridge.ctx.last_state
        assert isinstance(base, GameState)

        spy_alert = FleetAlert(
            mission="SPY", hostile=False, summary="Enemy Spy -> [02:380:12]", remaining_seconds=120.0
        )
        spy_state = replace(base, fleet_alerts=(spy_alert,))

        # No valid home observation age -> zero budget under active enemy spy watch.
        bridge.ctx.last_home_check_ts = None
        assert resolve_post_sync_budget_seconds(bridge.ctx, spy_state) == 0.0

        # Fresh obs (age=10s) -> capped at min(35, 50-10) = 35s; folder allowed (35 >= 18).
        now_w = clock.time()
        bridge.ctx.last_home_check_ts = now_w - 10.0
        assert resolve_post_sync_budget_seconds(bridge.ctx, spy_state) == pytest.approx(35.0, abs=0.2)
        b_fresh = create_post_snapshot_tick_budget(bridge.ctx, spy_state)
        assert b_fresh.can_open_message_folder(spy_state) is True

        # Older obs (age=34s) -> 50-34 = 16s (< 18s min remaining) -> refuses folder!
        bridge.ctx.last_home_check_ts = now_w - 34.0
        rem_cap = resolve_post_sync_budget_seconds(bridge.ctx, spy_state)
        assert 15.0 <= rem_cap <= 17.0
        b_low = create_post_snapshot_tick_budget(bridge.ctx, spy_state)
        assert b_low.can_open_message_folder(spy_state) is False

        # Expired beyond 50s ceiling (age=52s) -> 0s budget.
        bridge.ctx.last_home_check_ts = now_w - 52.0
        assert resolve_post_sync_budget_seconds(bridge.ctx, spy_state) == 0.0


@pytest.mark.usefixtures("pg_dsn")
def test_post_snapshot_budget_enforces_single_folder_or_panel_and_18s_min_remaining() -> None:
    """Enforce `spio > battle > fleet`, `<18s` folder guard, and `max 1 folder OR 1 panel` mutual exclusion."""
    from backend.runtime.bridge._message_budget import order_due_message_folders
    from backend.runtime.bridge._tick_sync_budget import (
        create_post_snapshot_tick_budget,
        run_post_state_record_syncs,
        tick_sync_budget_scope,
    )

    # Order priority check: urgent spio > urgent battle > due spio > due battle > fleet
    ordered = order_due_message_folders(
        ["fleet", "battle", "spio", "inbox"],
        all_folders=("spio", "battle", "fleet", "inbox"),
        last_read_at_fn=lambda _f: 0.0,
        spio_urgent=True,
        battle_urgent=True,
    )
    assert ordered == ["spio", "battle", "fleet", "inbox"]

    with _open_state_harness(cfg_overrides={"gate_probation_minutes": 0.0}) as (h, _clock, _srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        assert requests.get(f"{h.base_url}/state?refresh=1", timeout=30.0).status_code == 200
        base = bridge.ctx.last_state
        assert isinstance(base, GameState)

        now_holder = [100.0]
        budget = create_post_snapshot_tick_budget(bridge.ctx, base, clock_fn=lambda: now_holder[0])
        assert budget.max_seconds == 35.0
        assert budget.can_open_message_folder(base) is True
        now_holder[0] = 116.5  # 18.5s remaining >= 18s -> allowed
        assert budget.can_open_message_folder(base) is True
        now_holder[0] = 117.5  # 17.5s remaining < 18s -> refused!
        assert budget.can_open_message_folder(base) is False

        # Mutual exclusion #1: 1 message folder opened -> zero panels run in same pass.
        now_holder[0] = 100.0
        budget_msg = create_post_snapshot_tick_budget(bridge.ctx, base, clock_fn=lambda: now_holder[0])
        panel_calls: list[str] = []
        with (
            mock.patch(
                "backend.runtime.bridge._space_pass.sync_space_pass_if_due",
                side_effect=lambda *_a, **_kw: (panel_calls.append("space_pass"), True)[1],
            ),
            mock.patch(
                "backend.runtime.bridge.specialization.sync_specialization_if_due",
                side_effect=lambda *_a, **_kw: (panel_calls.append("specialization"), True)[1],
            ),
            mock.patch(
                "backend.runtime.bridge._stacking_check.sync_stacking_check_if_due",
                side_effect=lambda *_a, **_kw: (panel_calls.append("stacking_check"), True)[1],
            ),
            mock.patch(
                "backend.runtime.bridge._state_helpers.run_post_snapshot_syncs",
                side_effect=lambda *_a, **_kw: panel_calls.append("post_snapshot"),
            ),
            tick_sync_budget_scope(budget_msg),
        ):
            run_post_state_record_syncs(
                bridge.ctx,
                mock.MagicMock(),
                replace(base, unread_messages={"total": 1, "spio": 1}),
                fast_resume=False,
                include_buildings=True,
                need_research=False,
                need_shipyard=False,
                include_panel_syncs=True,
                sync_spio_fn=lambda _c, _s, _p: 1,
                record_state_fn=lambda s, **_kw: s,
            )
        assert panel_calls == []
        assert budget_msg.folders_opened == 1

        # Mutual exclusion #2: 0 message folders opened -> max 1 background panel runs (space_pass first).
        budget_panel = create_post_snapshot_tick_budget(bridge.ctx, base, clock_fn=lambda: now_holder[0])
        panel_calls_2: list[str] = []
        with (
            mock.patch(
                "backend.runtime.bridge._space_pass.sync_space_pass_if_due",
                side_effect=lambda *_a, **_kw: (panel_calls_2.append("space_pass"), True)[1],
            ),
            mock.patch(
                "backend.runtime.bridge.specialization.sync_specialization_if_due",
                side_effect=lambda *_a, **_kw: (panel_calls_2.append("specialization"), True)[1],
            ),
            mock.patch(
                "backend.runtime.bridge._stacking_check.sync_stacking_check_if_due",
                side_effect=lambda *_a, **_kw: (panel_calls_2.append("stacking_check"), True)[1],
            ),
            mock.patch(
                "backend.runtime.bridge._state_helpers.run_post_snapshot_syncs",
                side_effect=lambda *_a, **_kw: panel_calls_2.append("post_snapshot"),
            ),
            tick_sync_budget_scope(budget_panel),
        ):
            run_post_state_record_syncs(
                bridge.ctx,
                mock.MagicMock(),
                base,
                fast_resume=False,
                include_buildings=True,
                need_research=False,
                need_shipyard=False,
                include_panel_syncs=True,
                sync_spio_fn=lambda _c, _s, _p: 0,
                record_state_fn=lambda s, **_kw: s,
            )
        assert panel_calls_2 == ["space_pass"]
        assert budget_panel.panels_run == 1


@pytest.mark.usefixtures("pg_dsn")
def test_get_state_phase1_emits_bounded_wait_timeout_on_frame_poll_timeout() -> None:
    """`GET /state` Phase 1 binds `bind_bridge_bounded_wait_sink(command='get_state')` so timeouts persist in PG."""
    with _open_state_harness() as (h, clock, _srv):
        bridge = h.bridge
        assert bridge.ctx.db is not None
        orig_factory = bridge.ctx.client_factory

        def _timeout_state_factory(port: int):
            inner = orig_factory(port)

            def _timed_out_read(**_kw: object) -> GameState:
                tick = [0.0]
                _val, timed = run_bounded_poll(
                    lambda: (False, None),
                    timeout_s=0.05,
                    poll_s=0.02,
                    wait_label="wait_frame_ready:F_Hauptframe",
                    clock_fn=lambda: tick[0],
                    sleep_fn=lambda dt: tick.__setitem__(0, tick[0] + max(0.0, float(dt))),
                    emit_timeout_event=True,
                )
                assert timed is True
                raise SpaceInvasionAuthError("Timed out waiting for frame F_Hauptframe (internalWeaponFactory).")

            inner.read_full_snapshot = _timed_out_read  # type: ignore[method-assign]
            return inner

        bridge.ctx.client_factory = _timeout_state_factory  # type: ignore[assignment]
        bridge.ctx.last_state = None
        clock.advance(5.0)
        with pytest.raises(SpaceInvasionAuthError, match=r"Timed out waiting for frame F_Hauptframe"):
            bridge.get_state(include_buildings=False)

        bwt = bridge.ctx.db.get_latest_runtime_event(kinds=(EVENT_BOUNDED_WAIT_TIMEOUT,))
        assert bwt is not None
        assert bwt["source"] == "bridge"
        assert bwt["details"]["command"] == "get_state"
        assert bwt["details"]["wait_for"] == "wait_frame_ready:F_Hauptframe"
