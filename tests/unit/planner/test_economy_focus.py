"""Unit tests for `economy_focus` (`starbases` | `growth` Row 5b-168h) planner policies and invariants."""

from __future__ import annotations

from dataclasses import replace

import pytest

from backend.core.config import StrategyConfig
from backend.core.economy_focus import (
    DEFAULT_ECONOMY_FOCUS,
    DEFAULT_GROWTH_PAYBACK_DAYS,
    DEFAULT_LOAN_STARVATION_HOURS,
    ECONOMY_FOCUS_GROWTH,
    ECONOMY_FOCUS_STARBASES,
    economy_focus_effective_key,
    effective_loan_starvation_hours,
    effective_payback_window_days,
    effective_starbase_sink_enabled,
    hub_lender_withholds_starbase_reserve,
    is_growth_economy_focus,
    normalize_economy_focus,
    resolve_economy_focus,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.planner.ai.problem import build_path_problem
from backend.planner.economy_focus import (
    add_resources,
    compute_growth_buildout_progress,
    compute_growth_sink_extra_reserve,
    compute_plan_step_progress,
    evaluate_colony_loan_waits,
    extract_fifo1_starved_pid,
    normalize_ai_focus_and_horizon,
    planned_hub_loan_reserved_cost,
)
from backend.planner.heuristics import plan_ai_blast_furnace_throttles
from backend.planner.heuristics.transport_station import plan_interplanet_transports
from backend.planner.starbase_program import STARBASE_SHIP_ID, plan_starbase_program_actions

NOW_TS: float = 1_795_900_000.0


def _make_hub(
    *,
    metal: int = 25_000_000,
    kryptonite: int = 45_000_000,
    spice: int = 15_000_000,
    pig_iron: int = 5_000_000,
    b9: int = 13,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=100,
        name="Hub",
        coords="02:380:01",
        planet_type="normal",
        temperature=25,
        fields_used=120,
        fields_max=340,
        resources=Resources(pig_iron=pig_iron, metal=metal, kryptonite=kryptonite, spice=spice),
        storage=Resources(
            pig_iron=500_000_000,
            metal=500_000_000,
            kryptonite=500_000_000,
            spice=500_000_000,
        ),
        energy=EnergyBalance(produced=50_000, used=20_000),
        buildings={"b1": 35, "b2": 32, "b3": 33, "b4": 32, "b8": 15, "b9": b9, "b10": 15, "b17": 6},
        ships=dict(ships if ships is not None else {"s3": 2000, "s11": 500, "s16": 97}),
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
    )


def _make_colony(
    pid: int,
    coords: str,
    *,
    pig_iron: int = 40_000_000,
    metal: int = 2_000_000,
    kryptonite: int = 2_000_000,
    spice: int = 1_000_000,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Colony-{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=90,
        fields_max=320,
        resources=Resources(pig_iron=pig_iron, metal=metal, kryptonite=kryptonite, spice=spice),
        storage=Resources(
            pig_iron=200_000_000,
            metal=200_000_000,
            kryptonite=200_000_000,
            spice=200_000_000,
        ),
        energy=EnergyBalance(produced=25_000, used=15_000),
        buildings={"b1": 28, "b2": 26, "b3": 27, "b4": 25, "b9": 6, "b10": 10},
        ships={"s3": 100},
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
    )


def _make_state(hub: PlanetState, *colonies: PlanetState, queues: list[QueueJob] | None = None) -> GameState:
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="cmdr",
        timestamp=NOW_TS,
        active_planet_id=hub.planet_id,
        planets=[hub, *colonies],
        researches={"r1": 14, "r2": 14, "r3": 12, "r4": 12, "r5": 10, "r15": 2},
        active_queues=list(queues or ()),
        speedup_factor=1.0,
    )


def _colony_wait_step(
    col: PlanetState,
    *,
    bid: int = 3,
    target_level: int = 28,
    missing: Resources,
    payback_days: float = 18.0,
) -> PlannedAction:
    cost = add_resources(col.resources, missing)
    return PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=col.planet_id,
        planet_coords=col.coords,
        target_id=bid,
        target_name="Kryptonite mine",
        target_level=target_level,
        cost=cost,
        missing=missing,
        reason=f"AI-Planner #1: build Kryptonite mine L{target_level} (payback {payback_days:.1f}d)",
        executable_now=False,
    )


def test_economy_focus_derives_policy_without_mutating_saved_fields() -> None:
    """Switching `economy_focus` derives effective payback/lender policy without overwriting saved settings."""
    cfg_default = StrategyConfig(payback_window_days=14.0, starbase_sink_enabled=True)
    assert resolve_economy_focus(cfg_default) == DEFAULT_ECONOMY_FOCUS == ECONOMY_FOCUS_STARBASES
    assert not is_growth_economy_focus(cfg_default)
    assert effective_payback_window_days(cfg_default) == pytest.approx(14.0)
    assert effective_starbase_sink_enabled(cfg_default) is True
    assert effective_loan_starvation_hours(cfg_default) == pytest.approx(DEFAULT_LOAN_STARVATION_HOURS)
    assert hub_lender_withholds_starbase_reserve(cfg_default) is True

    cfg_growth = replace(cfg_default, economy_focus=ECONOMY_FOCUS_GROWTH)
    assert is_growth_economy_focus(cfg_growth)
    assert effective_payback_window_days(cfg_growth) == pytest.approx(DEFAULT_GROWTH_PAYBACK_DAYS)
    assert cfg_growth.payback_window_days == pytest.approx(14.0)
    assert cfg_growth.starbase_sink_enabled is True
    assert hub_lender_withholds_starbase_reserve(cfg_growth) is False

    # Switching back restores exact original behavior identically.
    cfg_back = replace(cfg_growth, economy_focus=ECONOMY_FOCUS_STARBASES)
    assert effective_payback_window_days(cfg_back) == pytest.approx(14.0)
    assert hub_lender_withholds_starbase_reserve(cfg_back) is True
    assert normalize_economy_focus("  GROWTH ") == ECONOMY_FOCUS_GROWTH
    with pytest.raises(ValueError, match="Unsupported economy_focus"):
        normalize_economy_focus("invalid_mode", strict=True)


def test_economy_focus_drift_key_and_late_game_horizon_derivation() -> None:
    """Legacy plans match default `starbases` (no spurious drift); `growth` engages 30d / 52w / 0.97."""
    cfg_sb = StrategyConfig(economy_focus="starbases", economy_focus_growth_payback_days=30.0)
    cfg_sb_alt_growth_pb = StrategyConfig(economy_focus="starbases", economy_focus_growth_payback_days=45.0)
    cfg_growth = StrategyConfig(economy_focus="growth", economy_focus_growth_payback_days=30.0)
    cfg_growth_45 = StrategyConfig(economy_focus="growth", economy_focus_growth_payback_days=45.0)

    # Legacy meta lacking `economy_focus` maps identically to `starbases` (no spurious drift).
    assert economy_focus_effective_key(cfg_sb) == economy_focus_effective_key({})
    assert economy_focus_effective_key(cfg_sb) == economy_focus_effective_key(cfg_sb_alt_growth_pb)
    assert economy_focus_effective_key(cfg_growth) != economy_focus_effective_key(cfg_sb)
    assert economy_focus_effective_key(cfg_growth) != economy_focus_effective_key(cfg_growth_45)

    merged: dict[str, object] = {
        "planner_valuation": "starbase",
        "payback_window_days": 14.0,
        "reward_weeks": 26,
        "weekly_discount": 0.90,
        "account_end_utc": "",
    }
    normalize_ai_focus_and_horizon(
        merged,
        {},
        starbase_config=cfg_growth,
        explicit_weeks=False,
        explicit_discount=False,
    )
    assert merged["economy_focus"] == "growth"
    assert merged["payback_window_days"] == pytest.approx(30.0)
    assert merged["reward_weeks"] == 52
    assert merged["weekly_discount"] == pytest.approx(0.97)


def test_growth_hub_lender_does_not_withhold_starbase_reserve_and_funds_colonies_first() -> None:
    """Row 5b-168h: in `growth`, Hub lender ignores Starbase horizon/sink reserve and uses 30d payback."""
    # Exact 1-Starbase stock (3M M / 2M K / 0.5M S) sits wholly inside Hub's 12h Starbase horizon reserve.
    hub = _make_hub(metal=3_000_000, kryptonite=2_000_000, spice=1_000_000)
    col = _make_colony(201, "02:380:05")
    state = _make_state(hub, col)
    step = _colony_wait_step(col, missing=Resources(metal=1_500_000, kryptonite=1_000_000), payback_days=18.0)

    # In `starbases` mode (even with payback_window_days=30), Hub withholds its Starbase horizon reserve -> 0 loans.
    cfg_sb_30 = StrategyConfig(
        economy_focus="starbases",
        payback_window_days=30.0,
        max_planets=2,
        allow_transport=True,
        allow_multi_planet=True,
        hub_lender_enabled=True,
        starbase_program_enabled=True,
        starbase_sink_enabled=True,
        flight_page_cost_enabled=False,
    )
    sb_transports = plan_interplanet_transports(state, cfg_sb_30, existing_plan=[step], now_ts=NOW_TS)
    sb_loans = [a for a in sb_transports if a.kind == "TRANSPORT" and str(a.reason).startswith("Hub loan:")]
    assert sb_loans == []

    # In `growth` mode with saved payback_window_days=14 untouched: lender withholds 0 Starbase reserve & funds 18d step.
    cfg_growth = replace(cfg_sb_30, economy_focus="growth", payback_window_days=14.0)
    gr_transports = plan_interplanet_transports(state, cfg_growth, existing_plan=[step], now_ts=NOW_TS)
    gr_loans = [a for a in gr_transports if a.kind == "TRANSPORT" and str(a.reason).startswith("Hub loan:")]
    assert len(gr_loans) == 1
    assert gr_loans[0].priority == "P1"
    assert gr_loans[0].target_id == col.planet_id
    assert gr_loans[0].cost.metal >= 1_500_000
    assert gr_loans[0].cost.kryptonite >= 1_000_000


def test_fifo1_loan_starvation_reserve_activates_at_threshold_and_releases_on_funding() -> None:
    """FIFO-1 reserves ONLY the single oldest starved colony step >= threshold, releasing immediately when funded."""
    hub = _make_hub(metal=5_000_000, kryptonite=5_000_000, spice=5_000_000)
    col_a = _make_colony(201, "02:380:05")
    col_b = _make_colony(202, "02:380:06")
    col_pig = _make_colony(203, "02:380:07", pig_iron=0)
    state = _make_state(hub, col_a, col_b, col_pig)

    step_a = _colony_wait_step(col_a, missing=Resources(metal=12_000_000, kryptonite=8_000_000), payback_days=20.0)
    step_b = _colony_wait_step(col_b, missing=Resources(metal=9_000_000, kryptonite=6_000_000), payback_days=22.0)
    # Colony missing Pig iron is NOT Hub-loan-short.
    step_pig = _colony_wait_step(
        col_pig,
        missing=Resources(pig_iron=5_000_000, metal=8_000_000, kryptonite=4_000_000),
        payback_days=15.0,
    )
    cfg = StrategyConfig(economy_focus="growth", economy_focus_loan_starvation_hours=168.0)

    # At t=0: A and B start waiting; col_pig excluded because Pig iron not ready.
    snap0 = evaluate_colony_loan_waits(state, [step_a, step_b, step_pig], cfg, prev_waits={}, now_ts=NOW_TS)
    assert set(snap0.active_waits.keys()) == {"201", "202"}
    assert snap0.short_gt24h_count == 0
    assert snap0.starved_planet_id is None
    assert snap0.starvation_reserve.is_zero()

    # Advance A to 48h and B to 30h: both >24h for reporting, still <168h so no starvation reserve yet.
    prev_48h = {
        "201": {**snap0.active_waits["201"], "first_short_ts": NOW_TS - 48.0 * 3600.0},
        "202": {**snap0.active_waits["202"], "first_short_ts": NOW_TS - 30.0 * 3600.0},
    }
    snap48 = evaluate_colony_loan_waits(state, [step_a, step_b, step_pig], cfg, prev_waits=prev_48h, now_ts=NOW_TS)
    assert snap48.short_gt24h_count == 2
    assert snap48.oldest_short_hours == pytest.approx(48.0)
    assert snap48.starved_planet_id is None
    assert snap48.starvation_reserve.is_zero()

    # Advance A to 168h and B to 170h? Make A oldest (172h), B second (169h): FIFO-1 reserves ONLY A!
    prev_172h = {
        "201": {**snap0.active_waits["201"], "first_short_ts": NOW_TS - 172.0 * 3600.0},
        "202": {**snap0.active_waits["202"], "first_short_ts": NOW_TS - 169.0 * 3600.0},
    }
    assert extract_fifo1_starved_pid(prev_172h, cfg, NOW_TS) == 201
    snap172 = evaluate_colony_loan_waits(state, [step_a, step_b], cfg, prev_waits=prev_172h, now_ts=NOW_TS)
    assert snap172.starved_planet_id == 201
    assert snap172.starvation_reserve.metal == 12_360_000  # ceil(12M * 1.03)
    assert snap172.starvation_reserve.kryptonite == 8_240_000  # ceil(8M * 1.03)

    # Setting starvation bound to 0 disables FIFO-1 reserve cleanly.
    cfg_off = replace(cfg, economy_focus_loan_starvation_hours=0.0)
    snap_off = evaluate_colony_loan_waits(state, [step_a, step_b], cfg_off, prev_waits=prev_172h, now_ts=NOW_TS)
    assert snap_off.starved_planet_id is None
    assert snap_off.starvation_reserve.is_zero()

    # When A receives a planned P1 Hub loan, A is released immediately and FIFO-1 advances to B (169h >= 168h).
    loan_to_a = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=hub.planet_id,
        planet_coords=hub.coords,
        target_id=col_a.planet_id,
        target_name=f"Transport -> {col_a.coords} ({col_a.name})",
        cost=Resources(metal=12_360_000, kryptonite=8_240_000),
        reason="Hub loan: 12.36M Metal, 8.24M Kryptonite to [02:380:05] for Kryptonite mine 28",
        executable_now=True,
    )
    snap_funded_a = evaluate_colony_loan_waits(
        state, [step_a, step_b, loan_to_a], cfg, prev_waits=prev_172h, now_ts=NOW_TS
    )
    assert "201" not in snap_funded_a.active_waits
    assert snap_funded_a.starved_planet_id == 202

    # When B is also funded (in-flight transport from Hub -> B), all reserves release to zero.
    in_flight_b = QueueJob(
        category="fleet",
        name=f"Transport {hub.coords} -> {col_b.coords}",
        detail="Transport outbound",
        origin_coords=hub.coords,
        remaining_seconds=600.0,
    )
    state_inflight = _make_state(hub, col_a, col_b, queues=[in_flight_b])
    snap_clear = evaluate_colony_loan_waits(
        state_inflight, [step_a, step_b, loan_to_a], cfg, prev_waits=prev_172h, now_ts=NOW_TS
    )
    assert snap_clear.active_waits == {}
    assert snap_clear.starved_planet_id is None
    assert snap_clear.starvation_reserve.is_zero()


def test_starbase_sink_never_consumes_reserved_loan_starvation_or_hub_step_stock() -> None:
    """Invariant: no `s16` order ever spends stock reserved for Hub builds, P1 Hub loans, or FIFO-1 starved steps."""
    cfg = StrategyConfig(
        economy_focus="growth",
        economy_focus_loan_starvation_hours=168.0,
        max_planets=2,
        starbase_program_enabled=True,
        starbase_sink_enabled=True,
        allow_shipyard=True,
    )
    col = _make_colony(201, "02:380:05")
    step_col = _colony_wait_step(col, missing=Resources(metal=3_000_000, kryptonite=2_500_000), payback_days=20.0)

    # Case 1: Hub has 5M M / 4M K / 2M S (1 SB = 3M/2M/0.5M) + planned P1 Hub loan (3M/2.5M) -> 0 SB ordered!
    hub_tight = _make_hub(metal=5_000_000, kryptonite=4_000_000, spice=2_000_000)
    state_tight = _make_state(hub_tight, col)
    loan = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=hub_tight.planet_id,
        planet_coords=hub_tight.coords,
        target_id=col.planet_id,
        target_name=f"Transport -> {col.coords} ({col.name})",
        cost=Resources(metal=3_000_000, kryptonite=2_500_000),
        reason="Hub loan: 3.00M Metal, 2.50M Kryptonite to [02:380:05] for Kryptonite mine 28",
        executable_now=True,
    )
    assert planned_hub_loan_reserved_cost(hub_tight.planet_id, [loan]).metal == 3_000_000
    extra1, _ = compute_growth_sink_extra_reserve(state_tight, [step_col, loan], cfg, now_ts=NOW_TS)
    sink1 = plan_starbase_program_actions(
        state_tight,
        cfg,
        existing_plan=[step_col, loan],
        reserved_cost=extra1,
        include_factory=False,
        include_squadron=False,
        include_sink=True,
        now_ts=NOW_TS,
    )
    assert [a for a in sink1 if a.kind == "BUILD_SHIP" and a.target_id == STARBASE_SHIP_ID] == []

    # Case 2: Hub has 7M M / 5M K / 2M S + same 3M/2.5M loan -> leftover 4M/2.5M/2M pays exactly 1 SB (NEVER 2)!
    hub_leftover = _make_hub(metal=7_000_000, kryptonite=5_000_000, spice=2_000_000)
    state_leftover = _make_state(hub_leftover, col)
    extra2, _ = compute_growth_sink_extra_reserve(state_leftover, [step_col, loan], cfg, now_ts=NOW_TS)
    sink2 = plan_starbase_program_actions(
        state_leftover,
        cfg,
        existing_plan=[step_col, loan],
        reserved_cost=extra2,
        include_factory=False,
        include_squadron=False,
        include_sink=True,
        now_ts=NOW_TS,
    )
    s16_orders = [a for a in sink2 if a.kind == "BUILD_SHIP" and a.target_id == STARBASE_SHIP_ID]
    assert len(s16_orders) == 1
    assert s16_orders[0].target_level == 1
    assert hub_leftover.resources.metal - (s16_orders[0].cost.metal * 1) >= loan.cost.metal
    assert hub_leftover.resources.kryptonite - (s16_orders[0].cost.kryptonite * 1) >= loan.cost.kryptonite

    # Case 3: FIFO-1 starved colony step (>=168h) blocks Hub sink from spending its reserved shortfall.
    prev_starved = {"201": {"step_key": "b3:28", "first_short_ts": NOW_TS - 170.0 * 3600.0}}
    extra3, snap3 = compute_growth_sink_extra_reserve(
        state_tight, [step_col], cfg, prev_waits=prev_starved, now_ts=NOW_TS
    )
    assert snap3 is not None and snap3.starved_planet_id == 201
    sink3 = plan_starbase_program_actions(
        state_tight,
        cfg,
        existing_plan=[step_col],
        reserved_cost=extra3,
        include_factory=False,
        include_squadron=False,
        include_sink=True,
        now_ts=NOW_TS,
    )
    assert [a for a in sink3 if a.kind == "BUILD_SHIP" and a.target_id == STARBASE_SHIP_ID] == []

    # Case 4: Hub's own executable P1 build reserves its cost ahead of sink orders.
    hub_build = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=hub_tight.planet_id,
        planet_coords=hub_tight.coords,
        target_id=1,
        target_name="Pig iron mine",
        target_level=36,
        cost=Resources(metal=3_000_000, kryptonite=2_500_000),
        missing=Resources(),
        reason="AI-Planner #2: build Pig iron mine L36",
        executable_now=True,
    )
    sink4 = plan_starbase_program_actions(
        state_tight,
        cfg,
        existing_plan=[hub_build],
        include_factory=False,
        include_squadron=False,
        include_sink=True,
        now_ts=NOW_TS,
    )
    assert [a for a in sink4 if a.kind == "BUILD_SHIP" and a.target_id == STARBASE_SHIP_ID] == []


def test_blast_furnace_rules_are_unaffected_by_economy_focus() -> None:
    """Blast furnace throttle decisions are identical between `starbases` and `growth` modes."""
    hub = _make_hub(pig_iron=1_000_000, metal=20_000_000)
    col = _make_colony(201, "02:380:05", pig_iron=500_000, metal=1_000_000)
    state = _make_state(hub, col)
    ai_acts = [
        _colony_wait_step(col, missing=Resources(pig_iron=2_000_000, metal=0, kryptonite=0), payback_days=10.0),
    ]
    cfg_sb = StrategyConfig(economy_focus="starbases")
    cfg_gr = StrategyConfig(economy_focus="growth")
    th_sb = plan_ai_blast_furnace_throttles(state, ai_acts, [], cfg_sb)
    th_gr = plan_ai_blast_furnace_throttles(state, ai_acts, [], cfg_gr)
    assert [(a.planet_id, a.target_id, a.target_level, a.reason) for a in th_sb] == [
        (a.planet_id, a.target_id, a.target_level, a.reason) for a in th_gr
    ]


def test_compute_plan_step_progress_counts_completed_build_and_research_steps() -> None:
    """`compute_plan_step_progress` counts completed `BUILD` and `RESEARCH` steps accurately."""
    hub = _make_hub()
    col = _make_colony(201, "02:380:05")
    state = _make_state(hub, col)
    plan_result: dict[str, object] = {
        "steps": [
            {"kind": "BUILD", "planet_id": 201, "planet_coords": "02:380:05", "entity_key": "b3", "target_level": 27},
            {"kind": "BUILD", "planet_id": 201, "planet_coords": "02:380:05", "entity_key": "b3", "target_level": 28},
            {"kind": "RESEARCH", "entity_key": "r1", "target_level": 14},
            {"kind": "COLONIZE_PREVIEW", "entity_key": "b1", "target_level": 1},
        ]
    }
    assert compute_plan_step_progress(state, plan_result) == (2, 3)


def test_growth_mode_caps_field_using_buildings_to_co_targets_while_keeping_research_uncapped() -> None:
    """In `growth` mode, no field-using building exceeds CO targets; research (`r1`/`r2`) stays uncapped."""
    hub = PlanetState(
        planet_id=100,
        name="Hub",
        coords="02:380:01",
        planet_type="normal",
        temperature=25,
        fields_used=120,
        fields_max=340,
        resources=Resources(pig_iron=5_000_000, metal=5_000_000, kryptonite=5_000_000, spice=2_000_000),
        storage=Resources(
            pig_iron=500_000_000,
            metal=500_000_000,
            kryptonite=500_000_000,
            spice=500_000_000,
        ),
        energy=EnergyBalance(produced=50_000, used=10_000),
        buildings={
            "b1": 10,
            "b2": 10,
            "b3": 10,
            "b4": 10,
            "b5": 12,
            "b7": 12,
            "b8": 12,
            "b9": 5,
            "b10": 4,
            "b11": 12,
            "b12": 12,
            "b13": 12,
            "b14": 12,
        },
        ships={"s3": 200},
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
    )
    state = _make_state(hub)
    state = replace(state, researches={"r1": 4, "r2": 10, "r3": 4, "r4": 4, "r5": 4, "r15": 1})
    co_targets: dict[str, int] = {
        "b1": 12,
        "b2": 11,
        "b3": 12,
        "b4": 10,
        "b5": 13,
        "b7": 12,
        "b8": 12,
        "b9": 5,
        "b10": 4,
        "b11": 12,
        "b12": 12,
        "b13": 12,
        "b14": 12,
    }
    target_config: dict[str, object] = {
        "schema_version": 1,
        "generated_at": "2026-11-29T00:00:00Z",
        "planned_research_levels": {"r1": 5, "r2": 10},
        "planets": [
            {
                "planet_id": 100,
                "coords": "02:380:01",
                "name": "Hub",
                "fields_max": 340,
                "temperature_c": 25,
                "is_central_planet": True,
                "pays_for_research": True,
                "buildings": [{"key": k, "target_level": v} for k, v in co_targets.items()],
            }
        ],
    }
    cfg_sb = StrategyConfig(economy_focus="starbases", max_planets=1)
    prob_sb = build_path_problem(
        state,
        target_config,
        expand_economy_beyond_targets=True,
        cap_buildings_to_co_targets=False,
        starbase_config=cfg_sb,
        accelerator_payback_enabled=True,
    )
    sb_build_extras = [
        (str(s["key"]), int(s["level_to"]))
        for s in prob_sb["steps"]
        if s.get("kind") == "build" and int(s.get("level_to") or 0) > co_targets.get(str(s.get("key")), 0)
    ]
    assert sb_build_extras, "Starbases mode must keep expanding payback candidates beyond CO targets"

    cfg_gr = StrategyConfig(economy_focus="growth", max_planets=1)
    prob_gr = build_path_problem(
        state,
        target_config,
        expand_economy_beyond_targets=True,
        cap_buildings_to_co_targets=True,
        starbase_config=cfg_gr,
        accelerator_payback_enabled=True,
    )
    gr_build_extras = [
        (str(s["key"]), int(s["level_to"]))
        for s in prob_gr["steps"]
        if s.get("kind") == "build" and int(s.get("level_to") or 0) > co_targets.get(str(s.get("key")), 0)
    ]
    assert gr_build_extras == [], f"Growth mode must not propose buildings above CO targets: {gr_build_extras}"
    gr_res_r1 = [int(s["level_to"]) for s in prob_gr["steps"] if s.get("kind") == "research" and s.get("key") == "r1"]
    assert max(gr_res_r1) > 5, f"Research r1 is not field-bound and should stay expanded, got {gr_res_r1}"


def test_growth_buildout_progress_is_monotonic_across_replans_and_reports_planet_co_goals() -> None:
    """`compute_growth_buildout_progress` stays monotonic across replans and flags per-planet CO goals reached."""
    hub = _make_hub()
    col = _make_colony(201, "02:380:05")
    state0 = _make_state(hub, col)
    co_goals: dict[str, object] = {
        "run_id": 32,
        "by_planet_id": {
            "100": {"planet_id": 100, "coords": "02:380:01", "goals": {"b1": 35, "b3": 33}},
            "201": {"planet_id": 201, "coords": "02:380:05", "goals": {"b3": 29}},
        },
    }
    cfg = StrategyConfig(economy_focus="growth", economy_focus_growth_payback_days=30.0)
    plan1: dict[str, object] = {
        "meta_parameters": {"economy_focus": "growth", "economy_focus_growth_payback_days": 30.0},
        "steps": [
            {"kind": "BUILD", "planet_id": 201, "planet_coords": "02:380:05", "entity_key": "b3", "target_level": 28},
            {"kind": "BUILD", "planet_id": 201, "planet_coords": "02:380:05", "entity_key": "b3", "target_level": 29},
        ],
    }
    prog0, sess0 = compute_growth_buildout_progress(state0, plan1, co_goals=co_goals, cfg=cfg)
    assert prog0["growth_steps_done"] == 0
    assert prog0["growth_steps_total"] == 2
    assert prog0["buildout_complete"] is False
    assert prog0["optimizer_goals_reached_count"] == 1
    assert prog0["optimizer_goals_total_planets"] == 2
    by_pid0 = {int(p["planet_id"]): p for p in prog0["planets"]}
    assert by_pid0[100]["optimizer_goals_reached"] is True
    assert by_pid0[201]["optimizer_goals_reached"] is False
    assert by_pid0[201]["optimizer_levels_remaining"] == 2

    # Colony completes b3->28 AND AI-Planner replans so plan2 only contains b3->29: progress must stay 1/2 (not 0/1)!
    col_28 = replace(col, buildings={**col.buildings, "b3": 28})
    state1 = _make_state(hub, col_28)
    plan2: dict[str, object] = {
        "meta_parameters": {"economy_focus": "growth", "economy_focus_growth_payback_days": 30.0},
        "steps": [
            {"kind": "BUILD", "planet_id": 201, "planet_coords": "02:380:05", "entity_key": "b3", "target_level": 29},
        ],
    }
    prog1, sess1 = compute_growth_buildout_progress(state1, plan2, co_goals=co_goals, cfg=cfg, session_state=sess0)
    assert prog1["growth_steps_done"] == 1
    assert prog1["growth_steps_total"] == 2
    assert prog1["growth_progress_pct"] == pytest.approx(50.0)

    # Colony completes b3->29 -> 2/2 complete, both planets at optimizer goals!
    col_29 = replace(col, buildings={**col.buildings, "b3": 29})
    state2 = _make_state(hub, col_29)
    plan_empty: dict[str, object] = {
        "meta_parameters": {"economy_focus": "growth", "economy_focus_growth_payback_days": 30.0},
        "steps": [],
    }
    prog2, _ = compute_growth_buildout_progress(state2, plan_empty, co_goals=co_goals, cfg=cfg, session_state=sess1)
    assert prog2["growth_steps_done"] == 2
    assert prog2["growth_steps_total"] == 2
    assert prog2["buildout_complete"] is True
    assert prog2["optimizer_goals_reached_count"] == 2
    assert all(bool(p["optimizer_goals_reached"]) for p in prog2["planets"])
