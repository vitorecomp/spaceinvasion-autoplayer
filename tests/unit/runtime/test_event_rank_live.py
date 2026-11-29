"""End-to-end live `ai_planner` + Commander value-based ranking tests for high-yield RECYCLEs."""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.core.action_priority import (
    ai_tick_rank_key,
    extract_yardstick_r_hi_floor,
    is_high_value_recycle,
)
from backend.core.config import StrategyConfig
from backend.core.event_rules import RUBBLE_EVENT_PREFIX
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.db.config_store import save_strategy_config
from backend.runtime.bridge import GameApiBridge
from backend.runtime.commander import action_dedup_key, pick_next_ready_action


def _state(*, with_yardstick: bool = True) -> GameState:
    hub = PlanetState(
        planet_id=101,
        name="Hub",
        coords="02:380:12",
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={"b10": 9},
        resources=Resources(0, 1_000_000, 1_000_000, 1_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s11": 260, "s3": 200, "s9": 10},
    )
    col = PlanetState(
        planet_id=102,
        name="Colony",
        coords="02:380:04",
        temperature=20,
        fields_used=40,
        fields_max=250,
        energy=EnergyBalance(4_000, 3_000),
        planet_type="normal",
        buildings={"b10": 5},
        resources=Resources(0, 200_000, 200_000, 200_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s11": 40, "s3": 50},
    )
    rs: dict[str, object] = {}
    if with_yardstick:
        rs["slot_yardstick_history"] = {
            "empire": {"r_hi": 171_549.0, "raid_r_hi": 93_021.8},
            "by_planet": {
                # Only trust per-planet r_hi once r_hi_count >= 5; colony 102 keeps < 5 so falls back to empire.
                "102": {"r_hi": 999_999.0, "r_hi_count": 2},
            },
        }
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_700_000_000.0,
        active_planet_id=101,
        planets=(hub, col),
        researches={},
        raid_stats=rs,
    )


def _fleet_acts() -> dict[str, PlannedAction]:
    return {
        "p0_esc": PlannedAction(
            priority="P0",
            kind="ESCAPE_FLIGHT",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=102,
            target_name="Colony",
            reason="Hostile arrival escape",
            executable_now=True,
        ),
        "p1_tr": PlannedAction(
            priority="P1",
            kind="TRANSPORT",
            planet_id=102,
            planet_coords="02:380:04",
            target_id=101,
            target_name="Hub",
            reason="Supply urgent P1 mine",
            executable_now=True,
        ),
        "p1_spy": PlannedAction(
            priority="P1",
            kind="SPY",
            planet_id=101,
            planet_coords="02:380:12",
            target_name="[02:381:05]",
            reason="Urgent spy check",
            executable_now=True,
        ),
        "p2_tr": PlannedAction(
            priority="P2",
            kind="TRANSPORT",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=102,
            target_name="Colony",
            reason="Routine balance transport",
            executable_now=True,
        ),
        "p2_st": PlannedAction(
            priority="P2",
            kind="STATION",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=102,
            target_name="Colony",
            reason="Fleet balance station",
            executable_now=True,
        ),
        "p2_col": PlannedAction(
            priority="P2",
            kind="COLONIZE",
            planet_id=101,
            planet_coords="02:380:12",
            target_name="[02:383:11]",
            reason="Open colony slot",
            executable_now=True,
        ),
        "p2_spy": PlannedAction(
            priority="P2",
            kind="SPY",
            planet_id=101,
            planet_coords="02:380:12",
            target_name="[02:382:09]",
            reason="Discovery scan",
            executable_now=True,
        ),
        "rec_2054k": PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=11,
            target_level=212,
            target_name="Rubble -> 02:387:04",
            reason="Harvest ~5,300,000 rubble at 02:387:04 with 212 Recycler(s) (2h 35m RT · 2,054,078 res/h)",
            executable_now=True,
        ),
        "rec_203k": PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=102,
            planet_coords="02:380:04",
            target_id=11,
            target_level=21,
            target_name="Rubble -> 02:387:11",
            reason="Harvest ~525,000 rubble at 02:387:11 with 21 Recycler(s) (2h 35m RT · 203,470 res/h)",
            executable_now=True,
        ),
        "rec_below": PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=11,
            target_level=2,
            target_name="Rubble -> 02:380:09",
            reason="Harvest ~50,000 rubble at 02:380:09 with 2 Recycler(s) (1h 00m RT · 50,000 res/h)",
            executable_now=True,
        ),
        "ev_5k": PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=11,
            target_level=2,
            target_name="Rubble -> 02:339:07",
            reason=f"{RUBBLE_EVENT_PREFIX} Harvest ~29,781 rubble at 02:339:07 with 2 Recycler(s) (1x clear · 5h 58m RT · 5,102 res/h)",
            executable_now=True,
        ),
        "ev_high_prefix": PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:12",
            target_id=11,
            target_level=38,
            target_name="Rubble -> 02:380:09 (ev)",
            reason=f"{RUBBLE_EVENT_PREFIX} Harvest ~927,512 rubble at 02:380:09 with 38 Recycler(s) (1x clear · 1h 00m RT · 927,512 res/h)",
            executable_now=True,
        ),
    }


def test_ai_tick_rank_value_floor_boosts_high_recycle_without_boosting_event_prefix_or_below_floor() -> None:
    st = _state(with_yardstick=True)
    acts = _fleet_acts()
    floor = extract_yardstick_r_hi_floor(st, 101)
    assert floor == 171_549.0
    assert extract_yardstick_r_hi_floor(st, 102) == 171_549.0  # r_hi_count=2 < 5 -> empire fallback
    assert extract_yardstick_r_hi_floor(_state(with_yardstick=False), 101) is None

    assert is_high_value_recycle(acts["rec_2054k"], rph_floor=floor) is True
    assert is_high_value_recycle(acts["rec_203k"], rph_floor=floor) is True
    assert is_high_value_recycle(acts["rec_below"], rph_floor=floor) is False
    assert is_high_value_recycle(acts["ev_5k"], rph_floor=floor) is False
    # Prefix class gets zero boost even above floor.
    assert is_high_value_recycle(acts["ev_high_prefix"], rph_floor=floor) is False
    # No yardstick floor -> no boost.
    assert is_high_value_recycle(acts["rec_2054k"], rph_floor=None) is False

    # Deliberately place low/event recycles and P2 fleet actions ahead of high-yield recycles.
    tier4_unsorted = [
        acts["ev_5k"],
        acts["ev_high_prefix"],
        acts["rec_below"],
        acts["p2_st"],
        acts["p2_tr"],
        acts["p2_col"],
        acts["p2_spy"],
        acts["rec_203k"],
        acts["rec_2054k"],
    ]
    picked_order: list[str] = []
    attempted: set[tuple[str, int, int | None, int | None, str]] = set()
    while True:
        nxt = pick_next_ready_action(tier4_unsorted, attempted, set(), is_ai_planner=True, state=st)
        if nxt is None:
            break
        picked_order.append(nxt.target_name)
        attempted.add(action_dedup_key(nxt))
    assert picked_order == [
        acts["rec_2054k"].target_name,
        acts["rec_203k"].target_name,
        acts["p2_spy"].target_name,
        acts["p2_col"].target_name,
        acts["p2_tr"].target_name,
        acts["p2_st"].target_name,
        # Low-value and event-prefix recycles remain in tail band (6), keeping input order after station.
        acts["ev_5k"].target_name,
        acts["ev_high_prefix"].target_name,
        acts["rec_below"].target_name,
    ]

    # P0 and urgent P1 actions remain strictly ahead of even 2.05M res/h RECYCLE;
    # high-value RECYCLE shares Tier 2 with ATTACK so it beats non-pre-raid P1 SPY (#1251).
    rec_rank = ai_tick_rank_key(acts["rec_2054k"], set(), recycle_floor_rph=floor)
    assert ai_tick_rank_key(acts["p0_esc"], set(), recycle_floor_rph=floor) < rec_rank
    assert ai_tick_rank_key(acts["p1_tr"], set(), recycle_floor_rph=floor) < rec_rank
    assert rec_rank < ai_tick_rank_key(acts["p1_spy"], set(), recycle_floor_rph=floor)


@pytest.mark.usefixtures("pg_dsn")
def test_hybrid_plan_assembly_ranks_harvest_2m_ahead_of_p2_fleet_and_keeps_ev_5k_and_below_floor_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = StrategyConfig(planner_mode="ai_planner", allow_raids=True, allow_galaxy_scan=True)
    cfg_path = tmp_path / "config.json"
    save_strategy_config(cfg, cfg_path)
    bridge = GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "event_rank_live.db",
    )
    try:
        st = _state(with_yardstick=True)
        acts = _fleet_acts()
        injected = [
            acts["ev_5k"],
            acts["ev_high_prefix"],
            acts["rec_below"],
            acts["p2_tr"],
            acts["p2_st"],
            acts["p2_spy"],
            acts["rec_203k"],
            acts["rec_2054k"],
            acts["p1_tr"],
        ]
        monkeypatch.setattr(
            "backend.runtime.bridge._plan_hybrid.plan_fleet_and_attack_actions",
            lambda *_args, **_kwargs: list(injected),
        )
        monkeypatch.setattr(
            "backend.runtime.bridge._plan_hybrid.plan_ai_blast_furnace_throttles",
            lambda *_args, **_kwargs: [],
        )
        hybrid_actions = bridge.plan_assembly.plan_hybrid_ai_actions_locked(
            st,
            {"actions": [], "steps": []},
            cfg,
        )
        ranked = [a for a in hybrid_actions if a.kind in ("TRANSPORT", "STATION", "SPY", "RECYCLE")]
        assert [(a.priority, a.kind, a.target_name) for a in ranked] == [
            ("P1", "TRANSPORT", acts["p1_tr"].target_name),
            ("P2", "RECYCLE", acts["rec_2054k"].target_name),
            ("P2", "RECYCLE", acts["rec_203k"].target_name),
            ("P2", "SPY", acts["p2_spy"].target_name),
            ("P2", "TRANSPORT", acts["p2_tr"].target_name),
            ("P2", "STATION", acts["p2_st"].target_name),
            ("P2", "RECYCLE", acts["ev_5k"].target_name),
            ("P2", "RECYCLE", acts["ev_high_prefix"].target_name),
            ("P2", "RECYCLE", acts["rec_below"].target_name),
        ]

        # Commander pick drains in exact P1 -> >=R_hi RECYCLE (2.05M -> 203k) -> P2 fleet -> below/prefix RECYCLE order.
        cmd_order: list[tuple[str, str]] = []
        attempted: set[tuple[str, int, int | None, int | None, str]] = set()
        while True:
            nxt = pick_next_ready_action(ranked, attempted, set(), is_ai_planner=True, state=st)
            if nxt is None:
                break
            cmd_order.append((nxt.kind, nxt.target_name))
            attempted.add(action_dedup_key(nxt))
        assert cmd_order == [(a.kind, a.target_name) for a in ranked]
    finally:
        bridge.close()
