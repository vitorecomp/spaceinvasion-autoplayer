"""Tests for `event-rank-p1`: active-event `>= 2x R_hi` RECYCLE sharing P1 transport band + streak guard."""

from __future__ import annotations

from dataclasses import asdict
import logging
from pathlib import Path

import pytest

from backend.core.action_priority import (
    P1_RECYCLE_STREAK_MAX,
    ai_tick_rank_key,
    is_p1_promoted_recycle,
    is_rubble_event_week_active,
)
from backend.core.config import StrategyConfig
from backend.core.event_rules import RUBBLE_EVENT_PREFIX
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.db.config_store import save_strategy_config
from backend.runtime.bridge import GameApiBridge
from backend.runtime.commander import LoopRuntimeState, action_dedup_key, pick_next_ready_action
from backend.runtime.commander.executor import execute_tick_batch, run_commander_tick
from backend.runtime.commander.summary import format_tick_summary_lines


def _state(*, event_active: bool = True) -> GameState:
    hub = PlanetState(
        planet_id=101,
        name="Hub",
        coords="02:380:08",
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={"b10": 12},
        resources=Resources(0, 1_000_000, 1_000_000, 1_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s11": 300, "s3": 200, "s9": 10},
    )
    col = PlanetState(
        planet_id=102,
        name="#TF Planet",
        coords="02:381:04",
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
    slug = "rubblefields" if event_active else "spacia_raid"
    rs: dict[str, object] = {
        "slot_yardstick_history": {"empire": {"r_hi": 200_168.0, "raid_r_hi": 93_021.8}},
        "event_calendar": {
            "active_event": slug,
            "entries": [
                {
                    "slug": slug,
                    "name": "Rubblefields" if event_active else "Spacia-Raid",
                    "start_date": "2026-11-27",
                    "end_date": "2026-12-03",
                    "active": True,
                }
            ],
        },
    }
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_795_773_600.0,
        active_planet_id=101,
        planets=(hub, col),
        researches={},
        raid_stats=rs,
    )


def _window_actions() -> dict[str, PlannedAction]:
    return {
        "p0_esc": PlannedAction(
            priority="P0",
            kind="ESCAPE_FLIGHT",
            planet_id=101,
            planet_coords="02:380:08",
            target_id=102,
            target_name="Save -> 02:381:04",
            reason="Hostile arrival escape",
            executable_now=True,
        ),
        "p1_build": PlannedAction(
            priority="P1",
            kind="BUILD",
            planet_id=102,
            planet_coords="02:381:04",
            target_id=1,
            target_level=30,
            target_name="Pig iron mine",
            reason="AI-Planner #4: build Pig iron mine L30",
            executable_now=True,
        ),
        "p1_research": PlannedAction(
            priority="P1",
            kind="RESEARCH",
            planet_id=101,
            planet_coords="02:380:08",
            target_id=5,
            target_level=14,
            target_name="Diffusion engine",
            reason="Research program: Diffusion engine 14",
            executable_now=True,
        ),
        "p1_ship": PlannedAction(
            priority="P1",
            kind="BUILD_SHIP",
            planet_id=101,
            planet_coords="02:380:08",
            target_id=3,
            target_level=40,
            target_name="Transmitter",
            reason="Urgent raid cargo",
            executable_now=True,
        ),
        "p1_merch": PlannedAction(
            priority="P1",
            kind="MERCHANT_TRADE",
            planet_id=101,
            planet_coords="02:380:08",
            target_name="Merchant",
            reason="Urgent build metal exchange",
            executable_now=True,
        ),
        "p1_tr_1m": PlannedAction(
            priority="P1",
            kind="TRANSPORT",
            planet_id=101,
            planet_coords="02:380:08",
            target_id=103,
            target_name="#TE Planet",
            reason="Supply #TE Planet [02:381:10] (1,236,750 res / 1-way 37m · RT 1h 14m, 1,006,565 res/h via 50x s11)",
            executable_now=True,
        ),
        "p1_tr_333k": PlannedAction(
            priority="P1",
            kind="TRANSPORT",
            planet_id=101,
            planet_coords="02:380:08",
            target_id=104,
            target_name="Colony",
            reason="Supply Colony [02:378:08] (736,000 res / 1-way 1h 06m · RT 2h 13m, 332,786 res/h via 5x s2)",
            executable_now=True,
        ),
        "p1_tr_326k": PlannedAction(
            priority="P1",
            kind="TRANSPORT",
            planet_id=101,
            planet_coords="02:380:08",
            target_id=105,
            target_name="#TD Planet",
            reason="Supply #TD Planet [02:381:08] (400,000 res / 1-way 37m · RT 1h 14m, 325,552 res/h via 16x s11)",
            executable_now=True,
        ),
        "p1_tr_82k": PlannedAction(
            priority="P1",
            kind="TRANSPORT",
            planet_id=101,
            planet_coords="02:380:08",
            target_id=102,
            target_name="#TF Planet",
            reason="Supply #TF Planet [02:381:04] (171,300 res / 1-way 1h 03m · RT 2h 05m, 82,010 res/h via 7x s11)",
            executable_now=True,
        ),
        "p1_tr_61k": PlannedAction(
            priority="P1",
            kind="TRANSPORT",
            planet_id=101,
            planet_coords="02:380:08",
            target_id=106,
            target_name="#TC Planet",
            reason="Supply #TC Planet [02:379:04] (75,000 res / 1-way 37m · RT 1h 14m, 61,041 res/h via 3x s11)",
            executable_now=True,
        ),
        "rec_472k": PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:08",
            target_id=11,
            target_level=50,
            target_name="Rubble -> 02:362:05",
            reason="Harvest ~1,180,000 rubble at 02:362:05 with 50 Recycler(s) (2h 30m RT · 472,768 res/h)",
            executable_now=True,
        ),
        "rec_446k": PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:08",
            target_id=11,
            target_level=45,
            target_name="Rubble -> 02:360:08",
            reason="Harvest ~1,116,000 rubble at 02:360:08 with 45 Recycler(s) (2h 30m RT · 446,503 res/h)",
            executable_now=True,
        ),
        "rec_434k": PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:08",
            target_id=11,
            target_level=44,
            target_name="Rubble -> 02:359:02",
            reason="Harvest ~1,086,000 rubble at 02:359:02 with 44 Recycler(s) (2h 30m RT · 434,436 res/h)",
            executable_now=True,
        ),
        "rec_373k": PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:08",
            target_id=11,
            target_level=38,
            target_name="Rubble -> 02:353:13",
            reason="Harvest ~934,000 rubble at 02:353:13 with 38 Recycler(s) (2h 30m RT · 373,817 res/h)",
            executable_now=True,
        ),
        "ev_prefix": PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=101,
            planet_coords="02:380:08",
            target_id=11,
            target_level=38,
            target_name="Rubble -> 02:350:01",
            reason=f"{RUBBLE_EVENT_PREFIX} Harvest ~927,512 rubble at 02:350:01 (1x clear · 1h 00m RT · 927,512 res/h)",
            executable_now=True,
        ),
    }


def test_window_rows_2x_yardstick_shares_p1_transport_band_and_stays_inert_outside_event() -> None:
    st_ev = _state(event_active=True)
    st_off = _state(event_active=False)
    acts = _window_actions()
    assert is_rubble_event_week_active(st_ev) is True
    assert is_rubble_event_week_active(st_off) is False

    assert is_p1_promoted_recycle(acts["rec_472k"], state=st_ev) is True
    assert is_p1_promoted_recycle(acts["rec_434k"], state=st_ev) is True
    assert is_p1_promoted_recycle(acts["rec_373k"], state=st_ev) is False  # < 2 * 200,168 = 400,336
    assert is_p1_promoted_recycle(acts["ev_prefix"], state=st_ev) is False  # prefix never boosted
    assert is_p1_promoted_recycle(acts["rec_472k"], state=st_off) is False  # outside event

    # 1.0M res/h P1 transport beats 472k/446k/434k recycles; those beat 333k/326k/82k/61k P1 transports;
    # below-2x 373k recycle and event-prefix recycle stay behind P1 transports.
    pool = [
        acts["ev_prefix"],
        acts["rec_373k"],
        acts["p1_tr_61k"],
        acts["p1_tr_82k"],
        acts["p1_tr_326k"],
        acts["p1_tr_333k"],
        acts["rec_434k"],
        acts["rec_446k"],
        acts["rec_472k"],
        acts["p1_tr_1m"],
    ]
    order_ev: list[str] = []
    att: set[tuple[str, int, int | None, int | None, str]] = set()
    while (nxt := pick_next_ready_action(pool, att, set(), is_ai_planner=True, state=st_ev)) is not None:
        order_ev.append(nxt.target_name)
        att.add(action_dedup_key(nxt))
    assert order_ev == [
        acts["p1_tr_1m"].target_name,
        acts["rec_472k"].target_name,
        acts["rec_446k"].target_name,
        acts["rec_434k"].target_name,
        acts["p1_tr_333k"].target_name,
        acts["p1_tr_326k"].target_name,
        acts["p1_tr_82k"].target_name,
        acts["p1_tr_61k"].target_name,
        acts["rec_373k"].target_name,
        acts["ev_prefix"].target_name,
    ]

    # P0, P1 BUILD, RESEARCH, BUILD_SHIP, and MERCHANT_TRADE always stay ahead of 472k RECYCLE.
    rec_key = ai_tick_rank_key(acts["rec_472k"], set(), state=st_ev)
    for higher in ("p0_esc", "p1_build", "p1_research", "p1_ship", "p1_merch"):
        assert ai_tick_rank_key(acts[higher], set(), state=st_ev) < rec_key

    # Outside event week: ALL P1 transports (even 61k) beat 472k RECYCLE.
    order_off: list[str] = []
    att_off: set[tuple[str, int, int | None, int | None, str]] = set()
    while (nxt := pick_next_ready_action(pool, att_off, set(), is_ai_planner=True, state=st_off)) is not None:
        order_off.append(nxt.target_name)
        att_off.add(action_dedup_key(nxt))
    first_rec_idx = order_off.index(acts["rec_472k"].target_name)
    assert all("Planet" in name or name == "Colony" for name in order_off[:first_rec_idx])


def test_starvation_streak_guard_bounds_consecutive_p1_recycles_and_logs_summary() -> None:
    st_ev = _state(event_active=True)
    acts = _window_actions()
    cfg = StrategyConfig(planner_mode="ai_planner", allow_multi_planet=False)
    pool = [
        acts["p1_tr_61k"],
        acts["p1_tr_82k"],
        acts["p1_tr_326k"],
        acts["rec_434k"],
        acts["rec_446k"],
        acts["rec_472k"],
    ]

    class _FakeTickApi:
        def __init__(self) -> None:
            self.remaining = list(pool)
            self.sent: list[tuple[str, str]] = []

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            _ = include_buildings
            return st_ev

        def send_command(self, payload: dict[str, object]) -> dict[str, object]:
            cmd = str(payload.get("command") or "")
            if cmd == "plan":
                return {
                    "ok": True,
                    "effective_planner_mode": "ai_planner",
                    "actions": [asdict(a) for a in self.remaining],
                }
            if cmd == "home_check":
                return {"ok": True, "fleet_alerts": [], "active_queues": []}
            tgt = str(payload.get("target_coords") or payload.get("coords") or payload.get("target_planet_id") or "")
            self.sent.append((cmd, tgt))
            if cmd == "recycle":
                self.remaining = [a for a in self.remaining if not (a.kind == "RECYCLE" and tgt in a.target_name)]
            elif cmd == "transport":
                self.remaining = [a for a in self.remaining if not (a.kind == "TRANSPORT" and str(a.target_id) == tgt)]
            return {"ok": True, "executed": True, "message": "ok"}

    # 1. Across single-action ticks (live production cadence), streak persists in LoopRuntimeState:
    # first 2 ticks pick 472k & 446k RECYCLE, 3rd tick yields to waiting 326k P1 TRANSPORT and resets streak -> 0!
    api = _FakeTickApi()
    rt_state = LoopRuntimeState(tick=1)
    tick_headlines: list[str] = []
    picked: list[tuple[str, str]] = []
    assert P1_RECYCLE_STREAK_MAX == 2

    for tick_idx in range(1, 5):
        streak_box = [rt_state.p1_recycle_streak]
        _, actual_action, actual_result, next_action, outcomes = run_commander_tick(
            api,  # type: ignore[arg-type]
            live=True,
            max_actions=1,
            config=cfg,
            p1_recycle_streak=streak_box[0],
            p1_recycle_streak_ref=streak_box,
            logger=logging.getLogger("test_event_rank_p1"),
        )
        rt_state.p1_recycle_streak = streak_box[0]
        assert actual_action is not None
        picked.append((actual_action.kind, actual_action.target_name))
        headline, _, _ = format_tick_summary_lines(
            tick=tick_idx,
            mode_label="LIVE",
            state=st_ev,
            actual_action=actual_action,
            actual_result=actual_result,
            next_action=next_action,
            outcomes=outcomes,
            p1_recycle_streak=rt_state.p1_recycle_streak,
        )
        tick_headlines.append(headline)

    assert picked == [
        ("RECYCLE", acts["rec_472k"].target_name),
        ("RECYCLE", acts["rec_446k"].target_name),
        ("TRANSPORT", acts["p1_tr_326k"].target_name),
        ("RECYCLE", acts["rec_434k"].target_name),
    ]
    assert "P1RecStreak=1/2" in tick_headlines[0]
    assert "P1RecStreak=2/2" in tick_headlines[1]
    assert "P1RecStreak=0/2" in tick_headlines[2]
    assert "P1RecStreak=1/2" in tick_headlines[3]

    # 2. Multi-action execute_tick_batch enforces the exact same cap mid-batch too.
    api_batch = _FakeTickApi()
    batch_streak = [0]
    _, _, _, _, batch_outcomes, _ = execute_tick_batch(
        api_batch,  # type: ignore[arg-type]
        st_ev,
        list(pool),
        None,
        live=True,
        max_actions=4,
        cfg=cfg,
        is_ai_planner=True,
        active_fsc={},
        recompute=lambda _s, _m: list(api_batch.remaining),
        p1_recycle_streak_ref=batch_streak,
    )
    assert len(batch_outcomes) == 4
    assert [cmd for cmd, _ in api_batch.sent] == ["recycle", "recycle", "transport", "recycle"]
    assert batch_streak[0] == 1

    # Outside event, P1RecStreak tag is omitted from headline when streak is 0.
    non_ev_headline, _, _ = format_tick_summary_lines(
        tick=5,
        mode_label="LIVE",
        state=_state(event_active=False),
        actual_action=acts["p1_tr_326k"],
        actual_result={"executed": True, "message": "ok"},
        next_action=None,
        outcomes=[{"executed": True}],
        p1_recycle_streak=0,
    )
    assert "P1RecStreak" not in non_ev_headline


@pytest.mark.usefixtures("pg_dsn")
def test_hybrid_plan_assembly_shares_p1_band_during_event_and_not_outside(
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
        db_path=tmp_path / "event_rank_p1.db",
    )
    try:
        acts = _window_actions()
        injected = [
            acts["ev_prefix"],
            acts["rec_373k"],
            acts["p1_tr_61k"],
            acts["p1_tr_82k"],
            acts["p1_tr_326k"],
            acts["rec_434k"],
            acts["rec_446k"],
            acts["rec_472k"],
            acts["p1_tr_1m"],
            acts["p1_build"],
        ]
        monkeypatch.setattr(
            "backend.runtime.bridge._plan_hybrid.plan_fleet_and_attack_actions",
            lambda *_args, **_kwargs: list(injected),
        )
        monkeypatch.setattr(
            "backend.runtime.bridge._plan_hybrid.plan_ai_blast_furnace_throttles",
            lambda *_args, **_kwargs: [],
        )
        hybrid_ev = bridge.plan_assembly.plan_hybrid_ai_actions_locked(
            _state(event_active=True), {"actions": [], "steps": []}, cfg
        )
        assert [a.target_name for a in hybrid_ev if a.kind in ("BUILD", "TRANSPORT", "RECYCLE")] == [
            acts["p1_build"].target_name,
            acts["p1_tr_1m"].target_name,
            acts["rec_472k"].target_name,
            acts["rec_446k"].target_name,
            acts["rec_434k"].target_name,
            acts["p1_tr_326k"].target_name,
            acts["p1_tr_82k"].target_name,
            acts["p1_tr_61k"].target_name,
            acts["rec_373k"].target_name,
            acts["ev_prefix"].target_name,
        ]

        hybrid_off = bridge.plan_assembly.plan_hybrid_ai_actions_locked(
            _state(event_active=False), {"actions": [], "steps": []}, cfg
        )
        assert [a.target_name for a in hybrid_off if a.kind in ("BUILD", "TRANSPORT", "RECYCLE")] == [
            acts["p1_build"].target_name,
            acts["p1_tr_61k"].target_name,
            acts["p1_tr_82k"].target_name,
            acts["p1_tr_326k"].target_name,
            acts["p1_tr_1m"].target_name,
            acts["rec_472k"].target_name,
            acts["rec_446k"].target_name,
            acts["rec_434k"].target_name,
            acts["rec_373k"].target_name,
            acts["ev_prefix"].target_name,
        ]
    finally:
        bridge.close()
