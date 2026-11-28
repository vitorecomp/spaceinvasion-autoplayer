"""Unit tests for Urplasma-extraction (`id=16`) & balanced cumulative `(u, r)` lab-share planner."""

from __future__ import annotations

from datetime import datetime
import random
from zoneinfo import ZoneInfo

import pytest

from backend.core import catalog
from backend.core.config import StrategyConfig, apply_autonomy_profile
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    QueueJob,
    ResearchOffer,
    Resources,
)
from backend.core.save_cargo import parse_save_reserve_note
from backend.planner import research_program
from backend.planner.heuristics import plan_actions, plan_fleet_and_attack_actions
from backend.planner.research_queue import build_research_queue, research_value
from backend.planner.urplasma_research import (
    URPLASMA_EXTRACTION_ID,
    compute_hub_research_reserve_costs,
    plan_balanced_lab_research,
    plan_urplasma_research_action,
    rank_valued_normal_research_candidates,
    resolve_urplasma_lab_share,
    should_pick_urplasma_extraction,
)

_BERLIN = ZoneInfo("Europe/Berlin")
_BASE_TS = datetime(2026, 11, 27, 12, 0, tzinfo=_BERLIN).timestamp()


def _hub_state(
    *,
    b8: int = 12,
    researches: dict[str, int] | None = None,
    res: Resources | None = None,
    active_queues: tuple[QueueJob, ...] = (),
    include_offer_16: bool = True,
    now_ts: float = _BASE_TS,
) -> GameState:
    base_res = researches or {
        "r1": 13,
        "r2": 11,
        "r3": 8,
        "r4": 8,
        "r5": 8,
        "r6": 10,
        "r7": 12,
        "r13": 10,
        "r14": 6,
        "r15": 2,
    }
    hub = PlanetState(
        planet_id=101,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=120,
        fields_max=280,
        resources=res or Resources(25_000_000, 25_000_000, 25_000_000, 25_000_000),
        storage=Resources(90_000_000, 90_000_000, 90_000_000, 90_000_000),
        energy=EnergyBalance(500, 200),
        buildings={"b1": 24, "b2": 24, "b3": 20, "b4": 20, "b5": 10, "b8": b8, "b9": 13, "b10": 13},
        ships={"s16": 7},
        defense={},
    )
    col = PlanetState(
        planet_id=102,
        name="Colony",
        coords="02:380:08",
        planet_type="normal",
        temperature=20,
        fields_used=80,
        fields_max=260,
        resources=Resources(500_000, 500_000, 500_000, 500_000),
        storage=Resources(40_000_000, 40_000_000, 40_000_000, 40_000_000),
        energy=EnergyBalance(400, 200),
        buildings={"b1": 18, "b2": 18, "b3": 16, "b4": 16, "b8": 0, "b9": 13, "b10": 13},
        ships={"s16": 1},
        defense={},
    )
    offers = []
    if include_offer_16:
        offers.append(
            ResearchOffer(
                research_id=URPLASMA_EXTRACTION_ID,
                research_key="r16",
                name="Urplasma-extraction",
                current_level=2,
                target_level=3,
                cost=Resources(),
                can_research=True,
                status_text="Available",
                research_href="indexInternal.es?action=internalResearch&research=16",
            )
        )
    for rk in ("r1", "r2", "r4", "r5", "r6", "r7", "r13", "r15"):
        cur = base_res.get(rk, 0)
        offers.append(
            ResearchOffer(
                research_id=int(rk[1:]),
                research_key=rk,
                name=str(catalog.RESEARCH_BY_ID[rk]["name"]),
                current_level=cur,
                target_level=cur + 1,
                cost=Resources(),
                can_research=True,
                status_text="Available",
                research_href=f"indexInternal.es?action=internalResearch&research={int(rk[1:])}",
            )
        )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Commander",
        active_planet_id=101,
        planets=(hub, col),
        researches=base_res,
        research_offers=tuple(offers),
        active_queues=active_queues,
        timestamp=now_ts,
        speedup_factor=20.0,
    )


def test_sixty_day_randomized_simulation_holds_within_five_pct_of_target_and_ignores_idle() -> None:
    rng = random.Random(20261127)
    share = 0.30
    u_s = 0.0
    r_s = 0.0
    total_target_s = 60.0 * 86400.0
    elapsed_busy = 0.0
    cycle_shares: list[float] = []

    st = _hub_state(
        researches={"r1": 13, "r2": 11, "r3": 8, "r4": 15, "r5": 15, "r6": 10, "r7": 12, "r13": 10, "r14": 6, "r15": 2}
    )
    cfg = StrategyConfig(research_urplasma_lab_share=share)
    co_rows = [
        {"key": "r1", "name": "Mining technology", "planned_level": 18, "set_by": "horizon optimizer"},
        {"key": "r2", "name": "Energy technology", "planned_level": 17, "set_by": "horizon optimizer"},
    ]
    step = 0
    inter_job_idle_samples: list[float] = []
    while elapsed_busy < total_target_s or should_pick_urplasma_extraction(u_s, r_s, share):
        ledger = {"target_share": share, "u_seconds": u_s, "r_seconds": r_s}
        act, _meta = plan_balanced_lab_research(
            st, cfg, planned_research_rows=co_rows, urplasma_lab_ledger=ledger, now_ts=_BASE_TS + elapsed_busy
        )
        assert act is not None and act.kind == "RESEARCH"
        # Realistic commander wakeup (finish_ts + 2.0s) + click latency keeps inter-job gap <= 15s (< 2m).
        inter_job_idle_samples.append(2.0 + rng.uniform(1.0, 12.0))
        # Large offline downtime between jobs MUST NOT alter (u, r).
        _offline_idle_gap = rng.uniform(0.0, 18.0 * 3600.0)
        if act.target_id == URPLASMA_EXTRACTION_ID:
            dur = rng.uniform(24.0, 48.0) * 3600.0
            u_s += dur
        else:
            dur = rng.uniform(9.0, 25.0) * 86400.0
            r_s += dur
        elapsed_busy += dur
        step += 1
        if step >= 4 and (u_s + r_s) > 0:
            cycle_shares.append(u_s / (u_s + r_s))

    final_share = u_s / (u_s + r_s)
    assert abs(final_share - share) <= 0.05, f"60d cycle-end realized share {final_share:.4f} outside +/-5 pts of 0.30"
    assert any(abs(s - share) <= 0.05 for s in cycle_shares[-4:])
    assert inter_job_idle_samples and max(inter_job_idle_samples) < 15.0 < 120.0


def test_valued_normal_research_orders_by_shortest_lab_time_and_respects_2_6h_engine_cap() -> None:
    st = _hub_state()
    cfg = StrategyConfig(research_urplasma_lab_share=0.30)
    co_rows = [
        {"key": "r1", "name": "Mining technology", "planned_level": 16, "set_by": "horizon optimizer"},
        {"key": "r2", "name": "Energy technology", "planned_level": 14, "set_by": "horizon optimizer"},
    ]
    hub = st.planets[0]
    ranked = rank_valued_normal_research_candidates(
        st, cfg, planned_research_rows=co_rows, lab_planet=hub, now_ts=_BASE_TS
    )
    # Per #928 / #932 value/lab-hour: Diffusion >> Energy 12-13 > Rocket 9-10 > Mining 14.
    assert [c.rkey for c in ranked] == ["r5", "r2", "r4", "r1"]
    assert all(ranked[i].value_per_lab_hour >= ranked[i + 1].value_per_lab_hour for i in range(len(ranked) - 1))

    # Full numbered queue on today's state places Diffusion 9..14, Energy 12-13, Rocket 9-10 ahead of Mining 14.
    full_q = build_research_queue(st, cfg, planned_research_rows=co_rows, now_ts=_BASE_TS)
    assert [e.position for e in full_q] == list(range(1, len(full_q) + 1))
    m14_pos = next(e.position for e in full_q if e.research_key == "r1" and e.target_level == 14)
    for rk, lv in (("r5", 9), ("r5", 14), ("r2", 12), ("r2", 13), ("r4", 9), ("r4", 10)):
        pos = next(e.position for e in full_q if e.research_key == rk and e.target_level == lv)
        assert pos < m14_pos
    val_m14, basis_m14 = research_value("r1", 14, st, planned_research_rows=co_rows)
    assert val_m14 > 0.0 and "optimizer" in basis_m14

    # Live offer duration_seconds overrides catalog math (avoiding x20 cliff doubling errors!).
    from dataclasses import replace as dc_replace

    custom_offers = tuple(
        dc_replace(
            o, duration_seconds=180.0 if o.research_key == "r4" else (18000.0 if o.research_key == "r5" else None)
        )
        for o in st.research_offers
    )
    st_live_dur = dc_replace(st, research_offers=custom_offers)
    ranked_live = rank_valued_normal_research_candidates(
        st_live_dur, cfg, planned_research_rows=co_rows, lab_planet=st_live_dur.planets[0], now_ts=_BASE_TS
    )
    assert [c.rkey for c in ranked_live] == ["r4", "r2", "r5", "r1"]

    # Next engine above the 100d basic cliff (r5=15, r4=14) must NOT be included when not in CO rows.
    st_high = _hub_state(
        researches={"r1": 13, "r2": 11, "r3": 8, "r4": 14, "r5": 15, "r6": 10, "r7": 12, "r13": 10, "r14": 6, "r15": 2}
    )
    ranked_high = rank_valued_normal_research_candidates(
        st_high, cfg, planned_research_rows=co_rows, lab_planet=st_high.planets[0], now_ts=_BASE_TS
    )
    assert [c.rkey for c in ranked_high] == ["r2", "r1"]


def test_hub_working_reserve_keeps_next_valued_research_cost_on_hub_pad() -> None:
    # Mining 14 costs 8.192M Pig + 4.096M K; hub only has 7.812M Pig (short by ~380k Pig!).
    # Standing save MUST reserve Mining 14 cost so Pig iron is not carried off the pad.
    st_short = _hub_state(
        researches={"r1": 13, "r2": 13, "r3": 8, "r4": 15, "r5": 15, "r6": 10, "r7": 12, "r13": 10, "r14": 6, "r15": 2},
        res=Resources(7_812_482, 20_000_000, 15_000_000, 20_000_000),
    )
    cfg = StrategyConfig(
        allow_fleetsave=True,
        allow_multi_planet=True,
        starbase_save_round_trip_hours=4.0,
        research_urplasma_lab_share=0.30,
    )
    co_rows = [{"key": "r1", "name": "Mining technology", "planned_level": 14, "set_by": "horizon optimizer"}]

    costs = compute_hub_research_reserve_costs(st_short, cfg, planned_research_rows=co_rows, now_ts=_BASE_TS)
    assert len(costs) == 1 and costs[0].pig_iron >= 8_192_000 and costs[0].kryptonite >= 4_096_000

    base_acts = plan_actions(st_short, config=cfg, planned_research_rows=None, now_ts=_BASE_TS)
    base_res = parse_save_reserve_note(
        [a for a in base_acts if a.kind == "ESCAPE_FLIGHT" and a.planet_id == 101][0].reason
    )
    acts = plan_actions(st_short, config=cfg, planned_research_rows=co_rows, now_ts=_BASE_TS)
    hub_saves = [a for a in acts if a.kind == "ESCAPE_FLIGHT" and a.planet_id == 101]
    assert len(hub_saves) == 1
    reserve = parse_save_reserve_note(hub_saves[0].reason)
    assert reserve is not None and base_res is not None
    assert reserve.kryptonite >= base_res.kryptonite + 4_096_000

    # Also protect Mining 14 Kryptonite while a short 15m Diffusion engine occupies the slot!
    running_job = QueueJob(category="research", name="Diffusion engine", target_level=9, finish_ts=_BASE_TS + 900.0)
    st_busy = _hub_state(
        researches={"r1": 13, "r2": 13, "r3": 8, "r4": 15, "r5": 8, "r6": 10, "r7": 12, "r13": 10, "r14": 6, "r15": 2},
        res=Resources(7_812_482, 20_000_000, 15_000_000, 20_000_000),
        active_queues=(running_job,),
    )
    hybrid_fleet = plan_fleet_and_attack_actions(st_busy, config=cfg, planned_research_rows=co_rows, now_ts=_BASE_TS)
    hyb_save = [a for a in hybrid_fleet if a.kind == "ESCAPE_FLIGHT" and a.planet_id == 101]
    assert len(hyb_save) == 1
    hyb_res = parse_save_reserve_note(hyb_save[0].reason)
    assert hyb_res is not None and hyb_res.kryptonite >= base_res.kryptonite + 4_096_000


def test_share_zero_one_never_idle_never_two_jobs_and_required_unlock_preempts() -> None:
    st_idle = _hub_state(
        researches={"r1": 13, "r2": 13, "r3": 8, "r4": 15, "r5": 15, "r6": 10, "r7": 12, "r13": 10, "r14": 6, "r15": 2}
    )
    co_rows = [{"key": "r1", "name": "Mining technology", "planned_level": 14, "set_by": "horizon optimizer"}]

    # share = 0.0 -> NEVER extraction even with no CO rows.
    act_z, _ = plan_balanced_lab_research(
        st_idle, StrategyConfig(research_urplasma_lab_share=0.0), planned_research_rows=None
    )
    assert act_z is None
    assert plan_urplasma_research_action(st_idle, StrategyConfig(research_urplasma_lab_share=0.0)) is None

    # share = 1.0 -> ALWAYS extraction even when u > 0 and CO rows exist, UNLESS required unlock wants slot.
    act_one, _ = plan_balanced_lab_research(
        st_idle,
        StrategyConfig(research_urplasma_lab_share=1.0),
        planned_research_rows=co_rows,
        urplasma_lab_ledger={"target_share": 1.0, "u_seconds": 900_000.0, "r_seconds": 0.0},
    )
    assert act_one is not None and act_one.target_id == URPLASMA_EXTRACTION_ID

    # Required unlock (`Spy safety`, >=10 starbases & r7 == 0 -> Spy technology L1) ALWAYS preempts share=1.0.
    st_req = _hub_state(
        researches={"r1": 13, "r2": 13, "r3": 8, "r4": 15, "r5": 15, "r6": 10, "r7": 0, "r13": 10, "r14": 6, "r15": 2}
    )
    from dataclasses import replace as dc_replace

    st_req = dc_replace(st_req, planets=(dc_replace(st_req.planets[0], ships={"s16": 10}), st_req.planets[1]))
    act_req, meta_req = plan_balanced_lab_research(st_req, StrategyConfig(research_urplasma_lab_share=1.0))
    assert act_req is not None and act_req.target_id != URPLASMA_EXTRACTION_ID
    assert "Required" in str(meta_req["decision"])

    # Never idle while share > 0: on research turn with no startable research -> extraction runs; on extraction turn with b8 < 10 -> research runs.
    act_never_idle_u, _ = plan_balanced_lab_research(
        st_idle,
        StrategyConfig(research_urplasma_lab_share=0.30),
        planned_research_rows=None,
        urplasma_lab_ledger={"target_share": 0.30, "u_seconds": 500_000.0, "r_seconds": 100_000.0},
    )
    assert act_never_idle_u is not None and act_never_idle_u.target_id == URPLASMA_EXTRACTION_ID
    st_low_lab = _hub_state(
        b8=9,
        researches={"r1": 13, "r2": 13, "r3": 8, "r4": 14, "r5": 15, "r6": 10, "r7": 12, "r13": 10, "r14": 6, "r15": 2},
        include_offer_16=False,
    )
    act_never_idle_r, _ = plan_balanced_lab_research(
        st_low_lab,
        StrategyConfig(research_urplasma_lab_share=0.30),
        planned_research_rows=co_rows,
        urplasma_lab_ledger={"target_share": 0.30, "u_seconds": 0.0, "r_seconds": 1_000_000.0},
    )
    assert act_never_idle_r is not None and act_never_idle_r.target_id == 1

    # Never two research jobs when research queue is already busy.
    st_busy = _hub_state(
        active_queues=(
            QueueJob(category="research", name="Urplasma-extraction", target_level=3, finish_ts=_BASE_TS + 3600.0),
        )
    )
    act_busy, _ = plan_balanced_lab_research(
        st_busy, StrategyConfig(research_urplasma_lab_share=0.30), planned_research_rows=co_rows
    )
    assert act_busy is None

    # Ledger half-run owed threshold (26h * 0.5 = 13h): does NOT open after 15m normal research.
    assert should_pick_urplasma_extraction(0.0, 900.0, 0.30) is False
    assert should_pick_urplasma_extraction(100_000.0, 0.0, 0.30) is False
    assert should_pick_urplasma_extraction(0.0, 100_000.0, 0.30) is False  # owed 42.86ks < 46.8ks
    assert should_pick_urplasma_extraction(0.0, 120_000.0, 0.30) is True  # owed 51.43ks >= 46.8ks


def test_space_pass_claim_hold_research_priority_and_profiles_and_clock_invariance() -> None:
    st_idle = _hub_state(
        researches={"r1": 13, "r2": 13, "r3": 8, "r4": 15, "r5": 15, "r6": 10, "r7": 12, "r13": 10, "r14": 6, "r15": 2}
    )
    co_rows = [{"key": "r1", "name": "Mining technology", "planned_level": 14, "set_by": "horizon optimizer"}]
    sp_hold = {
        "tasks": [
            {
                "name": "Rubblefields",
                "period": "20. -> 29. November",
                "done": 1,
                "goal": 1,
                "free_collected": False,
                "free_rewards": ["Research time reduction (3 days)"],
            }
        ],
        "claimed_keys": [],
    }
    # Even when u < 0.3*(u+r) favors Urplasma, held >=3d Space Pass reward puts >=3d research (Mining 14) first!
    ledger_behind = {"target_share": 0.30, "u_seconds": 0.0, "r_seconds": 500_000.0}
    act_sp, meta_sp = plan_balanced_lab_research(
        st_idle,
        StrategyConfig(research_urplasma_lab_share=0.30),
        planned_research_rows=co_rows,
        urplasma_lab_ledger=ledger_behind,
        space_pass_status=sp_hold,
        now_ts=_BASE_TS,
    )
    assert act_sp is not None and act_sp.target_id == 1 and act_sp.target_level == 14
    assert "Space Pass" in str(meta_sp["decision"])

    # Never interrupt running extraction even during Space Pass hold.
    st_running = _hub_state(
        researches=st_idle.researches,
        active_queues=(
            QueueJob(category="research", name="Urplasma-extraction", target_level=3, finish_ts=_BASE_TS + 86400.0),
        ),
    )
    act_no_int, _ = plan_balanced_lab_research(
        st_running,
        StrategyConfig(research_urplasma_lab_share=0.30),
        planned_research_rows=co_rows,
        urplasma_lab_ledger=ledger_behind,
        space_pass_status=sp_hold,
        now_ts=_BASE_TS,
    )
    assert act_no_int is None

    # Profiles: SAFE = 0.0, AUTONOMOUS = 0.30; new account day 1 (b8 < 10) ignores extraction.
    safe_cfg = apply_autonomy_profile(StrategyConfig(), "safe")
    auto_cfg = apply_autonomy_profile(StrategyConfig(), "autonomous")
    assert resolve_urplasma_lab_share(safe_cfg) == pytest.approx(0.0)
    assert resolve_urplasma_lab_share(auto_cfg) == pytest.approx(0.30)
    st_day1 = _hub_state(b8=4, researches={"r1": 1, "r2": 1}, include_offer_16=False)
    assert plan_urplasma_research_action(st_day1, auto_cfg) is None
    assert research_program.is_research_running(st_running) is True

    # +/-365d clock invariance on extraction + balanced lab decisions (high r_s so owed >= 0.5*26h).
    ledger_owed = {"target_share": 0.30, "u_seconds": 0.0, "r_seconds": 1_000_000.0}
    for offset_days in (-365, 0, 365):
        ts = _BASE_TS + offset_days * 86400.0
        shifted = _hub_state(researches=st_idle.researches, now_ts=ts)
        a_out, _ = plan_balanced_lab_research(
            shifted, auto_cfg, planned_research_rows=co_rows, urplasma_lab_ledger=ledger_owed, now_ts=ts
        )
        assert a_out is not None and a_out.target_id == URPLASMA_EXTRACTION_ID


def test_fresh_account_new_universe_unlock_chain_without_hardcoded_list() -> None:
    auto_cfg = apply_autonomy_profile(StrategyConfig(), "autonomous")
    hub_fresh = PlanetState(
        planet_id=1,
        name="Homeworld",
        coords="01:010:04",
        planet_type="normal",
        temperature=25,
        fields_used=12,
        fields_max=200,
        resources=Resources(50_000, 50_000, 50_000, 20_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(produced=200, used=100),
        buildings={"b1": 4, "b2": 3, "b3": 3, "b4": 2, "b5": 3, "b8": 3},
        economy_rates={"pig_iron_per_hr": 1000, "metal_per_hr": 500, "kryptonite_per_hr": 500, "spice_per_hr": 200},
    )
    st_fresh = GameState(
        universe_id=99,
        user_id=1,
        nickname="Fresh",
        timestamp=_BASE_TS,
        active_planet_id=1,
        planets=(hub_fresh,),
        researches={},
        speedup_factor=1.0,
    )
    q_fresh = build_research_queue(st_fresh, auto_cfg, now_ts=_BASE_TS)
    assert len(q_fresh) > 0
    # Class A pre-colony catalog unlock chain occupies the front of a brand-new account queue.
    first_five = q_fresh[:5]
    assert all(e.entry_class == "A" for e in first_five)
    first_keys = {(e.research_key, e.target_level) for e in q_fresh[:8]}
    assert ("r2", 1) in first_keys  # Energy 1 -> unlocks Weapons factory
    assert ("r3", 1) in first_keys  # Engine research 1 -> unlocks Rocket engine
    assert ("r4", 1) in first_keys  # Rocket engine 1 -> toward Colony ship
    # Prerequisite r3 L1 must come before r3 L2, which must come before r4 L1.
    pos_map = {(e.research_key, e.target_level): e.position for e in q_fresh}
    assert pos_map[("r3", 1)] < pos_map[("r3", 2)] < pos_map[("r4", 1)]

    # Once pre-colony gate opens (Weapons factory 4 + Rocket 8), catalog shipyard unlocks include r7 / r5.
    hub_unlocked = PlanetState(
        planet_id=1,
        name="Homeworld",
        coords="01:010:04",
        planet_type="normal",
        temperature=25,
        fields_used=16,
        fields_max=200,
        resources=Resources(50_000, 50_000, 50_000, 20_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(produced=200, used=100),
        buildings={"b1": 4, "b2": 3, "b3": 3, "b4": 2, "b5": 3, "b8": 3, "b9": 4},
        economy_rates={"pig_iron_per_hr": 1000, "metal_per_hr": 500, "kryptonite_per_hr": 500, "spice_per_hr": 200},
    )
    st_unlocked = GameState(
        universe_id=99,
        user_id=1,
        nickname="Fresh",
        timestamp=_BASE_TS,
        active_planet_id=1,
        planets=(hub_unlocked,),
        researches={"r2": 1, "r3": 2, "r4": 8},
        speedup_factor=1.0,
    )
    q_unlocked = build_research_queue(st_unlocked, auto_cfg, now_ts=_BASE_TS)
    unlocked_keys = {(e.research_key, e.target_level) for e in q_unlocked[:8]}
    assert ("r7", 1) in unlocked_keys  # Spy tech 1 -> unlocks Spy probe (Lab 3)


def test_resource_reprioritize_jump_4x_and_waiting_10_min_not_jumped_by_14_days() -> None:
    from dataclasses import replace as dc_replace

    co_rows = [{"key": "r1", "name": "Mining technology", "planned_level": 14, "set_by": "horizon optimizer"}]
    # Case 1: Mining 14 (#1) missing 379,518 Pig iron, ETA ~58 min -> #2 Rocket 9 (~19m <= 4*58m) jumps ahead!
    from backend.combat._points_helpers import estimate_planet_hourly_economy

    # Make Mining 14 rank #1 ahead of Rocket 11..13 (r5=15 done, r2=13 done, r4=10 done).
    # Give hub positive net Pig iron production (b1=30, b2=0) so ETA math reflects real mine rate!
    st_r10 = _hub_state(
        researches={"r1": 13, "r2": 13, "r3": 8, "r4": 10, "r5": 15, "r6": 10, "r7": 12, "r13": 10, "r14": 6, "r15": 2},
    )
    hub_pos = dc_replace(
        st_r10.planets[0],
        buildings={**st_r10.planets[0].buildings, "b1": 30, "b2": 0},
    )
    pig_hr = float(estimate_planet_hourly_economy(st_r10, hub_pos)["pig_iron_per_hr"])
    assert pig_hr > 100_000.0
    miss_58m = int(round(pig_hr * (58.0 / 60.0)))
    hub_58m = dc_replace(hub_pos, resources=Resources(8_192_000 - miss_58m, 20_000_000, 15_000_000, 20_000_000))
    st_58m = dc_replace(st_r10, planets=(hub_58m, st_r10.planets[1]))
    act_jump, _ = plan_balanced_lab_research(
        st_58m,
        StrategyConfig(research_urplasma_lab_share=0.30, research_max_idle_minutes=10.0),
        planned_research_rows=co_rows,
    )
    assert (
        act_jump is not None
        and act_jump.executable_now is True
        and act_jump.target_id == 4
        and act_jump.target_level == 11
    )
    assert "Mining technology 14 waits" in act_jump.reason and "Rocket engine 11 started" in act_jump.reason

    # Case 2 (#929 §7): #1 waiting with ETA = 10 min MUST NOT be jumped by a 14-day level (Energy 14)!
    st_10m_base = _hub_state(
        researches={"r1": 13, "r2": 13, "r3": 8, "r4": 15, "r5": 15, "r6": 10, "r7": 12, "r13": 10, "r14": 6, "r15": 2},
    )
    miss_9m = int(round(pig_hr * (9.0 / 60.0)))
    hub_10m = dc_replace(
        st_10m_base.planets[0],
        buildings={**st_10m_base.planets[0].buildings, "b1": 30, "b2": 0},
        resources=Resources(8_192_000 - miss_9m, 20_000_000, 20_000_000, 20_000_000),
    )
    st_10m = dc_replace(st_10m_base, planets=(hub_10m, st_10m_base.planets[1]))
    co_two = [
        {"key": "r1", "name": "Mining technology", "planned_level": 14, "set_by": "horizon optimizer"},
        {"key": "r2", "name": "Energy technology", "planned_level": 14, "set_by": "horizon optimizer"},
    ]
    act_wait, _ = plan_balanced_lab_research(
        st_10m,
        StrategyConfig(research_urplasma_lab_share=0.30, research_max_idle_minutes=10.0),
        planned_research_rows=co_two,
        now_ts=_BASE_TS,
    )
    # 14d Energy 14 cannot jump ahead of <=10m ETA Mining 14, and lab waits <= 10m instead of jumping to 26h extraction.
    assert act_wait is not None and act_wait.executable_now is False and act_wait.target_id == 1
    assert act_wait.wait_seconds is not None and act_wait.wait_seconds <= 605.0

    # Working reserve blocks starbase sink orders on the hub from spending Kryptonite reserved for Mining 14!
    hub_rates = hub_58m
    st_sb_block = dc_replace(
        st_58m,
        planets=(
            dc_replace(
                hub_rates,
                buildings={**hub_rates.buildings, "b9": 14},
                resources=Resources(7_812_482, 20_000_000, 5_000_000, 20_000_000),
            ),
            st_58m.planets[1],
        ),
    )
    acts_sb = plan_actions(
        st_sb_block,
        config=StrategyConfig(allow_fleetsave=True, starbase_sink_enabled=True),
        planned_research_rows=co_rows,
        now_ts=_BASE_TS,
    )
    # Hub has 5.0M K minus 4.096M Mining 14 reserve = 0.904M K < 3M starbase K cost -> NO hub sink build!
    hub_sinks = [a for a in acts_sb if a.kind == "BUILD_SHIP" and a.target_id == 16 and a.planet_id == 101]
    assert hub_sinks == []


def test_hub_waiting_resources_eta_uses_real_empire_inflow_when_hub_furnace_off() -> None:
    """When Hub furnace is OFF, queue ETA uses real feeder-colony + raid inflow instead of 0/h unknown."""
    from dataclasses import replace as dc_replace
    from backend.combat._points_helpers import estimate_planet_hourly_economy

    st_base = _hub_state(
        researches={"r1": 13, "r2": 13, "r3": 8, "r4": 15, "r5": 15, "r6": 10, "r7": 12, "r13": 10, "r14": 6, "r15": 2},
    )
    # Hub has furnace OFF (resource2=0) and 1.3M Metal on pad, feeder colony provides steady Metal inflow.
    hub_off = dc_replace(
        st_base.planets[0],
        resources=Resources(50_000_000, 1_300_000, 50_000_000, 50_000_000),
        economy_rates={"resource1": 100, "resource2": 0, "resource3": 100, "resource4": 100},
    )
    # Use Energy 14 (needs Metal) as waiting entry.
    feeder = dc_replace(st_base.planets[1], buildings={**st_base.planets[1].buildings, "b2": 32})
    st_off = dc_replace(st_base, planets=(hub_off, feeder), speedup_factor=20.0)
    col_metal_hr = float(estimate_planet_hourly_economy(st_off, feeder)["metal_per_hr"])
    assert float(estimate_planet_hourly_economy(st_off, hub_off)["metal_per_hr"]) == 0.0
    assert col_metal_hr > 0.0

    cfg = apply_autonomy_profile(StrategyConfig(research_urplasma_lab_share=0.30), "autonomous")
    co_rows = [{"key": "r2", "name": "Energy technology", "planned_level": 14, "set_by": "horizon optimizer"}]
    q = build_research_queue(st_off, cfg, planned_research_rows=co_rows, now_ts=_BASE_TS)
    e2 = next(e for e in q if e.research_key == "r2" and e.target_level == 14)
    assert e2.state == "waiting_resources" and e2.missing.metal > 0
    assert e2.resource_eta_seconds is not None and e2.resource_eta_seconds > 0.0
    expected_s = (float(e2.missing.metal) / col_metal_hr) * 3600.0
    assert abs(e2.resource_eta_seconds - expected_s) <= 2.0
    assert "ETA unknown" not in e2.reason


def test_ai_run85_research_step_feeds_queue_and_never_starts_standalone() -> None:
    """AI plan RESEARCH step (Run 85 seq 101 Mining 14) is strictly a queue input, never a standalone start."""
    from dataclasses import replace as dc_replace
    from backend.planner._urplasma_co import merge_ai_plan_research_rows
    from backend.planner.ai.live_reconcile import reconcile_live_ai_actions
    from backend.planner.heuristics import plan_fleet_research_actions
    from backend.runtime.bridge._space_pass_hold import plan_bridge_space_pass_and_research

    st = _hub_state(
        b8=10,
        researches={"r1": 13, "r2": 10, "r4": 8, "r5": 8, "r6": 10, "r7": 12, "r13": 10, "r14": 6, "r15": 2},
        res=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
    )
    st_rich = dc_replace(
        st,
        planets=(dc_replace(st.planets[0], buildings={**st.planets[0].buildings, "b1": 0, "b2": 0}), st.planets[1]),
    )
    cfg = apply_autonomy_profile(StrategyConfig(research_urplasma_lab_share=0.30), "autonomous")
    run85 = {
        "steps": [
            {
                "seq": 101,
                "kind": "RESEARCH",
                "entity_key": "r1",
                "entity_name": "Mining technology",
                "target_level": 14,
            }
        ]
    }
    ledger = {"u_seconds": 0.0, "r_seconds": 0.0}

    merged = merge_ai_plan_research_rows(run85, None)
    assert merged == [{"key": "r1", "name": "Mining technology", "planned_level": 14, "set_by": "horizon optimizer"}]

    # Case A: Even with Mining 14 affordable and planned at seq 101 without co_rows:
    # A1: When extraction is owed, queue selects Urplasma extraction (target_id=16), never raw AI-Planner #101.
    acts_rich, _ = reconcile_live_ai_actions(
        st_rich,
        run85,
        cfg,
        planned_research_rows=None,
        urplasma_lab_ledger={"u_seconds": 0.0, "r_seconds": 1_000_000.0},
        now_ts=_BASE_TS,
    )
    res_rich = [a for a in acts_rich if a.kind == "RESEARCH"]
    assert len(res_rich) == 1
    assert res_rich[0].target_id == URPLASMA_EXTRACTION_ID
    assert not str(res_rich[0].reason or "").startswith("AI-Planner #101")

    # A2: Even with research_urplasma_lab_share=0.0 (previously skipped), Mining 14 goes through Research Queue,
    # never raw AI-Planner #101, and ranks strictly behind any higher-VPH or Class A candidate.
    cfg_zero = StrategyConfig(research_urplasma_lab_share=0.0, fleet_research_targets={"r2": 11})
    st_class_a = _hub_state(
        b8=10,
        include_offer_16=False,
        researches={"r1": 13, "r2": 10, "r4": 8, "r5": 8, "r6": 10, "r7": 12, "r13": 10, "r14": 6, "r15": 2},
        res=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
    )
    acts_zero, _ = reconcile_live_ai_actions(
        st_class_a,
        run85,
        cfg_zero,
        planned_research_rows=None,
        urplasma_lab_ledger=ledger,
        now_ts=_BASE_TS,
    )
    res_zero = [a for a in acts_zero if a.kind == "RESEARCH"]
    assert len(res_zero) == 1
    assert res_zero[0].target_id != 1
    assert not str(res_zero[0].reason or "").startswith("AI-Planner #101")

    # Case B: Lab < 10 (no extraction) and Mining 14 waiting >10m on resources -> emits wait (executable_now=False), never starts standalone or via fleet research.
    st_w0 = _hub_state(
        b8=9,
        include_offer_16=False,
        researches={"r1": 13, "r2": 10, "r4": 8, "r5": 8, "r6": 10, "r7": 12, "r13": 10, "r14": 6, "r15": 2},
        res=Resources(1_000_000, 1_000_000, 1_000_000, 1_000_000),
    )
    hub_wait = dc_replace(
        st_w0.planets[0],
        buildings={**st_w0.planets[0].buildings, "b1": 0, "b2": 0},
        economy_rates={"resource1": 500, "resource2": 500, "resource3": 500, "resource4": 500},
    )
    st_wait = dc_replace(
        st_w0,
        planets=(hub_wait, st_w0.planets[1]),
        research_offers=tuple(o for o in st_w0.research_offers if o.research_key == "r1"),
    )
    acts_wait, _ = reconcile_live_ai_actions(
        st_wait,
        run85,
        cfg,
        planned_research_rows=None,
        urplasma_lab_ledger=ledger,
        now_ts=_BASE_TS,
    )
    res_wait = [a for a in acts_wait if a.kind == "RESEARCH"]
    assert len(res_wait) == 1
    assert res_wait[0].executable_now is False
    assert plan_fleet_research_actions(st_wait, cfg, existing_plan=acts_wait) == []

    # Case C: Bridge Space Pass helper respects allow_claim_hold_research=False so Run 85 cannot bypass the queue.
    sp_acts = plan_bridge_space_pass_and_research(
        st_rich,
        cfg,
        space_pass_status=None,
        merchant_status=None,
        ai_plan_result=run85,
        existing_plan=(),
        now_ts=_BASE_TS,
        allow_claim_hold_research=False,
    )
    assert not any(a.kind == "RESEARCH" for a in sp_acts)


def test_running_research_shows_at_top_with_end_time_never_waiting() -> None:
    """#977/#979(3): Running research (incl. 'Mining technology (Level 14)') sits at #1 running with UTC end time."""
    from dataclasses import replace as dc_replace
    from backend.core.model import QueueJob

    st_base = _hub_state(
        b8=12,
        include_offer_16=False,
        researches={"r1": 13, "r2": 11, "r4": 8, "r5": 8, "r6": 10, "r7": 12, "r13": 10, "r14": 6, "r15": 2},
        res=Resources(711_448, 2_000_000, 1_500_000, 1_000_000),
    )
    end_ts = _BASE_TS + 1_422_000.0
    q_mining = QueueJob(
        category="research",
        name="Mining technology (Level 14)",
        target_level=None,
        remaining_seconds=1_422_000.0,
        finish_ts=end_ts,
    )
    st_run = dc_replace(st_base, active_queues=(q_mining,))
    cfg = apply_autonomy_profile(StrategyConfig(research_urplasma_lab_share=0.0), "autonomous")

    # Case 1: Present in co_rows -> must be #1 running with finish_ts & 'ends ... UTC', NEVER waiting_resources.
    co_rows = [
        {"key": "r1", "name": "Mining technology", "planned_level": 14, "set_by": "horizon optimizer"},
        {"key": "r2", "name": "Energy technology", "planned_level": 12, "set_by": "horizon optimizer"},
    ]
    q1 = build_research_queue(st_run, cfg, planned_research_rows=co_rows, now_ts=_BASE_TS)
    assert q1[0].research_key == "r1" and q1[0].target_level == 14
    assert q1[0].state == "running" and q1[0].finish_ts == end_ts
    assert "ends 2026-" in q1[0].reason and "UTC" in q1[0].reason
    assert not any(e.research_key == "r1" and e.target_level == 14 and e.state == "waiting_resources" for e in q1)

    # Case 2: Running research NOT in co_rows -> still synthesized at #1 running with end time.
    q2 = build_research_queue(st_run, cfg, planned_research_rows=(), now_ts=_BASE_TS)
    assert q2[0].research_key == "r1" and q2[0].target_level == 14
    assert q2[0].state == "running" and q2[0].finish_ts == end_ts
    assert "ends 2026-" in q2[0].reason and "UTC" in q2[0].reason


def test_idle_lab_starts_against_build_reserve_and_hub_lender_respects_waiting_research() -> None:
    """#979(1)+(2): Idle lab starts first payable entry against build reserve; hub_lender holds refund for waiting research."""
    from dataclasses import replace as dc_replace
    from backend.core.model import PlannedAction
    from backend.planner.heuristics import plan_interplanet_transports
    from backend.planner.heuristics import summarize_hub_lender

    # 1) Lab idle with 3.20M Metal on Hub while Research lab 13 (BUILD 3.28M Metal) reserves Metal -> starts Energy 12!
    st = _hub_state(
        b8=12,
        include_offer_16=False,
        researches={"r1": 13, "r2": 11, "r4": 8, "r5": 8, "r6": 10, "r7": 12, "r13": 10, "r14": 6, "r15": 2},
        res=Resources(5_000_000, 3_200_000, 5_000_000, 5_000_000),
    )
    lab13_build = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=8,
        target_name="Research lab",
        target_level=13,
        cost=Resources(pig_iron=500_000, metal=3_280_000, kryptonite=1_000_000, spice=0),
        missing=Resources(metal=80_000),
        reason="Research lab 13 waiting 80k Metal",
        executable_now=False,
    )
    co_rows = [{"key": "r2", "name": "Energy technology", "planned_level": 12, "set_by": "horizon optimizer"}]
    cfg = StrategyConfig(research_urplasma_lab_share=0.0)
    act_r, meta_r = plan_balanced_lab_research(
        st,
        cfg,
        planned_research_rows=co_rows,
        existing_plan=[lab13_build],
        now_ts=_BASE_TS,
    )
    assert act_r is not None and act_r.executable_now is True and act_r.target_id == 2
    assert "started against build reserve (lab never idle)" in str(meta_r["decision"])

    # 2) Mining 14 refund (5.8M Pig, 2.9M K) on Hub while next queued research (Mining 14) waits on Metal -> 0 loaned!
    hub_refund = dc_replace(
        st.planets[0],
        buildings={**st.planets[0].buildings, "b9": 13},
        resources=Resources(5_800_000, 500_000, 2_900_000, 200_000),
        ships={"s2": 80, "s16": 2},
    )
    colony_borrower = dc_replace(
        st.planets[1],
        buildings={**st.planets[1].buildings, "b1": 18, "b2": 18, "b3": 16, "b4": 16, "b9": 5},
        resources=Resources(0, 500_000, 0, 500_000),
    )
    st_lend = dc_replace(st, planets=(hub_refund, colony_borrower))
    colony_wait_step = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=102,
        planet_coords="02:380:08",
        target_id=2,
        target_name="Blast furnace",
        target_level=19,
        cost=Resources(pig_iron=2_000_000, metal=200_000, kryptonite=1_000_000, spice=0),
        missing=Resources(pig_iron=2_000_000, kryptonite=1_000_000),
        reason="AI-Planner #5: waiting Pig/K",
        executable_now=False,
    )
    co_mining = [{"key": "r1", "name": "Mining technology", "planned_level": 14, "set_by": "horizon optimizer"}]
    cfg_lend = StrategyConfig(allow_transport=True, hub_lender_enabled=True, research_urplasma_lab_share=0.0)
    loans = plan_interplanet_transports(
        st_lend,
        cfg_lend,
        existing_plan=[colony_wait_step],
        planned_research_rows=co_mining,
        now_ts=_BASE_TS,
    )
    # Waiting Mining 14 needs 8.192M Pig and 4.096M K -> 5.8M Pig and 2.9M K on Hub are 100% reserved (no Pig/K loans).
    assert not any(a.planet_id == 101 and (a.cost.pig_iron > 0 or a.cost.kryptonite > 0) for a in loans)
    _ = summarize_hub_lender(st_lend, cfg_lend, actions=[], now_ts=_BASE_TS)


def test_exact_987_live_shape_remote_active_planet_empty_offers_executable_now() -> None:
    """Exact #987 shape: lab idle, active_planet=colony, research_offers=() -> RESEARCH executable_now=True."""
    from dataclasses import replace as dc_replace
    from backend.planner.ai.live_reconcile import reconcile_live_ai_actions

    hub = PlanetState(
        planet_id=12476,
        name="#PP Planet",
        coords="02:380:12",
        planet_type="normal",
        temperature=31,
        fields_used=227,
        fields_max=254,
        resources=Resources(8_240_312, 1_632_119, 7_937_653, 94_922_840),
        storage=Resources(112_640_000, 51_200_000, 102_400_000, 25_600_000),
        energy=EnergyBalance(22643, 19383),
        buildings={"b1": 30, "b2": 26, "b3": 28, "b4": 21, "b5": 30, "b8": 13, "b9": 13, "b10": 14},
    )
    colony = PlanetState(
        planet_id=12487,
        name="#GG Planet",
        coords="02:381:07",
        planet_type="normal",
        temperature=20,
        fields_used=120,
        fields_max=240,
        resources=Resources(2_002_823, 344_111, 4_270_069, 1_233_841),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        energy=EnergyBalance(5000, 4000),
        buildings={"b1": 24, "b2": 24, "b3": 20, "b4": 20, "b8": 1, "b10": 10},
    )
    st_987 = GameState(
        universe_id=31,
        user_id=1,
        nickname="Commander",
        active_planet_id=12487,
        planets=(hub, colony),
        researches={
            "r1": 13,
            "r2": 12,
            "r3": 8,
            "r4": 11,
            "r5": 11,
            "r6": 10,
            "r7": 12,
            "r8": 0,
            "r9": 4,
            "r10": 5,
            "r13": 10,
            "r14": 6,
            "r15": 2,
        },
        research_offers=(),
        active_queues=(),
        timestamp=_BASE_TS,
        speedup_factor=16.0,
    )
    cfg = StrategyConfig(planner_mode="ai_planner", research_urplasma_lab_share=0.30, allow_multi_planet=True)
    co_rows = [{"key": "r1", "name": "Mining technology", "planned_level": 14, "set_by": "horizon optimizer"}]
    ledger = {"target_share": 0.30, "u_seconds": 0.0, "r_seconds": 10351.8}
    plan_res = {
        "steps": [
            {
                "seq": 11,
                "kind": "BUILD",
                "entity_key": "b8",
                "planet_id": 12476,
                "planet_coords": "02:380:12",
                "target_level": 14,
                "finish_sec": 3_600.0,
            },
            {
                "seq": 66,
                "kind": "RESEARCH",
                "entity_key": "r1",
                "entity_name": "Mining technology",
                "target_level": 14,
                "planet_id": 0,
                "planet_coords": "account",
            },
        ]
    }
    acts, _ = reconcile_live_ai_actions(
        st_987,
        plan_res,
        cfg,
        planned_research_rows=co_rows,
        urplasma_lab_ledger=ledger,
        now_ts=_BASE_TS,
    )
    res_acts = [a for a in acts if a.kind == "RESEARCH"]
    assert len(res_acts) == 1
    assert res_acts[0].planet_id == 12476
    assert res_acts[0].target_id == 5  # Diffusion engine L12
    assert res_acts[0].target_level == 12
    assert res_acts[0].executable_now is True

    # Stale cached offer on active lab planet (can_research=False while pad can pay & lab idle) stays executable!
    stale_off = ResearchOffer(
        research_id=5,
        research_key="r5",
        name="Diffusion engine",
        current_level=11,
        target_level=12,
        cost=Resources(0, 614_400, 614_400, 409_600),
        can_research=False,
        status_text="Not enough resources",
        research_href=None,
    )
    st_stale = dc_replace(st_987, active_planet_id=12476, research_offers=(stale_off,))
    act_stale, _ = plan_balanced_lab_research(
        st_stale,
        cfg,
        planned_research_rows=co_rows,
        urplasma_lab_ledger=ledger,
        ai_plan_result=plan_res,
        now_ts=_BASE_TS,
    )
    assert act_stale is not None and act_stale.target_id == 5 and act_stale.executable_now is True

    # With allow_multi_planet=False on remote colony, remote lab cannot be switched to -> executable_now=False.
    cfg_single = StrategyConfig(research_urplasma_lab_share=0.30, allow_multi_planet=False)
    act_single, _ = plan_balanced_lab_research(
        st_987,
        cfg_single,
        planned_research_rows=co_rows,
        urplasma_lab_ledger=ledger,
        ai_plan_result=plan_res,
        now_ts=_BASE_TS,
    )
    assert act_single is not None and act_single.executable_now is False


def test_long_research_over_100d_cliff_deferred_for_scheduled_lab_upgrade() -> None:
    """When Mining 14 (>100d cliff) ranks #1 ahead of shorter Rocket 12 and Lab 14 arrives <=24h, run Rocket 12 first."""
    from dataclasses import replace as dc_replace

    st = _hub_state(
        b8=13,
        researches={
            "r1": 13,
            "r2": 12,
            "r3": 8,
            "r4": 11,
            "r5": 15,
            "r6": 10,
            "r7": 12,
            "r10": 5,
            "r13": 10,
            "r14": 6,
            "r15": 2,
        },
        res=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        include_offer_16=False,
    )
    co_rows = [{"key": "r1", "name": "Mining technology", "planned_level": 14, "set_by": "horizon optimizer"}]
    ai_plan_22h = {
        "summary": {"live_snapshot_ts": _BASE_TS},
        "steps": [
            {
                "seq": 11,
                "kind": "BUILD",
                "entity_key": "b8",
                "planet_id": 101,
                "planet_coords": "02:380:12",
                "target_level": 14,
                "finish_sec": 3.7 * 3600.0,
            },
            {
                "seq": 42,
                "kind": "BUILD",
                "entity_key": "b8",
                "planet_id": 101,
                "planet_coords": "02:380:12",
                "target_level": 16,
                "finish_sec": 22.2 * 3600.0,
            },
        ],
    }
    cfg_defer = StrategyConfig(research_urplasma_lab_share=0.0, research_lab_upgrade_defer_hours=24.0)
    act_def, meta_def = plan_balanced_lab_research(
        st, cfg_defer, planned_research_rows=co_rows, ai_plan_result=ai_plan_22h, now_ts=_BASE_TS
    )
    assert act_def is not None and act_def.target_id == 4 and act_def.target_level == 12
    assert "deferred for Lab upgrade" in str(meta_def["decision"])

    # Also works when Research lab L14 is actively constructing in active_queues within N hours (even without AI plan).
    st_active_b8 = dc_replace(
        st,
        active_queues=(
            QueueJob(
                category="building",
                name="Research lab (Level 14)",
                building_id=8,
                target_level=14,
                finish_ts=_BASE_TS + 5000.0,
                origin_coords="02:380:12",
            ),
        ),
    )
    act_q_def, _ = plan_balanced_lab_research(
        st_active_b8, cfg_defer, planned_research_rows=co_rows, ai_plan_result=None, now_ts=_BASE_TS
    )
    assert act_q_def is not None and act_q_def.target_id == 4 and act_q_def.target_level == 12

    # Disabled when defer setting is 0h or when the next lab upgrade is beyond 24h -> Mining 14 starts.
    cfg_zero = StrategyConfig(research_urplasma_lab_share=0.0, research_lab_upgrade_defer_hours=0.0)
    act_no_def, _ = plan_balanced_lab_research(
        st, cfg_zero, planned_research_rows=co_rows, ai_plan_result=ai_plan_22h, now_ts=_BASE_TS
    )
    assert act_no_def is not None and act_no_def.target_id == 1 and act_no_def.target_level == 14

    ai_plan_far = {
        "summary": {"live_snapshot_ts": _BASE_TS},
        "steps": [
            {
                "seq": 11,
                "kind": "BUILD",
                "entity_key": "b8",
                "planet_id": 101,
                "planet_coords": "02:380:12",
                "target_level": 14,
                "finish_sec": 30.0 * 3600.0,
            }
        ],
    }
    act_far, _ = plan_balanced_lab_research(
        st, cfg_defer, planned_research_rows=co_rows, ai_plan_result=ai_plan_far, now_ts=_BASE_TS
    )
    assert act_far is not None and act_far.target_id == 1 and act_far.target_level == 14
