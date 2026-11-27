"""Unit tests for hub-as-lender P1 supply loans, horizon reserve, slots, and convoy hysteresis."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.core.raid_slots import LARGE_RAID_HOLD_MARKER, LARGE_RAID_NOTE, keep_slots_for_large_raids
from backend.planner.heuristics import (
    FLEET_SLOT_LIMITS_KEY,
    plan_fleet_and_attack_actions,
    summarize_hub_lender,
)
from backend.planner.heuristics._hub_convoy import is_hub_convoy_action
from backend.planner.heuristics._hub_lender import (
    compute_hub_horizon_reserve,
    compute_hub_lendable_resources,
    is_hub_loan_action,
)
from backend.planner.provenance import PLAN_TAG_HUB_LENDER, PLAN_TAGS, classify_plan_reason

HUB_ID = 101
NOW = 1_700_000_000.0


def _cfg(**overrides: object) -> StrategyConfig:
    base: dict[str, object] = {
        "planner_mode": "priority",
        "allow_multi_planet": True,
        "allow_transport": True,
        "allow_raids": False,
        "allow_galaxy_scan": False,
        "allow_colonize": False,
        "allow_shipyard": True,
        "allow_research": True,
        "auto_throttle_blast_furnace": False,
        "max_planets": 2,
        "starbase_program_enabled": True,
        "starbase_sink_enabled": True,
        "starbase_min_weapons_factory_level": 13,
        "starbase_queue_horizon_hours": 12.0,
        "hub_convoy_enabled": True,
        "hub_convoy_spice_floor": 100_000,
        "hub_convoy_min_load": 400_000,
        "hub_lender_enabled": True,
        "hub_lender_convoy_cooldown_seconds": 3600,
        "payback_window_days": 14.0,
        "reserved_spy_slots": 0,
        "colony_escape_reserved_slots": 0,
    }
    base.update(overrides)
    return StrategyConfig(**base)  # type: ignore[arg-type]


def _planet(
    pid: int,
    coords: str,
    *,
    name: str | None = None,
    b1: int = 12,
    b2: int = 10,
    b3: int = 10,
    b4: int = 10,
    b7: int = 8,
    b8: int = 0,
    b9: int = 8,
    b10: int = 10,
    b17: int = 0,
    res: Resources = Resources(),
    storage: Resources = Resources(100_000_000, 100_000_000, 100_000_000, 100_000_000),
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name or f"Colony-{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=60,
        fields_max=300,
        resources=res,
        storage=storage,
        energy=EnergyBalance(10_000, 3_000),
        buildings={
            "b1": b1,
            "b2": b2,
            "b3": b3,
            "b4": b4,
            "b5": 15,
            "b7": b7,
            "b8": b8,
            "b9": b9,
            "b10": b10,
            "b17": b17,
        },
        ships=ships or {},
    )


def _state(
    *planets: PlanetState,
    queues: tuple[QueueJob, ...] = (),
    raid_targets: tuple[dict[str, object], ...] = (),
    raid_stats: dict[str, object] | None = None,
    researches: dict[str, int] | None = None,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        speedup_factor=20.0,
        active_planet_id=planets[0].planet_id if planets else 0,
        planets=planets,
        researches=researches or {"r4": 8, "r5": 8, "r6": 8, "r8": 4, "r9": 4, "r10": 4, "r15": 2},
        active_queues=queues,
        raid_targets=raid_targets,
        raid_stats=raid_stats or {},
    )


def _wait_step(
    pid: int,
    coords: str,
    bid: int,
    name: str,
    lvl: int,
    *,
    cost: Resources,
    missing: Resources,
    reason: str,
) -> PlannedAction:
    return PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=pid,
        planet_coords=coords,
        target_id=bid,
        target_name=name,
        target_level=lvl,
        cost=cost,
        missing=missing,
        reason=reason,
        executable_now=False,
    )


def test_horizon_reserve_time_integrated_unlock_active_upgrades_and_basis() -> None:
    hub_plain = _planet(HUB_ID, "02:380:12", name="Hub", b7=12, b8=12, b9=13, b17=0)
    st_plain = _state(hub_plain)
    # b9=13, b17=0 built, r15=2, speedup=20 -> 13.75/day -> 12h * 0.573 = 6.88 -> ceil = 7 starbases.
    cap_cfg = _cfg(hub_lender_reserve_mode="capacity")
    n_plain, resv_plain = compute_hub_horizon_reserve(st_plain, hub_plain, cap_cfg)
    assert n_plain == 7
    assert resv_plain == Resources(0, 21_000_000, 14_000_000, 3_500_000)
    # In default 'binding' mode with zero stock and zero inflow, binding_n=0 -> reserve=0 while capacity_need keeps 7.
    n_bind, resv_bind = compute_hub_horizon_reserve(st_plain, hub_plain, _cfg())
    assert n_bind == 7 and resv_bind == Resources()
    snap_bind = summarize_hub_lender(st_plain, _cfg())
    assert snap_bind["binding_n"] == 0.0
    assert snap_bind["capacity_need"] == {
        "pig_iron": 0,
        "metal": 21_000_000,
        "kryptonite": 14_000_000,
        "spice": 3_500_000,
    }

    # Planned-only b17 step that has NOT started in active_queues is ignored (still 7 starbases).
    planned_b17 = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=HUB_ID,
        planet_coords="02:380:12",
        target_id=17,
        target_name="Microsystem accelerator",
        target_level=1,
        cost=Resources(0, 100_000, 100_000, 0),
        reason="Starbase capacity: Microsystem accelerator 1/1 at hub",
        executable_now=True,
    )
    n_plan_only, resv_plan_only = compute_hub_horizon_reserve(st_plain, hub_plain, cap_cfg, existing_plan=[planned_b17])
    assert n_plan_only == 7
    assert resv_plan_only == Resources(0, 21_000_000, 14_000_000, 3_500_000)

    # Live scenario (2026-11-24 22:54 UTC): b17=0 built, b17 L1 under construction done in 1.30h (00:12 UTC),
    # b17 L2 planned only (ignored), Black hole research 2 running done in 4.46h, horizon 12h:
    # (12 - 4.46) * 27.5 / 24 = 8.6395... -> ceil = 9 starbases (27M / 18M / 4.5M).
    t_2254 = datetime(2026, 11, 24, 22, 54, 0, tzinfo=timezone.utc).timestamp()
    hub_live = _planet(
        HUB_ID,
        "02:380:12",
        name="Hub",
        b7=12,
        b8=12,
        b9=13,
        b17=0,
        res=Resources(0, 71_700_000, 44_200_000, 14_600_000),
    )
    planned_l2 = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=HUB_ID,
        planet_coords="02:380:12",
        target_id=17,
        target_name="Microsystem accelerator",
        target_level=2,
        cost=Resources(0, 200_000, 200_000, 0),
        reason="Starbase capacity: Microsystem accelerator 2/2 (build queue full)",
        executable_now=False,
    )
    q_b17_l1 = QueueJob(
        category="building",
        name="Microsystem accelerator 1",
        building_id=17,
        target_level=1,
        remaining_seconds=1.30 * 3600.0,
        origin_coords="02:380:12",
    )
    q_r15_l2 = QueueJob(
        category="research",
        name="Black hole research 2",
        target_level=2,
        remaining_seconds=4.46 * 3600.0,
    )
    st_live = replace(
        _state(hub_live, queues=(q_b17_l1, q_r15_l2), researches={"r4": 8, "r5": 8, "r6": 8, "r15": 1}),
        timestamp=t_2254,
    )
    summary_live = summarize_hub_lender(st_live, _cfg(), actions=[planned_l2], now_ts=t_2254)
    assert summary_live["reserve_starbases"] == 9
    assert summary_live["reserve_basis"] == "unlock in 4.5 h, level 1 from 00:12"
    assert summary_live["horizon_reserve"] == {
        "pig_iron": 0,
        "metal": 27_000_000,
        "kryptonite": 18_000_000,
        "spice": 4_500_000,
    }
    assert summary_live["lendable"] == {
        "pig_iron": 0,
        "metal": 44_495_000,  # 71.7M - 27M horizon - 200k P1 planned_l2 - 5k cushion
        "kryptonite": 26_195_000 - 200_000,
        "spice": 10_094_500,
    }
    summary_no_plan = summarize_hub_lender(st_live, _cfg(), actions=[], now_ts=t_2254)
    assert summary_no_plan["reserve_starbases"] == 9
    assert summary_no_plan["lendable"] == {
        "pig_iron": 0,
        "metal": 44_695_000,
        "kryptonite": 26_195_000,
        "spice": 10_094_500,
    }

    # Piecewise integration when b17=1 completes AFTER unlock inside horizon:
    # 6h * 13.75/24 + 6h * 27.5/24 = 3.4375 + 6.875 = 10.3125 -> ceil = 11 starbases.
    q_b17_mid = QueueJob(
        category="building",
        name="Microsystem accelerator 1",
        building_id=17,
        target_level=1,
        remaining_seconds=6.0 * 3600.0,
        origin_coords="02:380:12",
    )
    st_mid = replace(_state(hub_live, queues=(q_b17_mid,)), timestamp=t_2254)
    n_mid, _ = compute_hub_horizon_reserve(st_mid, hub_live, _cfg(), now_ts=t_2254)
    assert n_mid == 11

    # After unlock with b17=2 built -> 12h * 55/24 = 27.5 -> ceil = 28 starbases.
    hub_l2 = _planet(HUB_ID, "02:380:12", name="Hub", b7=12, b8=12, b9=13, b17=2)
    n_l2, _ = compute_hub_horizon_reserve(_state(hub_l2), hub_l2, _cfg(), now_ts=t_2254)
    assert n_l2 == 28

    # Before unlock when r15=1 is NOT running -> unlock treated as now (7 starbases, horizon 0 -> 1).
    st_no_r15_q = _state(hub_plain, researches={"r4": 8, "r5": 8, "r6": 8, "r15": 1})
    assert compute_hub_horizon_reserve(st_no_r15_q, hub_plain, _cfg())[0] == 7
    # When running Black hole research 2 takes >= horizon -> 0 starbases inside horizon.
    q_r15_far = QueueJob(
        category="research", name="Black hole research 2", target_level=2, remaining_seconds=15 * 3600.0
    )
    st_far_unlock = _state(hub_plain, queues=(q_r15_far,), researches={"r4": 8, "r5": 8, "r6": 8, "r15": 1})
    assert compute_hub_horizon_reserve(st_far_unlock, hub_plain, _cfg())[0] == 0

    # Horizon 0 -> reserve of 1 starbase once unlocked (capacity mode when stock=0).
    n_zero, resv_zero = compute_hub_horizon_reserve(st_plain, hub_plain, cap_cfg)
    n_zero_0, resv_zero_0 = compute_hub_horizon_reserve(
        st_plain, hub_plain, replace(cap_cfg, starbase_queue_horizon_hours=0.0)
    )
    assert n_zero == 7
    assert n_zero_0 == 1
    assert resv_zero_0 == Resources(0, 3_000_000, 2_000_000, 500_000)

    # Unqualified hub shipyard (b9=8 < 13) -> reserve 0 and hub acts as normal donor.
    hub_unqual = _planet(
        HUB_ID,
        "02:380:12",
        name="Hub",
        b8=12,
        b9=8,
        res=Resources(0, 5_000_000, 5_000_000, 5_000_000),
        ships={"s3": 20},
    )
    col = _planet(102, "02:380:06", b1=8, b2=8, b3=8, b4=8)
    st_unqual = _state(hub_unqual, col)
    assert compute_hub_horizon_reserve(st_unqual, hub_unqual, _cfg()) == (0, Resources())
    step = _wait_step(
        102,
        "02:380:06",
        5,
        "Fusion plant",
        28,
        cost=Resources(0, 0, 1_190_000, 0),
        missing=Resources(0, 0, 1_190_000, 0),
        reason="AI-Planner #1: build Fusion plant L28 (payback 2.2d)",
    )
    acts = plan_fleet_and_attack_actions(st_unqual, config=_cfg(), existing_plan=[step], now_ts=NOW)
    assert not any(is_hub_loan_action(a) for a in acts)
    assert any(a.kind == "TRANSPORT" and a.priority == "P1" and a.target_id == 102 for a in acts)


def test_live_numbers_three_waits_payback_rank_exact_sizing_and_horizon_protection() -> None:
    # Hub holds 67.0M M, 41.4M K, 12.2M S + 2M Pig iron above its own P0/P1 need; b17=1 built -> 14 s16 reserved.
    b17_hub = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=HUB_ID,
        planet_coords="02:380:12",
        target_id=17,
        target_name="Microsystem accelerator",
        target_level=1,
        cost=Resources(0, 500_000, 500_000, 100_000),
        reason="Starbase capacity: Microsystem accelerator 1/1 at hub",
        executable_now=True,
    )
    hub = _planet(
        HUB_ID,
        "02:380:12",
        name="Hub",
        b7=12,
        b8=12,
        b9=13,
        b17=1,
        res=Resources(2_000_000, 67_500_000, 41_900_000, 12_300_000),
        ships={"s3": 200},
    )
    # Three waiting colonies matching live 21:28 UTC waits:
    # 02:380:06 Fusion 28 waits ~5.6h for 1.19M K (payback 2.2d)
    col_fus = _planet(102, "02:380:06", b1=10, b2=10, b3=16, b4=10, res=Resources(0, 0, 100_000, 0))
    step_fus = _wait_step(
        102,
        "02:380:06",
        5,
        "Fusion plant",
        28,
        cost=Resources(0, 0, 1_290_000, 0),
        missing=Resources(0, 0, 1_190_000, 0),
        reason="AI-Planner #10: build Fusion plant L28 (payback 2.2d)",
    )
    # 02:381:07 Microsystem 2 (capacity) waits ~4.3h for 1.85M K + 0.46M M
    col_cap = _planet(103, "02:381:07", b1=10, b2=14, b3=18, b4=10, res=Resources(0, 0, 0, 0))
    step_cap = _wait_step(
        103,
        "02:381:07",
        17,
        "Microsystem accelerator",
        2,
        cost=Resources(0, 460_000, 1_850_000, 0),
        missing=Resources(0, 460_000, 1_850_000, 0),
        reason="Starbase capacity: Microsystem accelerator 2/2 at [02:381:07]",
    )
    # 02:381:05 Spice mine 23 waits ~12.8h for 1.84M M + 0.48M K (payback 9.4d)
    col_spi = _planet(104, "02:381:05", b1=10, b2=14, b3=12, b4=10, res=Resources(0, 0, 0, 0))
    step_spi = _wait_step(
        104,
        "02:381:05",
        4,
        "Spice mine",
        23,
        cost=Resources(0, 1_840_000, 480_000, 0),
        missing=Resources(0, 1_840_000, 480_000, 0),
        reason="AI-Planner #15: build Spice mine L23 (payback 9.4d)",
    )
    st = _state(hub, col_fus, col_cap, col_spi)
    existing = [b17_hub, step_spi, step_fus, step_cap]
    cfg = _cfg(ai_adaptive_execution=True)

    lendable = compute_hub_lendable_resources(
        hub,
        cfg,
        existing_plan=existing,
        horizon_reserve=compute_hub_horizon_reserve(st, hub, cfg, existing_plan=existing)[1],
    )
    # Cushion = 5k (and 500 fuel on Spice); 67M - 42M = 25M M, 41.4M - 28M = 13.4M K, 12.2M - 7M = 5.2M S.
    assert lendable.pig_iron == 1_995_000
    assert lendable.metal == 24_995_000
    assert lendable.kryptonite == 13_395_000
    assert lendable.spice == 5_194_500

    acts = plan_fleet_and_attack_actions(st, config=cfg, existing_plan=existing, now_ts=NOW)
    loans = [a for a in acts if is_hub_loan_action(a)]
    assert [a.target_id for a in loans] == [103, 102, 104]  # capacity -> 2.2d payback -> 9.4d payback

    # Exact missing + 3% sizing, no spare fill:
    assert loans[0].cost == Resources(0, 473_800, 1_905_500, 0)
    assert loans[1].cost == Resources(0, 0, 1_225_700, 0)
    assert loans[2].cost == Resources(0, 1_895_200, 494_400, 0)
    assert "to [02:380:06] for Fusion plant 28" in loans[1].reason
    assert "hub keeps 14 starbases of stock" in loans[1].reason
    assert "saves " in loans[1].reason and "RT" in loans[1].reason and "res/h" in loans[1].reason
    assert classify_plan_reason(loans[1].kind, loans[1].reason) == (PLAN_TAG_HUB_LENDER, None)
    assert PLAN_TAG_HUB_LENDER in PLAN_TAGS

    # Balanced tight stock (13x M/K/S = 39M / 26M / 6.5M) -> reserve == stock in binding mode, no M/K/S loan;
    # in capacity mode (41M / 28M / 7M <= 42M / 28M / 7M) -> also no M/K/S loan; Pig iron still lends.
    hub_tight_bal = replace(hub, resources=Resources(2_000_000, 39_000_000, 26_000_000, 6_500_000))
    acts_tight = plan_fleet_and_attack_actions(
        _state(hub_tight_bal, col_fus), config=cfg, existing_plan=[b17_hub, step_fus], now_ts=NOW
    )
    assert not any(is_hub_loan_action(a) for a in acts_tight)

    hub_tight_cap = replace(hub, resources=Resources(2_000_000, 41_000_000, 28_000_000, 7_000_000))
    acts_tight_cap = plan_fleet_and_attack_actions(
        _state(hub_tight_cap, col_fus),
        config=replace(cfg, hub_lender_reserve_mode="capacity"),
        existing_plan=[b17_hub, step_fus],
        now_ts=NOW,
    )
    assert not any(is_hub_loan_action(a) for a in acts_tight_cap)

    pig_step = _wait_step(
        102,
        "02:380:06",
        1,
        "Pig iron mine",
        20,
        cost=Resources(500_000, 0, 0, 0),
        missing=Resources(500_000, 0, 0, 0),
        reason="AI-Planner #5: build Pig iron mine L20 (payback 1.5d)",
    )
    acts_pig = plan_fleet_and_attack_actions(
        _state(hub_tight_bal, col_fus), config=cfg, existing_plan=[b17_hub, pig_step], now_ts=NOW
    )
    pig_loans = [a for a in acts_pig if is_hub_loan_action(a)]
    assert len(pig_loans) == 1 and pig_loans[0].cost == Resources(515_000, 0, 0, 0)


def test_lender_guards_payback_cutoff_tiebreak_round_trip_busy_builder_and_legacy_switch() -> None:
    hub = _planet(
        HUB_ID,
        "02:380:12",
        name="Hub",
        b7=12,
        b8=12,
        b9=13,
        res=Resources(1_000_000, 60_000_000, 40_000_000, 12_000_000),
        ships={"s3": 40},  # capped cargo so only top loan fits
    )
    # 1) Payback > payback_window_days (20.0d > 14.0d) -> skipped; tiebreak on equal payback picks higher saved_h/cargo.
    col_bad_pb = _planet(102, "02:380:06", b1=10, b2=10, b3=10, b4=10)
    col_tie_big_save = _planet(103, "02:380:07", b1=10, b2=10, b3=11, b4=10)
    col_tie_low_save = _planet(104, "02:380:08", b1=10, b2=10, b3=18, b4=10)

    bad_pb_step = _wait_step(
        102,
        "02:380:06",
        4,
        "Spice mine",
        30,
        cost=Resources(0, 500_000, 0, 0),
        missing=Resources(0, 500_000, 0, 0),
        reason="AI-Planner #1: build Spice mine L30 (payback 20.0d)",
    )
    tie_high_step = _wait_step(
        103,
        "02:380:07",
        5,
        "Fusion plant",
        26,
        cost=Resources(0, 0, 500_000, 0),
        missing=Resources(0, 0, 500_000, 0),
        reason="AI-Planner #2: build Fusion plant L26 (payback 3.0d)",
    )
    tie_low_step = _wait_step(
        104,
        "02:380:08",
        5,
        "Fusion plant",
        26,
        cost=Resources(0, 0, 2_000_000, 0),
        missing=Resources(0, 0, 2_000_000, 0),
        reason="AI-Planner #3: build Fusion plant L26 (payback 3.0d)",
    )
    st = _state(hub, col_bad_pb, col_tie_big_save, col_tie_low_save)
    acts = plan_fleet_and_attack_actions(
        st, config=_cfg(), existing_plan=[bad_pb_step, tie_low_step, tie_high_step], now_ts=NOW
    )
    loans = [a for a in acts if is_hub_loan_action(a)]
    assert [a.target_id for a in loans] == [103, 104]  # 102 excluded (>14d); 103 beats 104 on saved_h/cargo

    # 2) Round trip >= wait -> skipped (tiny wait on high-mine colony vs galaxy distance).
    col_far_fast = _planet(105, "09:380:08", b1=25, b2=25, b3=30, b4=25)
    tiny_step = _wait_step(
        105,
        "09:380:08",
        3,
        "Kryptonite mine",
        31,
        cost=Resources(0, 50_000, 0, 0),
        missing=Resources(0, 50_000, 0, 0),
        reason="AI-Planner #4: build Kryptonite mine L31 (payback 2.0d)",
    )
    acts_rt = plan_fleet_and_attack_actions(
        _state(hub, col_far_fast), config=_cfg(), existing_plan=[tiny_step], now_ts=NOW
    )
    assert not any(is_hub_loan_action(a) for a in acts_rt)

    # 3) Builder busy > 10m -> skipped; <= 10m -> allowed.
    busy_q = QueueJob(
        category="building", name="Metal warehouse 10", remaining_seconds=900.0, origin_coords="02:380:07"
    )
    acts_busy = plan_fleet_and_attack_actions(
        _state(hub, col_tie_big_save, queues=(busy_q,)), config=_cfg(), existing_plan=[tie_high_step], now_ts=NOW
    )
    assert not any(is_hub_loan_action(a) for a in acts_busy)
    soon_q = QueueJob(
        category="building", name="Metal warehouse 10", remaining_seconds=500.0, origin_coords="02:380:07"
    )
    acts_soon = plan_fleet_and_attack_actions(
        _state(hub, col_tie_big_save, queues=(soon_q,)), config=_cfg(), existing_plan=[tie_high_step], now_ts=NOW
    )
    assert any(is_hub_loan_action(a) for a in acts_soon)

    # 4) Legacy switch hub_lender_enabled=False -> disabled.
    acts_off = plan_fleet_and_attack_actions(
        _state(hub, col_tie_big_save), config=_cfg(hub_lender_enabled=False), existing_plan=[tie_high_step], now_ts=NOW
    )
    assert not any(is_hub_loan_action(a) for a in acts_off)
    assert summarize_hub_lender(_state(hub), _cfg(hub_lender_enabled=False))["enabled"] is False


def test_convoy_hysteresis_inbound_planned_and_cooldown() -> None:
    hub = _planet(
        HUB_ID,
        "02:380:12",
        name="Hub",
        b7=12,
        b8=12,
        b9=13,
        res=Resources(0, 60_000_000, 40_000_000, 12_000_000),
        ships={"s3": 40},
    )
    # Colony needs 1.2M Kry for Fusion 28, while holding 800k Metal that would trigger a Hub convoy.
    col = _planet(
        102,
        "02:380:06",
        b1=10,
        b2=10,
        b3=14,
        b4=10,
        res=Resources(0, 800_000, 100_000, 300_000),
        ships={"s3": 10},
    )
    fus_step = _wait_step(
        102,
        "02:380:06",
        5,
        "Fusion plant",
        28,
        cost=Resources(0, 0, 1_300_000, 0),
        missing=Resources(0, 0, 1_200_000, 0),
        reason="AI-Planner #1: build Fusion plant L28 (payback 2.2d)",
    )
    # (b) Planned P1 hub loan this tick -> convoy from 102 is paused.
    acts_planned = plan_fleet_and_attack_actions(_state(hub, col), config=_cfg(), existing_plan=[fus_step], now_ts=NOW)
    assert any(is_hub_loan_action(a) and a.target_id == 102 for a in acts_planned)
    assert not any(is_hub_convoy_action(a) for a in acts_planned)

    # (a) Outbound hub -> colony Transport already in flight -> convoy from 102 is paused.
    inflight_loan = QueueJob(
        category="fleet",
        name="Transport -> 02:380:06 (Colony-102)",
        detail="Outbound transport",
        remaining_seconds=600.0,
        origin_coords="02:380:12",
    )
    acts_inflight = plan_fleet_and_attack_actions(_state(hub, col, queues=(inflight_loan,)), config=_cfg(), now_ts=NOW)
    assert not any(is_hub_convoy_action(a) for a in acts_inflight)

    # (c) Recent hub loan landed 1800s ago (< 3600s cooldown) -> paused; 4000s ago (> 3600s) -> convoy resumes.
    rs_recent = {"hub_lender_cooldowns": {"102": NOW - 1800.0}}
    acts_cd = plan_fleet_and_attack_actions(_state(hub, col, raid_stats=rs_recent), config=_cfg(), now_ts=NOW)
    assert not any(is_hub_convoy_action(a) for a in acts_cd)

    rs_old = {"hub_lender_cooldowns": {"102": NOW - 4000.0}}
    acts_ok = plan_fleet_and_attack_actions(_state(hub, col, raid_stats=rs_old), config=_cfg(), now_ts=NOW)
    assert any(is_hub_convoy_action(a) and a.planet_id == 102 for a in acts_ok)


def test_hub_full_slots_emits_held_loan_and_large_raid_never_holds_p1_loan() -> None:
    hub = _planet(
        HUB_ID,
        "02:380:12",
        name="Hub",
        b7=12,
        b8=12,
        b9=13,
        b10=10,
        res=Resources(0, 60_000_000, 40_000_000, 12_000_000),
        ships={"s3": 40},
    )
    col = _planet(102, "02:380:06", b1=10, b2=10, b3=14, b4=10)
    fus_step = _wait_step(
        102,
        "02:380:06",
        5,
        "Fusion plant",
        28,
        cost=Resources(0, 0, 1_200_000, 0),
        missing=Resources(0, 0, 1_200_000, 0),
        reason="AI-Planner #1: build Fusion plant L28 (payback 2.2d)",
    )
    spacia = {
        "coords": "02:381:09",
        "owner": "Spacia",
        "planet_name": "Spacia",
        "is_spacia": True,
        "status_color": "purple",
        "has_spy_intel": True,
        "last_spied_ts": NOW - 5.0,
        "resources": {"pig_iron": 500_000, "metal": 500_000, "kryptonite": 500_000, "spice": 500_000},
        "fleet": {},
        "defense": {},
    }
    in_flight_11 = tuple(
        QueueJob(
            category="fleet",
            name="Attack -> 02:382:01",
            detail="Outbound",
            remaining_seconds=600.0,
            origin_coords="02:380:12",
        )
        for _ in range(11)
    )
    st_11 = _state(
        hub,
        col,
        queues=in_flight_11,
        raid_targets=(spacia,),
        raid_stats={FLEET_SLOT_LIMITS_KEY: {str(HUB_ID): 11}},
    )
    acts_11 = plan_fleet_and_attack_actions(st_11, config=_cfg(allow_raids=True), existing_plan=[fus_step], now_ts=NOW)
    loans_11 = [a for a in acts_11 if is_hub_loan_action(a)]
    assert len(loans_11) == 1
    assert loans_11[0].executable_now is False and "Fleet slots full (11/11 in flight)" in loans_11[0].reason
    assert summarize_hub_lender(st_11, _cfg(), actions=acts_11)["waiting"] == 1

    # Free 1 slot (10/11) with a ready P2 Large raid: P1 Hub loan stays executable_now=True (never held by large raid),
    # while P2 Hub convoy still yields to a P2 Large raid.
    st_10 = _state(
        hub,
        col,
        queues=in_flight_11[:10],
        raid_targets=(spacia,),
        raid_stats={FLEET_SLOT_LIMITS_KEY: {str(HUB_ID): 11}},
    )
    acts_10 = plan_fleet_and_attack_actions(st_10, config=_cfg(allow_raids=True), existing_plan=[fus_step], now_ts=NOW)
    loan_10 = next(a for a in acts_10 if is_hub_loan_action(a))
    assert loan_10.executable_now is True
    assert LARGE_RAID_HOLD_MARKER not in loan_10.reason
    assert acts_10.index(loan_10) < next(i for i, a in enumerate(acts_10) if a.kind == "ATTACK")

    large = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=HUB_ID,
        planet_coords="02:380:12",
        target_name="02:381:09",
        reason=f"Spacia raid [Large raid] {LARGE_RAID_NOTE}",
        executable_now=True,
    )
    p2_convoy = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=HUB_ID,
        planet_coords="02:380:12",
        target_name="Transport -> 02:380:12",
        reason="Hub convoy: 1.0M",
        executable_now=True,
    )
    kept = keep_slots_for_large_raids([loan_10, p2_convoy, large], {HUB_ID: 10}, {HUB_ID: 11})
    assert kept[0].executable_now is True and kept[1].executable_now is False


def test_binding_inflow_reserve_listed_s16_page_cost_and_per_resource_lock() -> None:
    # Live-like Metal-bound hub (b17=2 -> cap=28, stock 1.28M M / 17.06M K / 25.00M S) with 24h vs 48h inflows.
    inflow_stats = {
        "hub_lender_inflow": {
            "loot_by_origin_24h": {
                "101": {"pig_iron": 18_800_000, "metal": 72_000_000, "kryptonite": 79_500_000, "spice": 46_700_000}
            },
            "convoy_arrivals_24h": {
                "101": {"pig_iron": 0, "metal": 38_000_000, "kryptonite": 8_880_000, "spice": 13_280_000}
            },
            "loot_by_origin_48h": {
                "101": {"pig_iron": 26_450_000, "metal": 90_470_000, "kryptonite": 98_290_000, "spice": 62_870_000}
            },
            "convoy_arrivals_48h": {
                "101": {"pig_iron": 4_990_000, "metal": 48_760_000, "kryptonite": 10_450_000, "spice": 16_760_000}
            },
        },
        "page_cost_economics": {
            "page_price_res": 4000,
            "est_pages": {"TRANSPORT": 5.6},
        },
    }
    hub = _planet(
        HUB_ID,
        "02:380:12",
        name="Hub",
        b7=12,
        b8=12,
        b9=13,
        b17=2,
        res=Resources(6_000_000, 1_280_000, 17_060_000, 25_000_000),
        ships={"s3": 200},
    )
    col = _planet(102, "02:380:06", b1=10, b2=10, b3=16, b4=10, res=Resources(0, 800_000, 0, 300_000), ships={"s3": 20})
    st = _state(hub, col, researches={"r4": 8, "r5": 8, "r6": 8, "r15": 8}, raid_stats=inflow_stats)
    cfg = _cfg(ai_adaptive_execution=True)

    summary = summarize_hub_lender(st, cfg, now_ts=NOW)
    assert summary["reserve_mode"] == "binding"
    assert summary["reserve_starbases"] == 28
    assert summary["capacity_need"]["metal"] == 84_000_000
    assert 18.0 < float(summary["binding_n"]) < 19.5  # uses higher 24h inflow (~55M M / 12h) for n
    # binding_n = (1.28M + 55M) / 3M = 18.76; inflow_lo_K = (98.29M + 10.45M) / 4 = 27.185M -> reserve_K = 10.335M.
    assert summary["horizon_reserve"]["kryptonite"] == 10_335_000
    assert summary["lendable"]["kryptonite"] == 6_720_000  # 17.06M - 10.335M - 5k cushion freed while Metal binds!

    # Listed executable P2 BUILD_SHIP s16 order at hub must be deducted before lending.
    s16_p2 = PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=HUB_ID,
        planet_coords="02:380:12",
        target_id=16,
        target_name="Imperial starbase",
        target_level=2,
        cost=Resources(0, 3_000_000, 2_000_000, 500_000),
        reason="Starbase sink: 2 x Imperial starbase at hub",
        executable_now=True,
    )
    lend_after_sb = compute_hub_lendable_resources(
        hub,
        cfg,
        existing_plan=[s16_p2],
        horizon_reserve=compute_hub_horizon_reserve(st, hub, cfg, existing_plan=[s16_p2], now_ts=NOW)[1],
        state=st,
        now_ts=NOW,
    )
    assert lend_after_sb.kryptonite == 2_720_000  # 6.72M lendable - 2 * 2M s16

    # Page-cost floor: 5.6 * 4000 = 22,400 -> 15k loan skipped, 30k loan allowed.
    tiny_wait = _wait_step(
        102,
        "02:380:06",
        5,
        "Fusion plant",
        20,
        cost=Resources(0, 0, 15_000, 0),
        missing=Resources(0, 0, 15_000, 0),
        reason="AI-Planner #1: build Fusion plant L20 (payback 1.0d)",
    )
    ok_wait = _wait_step(
        102,
        "02:380:06",
        5,
        "Fusion plant",
        28,
        cost=Resources(0, 0, 2_000_000, 0),
        missing=Resources(0, 0, 2_000_000, 0),
        reason="AI-Planner #2: build Fusion plant L28 (payback 2.0d)",
    )
    acts_tiny = plan_fleet_and_attack_actions(st, config=cfg, existing_plan=[tiny_wait], now_ts=NOW)
    assert not any(is_hub_loan_action(a) for a in acts_tiny)
    acts_ok = plan_fleet_and_attack_actions(st, config=cfg, existing_plan=[ok_wait], now_ts=NOW)
    assert any(is_hub_loan_action(a) and a.cost.kryptonite >= 2_000_000 for a in acts_ok)

    # Per-resource 6h hold: after 1h cooldown expired, Metal still convoys while 6h-locked Kryptonite stays on colony.
    col_locked = _planet(102, "02:380:06", res=Resources(0, 800_000, 1_500_000, 300_000), ships={"s3": 20})
    st_lock = _state(
        hub,
        col_locked,
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 8},
        raid_stats={
            "hub_lender_cooldowns": {"102": NOW - 4000.0},
            "hub_lender_resource_locks": {"102": {"pig_iron": 0, "metal": 0, "kryptonite": 1_500_000, "spice": 0}},
        },
    )
    acts_conv = plan_fleet_and_attack_actions(st_lock, config=cfg, existing_plan=[], now_ts=NOW)
    convoys = [a for a in acts_conv if is_hub_convoy_action(a)]
    assert len(convoys) == 1
    assert convoys[0].cost.metal == 800_000
    assert convoys[0].cost.kryptonite == 0
