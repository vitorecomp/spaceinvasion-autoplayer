"""Unit tests for `P1 SPECIALIZATION_SPEND` planner rule, provenance, and commander payload mapping."""

from __future__ import annotations

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.planner.heuristics import plan_actions
from backend.planner.provenance import PLAN_TAG_SPECIALIZATION, classify_plan_reason
from backend.planner.specialization import plan_specialization_action
from backend.runtime.commander.payloads import action_to_command_payload


def _sample_state() -> GameState:
    planet = PlanetState(
        planet_id=20001,
        name="Homeworld",
        coords="02:380:12",
        planet_type="normal",
        temperature=30,
        fields_used=40,
        fields_max=230,
        resources=Resources(50_000, 40_000, 30_000, 10_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(produced=400, used=200),
        buildings={"b1": 10, "b2": 8, "b3": 8, "b4": 5, "b5": 10},
    )
    return GameState(
        universe_id=31,
        user_id=101,
        nickname="Tester",
        timestamp=1_760_000_000.0,
        planets=(planet,),
        active_planet_id=20001,
    )


def test_planner_no_action_when_zero_free_points_or_unconfigured() -> None:
    st = _sample_state()
    assert plan_specialization_action(st, specialization_status=None) is None
    assert (
        plan_specialization_action(
            st,
            specialization_status={
                "enabled": False,
                "configured": [],
                "tiers": {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0},
                "free_points": 2,
            },
        )
        is None
    )
    assert (
        plan_specialization_action(
            st,
            specialization_status={
                "enabled": True,
                "configured": ["fleeter", "miner"],
                "tiers": {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0},
                "free_points": 0,
            },
        )
        is None
    )


def test_planner_follows_list_order_and_advances_after_tier4() -> None:
    st = _sample_state()
    act1 = plan_specialization_action(
        st,
        specialization_status={
            "enabled": True,
            "configured": ["fleeter", "miner"],
            "tiers": {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0},
            "free_points": 1,
        },
        now_ts=1_760_000_000.0,
    )
    assert act1 is not None
    assert act1.priority == "P1"
    assert act1.kind == "SPECIALIZATION_SPEND"
    assert act1.target_name == "fleeter"
    assert act1.target_level == 3
    assert act1.executable_now is True
    assert classify_plan_reason(act1.kind, act1.reason) == (PLAN_TAG_SPECIALIZATION, None)

    act2 = plan_specialization_action(
        st,
        specialization_status={
            "enabled": True,
            "configured": ["fleeter", "miner"],
            "tiers": {"miner": 1, "fleeter": 4, "researcher": 0, "alien": 0},
            "free_points": 1,
        },
        now_ts=1_760_000_000.0,
    )
    assert act2 is not None
    assert act2.target_name == "miner"
    assert act2.target_level == 2

    assert (
        plan_specialization_action(
            st,
            specialization_status={
                "enabled": True,
                "configured": ["fleeter", "miner"],
                "tiers": {"miner": 4, "fleeter": 4, "researcher": 0, "alien": 0},
                "free_points": 1,
            },
            now_ts=1_760_000_000.0,
        )
        is None
    )


def test_planner_respects_24h_failure_pause_and_emits_in_priority_mode() -> None:
    st = _sample_state()
    status = {
        "enabled": True,
        "configured": ["fleeter"],
        "tiers": {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0},
        "free_points": 1,
        "failure_pause_until": 1_760_086_400.0,
    }
    assert plan_specialization_action(st, specialization_status=status, now_ts=1_760_080_000.0) is None
    unpaused = plan_specialization_action(st, specialization_status=status, now_ts=1_760_086_401.0)
    assert unpaused is not None and unpaused.kind == "SPECIALIZATION_SPEND"

    actions = plan_actions(
        st,
        config=StrategyConfig(planner_mode="priority"),
        now_ts=1_760_086_401.0,
        specialization_status=status,
    )
    spec_acts = [a for a in actions if a.kind == "SPECIALIZATION_SPEND"]
    assert len(spec_acts) == 1
    assert spec_acts[0].priority == "P1"
    assert spec_acts[0].target_name == "fleeter"

    payload = action_to_command_payload(spec_acts[0], dry_run=False)
    assert payload == {"command": "specialization_spend", "dry_run": False, "path": "fleeter"}
