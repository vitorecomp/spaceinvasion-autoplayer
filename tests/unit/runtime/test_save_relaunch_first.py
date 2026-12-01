"""E2E and unit tests for `save-relaunch-first` arrival wakeup, 1-page Hub read, and `[flush, standing save]` first."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import datetime as dt
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
)
from backend.core.standing_save import is_standing_save_action
from backend.core.standing_save_priority import (
    STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS,
    collect_standing_save_return_etas,
    has_matured_standing_save_return,
    prune_arrived_standing_save_queues,
)
from backend.runtime.commander import (
    compute_next_wakeup_seconds,
    run_commander_tick,
)
from backend.session.auth import AntiBotChallengeError
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _utc_ts(hour: int, minute: int, second: int = 0, *, day: int = 29) -> float:
    return dt.datetime(2026, 11, day, hour, minute, second, tzinfo=dt.timezone.utc).timestamp()


class _ArrivalHubServer(FakeSpaceInvasionServer):
    """Test server with configurable starbase arrival hook and optional `build_ship(s16)` refusal."""

    def __init__(
        self,
        *args: Any,
        returning_eta: float | None = None,
        returning_s16: int = 105,
        reject_s16_flush: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.returning_eta: float | None = returning_eta
        self.returning_s16: int = int(returning_s16)
        self.reject_s16_flush = reject_s16_flush
        self._wf_visits: int = 0
        self.on_action_hook: Any = None
        self.ordered_events: list[dict[str, Any]] = []

    def _sync_own_fadata(self) -> None:
        if self.returning_eta is None:
            self.own_fadata_rows = []
            return
        rem_s = max(0, int(round(self.returning_eta - self.clock.time())))
        row = json.dumps(
            {
                "id": 330000001,
                "t": rem_s,
                "a": "SAVE",
                "return": True,
                "start": "[02:380:12] Hub",
                "dest": "[02:380:08] NearestSave",
                "tt": f"{self.returning_s16} Imperial starbase",
            }
        )
        self.own_fadata_rows = [row]

    def _render_frame_inner(self, frame_id: str, url: str, form_data: dict[str, Any] | None = None) -> tuple[str, str]:
        self._sync_own_fadata()
        qs = parse_qs(urlparse(url).query)
        action = qs.get("action", [""])[0]
        if self.reject_s16_flush and frame_id == "F_Hauptframe" and action == "internalWeaponFactory":
            self._wf_visits += 1
            if self._wf_visits >= 2:
                self.ordered_events.append({"action": "build_ship_rejected", "sid": 16})
                self.action_log.append({"action": "build_ship_rejected", "sid": 16})
                ap = self._active_planet()
                sq = self.sid_query()
                sq_amp = f"&{sq}" if sq else ""
                html = super()._render_weapon_factory_html(ap, sq_amp)
                html = html.replace('name="ship[16]"', 'name="locked_ship_16" disabled="disabled"')
                return url, html
        before_actions = len(self.action_log)
        before_fleets = len(self.launched_fleets)
        res = super()._render_frame_inner(frame_id, url, form_data)
        for act_entry in self.action_log[before_actions:]:
            self.ordered_events.append(dict(act_entry))
        for flt_entry in self.launched_fleets[before_fleets:]:
            self.ordered_events.append({"action": "fleet", **flt_entry})
        if self.on_action_hook is not None and (
            len(self.action_log) > before_actions or len(self.launched_fleets) > before_fleets
        ):
            self.on_action_hook(self)
        return res


def _build_arrival_server(
    clock: FakeClock,
    *,
    docked_s16: int,
    returning_eta: float | None = None,
    returning_s16: int = 105,
    reject_s16_flush: bool = False,
) -> _ArrivalHubServer:
    planets = {
        12476: {
            "planet_id": 12476,
            "name": "Hub",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 18,
            "fields_used": 300,
            "fields_max": 300,
            "resources": [2_000_000, 35_000_000, 28_000_000, 35_000_000],
            "storage": [250_000_000, 250_000_000, 250_000_000, 250_000_000],
            "energy": {"produced": 30_000, "used": 20_000},
            "buildings": {
                "b1": 31,
                "b2": 26,
                "b3": 28,
                "b4": 24,
                "b5": 30,
                "b7": 10,
                "b8": 14,
                "b9": 13,
                "b10": 14,
                "b17": 2,
            },
            "ships": {"s16": docked_s16, "s3": 40, "s10": 10, "s11": 25},
            "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
        },
        12475: {
            "planet_id": 12475,
            "name": "NearestSave",
            "coords": "02:380:08",
            "planet_type": "normal",
            "temperature": 22,
            "fields_used": 100,
            "fields_max": 280,
            "resources": [200_000, 200_000, 200_000, 200_000],
            "storage": [50_000_000, 50_000_000, 50_000_000, 50_000_000],
            "energy": {"produced": 10_000, "used": 6_000},
            "buildings": {"b1": 20, "b2": 20, "b3": 20, "b4": 20, "b5": 15, "b10": 8},
            "ships": {"s3": 10},
            "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
        },
        12472: {
            "planet_id": 12472,
            "name": "ColRich",
            "coords": "02:378:08",
            "planet_type": "normal",
            "temperature": 20,
            "fields_used": 110,
            "fields_max": 280,
            "resources": [50_000_000, 5_000_000, 40_000_000, 5_000_000],
            "storage": [100_000_000, 100_000_000, 100_000_000, 100_000_000],
            "energy": {"produced": 15_000, "used": 8_000},
            "buildings": {"b1": 24, "b2": 22, "b3": 24, "b4": 22, "b5": 12, "b10": 8},
            "ships": {"s3": 40, "s11": 20},
            "economy_rates": {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
        },
    }
    srv = _ArrivalHubServer(
        clock=clock,
        active_planet_id=12476,
        planets=planets,
        researches={
            "r1": 15,
            "r2": 12,
            "r3": 10,
            "r4": 12,
            "r5": 12,
            "r6": 10,
            "r7": 12,
            "r8": 12,
            "r9": 12,
            "r10": 12,
            "r11": 12,
            "r12": 12,
            "r13": 10,
            "r14": 10,
            "r15": 10,
        },
        speedup_factor=20.0,
        deduct_dispatched_ships=True,
        returning_eta=returning_eta,
        returning_s16=returning_s16,
        reject_s16_flush=reject_s16_flush,
    )
    srv.fleet_step2_speed_select = True
    return srv


def _cfg(*, quiet_hours_utc: str = "") -> StrategyConfig:
    return StrategyConfig(
        planner_mode="heuristic",
        max_planets=3,
        allow_multi_planet=True,
        allow_research=False,
        allow_shipyard=True,
        allow_transport=True,
        allow_fleetsave=True,
        starbase_program_enabled=True,
        starbase_sink_enabled=True,
        starbase_standing_save_enabled=True,
        starbase_save_min_docked=1,
        action_batch_interval_seconds=120,
        gate_probation_minutes=0,
        operator_quiet_hours_utc=quiet_hours_utc,
    )


def test_arrival_wakeup_waits_eta_plus_buffer_and_reads_one_page_then_flush_and_save_first() -> None:
    t0 = _utc_ts(22, 50, 0)
    eta = t0 + 40.0
    clock = FakeClock(initial=t0, realtime=False)
    srv = _build_arrival_server(clock, docked_s16=0, returning_eta=eta, returning_s16=105)
    cfg = _cfg(quiet_hours_utc="23:00-07:00")
    with E2ETestHarness(server=srv, config=cfg, clock=clock) as h:
        assert h.api is not None and h.bridge is not None
        st0 = h.api.get_state(include_buildings=True)
        filler_act = PlannedAction(
            priority="P2",
            kind="BUILD",
            planet_id=12475,
            planet_coords="02:380:08",
            target_id=1,
            target_name="Pig iron mine",
            reason="Wait filler",
            executable_now=False,
            wait_seconds=600.0,
        )
        eta_obs = collect_standing_save_return_etas(st0, cfg)[0][0]
        expected_wake = max(0.0, eta_obs - float(st0.timestamp or 0.0)) + STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS
        wake_s, wake_rsn = compute_next_wakeup_seconds(
            st0, filler_act, [], min_interval_s=120.0, max_idle_s=900.0, quiet_hours_active=True
        )
        assert abs(wake_s - expected_wake) <= 0.5
        assert 40.0 <= wake_s <= 45.0
        assert "standing save" in wake_rsn.lower()

        # Advance past ETA + 4s buffer and simulate returning 105x s16 docking on Hub.
        clock.advance(40.0 + STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS + 1.0)
        srv.planets[12476]["ships"]["s16"] = 105
        srv.returning_eta = None
        views_before = len(srv.page_view_log)

        _, _, _, _, outcomes = run_commander_tick(h.api, live=True, max_actions=6, config=cfg)
        assert outcomes and all(bool(o.get("executed")) for o in outcomes[:2])

        # Arrival read before first action loaded strictly 1 F_planets page (no internalHome/buildings/spio)!
        pre_action_views = srv.page_view_log[views_before:]
        assert pre_action_views and pre_action_views[0]["frame"] == "F_planets"
        # Before the flush action navigated to internalWeaponFactory, zero internalHome/internalBuildings views happened.
        first_wf_idx = next(
            (idx for idx, pv in enumerate(pre_action_views) if pv.get("action") == "internalWeaponFactory"),
            len(pre_action_views),
        )
        assert [pv["frame"] for pv in pre_action_views[:first_wf_idx]] == ["F_planets"]

        # Action #1 = BUILD_SHIP(s16) flush; Action #2 (same tick, zero transports/other Hub fleets in between) = Save!
        assert srv.ordered_events and srv.ordered_events[0]["action"] == "build_ship", (
            f"events={srv.ordered_events} outcomes={outcomes}"
        )
        assert srv.ordered_events[0]["sid"] == 16, f"events={srv.ordered_events}"
        assert len(srv.launched_fleets) >= 1, f"events={srv.ordered_events} outcomes={outcomes}"
        assert srv.launched_fleets[0]["target_coords"] in {"02:380:08", "02:378:08"}, (
            f"launched={srv.launched_fleets} events={srv.ordered_events} outcomes={outcomes}"
        )
        assert int(srv.planets[12476]["ships"].get("s16", 0)) == 0
        # Nothing non-P0 from Hub or colonies ran before the standing save launched!
        save_log_idx = next(
            i
            for i, a in enumerate(srv.ordered_events)
            if a.get("action") == "fleet" and a.get("target_coords") in {"02:380:08", "02:378:08"}
        )
        assert all(a.get("action") == "build_ship" and a.get("sid") == 16 for a in srv.ordered_events[:save_log_idx]), (
            f"events={srv.ordered_events}"
        )


def test_mid_batch_arrival_triggers_one_page_hub_read_and_preempts_queued_transports() -> None:
    t0 = _utc_ts(6, 4, 0, day=30)
    eta = t0 + 15.0
    clock = FakeClock(initial=t0, realtime=False)
    srv = _build_arrival_server(clock, docked_s16=0, returning_eta=eta, returning_s16=105)
    # Give ColRich a build + Hub idle until arrival so Action #1 runs on colony, advancing clock past ETA + 4s!
    cfg = _cfg(quiet_hours_utc="06:10-08:00")
    step_fired = [False]

    def _on_first_action(server: FakeSpaceInvasionServer) -> None:
        if step_fired[0]:
            return
        step_fired[0] = True
        clock.advance(25.0)
        server.planets[12476]["ships"]["s16"] = 109
        if isinstance(server, _ArrivalHubServer):
            server.returning_eta = None

    srv.on_action_hook = _on_first_action
    with E2ETestHarness(server=srv, config=cfg, clock=clock) as h:
        assert h.api is not None and h.bridge is not None
        h.api.get_state(include_buildings=True)
        _, _, _, _, outcomes = run_commander_tick(h.api, live=True, max_actions=6, config=cfg)
        assert outcomes and step_fired[0] is True
        # First action ran on colony; mid-batch Hub arrival check detected 109 docked s16 via F_planets
        # and IMMEDIATELY ran flush (build_ship 16) + standing save ahead of remaining colony builds/transports!
        build_16_idx = next(
            (i for i, a in enumerate(srv.ordered_events) if a.get("action") == "build_ship" and a.get("sid") == 16),
            None,
        )
        save_idx = next(
            (
                i
                for i, a in enumerate(srv.ordered_events)
                if a.get("action") == "fleet" and a.get("target_coords") in {"02:380:08", "02:378:08"}
            ),
            None,
        )
        assert build_16_idx == 1, f"events={srv.ordered_events} outcomes={outcomes}"
        assert save_idx == 2, f"events={srv.ordered_events} outcomes={outcomes}"
        assert int(srv.planets[12476]["ships"].get("s16", 0)) == 0


def test_failed_s16_flush_releases_hold_and_launches_standing_save_same_tick() -> None:
    t0 = _utc_ts(22, 55, 0)
    clock = FakeClock(initial=t0, realtime=False)
    srv = _build_arrival_server(clock, docked_s16=109, reject_s16_flush=True)
    cfg = _cfg(quiet_hours_utc="23:00-07:00")
    with E2ETestHarness(server=srv, config=cfg, clock=clock) as h:
        assert h.api is not None
        h.api.get_state(include_buildings=True)
        _, _, _, _, outcomes = run_commander_tick(h.api, live=True, max_actions=4, config=cfg)
        # Flush attempt rejected on server -> Commander skipped waiting and launched 109x s16 IN THE SAME TICK!
        assert srv.ordered_events and srv.ordered_events[0]["action"] == "build_ship_rejected", (
            f"events={srv.ordered_events} outcomes={outcomes}"
        )
        assert (
            len(srv.ordered_events) >= 2
            and srv.ordered_events[1]["action"] == "fleet"
            and srv.ordered_events[1]["target_coords"] in {"02:380:08", "02:378:08"}
        ), f"events={srv.ordered_events} outcomes={outcomes}"
        assert int(srv.planets[12476]["ships"].get("s16", 0)) == 0


def test_clock_skew_preserves_unlanded_queue_then_prunes_when_docked() -> None:
    t0 = _utc_ts(6, 5, 0, day=30)
    eta = t0 + 10.0
    clock = FakeClock(initial=t0, realtime=False)
    # At ETA + 5s server F_planets STILL shows 0 docked s16 (server clock skew), then docks on second check!
    srv = _build_arrival_server(clock, docked_s16=0, returning_eta=eta, returning_s16=105)
    cfg = _cfg()
    with E2ETestHarness(server=srv, config=cfg, clock=clock) as h:
        assert h.bridge is not None and h.api is not None
        st_init = h.api.get_state(include_buildings=True)
        assert len(collect_standing_save_return_etas(st_init, cfg)) == 1

        clock.advance(10.0 + STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS + 1.0)
        v_pre = len(srv.page_view_log)
        st_skew = h.api.get_state(include_buildings=True)
        views_used = srv.page_view_log[v_pre:]
        # Only 1 page view (F_planets) even though include_buildings=True was requested!
        assert [v["frame"] for v in views_used] == ["F_planets"]
        # Unlanded queue was preserved despite finish_ts <= now_wall so wakeup/retry never loses track of 105x s16!
        assert len(collect_standing_save_return_etas(st_skew, cfg)) == 1
        assert has_matured_standing_save_return(st_skew, cfg, now_wall=clock.time()) is True

        # Within 15s cooldown, cache serves state cleanly without spamming extra page views.
        v_cd = len(srv.page_view_log)
        _ = h.api.get_state(include_buildings=False)
        assert len(srv.page_view_log) == v_cd

        # After 15s cooldown with docked s16 on F_planets, 1 page read updates docked=105 and prunes arrived queue!
        clock.advance(16.0)
        srv.planets[12476]["ships"]["s16"] = 105
        v_post = len(srv.page_view_log)
        st_landed = h.api.get_state(include_buildings=False)
        assert [v["frame"] for v in srv.page_view_log[v_post:]] == ["F_planets"]
        assert st_landed.planets[0].ships.get("s16") == 105
        assert collect_standing_save_return_etas(st_landed, cfg) == ()


def test_ai_planner_hybrid_mode_orders_flush_then_standing_save_first() -> None:
    t0 = _utc_ts(22, 55, 0)
    clock = FakeClock(initial=t0, realtime=False)
    srv = _build_arrival_server(clock, docked_s16=109)
    cfg = replace(_cfg(quiet_hours_utc="23:00-07:00"), planner_mode="ai_planner", planner_valuation="starbase")
    with E2ETestHarness(server=srv, config=cfg, clock=clock) as h:
        assert h.bridge is not None and h.api is not None
        st = h.api.get_state(include_buildings=True)
        # Seed active AI plan with competing P1 BUILD / TRANSPORT ahead in steps
        assert h.bridge.ctx.db is not None
        h.bridge.ctx.db.record_ai_planner_run(
            {
                "ok": True,
                "status": "ok",
                "steps": [
                    {
                        "seq": 1,
                        "action": "BUILD",
                        "planet_id": 12472,
                        "planet_coords": "02:378:08",
                        "building_id": 1,
                        "target_level": 25,
                        "priority": "P1",
                    }
                ],
                "summary": {"status": "ok"},
            },
            set_active=True,
        )
        acts = h.bridge.plan_assembly.plan_with_context(st, config=cfg)
        exec_non_p0 = [a for a in acts if a.priority != "P0" and (a.executable_now or is_standing_save_action(a))]
        assert exec_non_p0[0].kind == "BUILD_SHIP" and exec_non_p0[0].target_id == 16 and exec_non_p0[0].executable_now
        assert is_standing_save_action(exec_non_p0[1])


def test_hub_arrival_read_calls_ensure_in_game_and_pauses_on_turnstile_without_planets_reload() -> None:
    t0 = _utc_ts(6, 5, 0, day=30)
    eta = t0 + 10.0
    clock = FakeClock(initial=t0, realtime=False)
    srv = _build_arrival_server(clock, docked_s16=0, returning_eta=eta, returning_s16=105)
    cfg = _cfg()
    with E2ETestHarness(server=srv, config=cfg, clock=clock) as h:
        assert h.bridge is not None
        _ = h.bridge.get_state(include_buildings=True)
        clock.advance(10.0 + STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS + 1.0)

        calls: list[str] = []
        orig_factory = h.bridge.ctx.client_factory

        @contextmanager
        def _turnstile_factory(port: int):
            with orig_factory(port) as real_client:
                orig_read = real_client.read_planets_overview

                def _fail_ensure(*, priority: str = "normal") -> None:
                    calls.append(f"ensure:{priority}")
                    raise AntiBotChallengeError("Turnstile security verification")

                def _spy_read(**kw: Any) -> Any:
                    calls.append("read_planets_overview")
                    return orig_read(**kw)

                real_client.ensure_in_game = _fail_ensure  # type: ignore[method-assign]
                real_client.read_planets_overview = _spy_read  # type: ignore[method-assign]
                yield real_client

        h.bridge.ctx.client_factory = _turnstile_factory
        views_before = len(srv.page_view_log)
        with pytest.raises(AntiBotChallengeError):
            h.bridge.get_state(include_buildings=True)

        assert calls == ["ensure:interactive"]
        assert srv.page_view_log[views_before:] == []
        assert h.bridge.ctx.bot_control["captcha_blocked"] is True
        assert h.bridge.ctx.bot_control["paused"] is True


def test_prune_arrived_standing_save_queues_keeps_future_returning_wave_and_prefers_earliest_eta() -> None:
    t0 = _utc_ts(6, 5, 0, day=30)
    hub_prev = PlanetState(
        planet_id=12476,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=18,
        fields_used=300,
        fields_max=300,
        resources=Resources(2_000_000, 35_000_000, 28_000_000, 35_000_000),
        storage=Resources(250_000_000, 250_000_000, 250_000_000, 250_000_000),
        energy=EnergyBalance(30_000, 20_000),
        ships={"s16": 0},
    )
    hub_now = replace(hub_prev, ships={"s16": 105})
    q_future_4h = QueueJob(
        category="fleet",
        name="Save -> [02:380:08] ↩",
        detail="Returning · 4x s16",
        finish_ts=t0 + 14_400.0,
        origin_coords="02:380:12",
    )
    q_landed_105 = QueueJob(
        category="fleet",
        name="Save -> [02:380:08] ↩",
        detail="Returning · 105x s16",
        finish_ts=t0 - 5.0,
        origin_coords="02:380:12",
    )
    base_kw: dict[str, Any] = {
        "universe_id": 31,
        "user_id": 103603,
        "nickname": "cmdr",
        "timestamp": t0,
        "active_planet_id": 12476,
    }
    prev_st = GameState(planets=(hub_prev,), active_queues=(q_future_4h, q_landed_105), **base_kw)
    now_st = GameState(planets=(hub_now,), active_queues=(q_future_4h, q_landed_105), **base_kw)

    # 1) Future 4h returning wave must NEVER be pruned before the matured 105x s16 landing wave.
    pruned = prune_arrived_standing_save_queues(prev_st, now_st, now_wall=t0)
    assert pruned.active_queues == (q_future_4h,)

    # 2) Shipyard 1x s16 completion must NOT prune a 1x s16 fleet returning in 4h.
    q_future_1 = replace(q_future_4h, detail="Returning · 1x s16")
    prev_sy = GameState(planets=(hub_prev,), active_queues=(q_future_1,), **base_kw)
    now_sy = GameState(planets=(replace(hub_prev, ships={"s16": 1}),), active_queues=(q_future_1,), **base_kw)
    assert prune_arrived_standing_save_queues(prev_sy, now_sy, now_wall=t0).active_queues == (q_future_1,)

    # 3) Two waves inside <=300s window: matured/earlier ETA consumes gain ahead of newer ETA listed first.
    q_near_future = replace(q_future_4h, finish_ts=t0 + 120.0)
    now_near = GameState(planets=(hub_now,), active_queues=(q_near_future, q_landed_105), **base_kw)
    assert prune_arrived_standing_save_queues(prev_st, now_near, now_wall=t0).active_queues == (q_near_future,)
