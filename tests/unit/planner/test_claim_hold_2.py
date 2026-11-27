"""Hermetic tests for `claim-hold-2` (Multi-Production + Research Reduction hold, self-solving research, /dashboard)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    QueueJob,
    ResearchOffer,
    Resources,
)
from backend.planner.heuristics.assembly import plan_actions
from backend.planner.space_pass import (
    CLAIM_HOLD_DEADLINE_BUFFER_SECONDS,
    CLAIM_HOLD_HARD_RELEASE_BUFFER_SECONDS,
    build_space_pass_claim_hold_summary,
    evaluate_task_claim_hold,
    held_space_pass_task_keys,
    is_held_space_pass_reward,
    is_timed_assistant_reward,
    parse_research_reduction_seconds,
    plan_claim_hold_research_action,
    plan_space_pass_claim_actions,
)

_BERLIN = ZoneInfo("Europe/Berlin")
_DAY = 86_400.0


def _lab_state(
    *,
    now_ts: float,
    active_queues: tuple[QueueJob, ...] = (),
    researches: dict[str, int] | None = None,
    can_afford_r6: bool = True,
    can_afford_r1: bool = True,
) -> GameState:
    res = Resources(
        pig_iron=12_000_000 if can_afford_r1 else 100_000,
        metal=8_000_000 if can_afford_r6 else 100_000,
        kryptonite=6_000_000 if (can_afford_r1 or can_afford_r6) else 100_000,
        spice=3_000_000 if can_afford_r6 else 100_000,
    )
    lab = PlanetState(
        planet_id=12476,
        name="#PP Planet",
        coords="02:380:12",
        planet_type="normal",
        temperature=40,
        fields_used=120,
        fields_max=200,
        resources=res,
        storage=Resources(pig_iron=50_000_000, metal=50_000_000, kryptonite=50_000_000, spice=50_000_000),
        energy=EnergyBalance(produced=500, used=100),
        buildings={"b8": 12, "b9": 13, "b12": 9, "b13": 10},
    )
    default_res = {
        "r1": 13,
        "r2": 11,
        "r3": 8,
        "r4": 8,
        "r5": 8,
        "r6": 10,
        "r7": 12,
        "r8": 0,
        "r9": 4,
        "r10": 5,
        "r13": 10,
        "r14": 6,
        "r15": 2,
    }
    if researches is not None:
        default_res.update(researches)
    offers = (
        ResearchOffer(
            research_id=1,
            research_key="r1",
            name="Mining technology",
            current_level=default_res["r1"],
            target_level=default_res["r1"] + 1,
            cost=Resources(pig_iron=8_192_000, kryptonite=4_096_000),
            can_research=can_afford_r1,
            status_text="Research level 14" if can_afford_r1 else "Not enough resources",
            active=False,
            research_href="indexInternal.es?action=internalBuildItem&researchID=1" if can_afford_r1 else None,
        ),
        ResearchOffer(
            research_id=6,
            research_key="r6",
            name="Warp engine",
            current_level=default_res["r6"],
            target_level=default_res["r6"] + 1,
            cost=Resources(metal=5_120_000, kryptonite=2_048_000, spice=1_024_000),
            can_research=can_afford_r6,
            status_text="Research level 11" if can_afford_r6 else "Not enough resources",
            active=False,
            research_href="indexInternal.es?action=internalBuildItem&researchID=6" if can_afford_r6 else None,
        ),
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="tester",
        planets=(lab,),
        active_planet_id=lab.planet_id,
        researches=default_res,
        research_offers=offers,
        active_queues=active_queues,
        timestamp=now_ts,
        speedup_factor=20.0,
    )


def _rubble_status(start_ts: float, end_day_offset: int = 6) -> tuple[dict[str, object], dict[str, object], float]:
    start_dt = datetime.fromtimestamp(start_ts, tz=_BERLIN)
    end_date = start_dt.date() + timedelta(days=end_day_offset)
    period = f"{start_dt.date().isoformat()} - {end_date.isoformat()}"
    end_ts = (datetime.combine(end_date, datetime.min.time(), tzinfo=_BERLIN) + timedelta(days=1)).timestamp()
    task = {
        "period": period,
        "name": "Rubblefields",
        "done": 100,
        "goal": 100,
        "free_collected": False,
        "free_rewards": ["2x Multi-Production (24 hours)", "research time reduction (3 days)"],
        "controls": [{"index": 0, "row": "free", "forbidden": False}],
    }
    sp_status: dict[str, object] = {
        "read_ts": start_ts,
        "runtime": {"text": "06:12:00:00", "seconds": int(end_ts - start_ts + 86_400)},
        "tasks": [task],
        "claimed_keys": [],
        "attempted_claims": {},
    }
    return task, sp_status, end_ts


@pytest.mark.parametrize("day_shift", [-365 * _DAY, 0.0, 365 * _DAY])
def test_claim_hold_2_rubblefields_window_and_hard_release(day_shift: float) -> None:
    base_now = datetime(2026, 11, 27, 12, 0, tzinfo=_BERLIN).timestamp() + day_shift
    task, sp_status, end_ts = _rubble_status(base_now, end_day_offset=6)
    cfg = StrategyConfig()

    assert is_held_space_pass_reward(task) is True
    assert is_timed_assistant_reward(task) is False
    assert parse_research_reduction_seconds(task) == pytest.approx(3.0 * _DAY)

    # 1. Before soft release (end - 36h): holds even if a >= 3d research is active (protects Dec 2-3 mine peak).
    long_job = QueueJob(
        category="research",
        name="Mining technology (Level 14)",
        remaining_seconds=16.0 * _DAY,
        finish_ts=base_now + 16.0 * _DAY,
    )
    st_long = _lab_state(now_ts=base_now, active_queues=(long_job,))
    assert evaluate_task_claim_hold(st_long, cfg, task, space_pass_status=sp_status, now_ts=base_now).hold is True
    assert plan_space_pass_claim_actions(st_long, cfg, space_pass_status=sp_status, now_ts=base_now) == []
    dash_early = build_space_pass_claim_hold_summary(st_long, cfg, space_pass_status=sp_status, now_ts=base_now)
    assert dash_early is not None and dash_early["held"] is True
    assert "multi-production + 3.0d research cut until" in str(dash_early["dashboard_line"])
    assert "hard release" in str(dash_early["dashboard_line"])

    # 2. Inside [end - 36h, end - 12h): holds when lab is idle or running < 3d research, releases for >= 3d.
    in_window = end_ts - CLAIM_HOLD_DEADLINE_BUFFER_SECONDS + 3600.0
    st_idle = _lab_state(now_ts=in_window, active_queues=())
    dec_idle = evaluate_task_claim_hold(st_idle, cfg, task, space_pass_status=sp_status, now_ts=in_window)
    assert dec_idle.hold is True
    assert "active research >= 3.0d" in dec_idle.reason
    assert "hard release" in dec_idle.dashboard_line

    short_job = QueueJob(
        category="research",
        name="Energy technology (Level 12)",
        remaining_seconds=2.5 * _DAY,
        finish_ts=in_window + 2.5 * _DAY,
    )
    st_short = replace(st_idle, active_queues=(short_job,))
    assert evaluate_task_claim_hold(st_short, cfg, task, space_pass_status=sp_status, now_ts=in_window).hold is True

    long_in_win = QueueJob(
        category="research",
        name="Mining technology (Level 14)",
        remaining_seconds=16.0 * _DAY,
        finish_ts=in_window + 16.0 * _DAY,
    )
    st_ready = replace(st_idle, active_queues=(long_in_win,))
    dec_ready = evaluate_task_claim_hold(st_ready, cfg, task, space_pass_status=sp_status, now_ts=in_window)
    assert dec_ready.hold is False
    acts_ready = plan_space_pass_claim_actions(st_ready, cfg, space_pass_status=sp_status, now_ts=in_window)
    assert [a.target_name for a in acts_ready] == ["Rubblefields"]

    # 3. Inside final 12h: hard-releases unconditionally even when the lab is idle.
    at_hard = end_ts - CLAIM_HOLD_HARD_RELEASE_BUFFER_SECONDS + 60.0
    st_hard = _lab_state(now_ts=at_hard, active_queues=())
    dec_hard = evaluate_task_claim_hold(st_hard, cfg, task, space_pass_status=sp_status, now_ts=at_hard)
    assert dec_hard.hold is False
    assert "Hard release" in dec_hard.reason
    acts_hard = plan_space_pass_claim_actions(st_hard, cfg, space_pass_status=sp_status, now_ts=at_hard)
    assert [a.target_name for a in acts_hard] == ["Rubblefields"]


def test_pure_research_reduction_releases_early_on_long_research() -> None:
    now_ts = datetime(2026, 11, 27, 12, 0, tzinfo=_BERLIN).timestamp()
    _, sp_base, _ = _rubble_status(now_ts, end_day_offset=6)
    task = {
        "period": sp_base["tasks"][0]["period"],  # type: ignore[index]
        "name": "Alien-Attack",
        "done": 50,
        "goal": 50,
        "free_collected": False,
        "free_rewards": ["1.000 war emblems", "research time reduction (24 hours)"],
        "controls": [{"index": 0, "row": "free", "forbidden": False}],
    }
    sp_status = {**sp_base, "tasks": [task]}
    cfg = StrategyConfig()

    st_idle = _lab_state(now_ts=now_ts, active_queues=())
    assert evaluate_task_claim_hold(st_idle, cfg, task, space_pass_status=sp_status, now_ts=now_ts).hold is True
    assert held_space_pass_task_keys(st_idle, cfg, space_pass_status=sp_status, now_ts=now_ts)

    job_36h = QueueJob(
        category="research", name="Warp engine", remaining_seconds=36 * 3600.0, finish_ts=now_ts + 36 * 3600.0
    )
    st_running = replace(st_idle, active_queues=(job_36h,))
    assert evaluate_task_claim_hold(st_running, cfg, task, space_pass_status=sp_status, now_ts=now_ts).hold is False
    acts = plan_space_pass_claim_actions(st_running, cfg, space_pass_status=sp_status, now_ts=now_ts)
    assert [a.target_name for a in acts] == ["Alien-Attack"]


def test_claim_hold_2_self_solving_starts_planned_affordable_research_in_window() -> None:
    base_now = datetime(2026, 11, 27, 12, 0, tzinfo=_BERLIN).timestamp()
    _task, sp_status, end_ts = _rubble_status(base_now, end_day_offset=6)
    in_window = end_ts - CLAIM_HOLD_DEADLINE_BUFFER_SECONDS + 3600.0
    st_idle = _lab_state(now_ts=in_window, active_queues=())

    # 1. With no planned >= 3d research (e.g. Run 30 14d payback leaves AI steps empty & fleet_research_targets={}), lab stays idle.
    cfg_none = StrategyConfig()
    assert plan_claim_hold_research_action(st_idle, cfg_none, space_pass_status=sp_status, now_ts=in_window) is None

    # 2. With a >= 3d step planned in AI-Planner (`steps`: r1 L14 = 16.5d) and affordable, starts it inside the window.
    ai_res = {"steps": [{"kind": "RESEARCH", "key": "r1", "target_level": 14}]}
    res_act = plan_claim_hold_research_action(
        st_idle,
        cfg_none,
        space_pass_status=sp_status,
        ai_plan_result=ai_res,
        now_ts=in_window,
    )
    assert res_act is not None
    assert res_act.kind == "RESEARCH"
    assert res_act.target_id == 1 and res_act.target_level == 14
    assert res_act.executable_now is True
    assert "Space Pass claim hold" in res_act.reason

    # 3. Also works in priority mode (`plan_actions`) via `cfg.fleet_research_targets` without needing AI-Planner.
    cfg_prio = StrategyConfig(fleet_research_targets={"r6": 11}, research_urplasma_lab_share=0.0)
    prio_acts = plan_actions(st_idle, config=cfg_prio, space_pass_status=sp_status, now_ts=in_window)
    r_acts = [a for a in prio_acts if a.kind == "RESEARCH"]
    assert len(r_acts) == 1
    assert r_acts[0].target_id == 6 and r_acts[0].target_level == 11
    assert r_acts[0].executable_now is True
    assert not any(a.kind == "SPACE_PASS_CLAIM" for a in prio_acts)

    # 4. Before 36h window for bundled Multi-Production, self-solving does NOT jump ahead early.
    assert (
        plan_claim_hold_research_action(
            _lab_state(now_ts=base_now), cfg_prio, space_pass_status=sp_status, ai_plan_result=ai_res, now_ts=base_now
        )
        is None
    )
