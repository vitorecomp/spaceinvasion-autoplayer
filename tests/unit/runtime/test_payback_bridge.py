"""Bridge, live reconciliation, furnace hub smelting, and plan_eval tests for Starbase payback."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

from backend.core import catalog as game_data
from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    GameState,
    PlanetState,
    ResearchOffer,
    Resources,
    UnitOffer,
)
from backend.planner import ai as ap
from backend.planner.heuristics import plan_ai_blast_furnace_throttles, planet_next_build_reserve
from backend.planner.plan_eval import build_plan_eval_sample
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._plan_hybrid import plan_hybrid_ai_actions
from backend.runtime.bridge._planner_jobs_ai_runner import resolve_ai_job_params
from backend.runtime.bridge._planner_jobs_telemetry import detect_drift_reason


def _planet(
    pid: int,
    coords: str,
    name: str,
    *,
    temperature: int = 100,
    buildings: dict[str, int] | None = None,
    resources: Resources | None = None,
    storage: Resources | None = None,
    economy_rates: dict[str, int] | None = None,
    building_offers: tuple[BuildingOffer, ...] = (),
    ship_offers: tuple[UnitOffer, ...] = (),
) -> PlanetState:
    bmap = dict(
        buildings
        or {
            "b1": 22,
            "b2": 18,
            "b3": 20,
            "b4": 18,
            "b5": 22,
            "b7": 8,
            "b8": 8 if pid == 1 else 0,
            "b9": 1,
            "b11": 14,
            "b12": 14,
            "b13": 14,
            "b14": 14,
        }
    )
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=temperature,
        fields_used=sum(bmap.values()),
        fields_max=300,
        resources=resources or Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        storage=storage or Resources(20_000_000, 20_000_000, 20_000_000, 20_000_000),
        energy=EnergyBalance(produced=6000, used=4000),
        buildings=bmap,
        economy_rates=dict(
            economy_rates or {"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100, "resource5": 100}
        ),
        building_offers=building_offers,
        ship_offers=ship_offers,
    )


def _state(
    planets: tuple[PlanetState, ...],
    *,
    researches: dict[str, int] | None = None,
    research_offers: tuple[ResearchOffer, ...] = (),
    timestamp: float = 1_700_000_000.0,
) -> GameState:
    return GameState(
        universe_id=1,
        user_id=100,
        nickname="Tester",
        timestamp=timestamp,
        planets=planets,
        active_planet_id=planets[0].planet_id,
        researches=dict(researches or {"r1": 10, "r2": 10, "r4": 8}),
        research_offers=research_offers,
        speedup_factor=20.0,
    )


def _bridge(tmp_path: Path, cfg: StrategyConfig) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    db_path = tmp_path / "state" / "backend.db"
    save_strategy_config(cfg, cfg_path)
    return GameApiBridge(
        client_factory=lambda _p: MagicMock(),
        config_path=cfg_path,
        db_path=db_path,
        log_dir=None,
    )


def test_reconcile_emits_payback_suffix_and_programs_when_steps_empty() -> None:
    b2_c = game_data.building_cost(2, 19)
    b2_offer = BuildingOffer(
        building_id=2,
        name="Blast furnace",
        current_level=18,
        target_level=19,
        cost=Resources(b2_c["pig_iron"], b2_c["metal"], b2_c["kryptonite"], b2_c["spice"]),
        can_build=True,
        status_text="Build level 19",
        build_href="indexInternal.es?action=internalBuildItem&buildingID=2",
    )
    b9_c = game_data.building_cost(9, 2)
    b9_offer = BuildingOffer(
        building_id=9,
        name="Weapons factory",
        current_level=1,
        target_level=2,
        cost=Resources(b9_c["pig_iron"], b9_c["metal"], b9_c["kryptonite"], b9_c["spice"]),
        can_build=True,
        status_text="Build level 2",
        build_href="indexInternal.es?action=internalBuildItem&buildingID=9",
    )
    s9_offer = UnitOffer(
        unit_type="ship",
        unit_id=9,
        name="Solar cells",
        owned=0,
        cost=Resources(0, 2000, 200, 400),
        can_build=True,
        input_name="ship[9]",
        status_text="Buildable",
    )
    p1 = _planet(1, "01:010:01", "Hub", building_offers=(b2_offer, b9_offer), ship_offers=(s9_offer,))
    p2 = _planet(2, "01:010:02", "IdleCol", building_offers=(b2_offer,))
    r1_c = game_data.RESEARCH_BY_ID["r1"]["levels"][11]["cost"]
    r1_offer = ResearchOffer(
        research_id=1,
        research_key="r1",
        name="Mining technology",
        current_level=10,
        target_level=11,
        cost=Resources(r1_c["pig_iron"], r1_c["metal"], r1_c["kryptonite"], r1_c["spice"]),
        can_research=True,
        status_text="Research level 11",
        research_href="indexInternal.es?action=internalBuildItem&researchID=1",
    )
    st = _state(
        (p1, p2),
        researches={"r1": 10, "r2": 10, "r4": 8, "r6": 10, "r13": 10, "r15": 2, "r14": 6},
        research_offers=(r1_offer,),
    )
    cfg = StrategyConfig(
        planner_mode="ai_planner",
        max_planets=2,
        planet_limit_from_universe=False,
        allow_multi_planet=True,
        solar_cells_mode="all",
    )
    plan_with_pb = {
        "steps": [
            {"seq": 1, "kind": "BUILD", "planet_id": 1, "entity_key": "b2", "target_level": 19, "payback_days": 1.2},
            {"seq": 2, "kind": "RESEARCH", "entity_key": "r1", "target_level": 11, "payback_days": 4.5},
            {
                "seq": 3,
                "kind": "SHIPS",
                "planet_id": 1,
                "entity_key": "s9",
                "target_level": 10,
                "quantity": 10,
                "payback_days": 3.8,
            },
        ]
    }
    actions, _ = ap.reconcile_live_ai_actions(st, plan_with_pb, cfg)
    reasons_by_key = {(a.kind, a.target_id): a.reason for a in actions}
    assert "(payback 1.2d)" in reasons_by_key[("BUILD", 2)]
    assert "(payback 4.5d)" in reasons_by_key[("RESEARCH", 1)]
    assert "(payback 3.8d)" in reasons_by_key[("BUILD_SHIP", 9)]

    # Empty steps still run starbase_program & research_program, while idle colony holds zero reserve
    r6_c = game_data.RESEARCH_BY_ID["r6"]["levels"][9]["cost"]
    r6_offer = ResearchOffer(
        research_id=6,
        research_key="r6",
        name="Warp engine",
        current_level=8,
        target_level=9,
        cost=Resources(r6_c["pig_iron"], r6_c["metal"], r6_c["kryptonite"], r6_c["spice"]),
        can_research=True,
        status_text="Research level 9",
        research_href="indexInternal.es?action=internalBuildItem&researchID=6",
    )
    st_prog = replace(
        st,
        researches={"r1": 10, "r2": 10, "r3": 8, "r4": 8, "r6": 8, "r13": 10, "r15": 2, "r14": 2},
        research_offers=(r6_offer,),
    )
    prog_actions, _ = ap.reconcile_live_ai_actions(st_prog, {"steps": []}, cfg)
    assert any(a.kind == "RESEARCH" and a.target_id == 6 for a in prog_actions)
    assert any(a.kind == "BUILD" and a.target_id == 9 for a in prog_actions)
    assert planet_next_build_reserve(p2, prog_actions, None).is_zero()


def test_idle_complete_colony_smelts_for_hub_up_to_100pct_and_off_in_merchant(tmp_path: Path) -> None:
    def _colony_at(metal_pct: int, b2_rate: int) -> GameState:
        col = _planet(
            2,
            "01:010:02",
            "IdleCol",
            resources=Resources(5_000_000, int(10_000_000 * metal_pct / 100), 1_000_000, 500_000),
            storage=Resources(20_000_000, 10_000_000, 20_000_000, 20_000_000),
            economy_rates={
                "resource1": 100,
                "resource2": b2_rate,
                "resource3": 100,
                "resource4": 100,
                "resource5": 100,
            },
        )
        return _state((_planet(1, "01:010:01", "Hub"), col))

    for adaptive in (True, False):
        cfg = StrategyConfig(planner_mode="ai_planner", ai_adaptive_execution=adaptive)
        # 88% metal with b2 OFF -> turns ON with "smelting for the hub"
        acts_on = [
            a
            for a in plan_ai_blast_furnace_throttles(_colony_at(88, 0), (), (), cfg, idle_complete_pids={2})
            if a.planet_id == 2
        ]
        assert len(acts_on) == 1 and acts_on[0].target_level == 100
        assert "smelting for the hub" in acts_on[0].reason.lower()

        # >=100% metal with b2 ON -> pauses at 0%
        paused_pids: set[int] = set()
        acts_off = [
            a
            for a in plan_ai_blast_furnace_throttles(
                _colony_at(100, 100), (), (), cfg, metal_overflow_paused=paused_pids, idle_complete_pids={2}
            )
            if a.planet_id == 2
        ]
        assert len(acts_off) == 1 and acts_off[0].target_level == 0

        # Hitting <95% (94%) while paused -> resumes to 100% with "smelting for the hub"
        acts_res = [
            a
            for a in plan_ai_blast_furnace_throttles(
                _colony_at(94, 0),
                (),
                (),
                cfg,
                metal_overflow_paused={2},
                cleared_overflow_pids=set(),
                idle_complete_pids={2},
            )
            if a.planet_id == 2
        ]
        assert len(acts_res) == 1 and acts_res[0].target_level == 100
        assert "smelting for the hub" in acts_res[0].reason.lower()

    # Merchant mode suppresses idle_complete hub smelting (uses standard 85% overflow stop instead)
    cfg_merch = StrategyConfig(planner_mode="ai_planner", planner_valuation="merchant")
    bridge = _bridge(tmp_path, cfg_merch)
    try:
        st_m = _colony_at(88, 0)
        plan_empty = {
            "schema_version": 1,
            "summary": {
                "status": "reached",
                "valuation": "merchant",
                "prices": {"pig_iron": 0.25, "metal": 0.5, "kryptonite": 0.75, "spice": 1.0},
            },
            "steps": [],
            "meta_parameters": {"planner_valuation": "merchant"},
        }
        # Starbase mode turns idle_complete colony b2 ON at 88% ("smelting for the hub")
        acts_sb = plan_hybrid_ai_actions(
            bridge.ctx,
            bridge.ledgers,
            st_m,
            {
                "schema_version": 1,
                "summary": {"status": "reached", "valuation": "starbase"},
                "steps": [],
                "meta_parameters": {"planner_valuation": "starbase"},
            },
            StrategyConfig(planner_mode="ai_planner", planner_valuation="starbase"),
        )
        assert any("smelting for the hub" in a.reason.lower() for a in acts_sb)

        # Merchant mode suppresses idle_complete hub smelting (88% stays throttled/ignored)
        acts_m = plan_hybrid_ai_actions(bridge.ctx, bridge.ledgers, st_m, plan_empty, cfg_merch)
        assert all("smelting for the hub" not in a.reason.lower() for a in acts_m)
    finally:
        bridge.close()


def test_bridge_persists_prices_detects_payback_drift_and_feeds_plan_eval(tmp_path: Path) -> None:
    cfg = StrategyConfig(planner_mode="ai_planner", planner_valuation="starbase", payback_window_days=14.0)
    bridge = _bridge(tmp_path, cfg)
    try:
        p1 = _planet(1, "01:010:01", "Hub")
        st = _state((p1,))
        prev_prices = {"pig_iron": 0.05, "metal": 1.0, "kryptonite": 0.2, "spice": 0.4}
        active_co = {"id": 1, "result": {"schema_version": 1, "planets": [], "planned_research_levels": {}}}
        active_ai = {
            "id": 2,
            "result": {
                "schema_version": 1,
                "meta_parameters": {"planner_valuation": "starbase", "payback_window_days": 14.0},
                "summary": {
                    "status": "reached",
                    "valuation": "starbase",
                    "prices": prev_prices,
                    "potential_starbases_per_day": 1.75,
                    "payback": {"accepted_count": 3, "rejected_count": 1},
                    "colonies_founded": 1,
                },
                "attack_telemetry": {"income_basis": "realized", "median_loot": {"spice_eq": 0.0}},
                "steps": [],
            },
        }
        _, _, run_params, persisted = resolve_ai_job_params(
            active_co,
            active_ai,
            params={},
            auto_run_config_if_missing=False,
            override_config_run_id=None,
            override_config_result=None,
            cfg=cfg,
        )
        assert run_params["planner_valuation"] == "starbase"
        assert float(run_params["payback_window_days"]) == 14.0
        assert run_params["prev_starbase_prices"] == prev_prices
        assert "prev_starbase_prices" not in persisted

        # Changing payback_window_days in cfg triggers "payback_config_changed" drift
        cfg_changed = StrategyConfig(planner_mode="ai_planner", planner_valuation="starbase", payback_window_days=7.0)
        reason = detect_drift_reason(
            bridge.ctx,
            bridge.ledgers,
            st,
            active_ai,
            active_ai["result"],
            1_700_000_000.0,
            1_700_000_100.0,
            cfg=cfg_changed,
        )
        assert reason == "payback_config_changed"

        # plan_eval sample receives prices, potential_starbases_per_day, and payback summary
        sample = build_plan_eval_sample(st, (), config=cfg, now_ts=1_700_000_100.0, plan_result=active_ai["result"])
        emp = sample["empire"]
        assert emp["prices"] == prev_prices
        assert emp["potential_starbases_per_day"] == 1.75
        assert emp["payback"] == {"accepted_count": 3, "rejected_count": 1}

        # Pre-landing / legacy plans missing payback keys trigger immediate replan against default StrategyConfig
        for legacy_meta in (None, {}, {"scarcity_focus": 1.0}):
            legacy_res = {"schema_version": 1, "summary": {"colonies_founded": 1}}
            if legacy_meta is not None:
                legacy_res["meta_parameters"] = legacy_meta
            assert (
                detect_drift_reason(
                    bridge.ctx,
                    bridge.ledgers,
                    st,
                    {"id": 61, "result": legacy_res},
                    legacy_res,
                    1_700_000_000.0,
                    1_700_000_100.0,
                    cfg=cfg,
                )
                == "payback_config_changed"
            )
    finally:
        bridge.close()


def test_effective_keys_treat_missing_meta_as_legacy_and_solar_off() -> None:
    from backend.core.catalog.solar_power import solar_settings_effective_key
    from backend.planner.ai import travel_law_settings_effective_key
    from backend.planner.ai._payback import payback_settings_effective_key

    # Legacy / empty mappings lacking keys default to legacy travel (False), Merchant 0d, Solar off.
    assert travel_law_settings_effective_key(None) is False
    assert travel_law_settings_effective_key({}) is False
    assert travel_law_settings_effective_key({"scarcity_focus": 1.0}) is False
    assert travel_law_settings_effective_key(StrategyConfig()) is True
    assert travel_law_settings_effective_key(StrategyConfig(ai_use_measured_travel_law=False)) is False
    assert travel_law_settings_effective_key({"ai_use_measured_travel_law": True}) is True

    # Legacy / empty mappings lacking keys default to Merchant 0d (never current Starbase 14d defaults)
    assert payback_settings_effective_key(None) == ("merchant", 0.0)
    assert payback_settings_effective_key({}) == ("merchant", 0.0)
    assert payback_settings_effective_key({"scarcity_focus": 1.0}) == ("merchant", 0.0)

    # Config objects & mappings carrying keys preserve configured values
    assert payback_settings_effective_key(StrategyConfig()) == ("starbase", 14.0)
    assert payback_settings_effective_key(StrategyConfig(planner_valuation="merchant", payback_window_days=7.0)) == (
        "merchant",
        7.0,
    )
    assert payback_settings_effective_key({"planner_valuation": "starbase", "payback_window_days": 10.0}) == (
        "starbase",
        10.0,
    )
    assert payback_settings_effective_key({"planner_valuation": "merchant"}) == ("merchant", 0.0)

    # Same contract for solar_settings_effective_key: missing keys = "off"
    assert solar_settings_effective_key(None) == ("off", 0, 0.5, 1000)
    assert solar_settings_effective_key({}) == ("off", 0, 0.5, 1000)
    assert solar_settings_effective_key({"other_key": 123}) == ("off", 0, 0.5, 1000)
    solar_cfg = StrategyConfig(
        solar_cells_mode="trial",
        solar_cells_trial_planet_id=5,
        solar_vs_fusion_cost_ratio=0.7,
        solar_cells_max_per_planet=400,
    )
    assert solar_settings_effective_key(solar_cfg) == ("trial", 5, 0.7, 400)
    assert solar_settings_effective_key(
        {
            "solar_cells_mode": "trial",
            "solar_cells_trial_planet_id": 5,
            "solar_vs_fusion_cost_ratio": 0.7,
            "solar_cells_max_per_planet": 400,
        }
    ) == ("trial", 5, 0.7, 400)
