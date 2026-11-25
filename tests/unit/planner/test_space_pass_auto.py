"""Unit tests for Space Pass auto-claim planning (`backend.planner.space_pass`) and commander translation."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.planner.heuristics import plan_actions
from backend.planner.space_pass import plan_space_pass_claim_actions
from backend.runtime.commander.payloads import action_to_command_payload

_BERLIN = ZoneInfo("Europe/Berlin")


def _berlin_ts(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=_BERLIN).timestamp()


def _state() -> GameState:
    planet = PlanetState(
        planet_id=101,
        name="Home",
        coords="02:381:04",
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        resources=Resources(pig_iron=100_000, metal=100_000, kryptonite=100_000, spice=50_000),
        storage=Resources(pig_iron=1_000_000, metal=1_000_000, kryptonite=1_000_000, spice=1_000_000),
        energy=EnergyBalance(produced=5000, used=1000),
    )
    return GameState(
        universe_id=1,
        user_id=1,
        nickname="tester",
        timestamp=_berlin_ts(2026, 11, 23, 12, 0),
        active_planet_id=101,
        planets=(planet,),
    )


def _task(
    name: str,
    *,
    period: str = "Daily",
    done: int = 10,
    goal: int = 10,
    free_collected: bool = False,
    free_rewards: list[str] | None = None,
    controls: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "period": period,
        "name": name,
        "done": done,
        "goal": goal,
        "free_collected": free_collected,
        "free_rewards": free_rewards if free_rewards is not None else ["Assistant pack (24h)"],
        "controls": (
            controls
            if controls is not None
            else [{"index": 0, "tag": "a", "text": "Collect", "row": "free", "forbidden": False}]
        ),
    }


def test_space_pass_auto_claim_defaults_true_and_respects_config_toggle() -> None:
    now_t = _berlin_ts(2026, 11, 23, 12, 0)
    cfg_default = StrategyConfig()
    assert cfg_default.space_pass_auto_claim is True
    status = {"today_day_key": "2026-11-23", "tasks": [_task("Daily Pack")], "claimed_keys": [], "attempted_claims": {}}

    acts = plan_space_pass_claim_actions(_state(), cfg_default, space_pass_status=status, now_ts=now_t)
    assert len(acts) == 1
    assert acts[0].priority == "P2"
    assert acts[0].kind == "SPACE_PASS_CLAIM"
    assert acts[0].target_id is None
    assert acts[0].target_name == "Daily Pack"
    assert acts[0].executable_now is True
    assert "Assistant pack (24h)" in acts[0].reason

    cfg_off = StrategyConfig(space_pass_auto_claim=False)
    assert plan_space_pass_claim_actions(_state(), cfg_off, space_pass_status=status, now_ts=now_t) == []


def test_space_pass_auto_claim_guards_controls_progress_and_collected_flags() -> None:
    status = {
        "today_day_key": "2026-11-23",
        "claimed_keys": ["daily|already in claimed keys"],
        "attempted_claims": {},
        "tasks": [
            _task("Incomplete", done=9, goal=10),
            _task("Already Collected", free_collected=True),
            _task("Already In Claimed Keys"),
            _task(
                "VipOnly",
                controls=[{"index": 0, "tag": "a", "text": "Collect VIP", "row": "vip", "forbidden": True}],
            ),
            _task(
                "ForbiddenFree",
                controls=[{"index": 0, "tag": "a", "text": "Buy 35 Urplasma", "row": "free", "forbidden": True}],
            ),
            _task(
                "TwoFreeControls",
                controls=[
                    {"index": 0, "tag": "a", "text": "Collect A", "row": "free", "forbidden": False},
                    {"index": 1, "tag": "a", "text": "Collect B", "row": "free", "forbidden": False},
                ],
            ),
            _task("ReadyValid", done=100, goal=100, free_rewards=["1x Assistant pack (24h)"]),
        ],
    }
    acts = plan_space_pass_claim_actions(
        _state(), StrategyConfig(), space_pass_status=status, now_ts=_berlin_ts(2026, 11, 23, 12, 0)
    )
    assert [a.target_name for a in acts] == ["ReadyValid"]


def test_space_pass_auto_claim_limits_to_one_attempt_per_berlin_day() -> None:
    t_day1 = _berlin_ts(2026, 11, 23, 23, 30)
    t_day2 = _berlin_ts(2026, 11, 24, 0, 5)
    status = {
        "today_day_key": "2026-11-23",
        "tasks": [_task("Daily Pack", period="Daily")],
        "claimed_keys": [],
        "attempted_claims": {"daily|daily pack": "2026-11-23"},
    }
    # Same Berlin day -> skipped (already attempted once today).
    assert plan_space_pass_claim_actions(_state(), StrategyConfig(), space_pass_status=status, now_ts=t_day1) == []
    # Next Berlin day (00:05 CET) -> eligible for a fresh attempt.
    next_day = plan_space_pass_claim_actions(_state(), StrategyConfig(), space_pass_status=status, now_ts=t_day2)
    assert len(next_day) == 1
    assert next_day[0].target_name == "Daily Pack"


def test_plan_actions_integrates_space_pass_claim_and_commander_payload() -> None:
    status = {
        "today_day_key": "2026-11-23",
        "tasks": [_task("Spacia-Raid")],
        "claimed_keys": [],
        "attempted_claims": {},
    }
    plan = plan_actions(
        _state(), config=StrategyConfig(), space_pass_status=status, now_ts=_berlin_ts(2026, 11, 23, 12)
    )
    sp_acts = [a for a in plan if a.kind == "SPACE_PASS_CLAIM"]
    assert len(sp_acts) == 1
    assert sp_acts[0].priority == "P2"
    assert sp_acts[0].target_name == "Spacia-Raid"

    payload = action_to_command_payload(sp_acts[0], dry_run=False)
    assert payload == {
        "command": "space_pass_claim",
        "task": "Spacia-Raid",
        "planet_id": 101,
        "dry_run": False,
    }

    no_pid = PlannedAction(
        priority="P2",
        kind="SPACE_PASS_CLAIM",
        planet_id=0,
        planet_coords="",
        target_name="Spacia-Raid",
        reason="auto",
        executable_now=True,
    )
    assert action_to_command_payload(no_pid, dry_run=True) == {
        "command": "space_pass_claim",
        "task": "Spacia-Raid",
        "dry_run": True,
    }
