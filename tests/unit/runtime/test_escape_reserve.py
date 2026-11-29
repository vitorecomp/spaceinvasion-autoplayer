"""Unit and PostgreSQL integration tests for per-colony P0 Escape Transmitter (`s3`) reserves."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import tempfile

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.core.action_priority import ai_tick_rank_key
from backend.core.colony_escape_reserve import (
    COLONY_ESCAPE_RESERVE_TAG,
    COLONY_PEAK_MKS_24H_META_KEY,
    COLONY_RESERVE_HUB_RAID_24H_META_KEY,
    COLONY_RESERVE_LEDGER_META_KEY,
    HUB_RAID_KEEP_FLOOR_S3,
    colony_reserve_target,
    compute_colony_escape_reserves,
    is_p1_colony_escape_reserve_station,
    reserved_s3_for_planet,
)
from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
)
from backend.core.raid_ships import raid_hulls_docked, raid_hulls_to_send
from backend.core.transport_hulls import transport_hulls_available
from backend.db.models import ActionHistory, PlanetSnapshot
from backend.db.queries import query_raid_stats_detailed
from backend.planner.heuristics import (
    compute_raid_cargo_target,
    plan_actions,
    plan_colony_escape_build_actions,
    plan_colony_escape_station_actions,
    plan_hub_convoys,
)
from backend.planner.plan_eval import build_plan_eval_sample
from backend.planner.provenance import PLAN_TAG_ESCAPE_RESERVE, PLAN_TAGS, classify_plan_reason
from backend.runtime.api import ApiRequestError
from backend.runtime.api.payloads.strategy_config import StrategyConfigData
from backend.runtime.bridge import BridgeContext, GameApiBridge
from backend.runtime.bridge.plan_assembly import PlanAssemblyService
from backend.runtime.commander import action_dedup_key, pick_next_ready_action
from backend.session.executor import ActionExecutor, ExecutionResult
from tests.pg_harness import get_shared_pg_harness


class _RecDispatcher:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def dispatch_fleet_mission(
        self,
        _client: object,
        _state: GameState,
        action: PlannedAction,
        *,
        ships_to_send: dict[str, int],
        mission_kind: str,
        **kw: object,
    ) -> ExecutionResult:
        self.calls.append({"mission_kind": mission_kind, "ships_to_send": dict(ships_to_send), **kw})
        return ExecutionResult(executed=True, dry_run=False, action=action, message="Captured")


def _capture_executor() -> tuple[ActionExecutor, _RecDispatcher]:
    ex = ActionExecutor(
        dry_run=False,
        allow_fleetsave=True,
        allow_raids=True,
        allow_transport=True,
        enforce_hourly_cap=False,
        colony_escape_reserve_max_per_planet=25,
    )
    disp = _RecDispatcher()
    ex._missions._dispatcher = disp  # noqa: SLF001
    return ex, disp


BASE_TS = 1_795_680_000.0
YEAR_S = 365.0 * 86_400.0
RESEARCH = {"r4": 8, "r5": 8, "r6": 6, "r8": 4, "r9": 4, "r10": 4, "r15": 2}


def _planet(
    pid: int,
    coords: str,
    name: str,
    *,
    ptype: str = "normal",
    fields_max: int = 350,
    b7: int = 0,
    b8: int = 0,
    b9: int = 0,
    b10: int = 4,
    b17: int = 0,
    resources: Resources | None = None,
    ships: dict[str, int] | None = None,
    building_offers: tuple[BuildingOffer, ...] = (),
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type=ptype,
        temperature=20,
        fields_used=60,
        fields_max=fields_max,
        resources=resources or Resources(),
        storage=Resources(100_000_000, 100_000_000, 100_000_000, 100_000_000),
        energy=EnergyBalance(5_000, 1_000),
        buildings={
            "b1": 15,
            "b2": 10,
            "b3": 15,
            "b4": 10,
            "b5": 5,
            "b7": b7,
            "b8": b8,
            "b9": b9,
            "b10": b10,
            "b17": b17,
        },
        ships=dict(ships or {}),
        building_offers=building_offers,
    )


def _state(
    *planets: PlanetState,
    researches: dict[str, int] | None = None,
    specs: dict[str, int] | None = None,
    queues: tuple[QueueJob, ...] = (),
    alerts: tuple[FleetAlert, ...] = (),
    raid_targets: tuple[dict[str, object], ...] = (),
    raid_stats: dict[str, object] | None = None,
    ts: float = BASE_TS,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        timestamp=ts,
        planets=tuple(planets),
        active_planet_id=planets[0].planet_id if planets else None,
        researches=dict(RESEARCH if researches is None else researches),
        specs=dict(specs or {}),
        active_queues=queues,
        fleet_alerts=alerts,
        raid_targets=raid_targets,
        raid_stats=dict(raid_stats) if raid_stats is not None else {},
    )


def _spacia_target(coords: str = "02:381:09") -> dict[str, object]:
    return {
        "coords": coords,
        "owner": "Spacia",
        "planet_name": "Spacia",
        "is_spacia": True,
        "status_color": "purple",
        "has_spy_intel": True,
        "last_spied_ts": BASE_TS - 120.0,
        "resources": {"pig_iron": 500_000, "metal": 1_000_000, "kryptonite": 800_000, "spice": 400_000},
        "fleet": {},
        "defense": {},
    }


def _cfg(**overrides: object) -> StrategyConfig:
    base: dict[str, object] = {
        "allow_shipyard": True,
        "allow_transport": True,
        "allow_multi_planet": True,
        "allow_raids": True,
        "allow_fleetsave": True,
        "hub_convoy_enabled": True,
        "colony_escape_reserve_max_per_planet": 25,
    }
    base.update(overrides)
    return StrategyConfig(**base)  # type: ignore[arg-type]


def test_setting_bounds_disable_zero_and_planet_exclusions() -> None:
    assert StrategyConfig().colony_escape_reserve_max_per_planet == 25
    assert StrategyConfigData().colony_escape_reserve_max_per_planet == 25
    assert PLAN_TAG_ESCAPE_RESERVE in PLAN_TAGS
    assert classify_plan_reason("BUILD_SHIP", f"{COLONY_ESCAPE_RESERVE_TAG} 5 Transmitters") == (
        PLAN_TAG_ESCAPE_RESERVE,
        None,
    )

    with tempfile.TemporaryDirectory(prefix="si_resv_cfg_") as td:
        p = Path(td)
        cfg_path = p / "config.json"
        save_strategy_config(_cfg(), cfg_path)
        bridge = GameApiBridge(
            debug_port=0, config_path=cfg_path, env_file=p / ".env", log_dir=p / "logs", db_path=p / "resv.db"
        )
        bridge.handle_command({"command": "update_config", "config": {"colony_escape_reserve_max_per_planet": 0}})
        assert bridge.ctx.strategy_config.colony_escape_reserve_max_per_planet == 0
        bridge.handle_command({"command": "update_config", "config": {"colony_escape_reserve_max_per_planet": 500}})
        assert bridge.ctx.strategy_config.colony_escape_reserve_max_per_planet == 500
        for bad in (-1, 501):
            with pytest.raises(ApiRequestError):
                bridge.handle_command(
                    {"command": "update_config", "config": {"colony_escape_reserve_max_per_planet": bad}}
                )

    hub = _planet(
        1,
        "02:380:12",
        "Hub",
        b7=12,
        b8=12,
        b9=13,
        resources=Resources(0, 10_000_000, 10_000_000, 10_000_000),
        ships={"s3": 20},
    )
    col = _planet(2, "02:380:06", "Col", resources=Resources(50_000_000, 1_500_000, 1_000_000, 0), ships={"s3": 5})
    raid_p = _planet(3, "02:380:07", "Raid", ptype="raid", resources=Resources(0, 5_000_000, 5_000_000, 0))
    ast_p = _planet(4, "02:380:08", "Ast", ptype="asteroid", resources=Resources(0, 5_000_000, 5_000_000, 0))
    tiny_p = PlanetState(
        planet_id=5,
        name="Tiny",
        coords="02:380:09",
        planet_type="normal",
        temperature=20,
        fields_used=0,
        fields_max=120,
        resources=Resources(0, 5_000_000, 5_000_000, 0),
        storage=Resources(100_000_000, 100_000_000, 100_000_000, 100_000_000),
        energy=EnergyBalance(0, 0),
        buildings={},
        ships={},
    )
    st = _state(hub, col, raid_p, ast_p, tiny_p)

    disabled = compute_colony_escape_reserves(st, _cfg(colony_escape_reserve_max_per_planet=0), now_ts=BASE_TS)
    assert not disabled.enabled and disabled.total_target == 0 and disabled.reserved_docked_on(2) == 0

    plan = compute_colony_escape_reserves(st, _cfg(), now_ts=BASE_TS)
    assert set(plan.target_by_pid) == {2}
    assert plan.target_by_pid[2] == 10  # 2.5M M+K+S -> 10 s3; Pig 50M ignored
    assert plan.reserved_docked_on(1) == 0
    assert plan.deficit_by_pid[2] == 5


def test_formula_miner_spec_and_24h_peak_pg_hydration() -> None:
    assert colony_reserve_target(2_500_001, cap_per_s3=250_000, cap_max=25) == 11
    assert colony_reserve_target(9_000_000, cap_per_s3=250_000, cap_max=25) == 25

    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="esc_resv_peak", from_template=True)
    engine = create_engine(dsn)
    try:
        with Session(engine) as session:
            session.add_all(
                [
                    PlanetSnapshot(
                        ts=BASE_TS - 12 * 3600.0,
                        universe_id=31,
                        planet_id=2,
                        coords="02:380:06",
                        name="Col",
                        planet_type="normal",
                        temperature=20,
                        fields_used=60,
                        fields_max=350,
                        pig_iron=80_000_000,
                        metal=3_000_000,
                        kryptonite=2_100_000,
                        spice=300_000,
                        energy_produced=5000,
                        energy_used=1000,
                        buildings_json="{}",
                        ships_json="{}",
                        defense_json="{}",
                        economy_rates_json="{}",
                        researches_json="{}",
                    ),
                    PlanetSnapshot(
                        ts=BASE_TS - 30 * 3600.0,  # outside 24h window -> ignored
                        universe_id=31,
                        planet_id=2,
                        coords="02:380:06",
                        name="Col",
                        planet_type="normal",
                        temperature=20,
                        fields_used=60,
                        fields_max=350,
                        pig_iron=0,
                        metal=15_000_000,
                        kryptonite=15_000_000,
                        spice=0,
                        energy_produced=5000,
                        energy_used=1000,
                        buildings_json="{}",
                        ships_json="{}",
                        defense_json="{}",
                        economy_rates_json="{}",
                        researches_json="{}",
                    ),
                ]
            )
            session.commit()
            rs = query_raid_stats_detailed(session, now=BASE_TS)
    finally:
        engine.dispose()

    assert rs[COLONY_PEAK_MKS_24H_META_KEY]["2"] == 5_400_000
    hub = _planet(1, "02:380:12", "Hub", b7=12, b8=12, b9=13)
    col = _planet(2, "02:380:06", "Col", resources=Resources(0, 100_000, 100_000, 0))
    p_m0 = compute_colony_escape_reserves(_state(hub, col, raid_stats=rs), _cfg(), now_ts=BASE_TS)
    p_m4 = compute_colony_escape_reserves(_state(hub, col, specs={"miner": 4}, raid_stats=rs), _cfg(), now_ts=BASE_TS)
    assert p_m0.cap_per_s3 == 250_000 and p_m0.target_by_pid[2] == 22
    assert p_m4.cap_per_s3 == 300_000 and p_m4.target_by_pid[2] == 18


def test_reserve_s3_invisible_to_non_convoy_missions_and_raid_cargo_cap() -> None:
    hub = _planet(
        1,
        "02:380:12",
        "Hub",
        b7=12,
        b8=12,
        b9=13,
        resources=Resources(0, 5_000_000, 4_000_000, 2_000_000),
        ships={"s3": 5, "s16": 2},
    )
    col = _planet(2, "02:380:06", "Col", resources=Resources(0, 2_000_000, 1_750_000, 0), ships={"s3": 10})
    borrower = _planet(
        3,
        "02:380:08",
        "Need",
        building_offers=(BuildingOffer(1, "Pig iron mine", 15, 16, Resources(0, 50_000, 0, 0), False, "Wait"),),
    )
    rs_hub = {
        COLONY_RESERVE_LEDGER_META_KEY: {
            "ordered_1h": 5,
            "ordered_72h": 5,
            "stationed_72h": 0,
            "hub_orders": [{"ts": BASE_TS - 900.0, "planet_id": 1, "quantity": 5}],
        }
    }
    st = _state(hub, col, borrower, raid_targets=(_spacia_target(),), raid_stats=rs_hub)
    cfg = _cfg(hub_convoy_enabled=False, starbase_standing_save_enabled=False, max_planets=3)

    assert raid_hulls_docked(col.ships, reserved_s3=reserved_s3_for_planet(st, cfg, 2, now_ts=BASE_TS)) == {}
    assert raid_hulls_to_send(col.ships, None, reserved_s3=10) == {}
    assert transport_hulls_available(col.ships, reserved_s3=10) == {}

    acts = plan_actions(st, config=cfg, now_ts=BASE_TS)
    assert not any(a.kind == "ATTACK" and a.executable_now for a in acts)
    assert not any(a.kind == "TRANSPORT" and a.planet_id in (1, 2) for a in acts)

    # Executor respects reserved s3 across ATTACK, non-convoy TRANSPORT, and non-reserve STATION.
    ex, disp = _capture_executor()
    dummy_client = object()
    res_atk = ex.execute_action(
        dummy_client,
        st,
        PlannedAction(
            "P2",
            "ATTACK",
            2,
            "02:380:06",
            target_id=0,
            target_name="02:382:07",
            reason="Raid [Fleet: 5x s3]",
            executable_now=True,
        ),
    )
    assert res_atk.executed is False and "Aborted:" in res_atk.message
    res_tr = ex.execute_action(
        dummy_client,
        st,
        PlannedAction(
            "P1",
            "TRANSPORT",
            2,
            "02:380:06",
            target_id=3,
            target_name="Transport -> 02:380:08",
            cost=Resources(0, 100_000, 0, 0),
            reason="Loan",
            executable_now=True,
        ),
    )
    assert res_tr.executed is False and "Aborted:" in res_tr.message
    res_st = ex.execute_action(
        dummy_client,
        st,
        PlannedAction(
            "P2",
            "STATION",
            2,
            "02:380:06",
            target_id=3,
            target_name="Station -> 02:380:08 [5x s3]",
            reason="Redeploy [5x s3]",
            executable_now=True,
        ),
    )
    assert res_st.executed is False and "Aborted:" in res_st.message
    res_esc = ex.execute_action(
        dummy_client,
        st,
        PlannedAction(
            "P0",
            "ESCAPE_FLIGHT",
            2,
            "02:380:06",
            target_name="Escape -> 02:380:08",
            reason="Escape flight",
            executable_now=True,
        ),
    )
    assert res_esc.executed is True and disp.calls[-1]["ships_to_send"] == {"s3": 10}
    assert ex.colony_escape_reserve_max_per_planet == 25

    # raid_cargo_max_transmitters=600 stays dedicated to raid s3 (excludes 25 colony reserve + 10 Hub staged/queued).
    st_cap = _state(
        _planet(
            1,
            "02:380:12",
            "Hub",
            b7=12,
            b8=12,
            b9=13,
            resources=Resources(0, 10_000_000, 10_000_000, 5_000_000),
            ships={"s3": 500},
        ),
        _planet(2, "02:380:06", "Col", resources=Resources(0, 4_000_000, 2_250_000, 0), ships={"s3": 15}),
        raid_targets=(_spacia_target(),),
        raid_stats={
            COLONY_RESERVE_LEDGER_META_KEY: {
                "ordered_1h": 10,
                "ordered_72h": 10,
                "stationed_72h": 0,
                "hub_orders": [{"ts": BASE_TS - 300.0, "planet_id": 1, "quantity": 10}],
            }
        },
    )
    rc = compute_raid_cargo_target(st_cap, _cfg(raid_cargo_max_transmitters=600), now_ts=BASE_TS)
    assert rc.s3_owned == 490  # 500 + 15 - (15 col + 10 hub_staged) = 490 raid s3


def test_hub_convoy_reserve_s3_coverage_guard_hostile_lock_and_inflight_cover() -> None:
    hub = _planet(1, "02:380:12", "Hub", b7=12, b8=12, b9=13, resources=Resources(0, 1_000_000, 1_000_000, 1_000_000))
    # 1) Well-covered colony: 10 reserve s3 + 20 Recyclers (500k) -> sends 10x s3 (2.3M) leaving 100k <= 500k!
    col_ok = _planet(
        2, "02:380:06", "#TC", resources=Resources(0, 1_200_000, 1_100_000, 100_000), ships={"s3": 10, "s11": 20}
    )
    cfg_hc = _cfg(max_planets=2)
    convoys_ok = plan_hub_convoys(_state(hub, col_ok), cfg_hc, now_ts=BASE_TS)
    assert len(convoys_ok) == 1 and "10x s3" in convoys_ok[0].reason
    ex_conv, disp_conv = _capture_executor()
    res_conv = ex_conv.execute_action(object(), _state(hub, col_ok), convoys_ok[0])
    assert res_conv.executed is True and disp_conv.calls[-1]["ships_to_send"] == {"s3": 10}

    # 2) Partial subset step-down: 10 reserve s3, 0 Recyclers, cur_MKS=2.45M, kept=100k -> 6x s3 leaves 0.995M <= 4x s3 (1.0M)
    col_part = _planet(2, "02:380:06", "#Part", resources=Resources(0, 1_200_000, 1_150_000, 100_000), ships={"s3": 10})
    convoys_part = plan_hub_convoys(_state(hub, col_part), cfg_hc, now_ts=BASE_TS)
    assert len(convoys_part) == 1 and "6x s3" in convoys_part[0].reason

    # 3) Under-covered colony: cur_MKS=4.1M > 3.0M total docked -> keeps 10x s3 & 20x s11 docked (never loads s11 to Hub);
    # adding non-s11 hulls (20x s2 = 500k >= min_load) flies on s2 without touching reserved s3 or s11.
    col_under = _planet(
        2, "02:380:06", "#TB", resources=Resources(0, 2_000_000, 2_000_000, 100_000), ships={"s3": 10, "s11": 20}
    )
    assert plan_hub_convoys(_state(hub, col_under), cfg_hc, now_ts=BASE_TS) == []
    col_under_s2 = replace(col_under, ships={"s2": 20, "s3": 10, "s11": 20})
    convoys_under = plan_hub_convoys(_state(hub, col_under_s2), cfg_hc, now_ts=BASE_TS)
    assert (
        len(convoys_under) == 1
        and "20x s2" in convoys_under[0].reason
        and "s3" not in convoys_under[0].reason
        and "s11" not in convoys_under[0].reason
    )

    # 4) Open hostile attack alert blocks Hub convoy on threatened colony
    alert = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Attack -> [02:380:06]",
        target_coords="02:380:06",
        remaining_seconds=500.0,
        arrival_ts=BASE_TS + 500.0,
    )
    assert plan_hub_convoys(_state(hub, col_ok, alerts=(alert,)), cfg_hc, now_ts=BASE_TS) == []

    # 5) While 10x reserve s3 are in-flight on Hub convoy (outbound or returning), deficit remains 0!
    q_conv = QueueJob(
        "fleet",
        "Transport ↩ 02:380:12",
        detail="Returning · 10x Transmitter",
        origin_coords="02:380:06",
        remaining_seconds=1200.0,
    )
    col_away = replace(col_ok, ships={"s3": 0, "s11": 20})
    p_away = compute_colony_escape_reserves(
        _state(hub, col_away, queues=(q_conv,), raid_stats={COLONY_PEAK_MKS_24H_META_KEY: {"2": 2_400_000}}),
        cfg_hc,
        now_ts=BASE_TS,
    )
    assert p_away.deficit_by_pid[2] == 0


def test_local_build_hub_pacing_starbase_shield_krypt_priority_and_pg_ledger() -> None:
    hub = _planet(
        1, "02:380:12", "Hub", b7=12, b8=12, b9=13, b17=5, resources=Resources(500_000, 5_000_000, 3_500_000, 1_500_000)
    )
    col_local = _planet(2, "02:380:02", "LocalWF", b9=8, resources=Resources(0, 1_000_000, 1_000_000, 0))
    col_low_k = _planet(3, "02:380:04", "#LowK", resources=Resources(0, 3_500_000, 400_000, 0))
    col_high_k = _planet(4, "02:380:06", "#TB", resources=Resources(0, 1_400_000, 2_700_000, 0))
    inflow_rs = {
        "hub_lender_inflow": {
            "convoy_arrivals_24h": {"1": {"metal": 96_000_000, "kryptonite": 60_000_000, "spice": 48_000_000}},
            "convoy_arrivals_48h": {"1": {"metal": 192_000_000, "kryptonite": 120_000_000, "spice": 96_000_000}},
        }
    }
    cfg_pb = _cfg(max_planets=2)
    # Hub K inflow = 2.5M/h -> 10% = 250k/h = 10 s3/h cap. Hub spare above 1x s16 (3M M, 2M K, 0.5M S) = 2M M, 1.5M K -> allows 10 s3.
    builds = plan_colony_escape_build_actions(
        _state(hub, col_local, col_low_k, col_high_k, raid_stats=inflow_rs), cfg_pb, now_ts=BASE_TS
    )
    by_pid = {a.planet_id: a for a in builds}
    assert by_pid[2].target_level == 8 and "locally" in by_pid[2].reason
    assert by_pid[1].target_level == 10 and "[02:380:06]" in by_pid[1].reason  # #TB (2.7M K) before #LowK!

    # Tight Hub K (2.01M K < 2M s16 + 25k) builds 0, never breaching 2M K s16 reserve!
    tight_hub = replace(hub, resources=Resources(0, 5_000_000, 2_010_000, 1_500_000))
    assert 1 not in {
        a.planet_id
        for a in plan_colony_escape_build_actions(
            _state(tight_hub, col_high_k, raid_stats=inflow_rs), cfg_pb, now_ts=BASE_TS
        )
    }

    # PG ActionHistory records Hub build + delivery via P2 STATION, respecting rolling 1h limit & clock shifts.
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="esc_resv_ord", from_template=True)
    engine = create_engine(dsn)
    try:
        with Session(engine) as session:
            session.add(
                ActionHistory(
                    ts=BASE_TS - 1200.0,
                    source="commander",
                    command="build_ship",
                    priority="P2",
                    kind="BUILD_SHIP",
                    planet_id=1,
                    planet_coords="02:380:12",
                    target_id=3,
                    target_level=10,
                    target_name="Transmitter",
                    reason=f"{COLONY_ESCAPE_RESERVE_TAG} 10 Transmitters on [02:380:12] for [02:380:06]",
                    executed=1,
                    dry_run=0,
                    message="Ordered 10x Transmitter",
                    details_json='{"ship_id": 3, "quantity": 10}',
                )
            )
            session.commit()
            rs_db = query_raid_stats_detailed(session, now=BASE_TS)
            rs_shift = query_raid_stats_detailed(session, now=BASE_TS + YEAR_S)
    finally:
        engine.dispose()

    assert rs_db[COLONY_RESERVE_LEDGER_META_KEY]["ordered_1h"] == 10
    assert rs_shift[COLONY_RESERVE_LEDGER_META_KEY]["ordered_1h"] == 0
    hub_built = replace(hub, ships={"s3": 10})
    st_ready = _state(hub_built, col_high_k, raid_stats={**inflow_rs, **rs_db})
    assert not any(
        a.planet_id == 1 and a.kind == "BUILD_SHIP"
        for a in plan_colony_escape_build_actions(st_ready, _cfg(), now_ts=BASE_TS)
    )
    st_acts = plan_colony_escape_station_actions(st_ready, _cfg(), now_ts=BASE_TS)
    assert len(st_acts) == 1 and st_acts[0].target_id == 4 and "10x s3" in st_acts[0].reason


def test_p0_escape_roundtrip_recalled_feint_and_clock_invariance_365d() -> None:
    hub = _planet(1, "02:380:12", "Hub", b7=12, b8=12, b9=13, resources=Resources(0, 8_000_000, 8_000_000, 2_000_000))
    col = _planet(2, "02:380:06", "#TB", resources=Resources(0, 1_500_000, 950_000, 50_000), ships={"s3": 10})
    alert = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Enemy Attack by Attacker -> [02:380:06] in 00:01:00",
        target_coords="02:380:06",
        target_name="#TB",
        remaining_seconds=60.0,
        arrival_ts=BASE_TS + 60.0,
        source="fadata",
    )
    st_esc = _state(hub, col, alerts=(alert,))
    plan_esc = plan_actions(st_esc, config=_cfg(), now_ts=BASE_TS)
    esc_acts = [a for a in plan_esc if a.kind == "ESCAPE_FLIGHT" and a.planet_id == 2]
    assert len(esc_acts) == 1 and esc_acts[0].priority == "P0" and esc_acts[0].executable_now
    ex_esc, disp_esc = _capture_executor()
    assert ex_esc.execute_action(object(), st_esc, esc_acts[0]).executed is True
    assert disp_esc.calls[-1]["ships_to_send"] == {"s3": 10}  # P0 escape launches ALL reserve s3

    # Recalled feint (Returning Escape flight): covered_owned == 10 -> Hub does NOT double-build!
    q_ret = QueueJob(
        "fleet",
        "Escape flight ↩ 02:380:12",
        detail="Returning · 10x Transmitter",
        origin_coords="02:380:06",
        remaining_seconds=300.0,
    )
    st_ret = _state(
        hub, replace(col, ships={"s3": 0}), queues=(q_ret,), raid_stats={COLONY_PEAK_MKS_24H_META_KEY: {"2": 2_500_000}}
    )
    assert compute_colony_escape_reserves(st_ret, _cfg(), now_ts=BASE_TS).deficit_by_pid[2] == 0
    assert plan_colony_escape_build_actions(st_ret, _cfg(), now_ts=BASE_TS) == []

    # After landing, the 10 s3 restore cleanly into docked reserve.
    st_landed = _state(hub, col, raid_stats={COLONY_PEAK_MKS_24H_META_KEY: {"2": 2_500_000}})
    assert reserved_s3_for_planet(st_landed, _cfg(), 2, now_ts=BASE_TS) == 10

    # +/-365-day clock invariance across reserve planning and full plan assembly.
    base_res = compute_colony_escape_reserves(st_landed, _cfg(), now_ts=BASE_TS)
    col_need = replace(col, ships={"s3": 4})
    st_build = _state(hub, col_need, raid_stats={COLONY_PEAK_MKS_24H_META_KEY: {"2": 2_500_000}})
    base_plan = [
        (a.priority, a.kind, a.planet_id, a.target_level, a.reason)
        for a in plan_actions(st_build, config=_cfg(), now_ts=BASE_TS)
    ]
    for delta in (-YEAR_S, YEAR_S):
        shifted = replace(st_landed, timestamp=BASE_TS + delta)
        assert (
            compute_colony_escape_reserves(shifted, _cfg(), now_ts=BASE_TS + delta).target_by_pid
            == base_res.target_by_pid
        )
        shifted_build = replace(st_build, timestamp=BASE_TS + delta)
        assert [
            (a.priority, a.kind, a.planet_id, a.target_level, a.reason)
            for a in plan_actions(shifted_build, config=_cfg(), now_ts=BASE_TS + delta)
        ] == base_plan
    assert isinstance(BridgeContext, type) and isinstance(PlanAssemblyService, type)


def test_hub_idle_station_24h_raid_keep_waiting_cargo_and_build_shortfall_pg() -> None:
    """Hub idle docked `s3` station first (keeping 24h raids + margin), sized by escape + waiting cargo."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="esc_resv_idle", from_template=True)
    engine = create_engine(dsn)
    try:
        with Session(engine) as session:
            session.add_all(
                [
                    ActionHistory(
                        ts=BASE_TS - 2400.0,
                        source="commander",
                        command="attack",
                        priority="P2",
                        kind="ATTACK",
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_id=0,
                        target_name="02:382:07",
                        reason="Raid [Fleet: 25x s3]",
                        executed=1,
                        dry_run=0,
                        message="Attack launched",
                        details_json='{"origin_planet_id": 1, "ships": {"s3": 25}, "flight_seconds_round_trip": 3600}',
                    ),
                    ActionHistory(
                        ts=BASE_TS - 1800.0,
                        source="commander",
                        command="attack",
                        priority="P2",
                        kind="ATTACK",
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_id=0,
                        target_name="02:382:09",
                        reason="Raid [Fleet: 35x s3]",
                        executed=1,
                        dry_run=0,
                        message="Attack launched",
                        details_json='{"origin_planet_id": 1, "ships": {"s3": 35}, "flight_seconds_round_trip": 3600}',
                    ),
                    ActionHistory(
                        ts=BASE_TS - 30.0 * 3600.0,  # outside 24h -> ignored
                        source="commander",
                        command="attack",
                        priority="P2",
                        kind="ATTACK",
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_id=0,
                        target_name="02:382:11",
                        reason="Raid [Fleet: 300x s3]",
                        executed=1,
                        dry_run=0,
                        message="Attack launched",
                        details_json='{"origin_planet_id": 1, "ships": {"s3": 300}, "flight_seconds_round_trip": 3600}',
                    ),
                    ActionHistory(
                        ts=BASE_TS - 900.0,
                        source="commander",
                        command="station",
                        priority="P2",
                        kind="STATION",
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_id=2,
                        target_name="Station -> 02:380:06 [20x s3]",
                        reason=f"{COLONY_ESCAPE_RESERVE_TAG} Station 20x s3 -> [02:380:06]",
                        executed=1,
                        dry_run=0,
                        message="Stationed 20x s3",
                        details_json='{"ships": {"s3": 20}}',
                    ),
                    ActionHistory(
                        ts=BASE_TS - 300.0,
                        source="commander",
                        command="build_ship",
                        priority="P2",
                        kind="BUILD_SHIP",
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_id=3,
                        target_level=5,
                        target_name="Transmitter",
                        reason=f"{COLONY_ESCAPE_RESERVE_TAG} 5 Transmitters on [02:380:12]",
                        executed=1,
                        dry_run=0,
                        message="Ordered 5x Transmitter",
                        details_json='{"ship_id": 3, "quantity": 5}',
                    ),
                ]
            )
            session.commit()
            rs_db = query_raid_stats_detailed(session, now=BASE_TS)
            rs_shift = query_raid_stats_detailed(session, now=BASE_TS + YEAR_S)
    finally:
        engine.dispose()

    hr = rs_db[COLONY_RESERVE_HUB_RAID_24H_META_KEY]["by_planet"]["1"]
    assert hr["peak_concurrent_s3"] == 60
    assert rs_db[COLONY_RESERVE_LEDGER_META_KEY]["staged_balance_72h"] == 5
    assert rs_shift[COLONY_RESERVE_HUB_RAID_24H_META_KEY]["by_planet"] == {}

    hub = _planet(
        1,
        "02:380:12",
        "Hub",
        b7=12,
        b8=12,
        b9=13,
        b17=5,
        resources=Resources(500_000, 10_000_000, 10_000_000, 5_000_000),
        ships={"s3": 527, "s16": 2},
    )
    # #TD-like: 1.85M M waiting cargo (22 s11 -> 2 unres = 100k -> 8 s3 total)
    col_td = _planet(2, "02:380:06", "#TD", b9=8, resources=Resources(0, 1_850_000, 0, 0), ships={"s11": 22})
    # #OA-like rich colony: 6.0M kept for mine + 2.0M waiting cargo = 8.0M total -> 25 escape + 8 cargo = 33 s3
    keep_act = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=3,
        planet_coords="02:380:08",
        target_id=1,
        target_name="Metal Mine",
        target_level=30,
        cost=Resources(0, 6_000_000, 0, 0),
        missing=Resources(0, 0, 0, 0),
        reason="Keep Metal Mine 30",
        executable_now=False,
    )
    col_oa = _planet(3, "02:380:08", "#OA", b9=8, resources=Resources(0, 8_000_000, 0, 0), ships={})
    st_hub = _state(hub, col_td, col_oa, raid_targets=(_spacia_target(),), raid_stats=rs_db)
    cfg_3 = _cfg(max_planets=3)
    plan_res = compute_colony_escape_reserves(st_hub, cfg_3, now_ts=BASE_TS)
    assert plan_res.hub_raid_keep_s3 == 75  # 60 peak + 25% margin (15)
    assert plan_res.ledger_staged_s3 == 5
    assert plan_res.hub_idle_surplus_s3 == 447  # 527 - 5 ledger - 75 keep
    assert plan_res.hub_staged_s3 == 33  # 8 (#TD) + 25 (#OA) fully covered by Hub

    # Stationing prioritizes waiting cargo, adds +8 cargo s3 on #OA (33 total), and Hub retains >= 75 s3.
    st_acts = plan_colony_escape_station_actions(st_hub, cfg_3, existing_plan=[keep_act], now_ts=BASE_TS)
    st_by_tgt = {a.target_id: a for a in st_acts}
    assert set(st_by_tgt) == {2, 3}
    assert "8x s3" in st_by_tgt[2].reason
    assert "33x s3" in st_by_tgt[3].reason and "+8 cargo s3" in st_by_tgt[3].reason

    # Zero BUILD_SHIP orders when Hub idle s3 covers all escape deficits (build only the shortfall).
    assert plan_colony_escape_build_actions(st_hub, cfg_3, now_ts=BASE_TS) == []

    # Full plan leaves Hub raid fleet protected (>= 75 s3) and stations both colonies cleanly.
    full = plan_actions(st_hub, config=cfg_3, now_ts=BASE_TS)
    assert not any(a.kind == "BUILD_SHIP" and COLONY_ESCAPE_RESERVE_TAG in str(a.reason or "") for a in full)
    full_st = [a for a in full if a.kind == "STATION" and COLONY_ESCAPE_RESERVE_TAG in str(a.reason or "")]
    assert len(full_st) == 2

    # Partial Hub idle s3: 35 docked (keep 25 -> 10 idle surplus), col_oa (0 K) needs 25 -> Hub stations 10 & builds only 15 shortfall.
    hub_small = replace(hub, ships={"s3": 35, "s16": 2})
    st_part = _state(hub_small, col_oa, raid_stats={COLONY_RESERVE_HUB_RAID_24H_META_KEY: {"by_planet": {}}})
    builds_part = plan_colony_escape_build_actions(st_part, _cfg(max_planets=2), now_ts=BASE_TS)
    assert (
        len(builds_part) == 1
        and builds_part[0].planet_id == 1
        and builds_part[0].target_level == 10
        and "backlog 15" in builds_part[0].reason
    )
    col_part15 = replace(col_oa, resources=Resources(0, 3_750_000, 0, 0))  # target 15 -> 10 idle + 5 shortfall
    st_part5 = _state(hub_small, col_part15, raid_stats={COLONY_RESERVE_HUB_RAID_24H_META_KEY: {"by_planet": {}}})
    builds_5 = plan_colony_escape_build_actions(st_part5, _cfg(max_planets=2), now_ts=BASE_TS)
    assert len(builds_5) == 1 and builds_5[0].planet_id == 1 and builds_5[0].target_level == 5


def test_stationed_convoy_roundtrip_reentry_and_hostile_abort() -> None:
    """Stationed `s3` fly convoys safely, stay accounted on return legs, re-lock at dock, and yield to P0 escape."""
    hub = _planet(1, "02:380:12", "Hub", b7=12, b8=12, b9=13, resources=Resources(0, 8_000_000, 8_000_000, 2_000_000))
    # 33 s3 landed (25 escape + 8 extra cargo s3) on rich #OA (6.0M kept incl. 100k Spice floor + 2.0M waiting cargo)
    keep_act = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=2,
        planet_coords="02:380:06",
        target_id=1,
        target_name="Metal Mine",
        target_level=30,
        cost=Resources(0, 5_900_000, 0, 0),
        missing=Resources(0, 0, 0, 0),
        reason="Keep Metal Mine 30",
        executable_now=False,
    )
    cfg_2 = _cfg(max_planets=2)
    col_landed = _planet(2, "02:380:06", "#OA", resources=Resources(0, 7_900_000, 0, 100_000), ships={"s3": 33})
    convoys = plan_hub_convoys(_state(hub, col_landed), cfg_2, existing_plan=[keep_act], now_ts=BASE_TS)
    assert len(convoys) == 1 and "8x s3" in convoys[0].reason and convoys[0].cost.metal == 2_000_000

    # Outbound/Returning convoy keeps 8 s3 counted in `covered_owned` (deficit stays 0 -> no panic rebuild/station).
    for arrow, leg in (("→", "Outbound"), ("↩", "Returning")):
        q_conv = QueueJob(
            "fleet",
            f"Transport {arrow} 02:380:12",
            detail=f"{leg} · 8x Transmitter",
            origin_coords="02:380:06",
            remaining_seconds=600.0,
        )
        col_away = replace(col_landed, resources=Resources(0, 5_900_000, 0, 100_000), ships={"s3": 25})
        res_mid = compute_colony_escape_reserves(
            _state(hub, col_away, queues=(q_conv,), raid_stats={COLONY_PEAK_MKS_24H_META_KEY: {"2": 8_000_000}}),
            cfg_2,
            now_ts=BASE_TS,
        )
        assert res_mid.deficit_by_pid[2] == 0
        assert res_mid.reserved_docked_on(2) == 25

    # Under open hostile alert, Hub convoy is blocked and P0 escape reserves stay at dock.
    alert = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Enemy Attack -> [02:380:06]",
        target_coords="02:380:06",
        remaining_seconds=120.0,
        arrival_ts=BASE_TS + 120.0,
    )
    col_under_25 = _planet(2, "02:380:06", "#OA", resources=Resources(0, 2_450_000, 0, 100_000), ships={"s3": 10})
    assert plan_hub_convoys(_state(hub, col_under_25, alerts=(alert,)), cfg_2, now_ts=BASE_TS) == []
    assert any(
        a.kind == "ESCAPE_FLIGHT" and a.planet_id == 2
        for a in plan_actions(_state(hub, col_under_25, alerts=(alert,)), config=_cfg(), now_ts=BASE_TS)
    )


def test_stacked_escape_fuel_floor_and_live_docked_p0_with_reserve_s3() -> None:
    """Stacked escape-fuel + escape-reserve: live P0 launches reserve s3 + landed hulls, convoy sizing keeps 1.5x floor."""
    from backend.planner.heuristics._escape_convoy_sizing import compute_colony_waiting_cargo_needs
    from backend.session.executor._escape_fuel_ops import resolve_live_escape_ships

    hub = _planet(1, "02:380:12", "Hub", b7=12, b8=12, b9=13, resources=Resources(0, 8_000_000, 8_000_000, 2_000_000))
    # Colony has 10 s3 docked in stale snapshot while live internalFleet already holds 25 reserve s3 + 20 s16.
    col = _planet(2, "02:380:06", "#OA", resources=Resources(0, 0, 0, 200_000), ships={"s3": 10})
    alert = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Enemy Attack -> [02:380:06]",
        target_coords="02:380:06",
        remaining_seconds=120.0,
        arrival_ts=BASE_TS + 120.0,
    )
    st_alert = _state(hub, col, alerts=(alert,))
    esc_acts = [
        a
        for a in plan_actions(st_alert, config=_cfg(), now_ts=BASE_TS)
        if a.kind == "ESCAPE_FLIGHT" and a.planet_id == 2
    ]
    assert len(esc_acts) == 1 and esc_acts[0].priority == "P0" and esc_acts[0].executable_now is True
    ex, disp = _capture_executor()
    assert ex.execute_action(object(), st_alert, esc_acts[0]).executed is True
    call = disp.calls[-1]
    assert call["all_docked_on_dispatch"] is True
    live_html = '<script>SI_TPL.fleetShips={"ship_3":25,"ship_16":20,"ship_9":5};</script>'
    assert resolve_live_escape_ships(live_html, call["ships_to_send"], all_docked_on_dispatch=True) == {
        "s3": 25,
        "s16": 20,
    }
    js_html = "<script>SI_TPL.fleetShips={ship_3: 25, 16: 20, s9: 5};</script>"
    assert resolve_live_escape_ships(js_html, call["ships_to_send"], all_docked_on_dispatch=True) == {
        "s3": 25,
        "s16": 20,
    }
    assert (
        resolve_live_escape_ships(
            "<script>SI_TPL.fleetShips={};</script>", call["ships_to_send"], all_docked_on_dispatch=True
        )
        == {}
    )

    # Convoy sizing respects escape_fuel_pad_floor_spice (250k floor suppresses 180k Spice convoy wait & extra s3).
    col_fuel = _planet(2, "02:380:06", "#OA", resources=Resources(0, 0, 0, 180_000), ships={"s3": 1})
    cfg_floor = _cfg(
        max_planets=2, hub_convoy_min_load=50_000, hub_convoy_spice_floor=10_000, escape_fuel_pad_floor_spice=250_000
    )
    st_floor = _state(hub, col_fuel)
    res_plan = compute_colony_escape_reserves(st_floor, cfg_floor, now_ts=BASE_TS)
    waiting, extra_s3, _ = compute_colony_waiting_cargo_needs(st_floor, cfg_floor, res_plan, now_ts=BASE_TS)
    assert waiting == {} and extra_s3 == {}
    assert plan_hub_convoys(st_floor, cfg_floor, now_ts=BASE_TS) == []


@pytest.mark.usefixtures("pg_dsn")
def test_live_shape_reserve_station_p1_transport_slot_priority_and_plan_eval_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live shape: P1 reserve STATION (25/25/11) uses Hub tr_res, beats P2 convoy & >=R_hi RECYCLE, respects spy/escape."""
    hub = _planet(
        1,
        "02:380:12",
        "Hub",
        b7=12,
        b8=12,
        b9=13,
        b10=12,
        resources=Resources(500_000, 8_000_000, 6_000_000, 2_000_000),
        ships={"s3": 120, "s10": 5, "s11": 80, "s16": 2},
    )
    col_37904 = _planet(
        2,
        "02:379:04",
        "#379",
        b10=5,
        resources=Resources(0, 1_500_000, 1_500_000, 100_000),
        ships={"s2": 10, "s3": 0, "s11": 40},
    )
    col_38104 = _planet(
        3,
        "02:381:04",
        "#381a",
        b10=5,
        resources=Resources(0, 200_000, 200_000, 20_000),
        ships={"s3": 0},
    )
    col_38110 = _planet(
        4,
        "02:381:10",
        "#381b",
        b10=5,
        resources=Resources(0, 200_000, 200_000, 20_000),
        ships={"s3": 0},
    )
    rs_live = {
        COLONY_PEAK_MKS_24H_META_KEY: {"2": 6_250_000, "3": 6_250_000, "4": 2_750_000},
        "slot_yardstick_history": {
            "empire": {"hi_count_24h": 10, "hi_rt_count": 10, "hi_mean_rt_h": 2.0, "r_hi": 200_000.0, "r_hi_count": 10},
            "by_planet": {
                "1": {"hi_count_24h": 10, "hi_rt_count": 10, "hi_mean_rt_h": 2.0, "r_hi": 200_000.0, "r_hi_count": 10},
                "2": {"hi_count_24h": 10, "hi_rt_count": 10, "hi_mean_rt_h": 2.0, "r_hi": 200_000.0, "r_hi_count": 10},
            },
        },
    }
    queues_10_of_12 = tuple(
        QueueJob(
            "fleet",
            f"Attack -> [02:382:{i + 1:02d}] Spacia Planet",
            detail="Outbound · 25 Transmitter",
            origin_coords="02:380:12",
            remaining_seconds=900.0 + i,
        )
        for i in range(10)
    )
    st_10 = _state(
        hub,
        col_37904,
        col_38104,
        col_38110,
        queues=queues_10_of_12,
        raid_stats=rs_live,
    )
    cfg_open = _cfg(
        planner_mode="ai_planner",
        max_planets=4,
        reserved_spy_slots=0,
        allow_raids=True,
        allow_transport=True,
        starbase_standing_save_enabled=False,
        hub_convoy_min_load=50_000,
    )
    reserve_stations = plan_colony_escape_station_actions(st_10, cfg_open, now_ts=BASE_TS)
    assert [(a.priority, a.kind, a.target_id, a.target_name) for a in reserve_stations] == [
        ("P1", "STATION", 2, "Station -> 02:379:04 25x s3"),
        ("P1", "STATION", 3, "Station -> 02:381:04 25x s3"),
        ("P1", "STATION", 4, "Station -> 02:381:10 11x s3"),
    ]
    assert all(COLONY_ESCAPE_RESERVE_TAG in a.reason for a in reserve_stations)

    convoys_379 = plan_hub_convoys(st_10, cfg_open, now_ts=BASE_TS)
    assert any(a.planet_id == 2 and a.kind == "TRANSPORT" and a.priority == "P2" for a in convoys_379)

    boosted_recycle_col = PlannedAction(
        priority="P2",
        kind="RECYCLE",
        planet_id=2,
        planet_coords="02:379:04",
        target_id=11,
        target_level=20,
        target_name="Rubble -> 02:379:08",
        reason="Harvest ~1,200,000 rubble at 02:379:08 with 20 Recycler(s) (1h 00m RT · 1,200,000 res/h)",
        executable_now=True,
    )
    hub_wait_transport = PlannedAction(
        priority="P2",
        kind="TRANSPORT",
        planet_id=1,
        planet_coords="02:380:12",
        target_id=3,
        target_name="Loan -> 02:381:04",
        reason="Build support loan to 02:381:04",
        executable_now=True,
    )
    hub_regular_station = PlannedAction(
        priority="P2",
        kind="STATION",
        planet_id=1,
        planet_coords="02:380:12",
        target_id=4,
        target_name="Station -> 02:381:10",
        reason="Regular fleet redeploy to 02:381:10",
        executable_now=True,
    )
    hub_large_raid = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=1,
        planet_coords="02:380:12",
        target_id=0,
        target_name="02:382:09",
        reason="[Large raid] 25x s3 against Spacia Planet 02:382:09",
        executable_now=True,
    )
    hub_spy = PlannedAction(
        priority="P2",
        kind="SPY",
        planet_id=1,
        planet_coords="02:380:12",
        target_name="02:382:07",
        reason="Scout Spacia 02:382:07 before raiding",
        executable_now=True,
    )
    for resv in reserve_stations:
        assert ai_tick_rank_key(resv, set(), recycle_floor_rph=200_000.0) < ai_tick_rank_key(
            boosted_recycle_col, set(), recycle_floor_rph=200_000.0
        )
        assert ai_tick_rank_key(resv, set(), recycle_floor_rph=200_000.0) < ai_tick_rank_key(
            convoys_379[0], set(), recycle_floor_rph=200_000.0
        )

    p0_esc = PlannedAction(
        priority="P0",
        kind="ESCAPE_FLIGHT",
        planet_id=1,
        planet_coords="02:380:12",
        target_name="Escape -> 02:379:04",
        reason="Hostile attack incoming",
        executable_now=True,
    )
    own_hi_rec = PlannedAction(
        priority="P2",
        kind="RECYCLE",
        planet_id=1,
        planet_coords="02:380:12",
        target_id=11,
        target_level=200,
        target_name="Rubble -> 02:379:04",
        reason="Harvest ~10,000,000 rubble at 02:379:04 with 200 Recycler(s) (1h 0m RT · 10,000,000 res/h)",
        executable_now=True,
    )
    p1_tr_ref = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=1,
        planet_coords="02:380:12",
        target_id=3,
        target_name="Loan -> 02:381:04",
        reason="P1 transport ref",
        executable_now=True,
    )
    assert (
        ai_tick_rank_key(p0_esc, set(), recycle_floor_rph=200_000.0, state=st_10)
        < ai_tick_rank_key(own_hi_rec, set(), recycle_floor_rph=200_000.0, state=st_10)
        < ai_tick_rank_key(reserve_stations[0], set(), recycle_floor_rph=200_000.0, state=st_10)
    )
    assert ai_tick_rank_key(reserve_stations[0], set(), recycle_floor_rph=200_000.0, state=st_10) == ai_tick_rank_key(
        p1_tr_ref, set(), recycle_floor_rph=200_000.0, state=st_10
    )

    cfg_path = tmp_path / "config.json"
    save_strategy_config(cfg_open, cfg_path)
    bridge = GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "esc_reserve_live.db",
    )
    try:
        bridge.ctx.observed_fleet_slots_by_pid[1] = (12, 12)
        injected = [
            hub_large_raid,
            hub_spy,
            hub_wait_transport,
            hub_regular_station,
            boosted_recycle_col,
            *convoys_379,
            *reserve_stations,
        ]
        monkeypatch.setattr(
            "backend.runtime.bridge._plan_hybrid.plan_fleet_and_attack_actions",
            lambda *_args, **_kwargs: list(injected),
        )
        monkeypatch.setattr(
            "backend.runtime.bridge._plan_hybrid.plan_ai_blast_furnace_throttles",
            lambda *_args, **_kwargs: [],
        )
        hybrid_ranked = bridge.plan_assembly.plan_hybrid_ai_actions_locked(
            st_10, {"actions": [], "steps": []}, cfg_open
        )
        fleet_order = [a for a in hybrid_ranked if a.kind in ("STATION", "TRANSPORT", "RECYCLE", "ATTACK")]
        assert [(a.priority, a.kind, a.target_id, COLONY_ESCAPE_RESERVE_TAG in a.reason) for a in fleet_order[:3]] == [
            ("P1", "STATION", 2, True),
            ("P1", "STATION", 3, True),
            ("P1", "STATION", 4, True),
        ]

        # 10/12 in flight, reserved_spy_slots=0, waiting Hub TRANSPORT & [Large raid]:
        # reserve STATIONs take the Hub's transport-reserved slot and stay ready, while regular STATION is held.
        held_open = bridge.ledgers.apply_fleet_slot_holds(st_10, hybrid_ranked, cfg=cfg_open)
        resv_open = [a for a in held_open if a.kind == "STATION" and COLONY_ESCAPE_RESERVE_TAG in a.reason]
        assert len(resv_open) == 3 and all(a.executable_now is True for a in resv_open)
        reg_open = next(a for a in held_open if a.kind == "STATION" and COLONY_ESCAPE_RESERVE_TAG not in a.reason)
        assert reg_open.executable_now is False

        # Commander drains P1 reserve STATIONs first, strictly ahead of boosted >=R_hi RECYCLE & P2 Hub convoy.
        picked: list[tuple[str, str, int | None]] = []
        attempted: set[tuple[str, int, int | None, int | None, str]] = set()
        while True:
            nxt = pick_next_ready_action(held_open, attempted, set(), is_ai_planner=True, state=st_10)
            if nxt is None:
                break
            picked.append((nxt.priority, nxt.kind, nxt.target_id))
            attempted.add(action_dedup_key(nxt))
        fleet_picks = [p for p in picked if p[1] in ("STATION", "TRANSPORT", "RECYCLE", "ATTACK")]
        assert fleet_picks[:3] == [("P1", "STATION", 2), ("P1", "STATION", 3), ("P1", "STATION", 4)]
        assert ("P2", "RECYCLE", 11) in picked and ("P2", "TRANSPORT", 1) in picked and ("P2", "ATTACK", 0) in picked
        assert picked.index(("P1", "STATION", 2)) < picked.index(("P2", "RECYCLE", 11))
        assert picked.index(("P1", "STATION", 2)) < picked.index(("P2", "TRANSPORT", 1))
        assert picked.index(("P1", "STATION", 2)) < picked.index(("P2", "ATTACK", 0))

        # 10/12 with reserved_spy_slots=1: Spy probes reserve still holds reserve STATIONs and records in sample.
        cfg_spy = replace(cfg_open, reserved_spy_slots=1)
        held_spy = bridge.ledgers.apply_fleet_slot_holds(st_10, hybrid_ranked, cfg=cfg_spy)
        resv_spy = [a for a in held_spy if a.kind == "STATION" and COLONY_ESCAPE_RESERVE_TAG in a.reason]
        assert len(resv_spy) == 3
        assert all(not a.executable_now and "Spy probes" in a.reason for a in resv_spy)
        sample_spy = build_plan_eval_sample(
            st_10, held_spy, fleet_slot_limits={1: 12, 2: 5, 3: 5, 4: 5}, config=cfg_spy, now_ts=BASE_TS
        )
        assert sample_spy["empire"]["fleet_actions"]["escape_reserve_station"] == {
            "n": 3,
            "ready": 0,
            "holds": {"fleet slot reserved for spy probes": 3},
        }
        assert sample_spy["empire"]["escape_reserve"]["station"]["n"] == 3
        assert sample_spy["empire"]["escape_reserve"]["station"]["holds"] == {"fleet slot reserved for spy probes": 3}

        # 11/12 with reserved_spy_slots=0: permanent starbase escape slot still holds reserve STATIONs and records.
        st_11 = replace(
            st_10,
            active_queues=(
                *queues_10_of_12,
                QueueJob(
                    "fleet",
                    "Attack -> [02:382:15] Spacia Planet",
                    detail="Outbound · 25 Transmitter",
                    origin_coords="02:380:12",
                    remaining_seconds=950.0,
                ),
            ),
        )
        held_esc = bridge.ledgers.apply_fleet_slot_holds(st_11, hybrid_ranked, cfg=cfg_open)
        resv_esc = [a for a in held_esc if a.kind == "STATION" and COLONY_ESCAPE_RESERVE_TAG in a.reason]
        assert len(resv_esc) == 3
        assert all(not a.executable_now and "starbase escape" in a.reason for a in resv_esc)
        sample_esc = build_plan_eval_sample(
            st_11, held_esc, fleet_slot_limits={1: 12, 2: 5, 3: 5, 4: 5}, config=cfg_open, now_ts=BASE_TS
        )
        assert sample_esc["empire"]["fleet_actions"]["escape_reserve_station"] == {
            "n": 3,
            "ready": 0,
            "holds": {"fleet slot reserved for starbase escape": 3},
        }
        assert sample_esc["empire"]["escape_reserve"]["station"]["n"] == 3
        assert sample_esc["empire"]["escape_reserve"]["station"]["holds"] == {
            "fleet slot reserved for starbase escape": 3
        }

        # Yield to ready high-value RECYCLE at an own-planet field: held at 10/12 (1 non-escape free),
        # and picked strictly after own-planet RECYCLE & before non-own RECYCLE >= R_hi at 9/12 (2 free).
        held_own_10 = bridge.ledgers.apply_fleet_slot_holds(st_10, [*reserve_stations, own_hi_rec], cfg=cfg_open)
        assert held_own_10[-1].executable_now is True
        assert all(
            not a.executable_now and "higher-yield recycle flight leaves first" in a.reason.lower()
            for a in held_own_10[:-1]
        )
        st_9 = replace(st_10, active_queues=queues_10_of_12[:9])
        held_own_9 = bridge.ledgers.apply_fleet_slot_holds(
            st_9, [*reserve_stations, own_hi_rec, boosted_recycle_col, *convoys_379], cfg=cfg_open
        )
        assert all(a.executable_now for a in held_own_9[:4])
        own_picks: list[tuple[str, str]] = []
        own_attempted: set[tuple[str, int, int | None, int | None, str]] = set()
        while True:
            nxt_o = pick_next_ready_action(held_own_9, own_attempted, set(), is_ai_planner=True, state=st_9)
            if nxt_o is None:
                break
            own_picks.append((nxt_o.kind, nxt_o.target_name))
            own_attempted.add(action_dedup_key(nxt_o))
        assert own_picks[0] == ("RECYCLE", "Rubble -> 02:379:04")
        assert own_picks[1] == ("STATION", "Station -> 02:379:04 25x s3")
        assert own_picks.index(("STATION", "Station -> 02:379:04 25x s3")) < own_picks.index(
            ("RECYCLE", "Rubble -> 02:379:08")
        )

        # P1 reserve STATION ties with P1 TRANSPORT and stays ahead of promoted P1 ACTIVATE_TRANSMITTER
        # in both AI rank key and heuristic plan assembly (`plan_band_subrank`).
        p1_tm = PlannedAction(
            priority="P1",
            kind="ACTIVATE_TRANSMITTER",
            planet_id=st_9.planets[0].planet_id,
            planet_coords=st_9.planets[0].coords,
            target_name="Interdimensional Transmitter",
            reason="Collect Command Central daily bonus [3x yield day]",
            executable_now=True,
        )
        assert (
            ai_tick_rank_key(own_hi_rec, set(), state=st_9)
            < ai_tick_rank_key(reserve_stations[0], set(), state=st_9)
            < ai_tick_rank_key(p1_tm, set(), state=st_9)
            < ai_tick_rank_key(boosted_recycle_col, set(), state=st_9)
        )
        p1_tr = replace(convoys_379[0], priority="P1")
        assert (
            ai_tick_rank_key(reserve_stations[0], set(), state=st_9)[:3]
            == (ai_tick_rank_key(p1_tr, set(), state=st_9)[:3])
        )
        tm_plan = plan_actions(
            st_9,
            config=replace(cfg_open, allow_transmitter=True),
            transmitter_status={"due": True, "yield_multiplier": 3, "free_spins_remaining": 25, "spendable_spins": 25},
            now_ts=BASE_TS,
        )
        tm_resv_idx = next(
            i for i, a in enumerate(tm_plan) if a.kind == "STATION" and COLONY_ESCAPE_RESERVE_TAG in a.reason
        )
        tm_spin_idx = next(i for i, a in enumerate(tm_plan) if a.kind == "ACTIVATE_TRANSMITTER" and a.priority == "P1")
        assert tm_resv_idx < tm_spin_idx
    finally:
        bridge.close()


def test_hub_draws_idle_docked_s3_before_ordering_under_stale_raid_peak_and_inflight_attacks() -> None:
    """Hub draws colony escape reserves from idle docked `s3` before any `BUILD_SHIP` even after stale 24h raid peaks."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="esc_resv_stale", from_template=True)
    engine = create_engine(dsn)
    try:
        with Session(engine) as session:
            # Stale 18h-ago high-concurrency wave (peak_concurrent_s3=220) + smaller 12h wave (peak=80).
            stale_rows = [
                ActionHistory(
                    ts=BASE_TS - 18.0 * 3600.0 + idx * 120.0,
                    source="commander",
                    command="attack",
                    priority="P2",
                    kind="ATTACK",
                    planet_id=1,
                    planet_coords="02:380:12",
                    target_id=0,
                    target_name=f"02:15{idx}:15",
                    reason="Raid [Fleet: 55x s3]",
                    executed=1,
                    dry_run=0,
                    message="Dispatched attack (55x s3)",
                    details_json='{"origin_planet_id": 1, "ships": {"s3": 55}, "flight_seconds_round_trip": 43200}',
                )
                for idx in range(4)
            ]
            recent_rows = [
                ActionHistory(
                    ts=BASE_TS - 2.0 * 3600.0 + idx * 60.0,
                    source="commander",
                    command="attack",
                    priority="P2",
                    kind="ATTACK",
                    planet_id=1,
                    planet_coords="02:380:12",
                    target_id=0,
                    target_name=f"02:20{idx}:12",
                    reason="Raid [Fleet: 20x s3]",
                    executed=1,
                    dry_run=0,
                    message="Dispatched attack (20x s3)",
                    details_json='{"origin_planet_id": 1, "ships": {"s3": 20}, "flight_seconds_round_trip": 36000}',
                )
                for idx in range(4)
            ]
            session.add_all([*stale_rows, *recent_rows])
            session.commit()
            rs_db = query_raid_stats_detailed(session, now=BASE_TS)
    finally:
        engine.dispose()

    hr = rs_db[COLONY_RESERVE_HUB_RAID_24H_META_KEY]["by_planet"]["1"]
    assert hr["peak_concurrent_s3"] == 220
    assert hr["recent_peak_concurrent_s3"] == 80

    # Hub has 360 docked `s3` + 80 active on in-flight `ATTACK` queues, while colonies need 55 (17+25+12+1) + cargo helper.
    hub = _planet(
        1,
        "02:380:12",
        "Hub",
        b7=12,
        b8=12,
        b9=13,
        resources=Resources(500_000, 8_000_000, 6_000_000, 2_000_000),
        ships={"s3": 360, "s16": 2},
    )
    col_tb = _planet(2, "02:380:06", "#TB", b9=8, resources=Resources(0, 6_250_000, 0, 0), ships={"s3": 0})
    col_def = _planet(3, "02:378:08", "Colony", b9=8, resources=Resources(0, 6_250_000, 0, 0), ships={"s3": 0})
    col_small = _planet(4, "02:382:04", "Col2", b9=8, resources=Resources(0, 3_000_000, 0, 0), ships={"s3": 0})
    col_cargo = _planet(5, "02:379:06", "#TG", b9=8, resources=Resources(0, 12_000_000, 0, 0), ships={"s3": 25})
    inflight_raids = (
        QueueJob(
            "fleet",
            "Attack ↩ [02:200:12] Spacia Planet",
            detail="Returning · 20 Transmitter",
            origin_coords="02:380:12",
            remaining_seconds=3600.0,
        ),
        QueueJob(
            "fleet",
            "Attack -> [02:201:12] Spacia Planet",
            detail="Outbound · 60 Transmitter",
            origin_coords="02:380:12",
            remaining_seconds=5400.0,
        ),
        QueueJob(
            "fleet",
            "Station → [02:380:06] #TB Planet",
            detail="Outbound · 8 Transmitter",
            origin_coords="02:380:12",
            remaining_seconds=900.0,
        ),
    )
    rs_full = {
        **rs_db,
        "hub_lender_inflow": {"by_planet": {"1": {"kryptonite_per_h": 1_000_000}}},
    }
    st_live = _state(hub, col_tb, col_def, col_small, col_cargo, queues=inflight_raids, raid_stats=rs_full)
    cfg = _cfg(max_planets=5)
    plan = compute_colony_escape_reserves(st_live, cfg, now_ts=BASE_TS)
    # 80 recent peak -> 100 target minus 80 in-flight ATTACK `s3` -> clamped to HUB_RAID_KEEP_FLOOR_S3 (25).
    assert plan.hub_raid_keep_s3 == HUB_RAID_KEEP_FLOOR_S3
    assert plan.hub_staged_s3 == 54  # (25-8=17) + 25 + 12; col_cargo already 25/25
    assert plan_colony_escape_build_actions(st_live, cfg, now_ts=BASE_TS) == []
    st_acts = plan_colony_escape_station_actions(st_live, cfg, now_ts=BASE_TS)
    p1_resv = [a for a in st_acts if is_p1_colony_escape_reserve_station(a)]
    p2_cargo = [a for a in st_acts if not is_p1_colony_escape_reserve_station(a)]
    assert {a.target_id: a.priority for a in st_acts} == {2: "P1", 3: "P1", 4: "P1", 5: "P2"}
    assert sum(1 for a in p1_resv) == 3
    assert len(p2_cargo) == 1 and "+cargo" not in p2_cargo[0].reason and "cargo s3" in p2_cargo[0].reason

    # Adversarial extreme: even when recent peak exceeds docked stock (`keep=375`, `0` in-flight -> `idle_surplus=0`),
    # P0 escape deficits still draw from idle docked `s3` above HUB_RAID_KEEP_FLOOR_S3 (no BUILD_SHIP, 0 Pass-2 cargo).
    rs_spike = {
        COLONY_RESERVE_HUB_RAID_24H_META_KEY: {
            "by_planet": {
                "1": {"peak_concurrent_s3": 300, "recent_peak_concurrent_s3": 300, "recent_max_single_s3": 80}
            }
        }
    }
    st_spike = _state(replace(hub, ships={"s3": 310}), col_def, col_cargo, raid_stats=rs_spike)
    plan_spike = compute_colony_escape_reserves(st_spike, _cfg(max_planets=3), now_ts=BASE_TS)
    assert plan_spike.hub_raid_keep_s3 == 375 and plan_spike.hub_idle_surplus_s3 == 0
    assert plan_spike.hub_staged_s3 == 25
    assert plan_colony_escape_build_actions(st_spike, _cfg(max_planets=3), now_ts=BASE_TS) == []
    spike_st = plan_colony_escape_station_actions(st_spike, _cfg(max_planets=3), now_ts=BASE_TS)
    assert len(spike_st) == 1 and spike_st[0].target_id == 3 and "25x s3" in spike_st[0].reason

    # Existing P1 hub transport commitment reduces uncommitted idle stock before BUILD_SHIP shortfall calculation.
    st_small = _state(
        replace(hub, ships={"s3": 35}), col_def, raid_stats={COLONY_RESERVE_HUB_RAID_24H_META_KEY: {"by_planet": {}}}
    )
    p1_hub_tr = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=1,
        planet_coords="02:380:12",
        target_id=5,
        target_name="02:379:06",
        reason="Urgent supply via 30x s3",
        executable_now=True,
    )
    builds_committed = plan_colony_escape_build_actions(
        st_small, _cfg(max_planets=2), existing_plan=[p1_hub_tr], now_ts=BASE_TS
    )
    assert len(builds_committed) == 1 and "backlog 20" in builds_committed[0].reason
