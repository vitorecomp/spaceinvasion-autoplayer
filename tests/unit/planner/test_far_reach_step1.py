"""Unit tests for Far Reach Step 1: far G2 Spacia re-spy, probe slot origin, G2 sweep priority, despawn cleanup."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from sqlalchemy import select

from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.db.models import SpyTarget
from backend.db.repos.galaxy import GalaxyRepository, GalaxySlotInput
from backend.db.session import DatabaseEngine, db_uow
from backend.planner.heuristics import plan_actions
from backend.planner.heuristics._fleet_slot_limits import select_probe_planet
from backend.runtime.bridge._sweep_guards import classify_ready_sweep_blocker_for_ctx
from backend.runtime.bridge._sweep_need import check_auto_sweep_blocked_locked, select_stale_home_systems_locked
from backend.runtime.bridge.bridge import ModularGameApiBridge
from backend.session.auth import AntiBotChallengeError

T0: float = 1_796_000_000.0


def _planet(
    pid: int,
    coords: str,
    *,
    s3: int = 0,
    s10: int = 0,
    b7: int = 6,
    b8: int = 0,
    b10: int = 6,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        resources=Resources(50_000, 50_000, 50_000, 50_000),
        storage=Resources(10_000_000, 10_000_000, 10_000_000, 10_000_000),
        energy=100,
        buildings={"b7": b7, "b8": b8, "b10": b10},
        ships={"s3": s3, "s10": s10},
    )


def test_record_system_scan_clears_despawned_spacia_without_inserting_unprobed_free(pg_dsn: str) -> None:
    with DatabaseEngine.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as db:
        with db_uow(db) as sess:
            repo = GalaxyRepository(sess)
            repo.record_galaxy_slots(
                [
                    GalaxySlotInput(
                        coords="02:380:05",
                        position=5,
                        owner="Spacia",
                        planet_name="Spacia",
                        status_color="yellow",
                        is_spacia=True,
                    )
                ],
                ts=T0 - 50_000.0,
            )
            repo.record_system_scan(
                2,
                380,
                [
                    GalaxySlotInput(coords="02:380:05", position=5, status_color="free", is_spacia=False),
                    GalaxySlotInput(coords="02:380:06", position=6, status_color="free", is_spacia=False),
                ],
                sync_spy_targets=False,
                clear_despawned_spacia=True,
                ts=T0,
            )
            sess.flush()
            row_05 = sess.execute(select(SpyTarget).where(SpyTarget.coords == "02:380:05")).scalar_one()
            row_06 = sess.execute(select(SpyTarget).where(SpyTarget.coords == "02:380:06")).scalar_one_or_none()
            assert row_05.status_color == "free"
            assert row_05.is_spacia == 0
            assert row_06 is None


def test_stale_spacia_respy_unblocked_for_far_g2_and_depleted_after_completed_raid() -> None:
    hub = _planet(1, "02:380:12", s3=40, s10=20, b8=12, b10=13)
    far_spacia = {
        "coords": "02:151:15",
        "owner": "Spacia",
        "planet_name": "Spacia",
        "is_spacia": True,
        "status_color": "yellow",
        "is_inactive": True,
        "last_scanned_ts": T0 - 3600.0,
        "last_spied_ts": T0 - 12.0 * 3600.0,
        "resources": {"pig_iron": 600_000, "metal": 600_000, "kryptonite": 600_000, "spice": 600_000},
        "ships": {},
        "defense": {},
    }
    state = GameState(
        universe_id=31,
        user_id=7,
        nickname="cmdr",
        timestamp=T0,
        planets=(hub,),
        active_planet_id=1,
        researches={"r5": 14, "r15": 10},
        raid_targets=(far_spacia,),
        raid_stats={
            "slot_yardstick_history": {"recycle_median_rph_48h": 310_000.0},
            "fleet_slot_limits": {1: 14},
            "history": [
                {
                    "target_coords": "02:151:15",
                    "attacked_ts": T0 - 10.0 * 3600.0,
                    "outcome": "Sent 20x s3",
                    "loot": {"pig_iron": 600_000, "metal": 600_000, "kryptonite": 600_000, "spice": 600_000},
                }
            ],
        },
    )
    cfg = StrategyConfig(allow_galaxy_scan=True, allow_raids=True)
    spies = [a for a in plan_actions(state, config=cfg, now_ts=T0) if a.kind == "SPY"]
    assert any("02:151:15" in a.target_name and a.executable_now for a in spies)

    # Active unmatched raid launched 1h ago still pauses immediate re-spy.
    mid_flight = replace(
        state,
        raid_stats={
            **dict(state.raid_stats),
            "history": [
                {
                    "target_coords": "02:151:15",
                    "attacked_ts": T0 - 3600.0,
                    "outcome": "Sent 20x s3",
                    "loot": {},
                }
            ],
        },
    )
    assert not any(
        "02:151:15" in a.target_name for a in plan_actions(mid_flight, config=cfg, now_ts=T0) if a.kind == "SPY"
    )

    # Yellow inactive below explicit min_rph floor stays held from re-spy while far Spacia above floor unblocks.
    low_yellow = {
        **far_spacia,
        "coords": "02:151:10",
        "owner": "Sleeper",
        "is_spacia": False,
        "resources": {"pig_iron": 20_000, "metal": 20_000, "kryptonite": 20_000, "spice": 20_000},
    }
    yellow_state = replace(
        state,
        raid_targets=(low_yellow,),
        raid_stats={"slot_yardstick_history": state.raid_stats["slot_yardstick_history"]},
    )
    cfg_floor = replace(cfg, attack_min_res_per_hour=50_000.0)
    assert any(
        "02:151:15" in a.target_name and a.executable_now
        for a in plan_actions(state, config=cfg_floor, now_ts=T0)
        if a.kind == "SPY"
    )
    assert not any(
        a.kind == "SPY" and "02:151:10" in a.target_name
        for a in plan_actions(yellow_state, config=cfg_floor, now_ts=T0)
    )


def test_select_probe_planet_prefers_free_non_escape_slots_over_busy_hub() -> None:
    hub = _planet(1, "02:380:12", s3=40, s10=851, b8=12, b10=13)
    col_tt = _planet(2, "02:378:04", s3=10, s10=11, b8=0, b10=10)
    busy_queues = tuple(
        QueueJob(category="fleet", name=f"Raid {i} -> [02:370:0{i % 9 + 1}]", origin_coords="02:380:12")
        for i in range(13)
    )
    state = GameState(
        universe_id=31,
        user_id=7,
        nickname="cmdr",
        timestamp=T0,
        planets=(hub, col_tt),
        active_planet_id=1,
        active_queues=busy_queues,
    )
    cfg = StrategyConfig(allow_galaxy_scan=True, spy_dispatch_planet_id=0, colony_escape_reserved_slots=1)
    des, probe, has_p, missing = select_probe_planet(state, hub, cfg, slot_limits={1: 14, 2: 11})
    assert des is None and has_p is True and missing is False
    assert probe is not None and probe.planet_id == 2
    state_t = replace(
        state,
        raid_targets=(
            {"coords": "02:377:09", "is_spacia": True, "status_color": "yellow", "last_scanned_ts": T0 - 60.0},
        ),
        raid_stats={"fleet_slot_limits": {1: 14, 2: 11}},
    )
    spies = [a for a in plan_actions(state_t, config=cfg, now_ts=T0) if a.kind == "SPY" and a.executable_now]
    assert any(a.planet_id == 2 and "02:377:09" in a.target_name for a in spies)

    # Explicit designation still overrides free-slot sorting.
    des2, probe2, _, _ = select_probe_planet(
        state, hub, replace(cfg, spy_dispatch_planet_id=1), slot_limits={1: 14, 2: 11}
    )
    assert des2 is not None and des2.planet_id == 1
    assert probe2 is not None and probe2.planet_id == 1


def test_home_sweep_prioritizes_stale_g2_spacia_and_unblocks_routine_transport(pg_dsn: str, tmp_path: Path) -> None:
    bridge = ModularGameApiBridge(
        config_path=tmp_path / "cfg.json",
        db_backend="postgres",
        db_url=pg_dsn,
        log_dir=None,
    )
    try:
        bridge.handle_command(
            {
                "command": "update_config",
                "config": {
                    "allow_galaxy_scan": True,
                    "discovery_max_scan_age_hours": 24,
                    "gate_probation_minutes": 0,
                },
            }
        )
        hub = _planet(1, "02:380:12", s3=40, s10=20, b8=12, b10=13)
        targets = (
            {"coords": "02:278:12", "is_spacia": True, "status_color": "yellow", "last_scanned_ts": T0 - 40.0 * 3600.0},
            {"coords": "02:151:15", "is_spacia": True, "status_color": "yellow", "last_scanned_ts": T0 - 40.0 * 3600.0},
        )
        bridge.ctx.last_state = GameState(
            universe_id=31,
            user_id=7,
            nickname="cmdr",
            timestamp=T0,
            planets=(hub,),
            active_planet_id=1,
            raid_targets=targets,
        )
        bridge.ctx.raid_targets = list(targets)
        assert bridge.ctx.db is not None
        for sys_i in range(1, 401):
            bridge.ctx.db.record_galaxy_scan(2, sys_i, [], ts=T0 - 40.0 * 3600.0)
        bridge.record_antibot_pause(AntiBotChallengeError("Baseline gate"))
        bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})

        stale = select_stale_home_systems_locked(bridge.ctx, galaxy=2, max_count=5, now_ts=T0 + 900.0)
        assert stale == [(2, 278), (2, 151)]

        # Routine P1 TRANSPORT alone does not starve overdue G2 Spacia refresh; ATTACK / BUILD still block.
        routine_tr = PlannedAction(
            priority="P1",
            kind="TRANSPORT",
            planet_id=1,
            planet_coords="02:380:12",
            target_name="02:378:04",
            reason="Transport 500k Metal",
            executable_now=True,
        )
        bridge.ctx.dash_plan_cache_val = ([routine_tr], {}, None)
        lvl_tr, rsn_tr = classify_ready_sweep_blocker_for_ctx(bridge.ctx)
        assert lvl_tr == "high" and "(TRANSPORT:" in rsn_tr
        blk, _, _ = check_auto_sweep_blocked_locked(
            bridge.ctx,
            is_manual=False,
            now_ts=T0 + 900.0,
            has_p0_p1_ready_fn=lambda: (True, rsn_tr),
        )
        assert blk is False

        urgent_bld = replace(routine_tr, kind="BUILD", target_name="Metal mine", reason="Build Metal mine")
        bridge.ctx.dash_plan_cache_val = ([routine_tr, urgent_bld], {}, None)
        lvl_bld, rsn_bld = classify_ready_sweep_blocker_for_ctx(bridge.ctx)
        assert lvl_bld == "high" and "(BUILD:" in rsn_bld
        blk_bld, _, _ = check_auto_sweep_blocked_locked(
            bridge.ctx,
            is_manual=False,
            now_ts=T0 + 900.0,
            has_p0_p1_ready_fn=lambda: (True, rsn_bld),
        )
        assert blk_bld is True
    finally:
        bridge.close()
