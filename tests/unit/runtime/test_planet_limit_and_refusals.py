"""Commit 1 tests: universe planet-limit parsing, daily sync, effective limit, and refusal cap."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import time
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
)
from backend.core.planet_limit import COLONY_REFUSAL_CAP_TTL_S, resolve_effective_max_planets
from backend.parsing import parse_universe_planet_limit, parse_universe_research_records
from backend.planner.heuristics import plan_actions
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._colony_refusal import (
    evaluate_colony_refusals_for_ctx,
    get_colony_refusal_state,
    track_colony_dispatch_for_refusal_ctx,
)
from backend.runtime.bridge._ledgers_universe import (
    effective_max_planets,
    get_universe_status,
    sync_universe_status_if_due,
)
from backend.session.executor import ExecutionResult

_BERLIN = ZoneInfo("Europe/Berlin")

_LIVE_UNIVERSE_HTML = """
<table>
  <tr>
    <td class="nachricht uni-k">planets</td>
    <td class="nachricht uni-v">14 (+3 <span style="font-size:10px">"Shop"</span>)</td>
  </tr>
  <tr>
    <td>Mining technology</td>
    <td>24</td>
    <td>TopMiner [01:015:08]</td>
  </tr>
</table>
"""


def _planet(
    pid: int,
    coords: str,
    *,
    fields_max: int = 320,
    ptype: str = "normal",
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type=ptype,
        temperature=20,
        fields_used=60,
        fields_max=fields_max,
        resources=Resources(200_000, 200_000, 200_000, 200_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(1000, 400),
        buildings={"b1": 10, "b2": 10, "b3": 10, "b4": 8, "b5": 10, "b8": 5, "b9": 6},
        ships=ships or {},
    )


def _empire_state(
    normal_count: int,
    *,
    timestamp: float = 1_795_000_000.0,
    queues: tuple[QueueJob, ...] = (),
    ships_on_hw: dict[str, int] | None = None,
    with_asteroid: bool = False,
) -> GameState:
    planets = [
        _planet(
            1000 + i,
            f"02:380:{i + 1:02d}",
            ships=(ships_on_hw if i == 0 else None),
        )
        for i in range(normal_count)
    ]
    if with_asteroid:
        planets.append(_planet(9999, "02:380:15", fields_max=15, ptype="asteroid"))
    return GameState(
        universe_id=313,
        user_id=1,
        nickname="cmdr",
        timestamp=timestamp,
        planets=tuple(planets),
        active_planet_id=planets[0].planet_id if planets else 0,
        active_queues=queues,
    )


def test_parse_universe_planet_limit_variants() -> None:
    assert parse_universe_planet_limit(_LIVE_UNIVERSE_HTML) == (14, 3)
    assert parse_universe_research_records(_LIVE_UNIVERSE_HTML)["r1"]["level"] == 24

    base_only = '<table><tr><td class="nachricht uni-k">planets</td><td class="nachricht uni-v">12</td></tr></table>'
    assert parse_universe_planet_limit(base_only) == (12, None)

    absent = "<table><tr><td>other</td><td>99</td></tr></table>"
    assert parse_universe_planet_limit(absent) == (None, None)
    assert parse_universe_planet_limit(None) == (None, None)
    assert parse_universe_planet_limit("") == (None, None)


def test_resolve_effective_max_planets_matrix() -> None:
    now_t = 1_795_000_000.0
    cfg_on = StrategyConfig(max_planets=11, planet_limit_from_universe=True)
    cfg_off = StrategyConfig(max_planets=11, planet_limit_from_universe=False)

    assert resolve_effective_max_planets(cfg_on, now_ts=now_t) == 11
    assert resolve_effective_max_planets(cfg_on, universe_status={"planet_limit": None}, now_ts=now_t) == 11
    assert resolve_effective_max_planets(cfg_on, universe_status={"planet_limit": 14}, now_ts=now_t) == 14

    active_cap = {"cap_planets": 12, "cap_expires_ts": now_t + 3600.0}
    assert (
        resolve_effective_max_planets(
            cfg_on,
            universe_status={"planet_limit": 14},
            refusal_cap=active_cap,
            now_ts=now_t,
        )
        == 12
    )
    assert (
        resolve_effective_max_planets(
            cfg_on,
            universe_status={"planet_limit": 14},
            refusal_cap=active_cap,
            now_ts=now_t + 3601.0,
        )
        == 14
    )
    assert (
        resolve_effective_max_planets(
            cfg_off,
            universe_status={"planet_limit": 14},
            refusal_cap={"cap_planets": 9, "cap_expires_ts": now_t + 3600.0},
            now_ts=now_t,
        )
        == 11
    )


def test_daily_universe_visit_once_per_berlin_day_preserves_research_and_dashboard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(max_planets=11, planet_limit_from_universe=True), cfg_path)
    day1_2330 = datetime(2026, 11, 23, 23, 30, 0, tzinfo=_BERLIN).timestamp()
    day1_2355 = datetime(2026, 11, 23, 23, 55, 0, tzinfo=_BERLIN).timestamp()
    day2_0005 = datetime(2026, 11, 24, 0, 5, 0, tzinfo=_BERLIN).timestamp()
    clock_now = [day1_2330]
    monkeypatch.setattr(time, "time", lambda: clock_now[0])

    fake_client = MagicMock()
    fake_client.navigate_menu.return_value = _LIVE_UNIVERSE_HTML
    state = _empire_state(11, timestamp=day1_2330)

    bridge = GameApiBridge(
        client_factory=lambda _p: fake_client,
        config_path=cfg_path,
        db_path=tmp_path / "state" / "backend.db",
        log_dir=None,
    )
    try:
        assert (
            sync_universe_status_if_due(bridge.ctx, fake_client, state, priority="interactive", now_ts=day1_2330)
            is False
        )
        assert fake_client.navigate_menu.call_count == 0

        assert sync_universe_status_if_due(bridge.ctx, fake_client, state, priority="normal", now_ts=day1_2330) is True
        assert fake_client.navigate_menu.call_count == 1
        fake_client.navigate_menu.assert_called_with("internalUniverse", priority="normal")

        uni = get_universe_status(bridge.ctx)
        assert uni["day"] == "2026-11-23"
        assert uni["planet_limit"] == 14
        assert uni["shop_extra"] == 3
        assert float(uni["read_ts"] or 0.0) == day1_2330
        assert effective_max_planets(bridge.ctx, now_ts=day1_2330) == 14

        assert bridge.ctx.db is not None
        recs = bridge.ctx.db.get_universe_research_max()
        r1 = next(r for r in recs if r["key"] == "r1")
        assert int(r1["server_record_level"]) == 24

        bridge.views.get_dashboard()
        bridge.wait_for_snapshot_rebuild()
        dash = bridge.views.get_dashboard()
        assert dash["universe_status"] == uni

        # Second check on the same Europe/Berlin day skips navigation.
        clock_now[0] = day1_2355
        assert sync_universe_status_if_due(bridge.ctx, fake_client, state, priority="normal", now_ts=day1_2355) is False
        assert fake_client.navigate_menu.call_count == 1

        # After Europe/Berlin midnight -> visits once again on the new day.
        clock_now[0] = day2_0005
        assert sync_universe_status_if_due(bridge.ctx, fake_client, state, priority="normal", now_ts=day2_0005) is True
        assert fake_client.navigate_menu.call_count == 2
        assert get_universe_status(bridge.ctx)["day"] == "2026-11-24"

        # With planet_limit_from_universe disabled, day 3 does not visit and setting wins.
        bridge.ctx.strategy_config = StrategyConfig(max_planets=11, planet_limit_from_universe=False)
        day3 = day2_0005 + 86400.0
        clock_now[0] = day3
        assert sync_universe_status_if_due(bridge.ctx, fake_client, state, priority="normal", now_ts=day3) is False
        assert fake_client.navigate_menu.call_count == 2
        assert effective_max_planets(bridge.ctx, now_ts=day3) == 11
    finally:
        bridge.close()


def test_refusal_cap_after_two_consecutive_refusals_clears_on_new_colony_and_expires(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(
        StrategyConfig(max_planets=11, planet_limit_from_universe=True, allow_colonize=True, allow_shipyard=True),
        cfg_path,
    )
    t0 = 1_795_000_000.0
    clock_now = [t0]
    monkeypatch.setattr(time, "time", lambda: clock_now[0])
    bridge = GameApiBridge(
        client_factory=lambda _p: MagicMock(),
        config_path=cfg_path,
        db_path=tmp_path / "state" / "backend.db",
        log_dir=None,
    )
    try:
        from backend.runtime.bridge._ledgers_universe import record_universe_status

        record_universe_status(bridge.ctx, planet_limit=14, shop_extra=3, ts=t0)
        assert effective_max_planets(bridge.ctx, now_ts=t0) == 14

        # Below max_planets setting (10 < 11): failed colonization does NOT increment refusal count.
        clock_now[0] = t0 + 1000.0
        st_10_fly = _empire_state(
            10,
            timestamp=t0,
            queues=(
                QueueJob(category="fleet", name="Colonize → 02:381:01", detail="Outbound · 5m", finish_ts=t0 + 300.0),
            ),
        )
        bridge.state_cache.record_state(st_10_fly, fetched_buildings=True, fetched_research=True)
        evaluate_colony_refusals_for_ctx(bridge.ctx, _empire_state(10, timestamp=t0 + 1000.0), now_ts=t0 + 1000.0)
        assert get_colony_refusal_state(bridge.ctx, now_ts=t0 + 1000.0)["consecutive_refusals"] == 0

        # At 11 normal planets (>= 11 setting): outbound flight 1 disappears.
        st_11 = _empire_state(11, timestamp=t0 + 1000.0)
        act_col1 = PlannedAction(
            priority="P1",
            kind="COLONIZE",
            planet_id=1000,
            planet_coords="02:380:01",
            target_name="Colonize 02:382:04",
            reason="expand",
        )
        bridge.intel_sync.record_colony_dispatch_outcome_locked(
            st_11,
            ExecutionResult(action=act_col1, executed=True, dry_run=False, message="Launched"),
            cmd="tick_once",
        )
        track_colony_dispatch_for_refusal_ctx(
            bridge.ctx,
            st_11,
            target_coords="02:382:04",
            origin_coords="02:380:01",
            now_ts=t0 + 1000.0,
        )
        clock_now[0] = t0 + 1010.0
        st_11_fly1 = _empire_state(
            11,
            timestamp=t0 + 1010.0,
            queues=(
                QueueJob(category="fleet", name="Colonize → 02:382:04", detail="Outbound · 5m", finish_ts=t0 + 1300.0),
            ),
        )
        assert evaluate_colony_refusals_for_ctx(bridge.ctx, st_11_fly1, now_ts=t0 + 1010.0) == 0
        # Gone at +500s (<= 10 min grace): NOT refused yet.
        clock_now[0] = t0 + 1800.0
        assert evaluate_colony_refusals_for_ctx(bridge.ctx, st_11, now_ts=t0 + 1800.0) == 0
        # Gone at +601s after arrival: 1st refusal recorded, cap still 14, no notification.
        clock_now[0] = t0 + 1901.0
        assert evaluate_colony_refusals_for_ctx(bridge.ctx, st_11, now_ts=t0 + 1901.0) == 1
        assert get_colony_refusal_state(bridge.ctx, now_ts=t0 + 1901.0)["consecutive_refusals"] == 1
        assert effective_max_planets(bridge.ctx, now_ts=t0 + 1901.0) == 14
        assert bridge.ctx.db is not None
        assert len(bridge.ctx.db.get_notifications()) == 0

        # A new colony appearing clears the consecutive refusal count back to 0.
        clock_now[0] = t0 + 2000.0
        st_12 = _empire_state(12, timestamp=t0 + 2000.0)
        bridge.intel_sync.record_new_colonies_locked(st_11, st_12)
        assert get_colony_refusal_state(bridge.ctx, now_ts=t0 + 2000.0)["consecutive_refusals"] == 0

        # Now two consecutive refusals at 12 normal planets set cap = 12 for 7 days and raise 1 notification.
        for idx, tc in enumerate(("02:383:04", "02:384:05"), start=1):
            arr = t0 + 3000.0 * idx
            clock_now[0] = arr - 100.0
            fly_st = _empire_state(
                12,
                timestamp=arr - 100.0,
                queues=(QueueJob(category="fleet", name=f"Colonize → {tc}", detail="Outbound · 2m", finish_ts=arr),),
            )
            assert evaluate_colony_refusals_for_ctx(bridge.ctx, fly_st, now_ts=arr - 100.0) == 0
            clock_now[0] = arr + 605.0
            assert (
                evaluate_colony_refusals_for_ctx(
                    bridge.ctx, _empire_state(12, timestamp=arr + 605.0), now_ts=arr + 605.0
                )
                == 1
            )

        clock_now[0] = t0 + 7000.0
        ref_st = get_colony_refusal_state(bridge.ctx, now_ts=clock_now[0])
        assert ref_st["consecutive_refusals"] == 2
        assert ref_st["cap_planets"] == 12
        assert effective_max_planets(bridge.ctx, now_ts=clock_now[0]) == 12

        notifs = bridge.ctx.db.get_notifications()
        assert len(notifs) == 1
        assert "12" in str(notifs[0]["title"])
        assert bridge.ctx.db.get_colony_attempts_summary()["failed_count"] >= 3

        # Fleet planner with 12 owned normal planets respects cap=12 and does not demand extra colony ships.
        enriched = bridge.ledgers.attach_raid_stats(_empire_state(12, timestamp=clock_now[0], ships_on_hw={"s8": 0}))
        actions = plan_actions(enriched, config=bridge.ctx.strategy_config, now_ts=clock_now[0])
        assert not any(a.kind == "BUILD_SHIP" and "colony" in a.target_name.lower() for a in actions)

        # After 7 days, the cap expires and effective limit returns to 14.
        after_7d = t0 + 6605.0 + COLONY_REFUSAL_CAP_TTL_S + 10.0
        clock_now[0] = after_7d
        assert effective_max_planets(bridge.ctx, now_ts=after_7d) == 14
    finally:
        bridge.close()


def test_all_max_planets_readers_honor_effective_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.runtime.bridge._intel_colonies import build_colony_candidates_payload
    from backend.runtime.bridge._ledgers_universe import record_universe_status
    from backend.runtime.bridge._planner_jobs_telemetry import evaluate_ai_planner_gate
    from backend.runtime.bridge._views_health import default_evaluate_ai_gate

    cfg_path = tmp_path / "config.json"
    save_strategy_config(
        StrategyConfig(max_planets=11, planet_limit_from_universe=True, planner_mode="ai_planner", allow_colonize=True),
        cfg_path,
    )
    t0 = 1_795_000_000.0
    monkeypatch.setattr(time, "time", lambda: t0)
    bridge = GameApiBridge(
        client_factory=lambda _p: MagicMock(),
        config_path=cfg_path,
        db_path=tmp_path / "state" / "backend.db",
        log_dir=None,
    )
    try:
        record_universe_status(bridge.ctx, planet_limit=14, shop_extra=3, ts=t0)
        st_11 = _empire_state(11, timestamp=t0)
        bridge.state_cache.record_state(st_11, fetched_buildings=True, fetched_research=True)

        gate = evaluate_ai_planner_gate(bridge.ctx, st_11)
        assert gate["max_planets"] == 14
        assert gate["live_ai_unlocked"] is False
        assert default_evaluate_ai_gate(bridge.ctx, st_11, bridge.ctx.strategy_config)["max_planets"] == 14

        cands = build_colony_candidates_payload(bridge.ctx)
        assert cands["max_planets"] == 14
        assert cands["needed_colonies"] == 3

        enriched = bridge.ledgers.attach_raid_stats(st_11)
        acts_14 = plan_actions(enriched, config=bridge.ctx.strategy_config, now_ts=t0)
        assert isinstance(acts_14, list)

        bridge.ctx.strategy_config = StrategyConfig(
            max_planets=11, planet_limit_from_universe=False, planner_mode="ai_planner", allow_colonize=True
        )
        assert evaluate_ai_planner_gate(bridge.ctx, st_11)["max_planets"] == 11
        assert build_colony_candidates_payload(bridge.ctx)["max_planets"] == 11
    finally:
        bridge.close()
