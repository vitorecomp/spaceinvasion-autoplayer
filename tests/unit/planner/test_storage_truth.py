"""Unit and integration tests for `storage-truth` (payback-gated warehouses, landing stock, 100% cap loss)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import cast

import pytest

from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
)
from backend.core.starbase_hub_truth import HUB_TRUTH_META_KEY
from backend.planner.ai import reconcile_live_ai_actions
from backend.planner.heuristics import plan_actions, plan_interplanet_transports
from backend.planner.plan_eval import STORAGE_FULL_LOST_SHARE, build_plan_eval_sample
from backend.planner.provenance import PLAN_TAG_STORAGE_TRUTH, classify_plan_reason
from backend.planner.storage_truth import (
    STORAGE_TRUTH_REASON_PREFIX,
    compute_landing_cargo_by_planet,
    compute_structural_storage_weights,
    evaluate_planet_storage_truth,
    plan_storage_truth_actions,
)
from backend.runtime.bridge import GameApiBridge

BASE_TS = 1_795_800_000.0  # 2026-11-27 07:20 UTC


def _starbase_cfg(*, planner_mode: str = "ai_planner", allow_transport: bool = True) -> StrategyConfig:
    return StrategyConfig(
        planner_mode=planner_mode,
        planner_valuation="starbase",
        starbase_program_enabled=True,
        starbase_value_enabled=True,
        allow_multi_planet=True,
        allow_transport=allow_transport,
        payback_window_days=14.0,
        storage_warn_ratio=0.85,
        max_planets=2,
    )


def _live_shaped_hub(
    *,
    spice_pad: int = 4_140_000,
    spice_cap: int = 25_600_000,
    metal_pad: int = 18_000_000,
    kryptonite_pad: int = 12_000_000,
    b14_lvl: int = 8,
    ships: Mapping[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=12476,
        name="#PP",
        coords="02:380:12",
        planet_type="normal",
        temperature=25,
        fields_used=180,
        fields_max=340,
        energy=EnergyBalance(produced=40_000, used=25_000),
        buildings={
            "b1": 28,
            "b2": 26,
            "b3": 24,
            "b4": 24,
            "b5": 28,
            "b7": 10,
            "b8": 12,
            "b9": 13,
            "b10": 10,
            "b11": 8,
            "b12": 8,
            "b13": 8,
            "b14": b14_lvl,
        },
        resources=Resources(5_000_000, metal_pad, kryptonite_pad, spice_pad),
        storage=Resources(56_320_000, 51_200_000, 51_200_000, spice_cap),
        ships=dict(ships or {"s3": 40, "s16": 2}),
    )


def _young_colony(
    *,
    planet_id: int = 15284,
    name: str = "02:378:08",
    coords: str = "02:378:08",
    resources: Resources = Resources(2_000_000, 200_000, 1_600_000, 800_000),
    storage: Resources = Resources(3_520_000, 1_600_000, 1_600_000, 800_000),
    buildings: Mapping[str, int] | None = None,
    offers: tuple[BuildingOffer, ...] = (),
    ships: Mapping[str, int] | None = None,
    economy_rates: Mapping[str, int] | None = None,
) -> PlanetState:
    bmap = dict(
        buildings
        or {
            "b1": 22,
            "b2": 18,
            "b3": 21,
            "b4": 17,
            "b5": 24,
            "b7": 6,
            "b8": 4,
            "b9": 6,
            "b10": 6,
            "b11": 5,
            "b12": 4,
            "b13": 4,
            "b14": 3,
        }
    )
    return PlanetState(
        planet_id=planet_id,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=140,
        fields_max=320,
        energy=EnergyBalance(produced=20_000, used=12_000),
        buildings=bmap,
        resources=resources,
        storage=storage,
        building_offers=offers,
        ships=dict(ships or {"s3": 60}),
        economy_rates=dict(economy_rates or {}),
    )


def _m_binding_hub_truth(
    *,
    spice_in_flight: float = 91_850_000.0,
    spice_supply_units: float = 116.5,
    k_weight: float = 0.0012,
    k_supply_units: float = 9.5,
    trailing_weights: Mapping[str, float] | None = None,
) -> dict[str, object]:
    return {
        HUB_TRUTH_META_KEY: {
            "binding": "metal",
            "weights": {
                "pig_iron": 0.489,
                "metal": 1.0,
                "kryptonite": k_weight,
                "spice": 0.0005,
            },
            "trailing_weights": dict(
                trailing_weights
                or {
                    "pig_iron": 0.489,
                    "metal": 1.0,
                    "kryptonite": k_weight,
                    "spice": 0.0005,
                }
            ),
            "supply_units": {
                "metal": 8.0,
                "kryptonite": k_supply_units,
                "spice": spice_supply_units,
            },
            "in_flight": {
                "pig_iron": 0.0,
                "metal": 0.0,
                "kryptonite": 0.0,
                "spice": spice_in_flight,
            },
        }
    }


def _live_state(
    hub: PlanetState,
    colony: PlanetState,
    *,
    active_queues: tuple[QueueJob, ...] = (),
    raid_stats: Mapping[str, object] | None = None,
    active_planet_id: int | None = None,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="Cmdr",
        timestamp=BASE_TS,
        speedup_factor=20.0,
        active_planet_id=hub.planet_id if active_planet_id is None else active_planet_id,
        planets=(hub, colony),
        researches={"r1": 14, "r2": 10, "r8": 12, "r15": 2},
        active_queues=active_queues,
        raid_stats=dict(raid_stats) if raid_stats is not None else _m_binding_hub_truth(),
    )


def test_colony_kryptonite_l4_to_l5_fires_and_hub_and_colony_spice_rejected_in_ai_and_heuristic_modes() -> None:
    """02:378:08 K L4->L5 fires today (fresh cap 2h/d floor); #PP Spice L9-L11 & colony Spice L4 are rejected."""
    hub = _live_shaped_hub(spice_pad=12_000_000, spice_cap=25_600_000, b14_lvl=8)
    colony = _young_colony(
        planet_id=15284,
        name="02:378:08",
        coords="02:378:08",
        resources=Resources(2_000_000, 200_000, 1_600_000, 800_000),
        storage=Resources(3_520_000, 1_600_000, 1_600_000, 800_000),
    )
    # Hub standing save carrying 91.85M Spice bounces back to #PP -> landing 103.85M > 102.4M (needs L9+L10+L11).
    hub_save = QueueJob(
        category="fleet",
        name="Escape flight → [02:378:08] 02:378:08",
        detail="Outbound · 86 Imperial starbase",
        origin_coords="02:380:12",
        remaining_seconds=3600,
        cargo=Resources(0, 0, 0, 91_850_000),
    )
    state = _live_state(hub, colony, active_queues=(hub_save,))
    cfg = _starbase_cfg(planner_mode="ai_planner")

    # 1. Decision-level checks (fresh cap: zero trailing capped_hours_per_day -> 2 h/day floor acts immediately).
    landing = compute_landing_cargo_by_planet(state)
    weights, sb_active = compute_structural_storage_weights(state, cfg, landing_cargo=landing, now_ts=BASE_TS)
    assert sb_active is True
    assert weights["kryptonite"] >= 0.05  # short-supply floor (< 20 SB-units)
    assert weights["spice"] <= 1e-5  # ~0 while hub Spice incl. holds > 20 SB-units

    hub_decs = evaluate_planet_storage_truth(
        state, hub, cfg, weights=weights, starbase_active=sb_active, landing_for_planet=landing.get(hub.planet_id)
    )
    hub_spice = next(d for d in hub_decs if d.resource == "spice")
    assert hub_spice.trigger == "landing_cap"
    assert hub_spice.clearance_level == 11  # L9 + L10 + L11 needed to clear 96M > 25.6M
    assert hub_spice.approved is False

    col_decs = evaluate_planet_storage_truth(
        state, colony, cfg, weights=weights, starbase_active=sb_active, landing_for_planet=landing.get(colony.planet_id)
    )
    col_k = next(d for d in col_decs if d.resource == "kryptonite")
    col_s = next(d for d in col_decs if d.resource == "spice")
    assert col_k.approved is True
    assert col_k.target_level == 5
    assert col_k.payback_days <= 3.0  # fresh-cap 2h/day floor clears immediately
    assert col_s.approved is False

    # 2. AI-planner reconciliation emits b13 L5 on 02:378:08 and NO Spice warehouses anywhere.
    ai_plan = {
        "steps": [
            {
                "seq": 40,
                "kind": "BUILD",
                "planet_id": 15284,
                "planet_coords": "02:378:08",
                "entity_key": "b5",
                "entity_name": "Fusion plant",
                "target_level": 25,
            }
        ]
    }
    ai_acts, _ = reconcile_live_ai_actions(state, ai_plan, cfg, now_ts=BASE_TS)
    st_ai = [a for a in ai_acts if a.reason.startswith(STORAGE_TRUTH_REASON_PREFIX)]
    assert [(a.planet_id, a.target_id, a.target_level, a.kind) for a in st_ai] == [(15284, 13, 5, "BUILD")]
    assert classify_plan_reason(st_ai[0].kind, st_ai[0].reason)[0] == PLAN_TAG_STORAGE_TRUTH
    assert not any(a.target_id == 14 for a in ai_acts)

    # 3. Heuristic mode parity: also emits b13 L5 on 02:378:08 and rejects all Spice warehouses.
    heur_acts = plan_actions(state, config=_starbase_cfg(planner_mode="priority"), now_ts=BASE_TS)
    st_heur = [a for a in heur_acts if a.reason.startswith(STORAGE_TRUTH_REASON_PREFIX)]
    assert [(a.planet_id, a.target_id, a.target_level) for a in st_heur] == [(15284, 13, 5)]
    assert not any(a.target_id == 14 and a.kind in ("BUILD", "WAIT_RESOURCES") for a in heur_acts)


def test_ai_planner_bridge_mode_reaches_storage_truth_with_priority_above_ai_steps(tmp_path: Path) -> None:
    """Real GameApiBridge in `ai_planner` mode emits `Storage truth:` b13 L5 ahead of AI steps."""
    cfg = _starbase_cfg(planner_mode="ai_planner", allow_transport=False)
    cfg_path = tmp_path / "config.json"
    save_strategy_config(cfg, cfg_path)
    bridge = GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "storage_truth.db",
    )
    try:
        db = bridge.ctx.db
        assert db is not None
        db.record_ai_planner_run(
            {
                "summary": {
                    "status": "reached",
                    "valuation": "starbase",
                    "prices": {"pig_iron": 0.489, "metal": 1.0, "kryptonite": 0.251, "spice": 0.001},
                },
                "steps": [
                    {
                        "seq": 1,
                        "kind": "BUILD",
                        "planet_id": 15284,
                        "planet_coords": "02:378:08",
                        "entity_key": "b5",
                        "entity_name": "Fusion plant",
                        "target_level": 25,
                    }
                ],
            },
            set_active=True,
            ts=BASE_TS,
        )
        hub = _live_shaped_hub()
        colony = _young_colony(
            planet_id=15284,
            coords="02:378:08",
            resources=Resources(2_000_000, 200_000, 1_600_000, 800_000),
            storage=Resources(3_520_000, 1_600_000, 1_600_000, 800_000),
        )
        hub_save = QueueJob(
            category="fleet",
            name="Escape flight → [02:378:08] 02:378:08",
            detail="Outbound · 86 Imperial starbase",
            origin_coords="02:380:12",
            remaining_seconds=3600,
            cargo=Resources(0, 0, 0, 91_850_000),
        )
        bridge.ctx.last_state = _live_state(hub, colony, active_queues=(hub_save,))
        bridge.publish_snapshot()
        dash = bridge.get_dashboard(refresh=False)
        raw_plan = cast(list[Mapping[str, object]], dash.get("plan") or dash.get("actions") or [])
        plan_resp = bridge.handle_command({"command": "plan", "refresh": False})
        cmd_plan = cast(list[Mapping[str, object]], plan_resp.get("actions") or plan_resp.get("plan") or [])
        for plan_rows in (raw_plan, cmd_plan):
            wh_rows = [row for row in plan_rows if str(row.get("reason") or "").startswith(STORAGE_TRUTH_REASON_PREFIX)]
            assert any(
                row.get("planet_id") == 15284 and row.get("target_id") == 13 and row.get("target_level") == 5
                for row in wh_rows
            )
            assert not any(
                row.get("target_id") == 14 and str(row.get("reason") or "").startswith(STORAGE_TRUTH_REASON_PREFIX)
                for row in plan_rows
            )
    finally:
        bridge.close()


def test_landing_cargo_excludes_other_planets_escape_flight() -> None:
    """Another planet's outbound ESCAPE_FLIGHT targeted here never counts toward destination landing stock."""
    hub = _live_shaped_hub(spice_pad=4_000_000)
    colony = _young_colony(
        planet_id=15284,
        coords="02:378:08",
        resources=Resources(100_000, 100_000, 100_000, 100_000),
        storage=Resources(3_520_000, 1_600_000, 1_600_000, 800_000),
    )
    queues = (
        # Hub escape bounced off 02:378:08 -> belongs strictly to hub (12476), NOT colony (15284).
        QueueJob(
            category="fleet",
            name="Escape flight → [02:378:08] 02:378:08",
            detail="Outbound · 86 Imperial starbase",
            origin_coords="02:380:12",
            remaining_seconds=5400,
            cargo=Resources(0, 10_000_000, 10_000_000, 91_850_000),
        ),
        # Outbound TRANSPORT from hub to 02:378:08 -> DOES unload at colony (15284).
        QueueJob(
            category="fleet",
            name="Transport → [02:378:08] 02:378:08",
            detail="Outbound · 20 Transmitter",
            origin_coords="02:380:12",
            remaining_seconds=1200,
            cargo=Resources(500_000, 0, 200_000, 0),
        ),
        # Hostile attack toward 02:378:08 -> ignored.
        QueueJob(
            category="fleet",
            name="Hostile attack → [02:378:08]",
            detail="Enemy · 500 Cruiser",
            origin_coords="02:100:01",
            remaining_seconds=600,
            cargo=Resources(9_999_999, 9_999_999, 9_999_999, 9_999_999),
        ),
    )
    state = _live_state(hub, colony, active_queues=queues)
    landing = compute_landing_cargo_by_planet(state)
    assert landing[12476] == Resources(0, 10_000_000, 10_000_000, 91_850_000)
    assert landing[15284] == Resources(500_000, 0, 200_000, 0)

    # Colony must NOT trigger any warehouse because of hub's escape save flying to its coords.
    acts = plan_storage_truth_actions(state, _starbase_cfg(), now_ts=BASE_TS)
    assert [a for a in acts if a.planet_id == 15284] == []


def test_imminent_4h_trigger_fires_without_spend_and_suppresses_with_spend_or_idle_mine() -> None:
    """<= 4h to cap fires with active mine + no spend due; suppressed by imminent spend or idle mine."""
    hub = _live_shaped_hub()
    # Pig iron cap = 3.52M; b1=22 at 20x produces ~340k/h -> 2.70M pad is 76.7% (< 85% warn) and ~2.4h to cap!
    col = _young_colony(
        planet_id=15290,
        name="02:382:04",
        coords="02:382:04",
        resources=Resources(2_700_000, 100_000, 100_000, 100_000),
        storage=Resources(3_520_000, 3_200_000, 3_200_000, 3_200_000),
        buildings={
            "b1": 22,
            "b2": 0,
            "b3": 15,
            "b4": 10,
            "b5": 24,
            "b7": 6,
            "b11": 5,
            "b12": 5,
            "b13": 5,
            "b14": 5,
        },
    )
    state = _live_state(hub, col)
    cfg = _starbase_cfg()

    # No spend due -> imminent_4h fires Pig iron warehouse L6!
    acts_no_spend = plan_storage_truth_actions(state, cfg, existing_plan=(), now_ts=BASE_TS)
    assert [(a.planet_id, a.target_id, a.target_level) for a in acts_no_spend] == [(15290, 11, 6)]
    assert "hits cap in" in acts_no_spend[0].reason

    # Imminent Pig iron spend due (executable Fusion plant costing 2.0M P) -> suppressed!
    imminent_spend = (
        PlannedAction(
            priority="P1",
            kind="BUILD",
            planet_id=15290,
            planet_coords="02:382:04",
            target_id=5,
            target_name="Fusion plant",
            target_level=25,
            cost=Resources(2_000_000, 0, 0, 0),
            missing=Resources(),
            reason="AI-Planner #1: build Fusion plant L25",
            executable_now=True,
        ),
    )
    assert plan_storage_truth_actions(state, cfg, existing_plan=imminent_spend, now_ts=BASE_TS) == []

    # Idle mine (Pig iron throttled to 0%) -> suppressed!
    col_idle = _young_colony(
        planet_id=15290,
        name="02:382:04",
        coords="02:382:04",
        resources=Resources(2_700_000, 100_000, 100_000, 100_000),
        storage=Resources(3_520_000, 3_200_000, 3_200_000, 3_200_000),
        buildings={"b1": 22, "b2": 0, "b3": 15, "b4": 10, "b5": 24, "b7": 6, "b11": 5, "b12": 5, "b13": 5, "b14": 5},
        economy_rates={"resource1": 0, "resource2": 100, "resource3": 100, "resource4": 100},
    )
    assert plan_storage_truth_actions(_live_state(hub, col_idle), cfg, now_ts=BASE_TS) == []


def test_colony_spice_warehouse_approved_when_hub_spice_is_short_and_trailing_weights_honored() -> None:
    """When hub Spice <= 20 SB-units, colony Spice warehouse passes; trailing hub-truth weights raise w_K."""
    hub = _live_shaped_hub(spice_pad=1_000_000, spice_cap=25_600_000)
    colony = _young_colony(
        planet_id=15284,
        coords="02:378:08",
        resources=Resources(500_000, 100_000, 100_000, 800_000),
        storage=Resources(3_520_000, 1_600_000, 1_600_000, 800_000),
    )
    rs = _m_binding_hub_truth(
        spice_in_flight=0.0,
        spice_supply_units=0.5,
        k_weight=0.0012,
        k_supply_units=30.0,  # >= 20 SB-units, so short-supply floor does NOT apply to K
        trailing_weights={"pig_iron": 0.489, "metal": 1.0, "kryptonite": 0.85, "spice": 0.2},
    )
    state = _live_state(hub, colony, raid_stats=rs)
    cfg = _starbase_cfg()
    weights, sb_active = compute_structural_storage_weights(state, cfg, now_ts=BASE_TS)
    assert sb_active is True
    assert weights["kryptonite"] == pytest.approx(0.85, abs=1e-6)  # taken from 24h trailing_weights
    assert weights["spice"] == pytest.approx(0.2, abs=1e-6)

    acts = plan_storage_truth_actions(state, cfg, now_ts=BASE_TS)
    assert [(a.planet_id, a.target_id, a.target_level) for a in acts] == [(15284, 14, 4)]


def test_storage_full_lost_share_is_100_percent() -> None:
    """Above-cap production loss is 100% (STORAGE_FULL_LOST_SHARE == 1.0), not 95%."""
    assert STORAGE_FULL_LOST_SHARE == pytest.approx(1.0)
    capped = _young_colony(
        planet_id=15284,
        coords="02:378:08",
        resources=Resources(500_000, 100_000, 1_600_000, 100_000),
        storage=Resources(3_520_000, 1_600_000, 1_600_000, 3_200_000),
    )
    uncapped = _young_colony(
        planet_id=15284,
        coords="02:378:08",
        resources=Resources(500_000, 100_000, 100_000, 100_000),
        storage=Resources(3_520_000, 1_600_000, 1_600_000, 3_200_000),
    )
    st_capped = GameState(
        universe_id=31,
        user_id=103603,
        nickname="Cmdr",
        timestamp=BASE_TS,
        speedup_factor=20.0,
        active_planet_id=15284,
        planets=(capped,),
        researches={"r1": 14, "r2": 10},
    )
    st_uncapped = GameState(
        universe_id=31,
        user_id=103603,
        nickname="Cmdr",
        timestamp=BASE_TS,
        speedup_factor=20.0,
        active_planet_id=15284,
        planets=(uncapped,),
        researches={"r1": 14, "r2": 10},
    )
    sample_cap = build_plan_eval_sample(st_capped, ())
    sample_uncap = build_plan_eval_sample(st_uncapped, ())
    emp_cap = cast(Mapping[str, Mapping[str, float]], sample_cap["empire"])
    emp_uncap = cast(Mapping[str, Mapping[str, float]], sample_uncap["empire"])
    assert emp_cap["rate"]["kryptonite"] > 0.0
    assert emp_cap["lost"]["kryptonite"] == pytest.approx(emp_cap["rate"]["kryptonite"], abs=1.0)
    assert emp_uncap["lost"]["kryptonite"] == pytest.approx(0.0)


def test_p1_spare_fill_transport_skips_spice_when_hub_spice_full() -> None:
    """P1 inter-planet spare-fill transport applies hub_convoy_starbase_policy hub_spice_full check."""
    cfg = _starbase_cfg(planner_mode="priority", allow_transport=True)
    # Hub needs 400k Metal for a P1 build; hub Spice is full via pad + in-flight save (>= 95% of 25.6M).
    hub_full = _live_shaped_hub(
        spice_pad=4_140_000,
        spice_cap=25_600_000,
        metal_pad=100_000,
        kryptonite_pad=5_000_000,
    )
    # Donor has exact Metal for Pass-1 shortfall (plus 5k cushion) and abundant Spice spare only.
    donor = _young_colony(
        planet_id=15284,
        coords="02:378:08",
        resources=Resources(0, 405_000, 0, 2_000_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        ships={"s3": 80},
    )
    hub_wait = (
        PlannedAction(
            priority="P1",
            kind="WAIT_RESOURCES",
            planet_id=12476,
            planet_coords="02:380:12",
            target_id=9,
            target_name="Weapons factory",
            target_level=14,
            cost=Resources(0, 500_000, 0, 0),
            missing=Resources(0, 400_000, 0, 0),
            reason="Starbase program: Weapons factory 14",
            executable_now=False,
        ),
    )
    save_job = QueueJob(
        category="fleet",
        name="Escape flight → [02:378:08] 02:378:08",
        detail="Outbound · 86 Imperial starbase",
        origin_coords="02:380:12",
        remaining_seconds=3600,
        cargo=Resources(0, 0, 0, 91_850_000),
    )
    st_full = _live_state(hub_full, donor, active_queues=(save_job,))
    trips_full = plan_interplanet_transports(st_full, cfg, existing_plan=hub_wait, now_ts=BASE_TS)
    assert len(trips_full) == 1
    assert trips_full[0].cost.metal >= 400_000
    assert trips_full[0].cost.spice == 0  # Pass-2 spare fill MUST skip Spice when hub Spice is full!

    # When hub Spice is NOT full (< 95% of 25.6M, no Spice in flight), Pass-2 spare fill DOES top up Spice.
    hub_room = _live_shaped_hub(
        spice_pad=1_000_000,
        spice_cap=25_600_000,
        metal_pad=100_000,
        kryptonite_pad=5_000_000,
    )
    rs_room = _m_binding_hub_truth(spice_in_flight=0.0, spice_supply_units=1.0)
    st_room = _live_state(hub_room, donor, active_queues=(), raid_stats=rs_room)
    trips_room = plan_interplanet_transports(st_room, cfg, existing_plan=hub_wait, now_ts=BASE_TS)
    assert len(trips_room) == 1
    assert trips_room[0].cost.metal >= 400_000
    assert trips_room[0].cost.spice > 0
