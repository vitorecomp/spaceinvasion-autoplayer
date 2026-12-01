"""Unit and PG tests for Far Reach Step 2: G1+G3 targeted Spacia views, staging, net/Tx-h ranking, refill cadence."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import time
from unittest import mock

import pytest

from backend.combat.spacia_cadence import (
    SPACIA_CADENCE_HOLD_TAG,
    compute_net_loot_per_tx_hour,
    spacia_multi_attack_supported,
)
from backend.core.action_priority import ai_tick_rank_key
from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.hub_drain import is_hub_surplus_recycler_station, is_hub_surplus_station_ready
from backend.core.page_purpose import (
    PAGE_LEDGER,
    RANK_ACTION,
    export_targeted_spacia_views,
    galaxy_views_snapshot,
    note_galaxy_views,
    page_purpose,
    seed_targeted_spacia_views,
    targeted_spacia_views_since,
)
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
)
from backend.db.models.intel import SpyReportRecord
from backend.db.models.messages import BattleReport
from backend.db.queries import query_raid_stats_detailed, query_spacia_refill_rph_by_coords
from backend.db.session import DatabaseEngine, db_uow
from backend.parsing.models import GalaxySlot
from backend.planner.heuristics import plan_actions
from backend.planner.heuristics.transport_station import plan_interplanet_stationing
from backend.runtime.bridge import GameApiBridge
from backend.session.auth import AntiBotChallengeError
from backend.session.client.galaxy import GalaxyNavigator
from backend.runtime.bridge._boot_probation_caches import hydrate_aux_caches, serialize_aux_and_sync_fields
from backend.runtime.bridge._sweep_modes import query_strategic_plan_for_ctx
from backend.runtime.bridge._sweep_worker import pick_due_worker_sweep_mode_locked
from backend.runtime.bridge._targeted_spacia_guard import (
    evaluate_targeted_spacia_blocked_locked,
    targeted_spacia_views_remaining,
)
from scripts._mission_scoreboard_metrics import Period, gate_economics_summary
from scripts._mission_scoreboard_targeted import (
    format_galaxy_views_day_line,
    galaxy_views_for_period,
    normalize_galaxy_view_kind,
)

T0: float = 1_796_200_000.0


def _planet(
    pid: int,
    coords: str,
    *,
    name: str | None = None,
    planet_type: str = "normal",
    s3: int = 0,
    s10: int = 0,
    b8: int = 8,
    b10: int = 8,
    res: Resources | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name or f"P{pid}",
        coords=coords,
        planet_type=planet_type,
        temperature=20,
        fields_used=60,
        fields_max=320,
        resources=res or Resources(40_000, 40_000, 40_000, 40_000),
        storage=Resources(10_000_000, 10_000_000, 10_000_000, 10_000_000),
        energy=EnergyBalance(500, 200),
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 15, "b8": b8, "b10": b10},
        ships={"s3": s3, "s10": s10},
    )


def _render_galaxy_html(galaxy: int, system: int) -> str:
    return (
        f'<html><body><textarea id="json-element">{{"position": {{"galaxy": {galaxy}, "system": {system}}}, '
        f'"planets": {{"1": {{"pla": 1, "uid": 2, "name": "Spacia", "uname": "Spacia", "temperature": 25}}}}}}'
        "</textarea></body></html>"
    )


def test_step2_config_defaults_and_g1_g3_no_blind_sweep(pg_dsn: str, tmp_path: Path) -> None:
    cfg = StrategyConfig(allow_galaxy_scan=True)
    assert cfg.strategic_sweep_min_spacia == 1
    assert cfg.targeted_spacia_sweep_max_views_per_hour == 12
    assert cfg.targeted_spacia_sweep_max_views_per_day == 120
    assert cfg.targeted_spacia_max_galaxy_delta == 1

    cfg_path = tmp_path / "cfg.json"
    save_strategy_config(cfg, cfg_path)
    bridge = GameApiBridge(debug_port=9222, config_path=cfg_path, db_path=pg_dsn, log_dir=None)
    try:
        bridge.ctx.last_state = GameState(
            31, 7, "cmdr", T0, (_planet(1, "02:380:12", s3=100, s10=50),), active_planet_id=1
        )
        old = T0 - 7200.0
        # Seed known Spacia in G1, G3 (delta=1), G4 (delta=2), and a non-Spacia inactive in G3:099 (must NOT blind sweep).
        assert bridge.ctx.db is not None
        for gal, sys_num, is_sp in ((1, 10, True), (3, 20, True), (4, 30, True), (3, 99, False)):
            slot = GalaxySlot(
                coords=f"{gal:02d}:{sys_num:03d}:05",
                position=5,
                name="Spacia" if is_sp else "OldCol",
                owner="Spacia" if is_sp else "Sleepy",
                status_color="yellow",
                is_spacia=is_sp,
            )
            bridge.ctx.db.record_galaxy_scan(gal, sys_num, [slot], ts=old)
            bridge.ctx.db.record_galaxy_slots([slot], ts=old)
        plan = query_strategic_plan_for_ctx(bridge.ctx, now_ts=T0)
        picked = {it["sector"] for it in plan["selected_sectors"]}
        assert picked == {"01:010", "03:020"}
    finally:
        bridge.close()


def test_targeted_spacia_guards_quiet_probation_alert_caps_and_persistence(pg_dsn: str, tmp_path: Path) -> None:
    PAGE_LEDGER.reset()
    cfg_path = tmp_path / "cfg.json"
    save_strategy_config(
        StrategyConfig(
            allow_galaxy_scan=True,
            home_galaxy_sweeps_per_day=0,
            gate_probation_minutes=10,
            targeted_spacia_sweep_max_views_per_hour=2,
            targeted_spacia_sweep_max_views_per_day=3,
        ),
        cfg_path,
    )
    bridge = GameApiBridge(debug_port=9222, config_path=cfg_path, db_path=pg_dsn, log_dir=None)
    try:
        ctx = bridge.ctx
        ctx.last_state = GameState(31, 7, "cmdr", T0, (_planet(1, "02:380:12", s3=100, s10=50),), active_planet_id=1)
        assert ctx.db is not None
        now_real = time.time()
        for sys_num in (11, 12, 13, 14):
            slot = GalaxySlot(
                coords=f"03:{sys_num:03d}:05",
                position=5,
                name="Spacia",
                owner="Spacia",
                status_color="yellow",
                is_spacia=True,
            )
            ctx.db.record_galaxy_scan(3, sys_num, [slot], ts=now_real - 7200.0)
            ctx.db.record_galaxy_slots([slot], ts=now_real - 7200.0)

        # 1. Boot probation active right at bridge start -> 0 targeted views allowed.
        blk_boot, rsn_boot, _ = evaluate_targeted_spacia_blocked_locked(ctx, now_ts=now_real)
        assert blk_boot and "boot probation" in rsn_boot.lower()
        assert pick_due_worker_sweep_mode_locked(ctx, {}, now_ts=now_real) is None

        # Move past the 10m post-boot probation window using post_boot_ts = now_real + 700.0.
        post_boot_ts = now_real + 700.0
        # 2. Gate probation -> 0 targeted views allowed via real _lifecycle_gates state.
        from backend.runtime.bridge._lifecycle_gates import set_last_gate_cleared_ts

        set_last_gate_cleared_ts(ctx, post_boot_ts - 60.0)
        assert evaluate_targeted_spacia_blocked_locked(ctx, now_ts=post_boot_ts)[0] is True
        set_last_gate_cleared_ts(ctx, 0.0)

        # 3. Operator quiet hours -> 0 targeted views allowed.
        ctx.strategy_config = StrategyConfig(
            allow_galaxy_scan=True,
            home_galaxy_sweeps_per_day=0,
            gate_probation_minutes=0,
            operator_quiet_hours_utc="00:00-23:59",
            targeted_spacia_sweep_max_views_per_hour=2,
            targeted_spacia_sweep_max_views_per_day=3,
        )
        assert evaluate_targeted_spacia_blocked_locked(ctx, now_ts=post_boot_ts)[0] is True

        # 4. Open hostile alert -> 0 targeted views allowed.
        ctx.strategy_config = StrategyConfig(
            allow_galaxy_scan=True,
            home_galaxy_sweeps_per_day=0,
            gate_probation_minutes=0,
            targeted_spacia_sweep_max_views_per_hour=2,
            targeted_spacia_sweep_max_views_per_day=3,
        )
        ctx.last_state = GameState(
            31,
            7,
            "cmdr",
            post_boot_ts,
            (_planet(1, "02:380:12", s3=100, s10=50),),
            active_planet_id=1,
            fleet_alerts=(
                FleetAlert(
                    mission="ATTACK",
                    hostile=True,
                    summary="Attack incoming",
                    target_coords="02:380:12",
                    remaining_seconds=1200,
                    arrival_ts=post_boot_ts + 1200.0,
                ),
            ),
        )
        blk_alt, rsn_alt, _ = evaluate_targeted_spacia_blocked_locked(ctx, now_ts=post_boot_ts)
        assert blk_alt and "hostile" in rsn_alt.lower()
        assert pick_due_worker_sweep_mode_locked(ctx, {}, now_ts=post_boot_ts) is None
        ctx.last_state = GameState(31, 7, "cmdr", post_boot_ts, (_planet(1, "02:380:12"),), active_planet_id=1)

        # 5. Hourly cap (2/h) and Daily cap (3/d) + boot persistence round-trip.
        seed_targeted_spacia_views([post_boot_ts - 120.0, post_boot_ts - 60.0], now_ts=post_boot_ts)
        assert targeted_spacia_views_remaining(ctx, now_ts=post_boot_ts)[0] == 0
        blk_hr, rsn_hr, _ = evaluate_targeted_spacia_blocked_locked(ctx, now_ts=post_boot_ts)
        assert blk_hr and "hourly cap" in rsn_hr.lower()
        assert pick_due_worker_sweep_mode_locked(ctx, {}, now_ts=post_boot_ts) is None

        # Two hours later: hourly cap resets, 1/3 daily slot left.
        later = post_boot_ts + 7200.0
        assert targeted_spacia_views_remaining(ctx, now_ts=later)[0] == 1
        seed_targeted_spacia_views([later - 30.0], now_ts=later)
        exported = serialize_aux_and_sync_fields(ctx, now_wall=later, now_mono=time.monotonic(), snap_wall=later)
        assert len(export_targeted_spacia_views(now_ts=later)) == 3
        PAGE_LEDGER.reset()
        hydrate_aux_caches(ctx, exported, now_wall=later)
        assert targeted_spacia_views_since(later - 86400.0, now_ts=later) == 3
        blk_day, rsn_day, _ = evaluate_targeted_spacia_blocked_locked(ctx, now_ts=later)
        assert blk_day and "daily cap" in rsn_day.lower()
    finally:
        PAGE_LEDGER.reset()
        bridge.close()


def test_targeted_spacia_page_purpose_and_scoreboard_checks_per_100(pg_dsn: str, tmp_path: Path) -> None:
    PAGE_LEDGER.reset()
    cfg_path = tmp_path / "cfg.json"
    save_strategy_config(
        StrategyConfig(
            allow_galaxy_scan=True,
            targeted_spacia_max_galaxy_delta=1,
            strategic_sweep_min_spacia=1,
        ),
        cfg_path,
    )

    class _FakeSweepClient:
        last_galaxy_nav_method = "direct"
        last_galaxy_max_galaxies = 14

        def __enter__(self) -> _FakeSweepClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def ensure_in_game(self, priority: str = "normal") -> None:
            return None

        def step_galaxy_system(
            self, *, galaxy: int, system: int, pace: bool = False, priority: str = "normal", on_intermediate_page=None
        ) -> tuple[str, int, int]:
            _ = (pace, priority, on_intermediate_page)
            note_galaxy_views(1)
            return _render_galaxy_html(galaxy, system), int(galaxy), int(system)

    bridge = GameApiBridge(
        debug_port=9222,
        config_path=cfg_path,
        db_path=pg_dsn,
        log_dir=None,
        client_factory=lambda _port: _FakeSweepClient(),
        ensure_session_fn=lambda: None,
    )
    try:
        now_real = time.time()
        bridge.ctx.last_state = GameState(
            31, 7, "cmdr", now_real, (_planet(1, "02:380:12", s3=10, s10=10),), active_planet_id=1
        )
        assert bridge.ctx.db is not None
        slot = GalaxySlot(
            coords="03:044:08", position=8, name="Spacia", owner="Spacia", status_color="yellow", is_spacia=True
        )
        bridge.ctx.db.record_galaxy_scan(3, 44, [slot], ts=now_real - 7200.0)
        bridge.ctx.db.record_galaxy_slots([slot], ts=now_real - 7200.0)

        res = bridge.run_galaxy_sweep(mode="strategic", delay_range=(0.0, 0.0), manual=True)
        assert res["executed"] is True
        gv_snap = galaxy_views_snapshot()
        assert gv_snap["by_purpose"].get("targeted_spacia") == 1
        assert targeted_spacia_views_since(0.0, now_ts=time.time() + 10.0) == 1
    finally:
        PAGE_LEDGER.reset()
        bridge.close()

    assert normalize_galaxy_view_kind("targeted_spacia") == "targeted_spacia"
    p = Period("d1", 1000.0, 87_400.0)
    gv_samples = [
        (1500.0, "b1", {"targeted_spacia": 0.0, "galaxy": 0.0}),
        (2000.0, "b1", {"targeted_spacia": 50.0, "galaxy": 10.0}),
    ]
    gv = galaxy_views_for_period(gv_samples, p, gates_detected=2)
    assert gv["targeted_views"] == 50.0
    assert gv["checks_per_100_targeted_views"] == 4.0
    assert "4.00 checks/100 targeted" in format_galaxy_views_day_line(gv, lambda v, digits=0: f"{float(v):.{digits}f}")
    pg_samples = [
        (1500.0, "b1", {"targeted_spacia": 0.0, "overview": 0.0}),
        (2000.0, "b1", {"targeted_spacia": 50.0, "overview": 50.0}),
    ]
    ge = gate_economics_summary(
        pg_samples,
        [],
        [(3000.0, 3600.0, True)],
        [3650.0],
        [(2000.0, 10_000.0, 0.0), (5600.0, 10_000.0, 0.0)],
        [],
        since=1000.0,
        until=87_400.0,
    )
    assert ge["targeted_views"] == 50.0
    assert ge["checks_per_100_targeted_views"] == 2.0


def test_probe_stationing_and_dynamic_s3_staging_and_colony_loot_retention() -> None:
    hub = _planet(1, "02:380:12", name="Hub", s3=450, s10=851, b10=12, res=Resources(50_000, 50_000, 50_000, 50_000))
    # Funded step colony C1 holds raid loot for its own build; C2 has no step and convoys surplus to Hub.
    c1 = _planet(2, "02:200:05", name="C1", s3=2, s10=0, b10=10, res=Resources(80_000, 80_000, 80_000, 40_000))
    c2 = _planet(3, "02:201:05", name="C2", s3=10, s10=0, b10=10, res=Resources(90_000, 90_000, 90_000, 40_000))
    c3 = _planet(4, "02:202:05", name="C3", s3=0, s10=0, b10=10)
    rk_parked = _planet(5, "02:390:09", name="[RK] Raid Col", planet_type="raid", s3=0, s10=0, b10=6)
    day_now = 1_796_212_800.0  # 12:00 UTC daytime
    cfg = StrategyConfig(allow_transport=True, allow_multi_planet=True, allow_raids=True, allow_shipyard=False)

    # 6 large raid targets exceeding 4x25=100 s3 so s3 seed cap scales up dynamically.
    raid_targets = [
        {
            "coords": f"03:0{i}0:05",
            "is_spacia": True,
            "status_color": "yellow",
            "is_inactive": True,
            "has_spy_intel": True,
            "last_spied_ts": day_now - 300.0,
            "resources": {"pig_iron": 2_000_000, "metal": 2_000_000, "kryptonite": 2_000_000, "spice": 2_000_000},
            "fleet": {},
            "defense": {},
        }
        for i in range(1, 7)
    ]
    st = GameState(
        31,
        7,
        "cmdr",
        day_now,
        (hub, c1, c2, c3, rk_parked),
        active_planet_id=1,
        raid_targets=tuple(raid_targets),
        specs={"miner": 4},
    )
    existing = [
        PlannedAction(
            priority="P1",
            kind="BUILD",
            planet_id=2,
            planet_coords=c1.coords,
            target_id=1,
            target_level=16,
            target_name="Pig iron",
            cost=Resources(80_000, 80_000, 80_000, 35_000),
            reason="Funded build on colony",
            executable_now=True,
        )
    ]
    stations = plan_interplanet_stationing(st, cfg, existing_plan=existing, now_ts=day_now)
    s10_targets = {a.target_id for a in stations if a.kind == "STATION" and "s10" in a.target_name}
    s3_actions = [a for a in stations if a.kind == "STATION" and "s3" in a.target_name]
    assert s10_targets
    assert 5 not in s10_targets
    assert all(a.target_id != 5 for a in s3_actions)
    assert s3_actions

    # Colony loot retention check through full plan_actions (C1 keeps loot for its own needs; C2 ships surplus to Hub).
    hub_sb = _planet(
        1,
        "02:380:12",
        name="Hub",
        s3=450,
        s10=851,
        b8=13,
        b10=13,
        res=Resources(2_500_000, 2_500_000, 2_500_000, 2_500_000),
    )
    hub_b = dict(hub_sb.buildings)
    hub_b["b7"] = 13
    hub_b.update({"b1": 24, "b2": 24, "b3": 24, "b4": 24})
    hub_sb = PlanetState(
        planet_id=hub_sb.planet_id,
        name=hub_sb.name,
        coords=hub_sb.coords,
        planet_type=hub_sb.planet_type,
        temperature=hub_sb.temperature,
        fields_used=hub_sb.fields_used,
        fields_max=hub_sb.fields_max,
        resources=hub_sb.resources,
        storage=hub_sb.storage,
        energy=hub_sb.energy,
        buildings=hub_b,
        ships=hub_sb.ships,
    )
    c1_loot = _planet(
        2, "02:200:05", name="C1", s3=80, s10=10, b10=10, res=Resources(300_000, 300_000, 300_000, 150_000)
    )
    c2_loot = _planet(
        3, "02:201:05", name="C2", s3=80, s10=10, b10=10, res=Resources(3_000_000, 3_000_000, 3_000_000, 2_000_000)
    )
    st_loot = GameState(
        31,
        7,
        "cmdr",
        day_now,
        (hub_sb, c1_loot, c2_loot, c3, rk_parked),
        active_planet_id=1,
        raid_targets=(),
        specs={"miner": 4},
    )
    full_plan = plan_actions(st_loot, config=cfg, now_ts=day_now)
    c1_outbound = [a for a in full_plan if a.kind == "TRANSPORT" and a.planet_id == 2]
    c2_to_hub = [a for a in full_plan if a.kind == "TRANSPORT" and a.planet_id == 3 and a.target_id == 1]
    assert not c1_outbound
    assert c2_to_hub


def test_net_tx_h_ranking_and_spacia_1_per_day_refill_gate(pg_dsn: str) -> None:
    high_net = compute_net_loot_per_tx_hour(
        1_400_000.0,
        {"s3": 40},
        origin_coords="02:200:05",
        target_coords="03:200:08",
        flight_s=3600.0,
        page_cost_res=5_000.0,
    )
    low_net = compute_net_loot_per_tx_hour(
        1_400_000.0,
        {"s3": 40},
        origin_coords="02:200:05",
        target_coords="03:399:08",
        flight_s=7200.0,
        page_cost_res=5_000.0,
    )
    assert high_net > low_net

    # Populate PG with 2 SpyReports + 1 BattleReport to measure Spacia refill RPH accurately.
    with DatabaseEngine.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as db:
        with db_uow(db) as sess:
            sess.add_all(
                [
                    SpyReportRecord(
                        ts=T0 - 10 * 3600.0,
                        target_coords="03:020:05",
                        is_spacia=1,
                        pig_iron=500_000,
                        metal=500_000,
                        kryptonite=500_000,
                        spice=500_000,
                    ),
                    BattleReport(
                        ts=T0 - 8 * 3600.0,
                        msg_uid="b-spacia-1",
                        target_coords="03:020:05",
                        outcome="win",
                        pig_iron=250_000,
                        metal=250_000,
                        kryptonite=250_000,
                        spice=250_000,
                    ),
                    SpyReportRecord(
                        ts=T0 - 2 * 3600.0,
                        target_coords="03:020:05",
                        is_spacia=1,
                        pig_iron=1_250_000,
                        metal=1_250_000,
                        kryptonite=1_250_000,
                        spice=1_250_000,
                    ),
                ]
            )
            sess.flush()
            refill_map = query_spacia_refill_rph_by_coords(sess, now=T0)
            assert abs(refill_map["03:020:05"] - 500_000.0) < 10.0
            stats = query_raid_stats_detailed(sess, now=T0, include_telemetry_summary=False)
            assert "spacia_refill_rph_by_coords" in stats

    # Planner cadence test: Spacia already raided 1x today -> held when no refill, unlocked when refill supports it.
    origin = _planet(1, "02:020:05", s3=100, s10=10, b10=12)
    t_fast = {
        "coords": "03:020:05",
        "is_spacia": True,
        "status_color": "yellow",
        "is_inactive": True,
        "has_spy_intel": True,
        "last_spied_ts": T0 - 300.0,
        "resources": {"pig_iron": 350_000, "metal": 350_000, "kryptonite": 350_000, "spice": 350_000},
        "fleet": {},
        "defense": {},
    }
    t_far = {
        "coords": "03:300:05",
        "is_spacia": True,
        "status_color": "yellow",
        "is_inactive": True,
        "has_spy_intel": True,
        "last_spied_ts": T0 - 300.0,
        "resources": {"pig_iron": 350_000, "metal": 350_000, "kryptonite": 350_000, "spice": 350_000},
        "fleet": {},
        "defense": {},
    }
    cfg = StrategyConfig(allow_raids=True, allow_transport=False, allow_shipyard=False)
    st = GameState(31, 7, "cmdr", T0, (origin,), active_planet_id=1, raid_targets=(t_fast, t_far))
    ranked_acts = [a for a in plan_actions(st, config=cfg, now_ts=T0) if a.kind == "ATTACK"]
    assert len(ranked_acts) == 2
    assert "03:020:05" in ranked_acts[0].target_name

    # After 1 raid in last 24h on 03:020:05: without measured refill -> held on 2nd raid.
    hist_one = [{"target_coords": "03:020:05", "attacked_ts": T0 - 7200.0, "is_exempt": False, "outcome": "win"}]
    stats_no_refill = {"history": hist_one, "spacia_refill_rph_by_coords": {}}
    acts_held = [
        a
        for a in plan_actions(st, config=cfg, raid_stats=stats_no_refill, now_ts=T0)
        if a.kind == "ATTACK" and "03:020:05" in a.target_name
    ]
    assert acts_held and acts_held[0].executable_now is False
    assert SPACIA_CADENCE_HOLD_TAG in acts_held[0].reason

    # With strong measured refill on 03:020:05 -> unlocked; low measured refill stays held.
    stats_hi = {"history": hist_one, "spacia_refill_rph_by_coords": {"03:020:05": 500_000.0}}
    acts_ok = [
        a
        for a in plan_actions(st, config=cfg, raid_stats=stats_hi, now_ts=T0)
        if a.kind == "ATTACK" and "03:020:05" in a.target_name
    ]
    assert acts_ok and acts_ok[0].executable_now is True
    assert not spacia_multi_attack_supported(
        is_spacia=True,
        attacks_24h=1,
        target_coords="03:020:05",
        spacia_refill_rph={"03:020:05": 100.0},
        ref_plunder_pct=50,
        flight_s=7200.0,
        ships={"s3": 40},
        origin_coords="02:020:05",
        page_cost_res=10_000.0,
        rph_floor=50_000.0,
    )


def test_home_sweep_non_contiguous_spacia_disables_blind_arrow_walk(pg_dsn: str, tmp_path: Path) -> None:
    """Finding 1: non-contiguous G2 Spacia picks in home sweeps must use max_arrow_distance=1 (never 400)."""
    PAGE_LEDGER.reset()
    cfg_path = tmp_path / "cfg_f1.json"
    save_strategy_config(
        StrategyConfig(
            allow_galaxy_scan=True,
            galaxy_scan_block_other_actions=True,
            home_galaxy_sweeps_per_day=2,
            home_galaxy_block_size=4,
            strategic_sweep_min_spacia=1,
            gate_probation_minutes=0,
            operator_quiet_hours_utc="",
            targeted_spacia_sweep_max_views_per_hour=12,
            targeted_spacia_sweep_max_views_per_day=120,
        ),
        cfg_path,
    )
    recorded_calls: list[tuple[int, int, int]] = []

    class _RecordingClient:
        last_galaxy_nav_method = "ajax_navigate"
        last_galaxy_max_galaxies = 14

        def __enter__(self) -> _RecordingClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def ensure_in_game(self, priority: str = "normal") -> None:
            _ = priority

        def step_galaxy_system(
            self,
            *,
            galaxy: int,
            system: int,
            pace: bool = False,
            priority: str = "normal",
            max_arrow_distance: int = 5,
            on_intermediate_page=None,
        ) -> tuple[str, int, int]:
            _ = (pace, priority, on_intermediate_page)
            recorded_calls.append((int(galaxy), int(system), int(max_arrow_distance)))
            note_galaxy_views(1)
            return _render_galaxy_html(galaxy, system), int(galaxy), int(system)

    now_real = time.time()
    with mock.patch("time.time", return_value=now_real - 10_000.0):
        bridge = GameApiBridge(
            debug_port=9222,
            config_path=cfg_path,
            db_path=pg_dsn,
            log_dir=None,
            client_factory=lambda _port: _RecordingClient(),
            ensure_session_fn=lambda: None,
        )
    try:
        bridge.ctx.last_state = GameState(
            31,
            7,
            "cmdr",
            now_real,
            (_planet(1, "02:380:12", s3=10, s10=10, res=Resources(0, 0, 0, 0)),),
            active_planet_id=1,
        )
        assert bridge.ctx.db is not None
        from backend.db.models.galaxy import GalaxyScan

        with DatabaseEngine.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as seed_eng:
            with db_uow(seed_eng) as sess:
                sess.add_all(
                    [
                        GalaxyScan(galaxy=2, system=s, last_scanned_ts=now_real - 600.0)
                        for s in range(1, 401)
                        if s not in (12, 334)
                    ]
                )
        for sys_num in (12, 334):
            slot = GalaxySlot(
                coords=f"02:{sys_num:03d}:08",
                position=8,
                name="Spacia",
                owner="Spacia",
                status_color="yellow",
                is_spacia=True,
            )
            bridge.ctx.db.record_galaxy_scan(2, sys_num, [slot], ts=now_real - 400_000.0)
            bridge.ctx.db.record_galaxy_slots([slot], ts=now_real - 400_000.0)
        res = bridge.run_galaxy_sweep(mode="home", manual=False, automatic=True, delay_range=(0.0, 0.0))
        assert res["executed"] is True, res
        assert (2, 12, 1) in recorded_calls and (2, 334, 1) in recorded_calls
        assert all(dist != 400 for _g, _s, dist in recorded_calls)
    finally:
        PAGE_LEDGER.reset()
        bridge.close()


def test_galaxy_navigator_targeted_forces_direct_nav_and_counts_fallback_and_abort() -> None:
    """Finding 2: targeted GalaxyNavigator steps force max_arrow_distance=1 and count retries/aborts at emission."""
    PAGE_LEDGER.reset()
    try:
        arrow_limits: list[int] = []
        fail_abort = [False]
        nav: GalaxyNavigator

        class _Driver:
            page_source = _render_galaxy_html(3, 103)

            def execute_script(self, *_args: object) -> str:
                return ""

        class _Stepper:
            def probe_ajax_step_state(self) -> tuple[bool, int, int, int, int]:
                return True, 3, 100, 400, 14

            def step_via_system_arrows(self, **kwargs: object) -> tuple[bool, tuple[int, int] | None]:
                eff = int(kwargs.get("eff_arrow_max", 0))  # type: ignore[arg-type]
                arrow_limits.append(eff)
                return False, None

            def step_via_galaxy_arrow(self, **_kwargs: object) -> tuple[bool, tuple[int, int] | None]:
                raise AssertionError("galaxy arrow should be skipped when eff_arrow_max == 1")

            def step_via_si_navigate(self, **_kwargs: object) -> tuple[bool, tuple[int, int] | None]:
                note_galaxy_views(1)
                if fail_abort[0]:
                    raise AntiBotChallengeError("bot check mid-step")
                return False, None  # Trigger _allow_full_load fallback.

        dom = SimpleNamespace(
            sync_galaxy_json_textarea=lambda: None,
            wait_galaxy_ajax_ready=lambda html: html,
            record_universe_bounds=lambda **_kw: (14, 400),
        )
        frames = SimpleNamespace(switch_frame=lambda _name: None)
        guards = SimpleNamespace(check_page_guards=lambda _html: None)
        state_ns = SimpleNamespace(
            driver=_Driver(),
            hooks=None,
            last_galaxy_nav_method="",
            last_galaxy_step_clicks=0,
            last_galaxy_coords=(0, 0),
            pace=lambda **_kw: None,
            page_limiter=SimpleNamespace(record_view=lambda _n: None),
        )
        nav = GalaxyNavigator(state_ns, frames, guards, dom=dom, stepper=_Stepper())  # type: ignore[arg-type]
        nav._load_galaxy_page = lambda _g, _s: note_galaxy_views(1) or _render_galaxy_html(3, 103)  # type: ignore[method-assign]
        nav._read_si_2d_meta = lambda obs: (True, obs)  # type: ignore[method-assign]

        now0 = time.time()
        with page_purpose("targeted_spacia", rank=RANK_ACTION):
            _, ag, asys = nav.step_galaxy_system(galaxy=3, system=103, max_arrow_distance=5, _allow_full_load=True)
            assert (ag, asys) == (3, 103)
            assert arrow_limits == [1]
            assert targeted_spacia_views_since(now0 - 10.0, now_ts=time.time() + 5.0) == 2

            fail_abort[0] = True
            with pytest.raises(AntiBotChallengeError):
                nav.step_galaxy_system(galaxy=3, system=104, max_arrow_distance=5, _allow_full_load=True)
            assert targeted_spacia_views_since(now0 - 10.0, now_ts=time.time() + 5.0) == 3
    finally:
        PAGE_LEDGER.reset()


def test_hub_raid_s3_protects_hub_escape_staged_p1_raid_s3_and_skips_rk_named() -> None:
    """Finding 3 & Finding 6: Hub keeps max(100, own_escape) + staged + P1 transport + raid s3; skips [RK] name."""
    day_now = 1_796_212_800.0
    # Hub has 229 s3 docked -> 30,000,000 resources (120 s3 escape at 250k/s3), C_def stages 9 s3, P1 transport (60 s3), raid reserve 30 s3.
    hub = _planet(
        1,
        "02:380:12",
        name="Hub",
        s3=229,
        b8=13,
        b10=12,
        res=Resources(7_500_000, 7_500_000, 7_500_000, 7_500_000),
    )
    # C_def creates hub_staged_s3=9 via resources; C_free already holds 1 escape s3 (no P1 deficit on this tick); C_rk is [RK]-named normal planet.
    c_def = _planet(
        2,
        "02:200:05",
        name="C_def",
        s3=0,
        b10=10,
        res=Resources(0, 1_000_000, 1_000_000, 0),
    )
    c_free = _planet(3, "02:379:05", name="C_free", s3=1, b10=10)
    c_rk_fake = _planet(4, "02:379:06", name="[RK] NormalName", planet_type="normal", s3=0, b10=10)
    raid_targets = (
        {
            "coords": "03:010:05",
            "is_spacia": True,
            "status_color": "yellow",
            "is_inactive": True,
            "has_spy_intel": True,
            "last_spied_ts": day_now - 300.0,
            "resources": {"pig_iron": 500_000, "metal": 500_000, "kryptonite": 500_000, "spice": 500_000},
            "fleet": {},
            "defense": {},
        },
    )
    st = GameState(
        31,
        7,
        "cmdr",
        day_now,
        (hub, c_def, c_free, c_rk_fake),
        active_planet_id=1,
        raid_targets=raid_targets,
        specs={},
    )
    cfg = StrategyConfig(allow_transport=True, allow_multi_planet=True, allow_raids=True, allow_shipyard=False)
    p1_tr = [
        PlannedAction(
            priority="P1",
            kind="TRANSPORT",
            planet_id=1,
            planet_coords=hub.coords,
            target_id=2,
            target_name="Transport -> 02:200:05",
            cost=Resources(metal=100_000),
            reason="Supply C_def [02:200:05] (60x s3)",
            executable_now=True,
        )
    ]
    # Protected = max(100, 120) + 9 + 60 + 30 = 219; spare = 10 < 15 -> 0 Raid s3 seed emitted; RK skipped everywhere.
    st_none = plan_interplanet_stationing(st, cfg, p1_transports=p1_tr, raid_s3_by_pid={1: 30}, now_ts=day_now)
    assert not [a for a in st_none if a.kind == "STATION" and "[Raid s3 seed]" in a.reason]
    assert not [a for a in st_none if a.target_id == 4]

    # With 260 docked -> 41 spare (>=15) -> only C_free gets seeded, never [RK] NormalName.
    hub_260 = _planet(
        1, "02:380:12", name="Hub", s3=260, b8=13, b10=12, res=Resources(7_500_000, 7_500_000, 7_500_000, 7_500_000)
    )
    st_more = GameState(
        31, 7, "cmdr", day_now, (hub_260, c_def, c_free, c_rk_fake), active_planet_id=1, raid_targets=raid_targets
    )
    st_acts = plan_interplanet_stationing(st_more, cfg, p1_transports=p1_tr, raid_s3_by_pid={1: 30}, now_ts=day_now)
    s3_seeding = [a for a in st_acts if a.kind == "STATION" and "[Raid s3 seed]" in a.reason]
    assert s3_seeding and all(a.target_id == 3 for a in s3_seeding)
    assert not [a for a in st_acts if a.target_id == 4]


def test_probe_and_raid_s3_seeding_rank_below_p1_transport_and_separate_from_hub_drain() -> None:
    """Finding 4: s10 probe & s3 raid stationing stay P2 below P1 TRANSPORT and never mask Hub drain slots."""
    day_now = 1_796_212_800.0
    hub = _planet(
        1,
        "02:380:12",
        name="Hub",
        s3=250,
        s10=120,
        b8=13,
        b10=1,
        res=Resources(500_000, 500_000, 500_000, 500_000),
    )
    c1 = _planet(
        2,
        "02:200:05",
        name="ColNeed",
        s3=0,
        s10=0,
        b8=1,
        b10=8,
        res=Resources(0, 0, 0, 0),
    )
    c_free = _planet(3, "02:201:05", name="ColFree", s3=0, s10=0, b10=10)
    raid_targets = (
        {
            "coords": "03:010:05",
            "is_spacia": True,
            "status_color": "yellow",
            "is_inactive": True,
            "has_spy_intel": True,
            "last_spied_ts": day_now - 300.0,
            "resources": {"pig_iron": 600_000, "metal": 600_000, "kryptonite": 600_000, "spice": 600_000},
            "fleet": {},
            "defense": {},
        },
    )
    st = GameState(31, 7, "cmdr", day_now, (hub, c1, c_free), active_planet_id=1, raid_targets=raid_targets)
    cfg = StrategyConfig(allow_transport=True, allow_multi_planet=True, allow_raids=True, allow_shipyard=False)
    actions = plan_actions(st, config=cfg, now_ts=day_now)
    seeds = [a for a in actions if a.kind == "STATION" and ("[Probe seed]" in a.reason or "[Raid s3 seed]" in a.reason)]
    p1_trs = [a for a in actions if a.kind == "TRANSPORT" and a.priority == "P1" and a.planet_id == 1]
    assert seeds and p1_trs
    assert p1_trs[0].executable_now is True
    for s_act in seeds:
        assert is_hub_surplus_recycler_station(s_act) is False
        assert ai_tick_rank_key(p1_trs[0], set(), state=st) < ai_tick_rank_key(s_act, set(), state=st)
        if "[Probe seed]" in s_act.reason:
            assert s_act.priority == "P2"
            assert is_hub_surplus_station_ready(s_act, st) is False


def test_targeted_views_persist_on_abort_and_gate_probation_uses_lifecycle_ts_and_cadence_fails_closed(
    pg_dsn: str, tmp_path: Path
) -> None:
    """Finding 5: aborted targeted steps persist across reload, gate cooldown reads lifecycle ts, cadence fails closed."""
    assert (
        spacia_multi_attack_supported(
            is_spacia=True,
            attacks_24h=1,
            target_coords="03:020:05",
            spacia_refill_rph=None,
            ref_plunder_pct=50,
            flight_s=3600.0,
            ships={"s3": 40},
            origin_coords="02:020:05",
        )
        is False
    )

    PAGE_LEDGER.reset()
    cfg_path = tmp_path / "cfg_f5.json"
    save_strategy_config(
        StrategyConfig(
            allow_galaxy_scan=True,
            home_galaxy_sweeps_per_day=0,
            gate_probation_minutes=0,
            targeted_spacia_max_galaxy_delta=1,
            strategic_sweep_min_spacia=1,
        ),
        cfg_path,
    )

    class _AbortingClient:
        last_galaxy_nav_method = "direct"
        last_galaxy_max_galaxies = 14

        def __enter__(self) -> _AbortingClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def ensure_in_game(self, priority: str = "normal") -> None:
            _ = priority

        def step_galaxy_system(self, **_kw: object) -> tuple[str, int, int]:
            note_galaxy_views(1)
            raise AntiBotChallengeError("CAPTCHA triggered")

    bridge = GameApiBridge(
        debug_port=9222,
        config_path=cfg_path,
        db_path=pg_dsn,
        log_dir=None,
        client_factory=lambda _port: _AbortingClient(),
        ensure_session_fn=lambda: None,
    )
    bridge2: GameApiBridge | None = None
    try:
        now_real = time.time()
        bridge.ctx.last_state = GameState(
            31, 7, "cmdr", now_real, (_planet(1, "02:380:12", s3=10, s10=10),), active_planet_id=1
        )
        assert bridge.ctx.db is not None
        slot = GalaxySlot(
            coords="03:044:08", position=8, name="Spacia", owner="Spacia", status_color="yellow", is_spacia=True
        )
        bridge.ctx.db.record_galaxy_scan(3, 44, [slot], ts=now_real - 7200.0)
        bridge.ctx.db.record_galaxy_slots([slot], ts=now_real - 7200.0)
        res = bridge.run_galaxy_sweep(mode="strategic", delay_range=(0.0, 0.0), manual=True)
        assert res["executed"] is False and "anti-bot" in str(res.get("message") or "").lower()

        # Real post-gate cooldown via mark_gate_resuming (not galaxy_sweep_mem) blocks targeted views.
        post_boot_ts = now_real + 700.0
        from backend.runtime.bridge._lifecycle_gates import mark_gate_resuming

        bridge.ctx.galaxy_sweep_mem.pop("last_gate_cleared_ts", None)
        mark_gate_resuming(bridge.ctx, now_ts=post_boot_ts - 60.0)
        blk_g, rsn_g, _ = evaluate_targeted_spacia_blocked_locked(bridge.ctx, now_ts=post_boot_ts)
        assert blk_g and "post-gate" in rsn_g.lower()

        bridge.close()
        PAGE_LEDGER.reset()
        bridge2 = GameApiBridge(debug_port=9222, config_path=cfg_path, db_path=pg_dsn, log_dir=None)
        assert targeted_spacia_views_since(now_real - 3600.0, now_ts=time.time() + 10.0) == 1
    finally:
        PAGE_LEDGER.reset()
        bridge.close()
        if bridge2 is not None:
            bridge2.close()


def test_probe_save_res_and_home_sweep_skips_exhausted_spacia(pg_dsn: str, tmp_path: Path) -> None:
    """Finding 7: probe planet selection subtracts save_res, and home sweep skips Spacia when 12/h cap full."""
    PAGE_LEDGER.reset()
    from backend.planner.heuristics._fleet_slot_limits import pick_probe_planet_by_free_slots

    now0 = 1_796_212_800.0
    p_save = PlanetState(
        planet_id=10,
        name="HubSave",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=60,
        fields_max=320,
        resources=Resources(40_000, 40_000, 40_000, 40_000),
        storage=Resources(10_000_000, 10_000_000, 10_000_000, 10_000_000),
        energy=EnergyBalance(500, 200),
        buildings={"b10": 4},  # 5 phys slots, 1 escape -> 4 non-escape, 1 save_res -> 3 net free (used=0).
        ships={"s10": 10, "s16": 20},
    )
    p_free = _planet(
        11,
        "02:381:04",
        name="ColFree",
        b10=4,
        s10=10,
    )
    st = GameState(
        31,
        7,
        "cmdr",
        now0,
        (p_save, p_free),
        active_planet_id=10,
        active_queues=(),
    )
    picked = pick_probe_planet_by_free_slots(
        [p_save, p_free],
        state=st,
        active_planet_id=10,
        slot_limits={},
        colony_reserved_slots=1,
        cfg=StrategyConfig(allow_fleetsave=True, starbase_standing_save_enabled=True, starbase_save_min_docked=1),
        now_ts=now0,
    )
    assert picked is not None and picked.planet_id == 11

    cfg_path = tmp_path / "cfg_f7.json"
    save_strategy_config(
        StrategyConfig(
            allow_galaxy_scan=True,
            home_galaxy_block_size=4,
            targeted_spacia_sweep_max_views_per_hour=2,
            targeted_spacia_sweep_max_views_per_day=10,
        ),
        cfg_path,
    )
    bridge = GameApiBridge(debug_port=9222, config_path=cfg_path, db_path=pg_dsn, log_dir=None)
    try:
        t_now = time.time()
        bridge.ctx.last_state = GameState(31, 7, "cmdr", t_now, (_planet(1, "02:380:12", s10=10),), active_planet_id=1)
        assert bridge.ctx.db is not None
        slot = GalaxySlot(
            coords="02:015:08", position=8, name="Spacia", owner="Spacia", status_color="yellow", is_spacia=True
        )
        bridge.ctx.db.record_galaxy_scan(2, 15, [slot], ts=t_now - 90_000.0)
        bridge.ctx.db.record_galaxy_slots([slot], ts=t_now - 90_000.0)
        seed_targeted_spacia_views([t_now - 60.0, t_now - 30.0], now_ts=t_now)

        from backend.runtime.bridge._sweep_need import select_stale_home_systems_locked

        picked_sys = select_stale_home_systems_locked(bridge.ctx, galaxy=2, max_count=4, now_ts=t_now)
        assert picked_sys and (2, 15) not in picked_sys
    finally:
        PAGE_LEDGER.reset()
        bridge.close()
