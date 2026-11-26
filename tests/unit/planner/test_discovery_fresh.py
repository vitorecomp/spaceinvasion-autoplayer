"""Real-dataclass, PG 16, bridge/API, and ±365d tests for discovery freshness and refusal breaker."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
import time
from unittest.mock import MagicMock

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.target_blocks import (
    CANT_BE_ATTACKED_BLOCK_SECONDS,
    DISCOVERY_PAUSED_REFUSALS_EVENT,
    cant_be_attacked_block_seconds,
    is_discovery_scan_fresh,
    is_target_cant_attack_blocked,
)
from backend.db.models import ActionHistory, RuntimeEvent, SpyTarget
from backend.db.queries import (
    query_active_blocked_targets,
    query_discovery_refusal_state,
    query_raid_stats_detailed,
    repair_spy_targets_sql,
)
from backend.db.repos import GalaxyRepository, GalaxySlotInput, RaidsRepository
from backend.db.session import DatabaseEngine, db_uow
from backend.parsing.fleet_page import parse_send_fleet_mission_block
from backend.parsing.models import GalaxySlot
from backend.planner.heuristics import plan_actions
from backend.runtime.bridge import GameApiBridge
from backend.session.executor import ExecutionResult
from tests.pg_harness import DisposablePostgresServer

T0: float = 1_795_656_000.0  # 2026-11-26 00:00:00 UTC


def _state_with_targets(
    raid_targets: tuple[dict[str, object], ...],
    *,
    now_ts: float = T0,
    raid_stats: dict[str, object] | None = None,
) -> GameState:
    home = PlanetState(
        planet_id=1,
        name="Home",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=40,
        fields_max=300,
        resources=Resources(50_000, 50_000, 50_000, 50_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(produced=500, used=100),
        buildings={"b1": 10, "b10": 6},
        ships={"s10": 30, "s3": 80},
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=now_ts,
        planets=(home,),
        active_planet_id=1,
        researches={"r4": 8, "r5": 8, "r6": 10, "r7": 8},
        specs={"fleeter": 2},
        raid_targets=raid_targets,
        raid_stats=raid_stats or {},
    )


def _cfg(*, max_scan_age_hours: int = 24) -> StrategyConfig:
    return StrategyConfig(
        planner_mode="priority",
        allow_galaxy_scan=True,
        allow_raids=True,
        allow_research=False,
        allow_shipyard=False,
        allow_colonize=False,
        discovery_spies_per_hour=20,
        discovery_max_scan_age_hours=max_scan_age_hours,
    )


def test_discovery_scan_freshness_threshold_filters_old_maps_without_touching_respy() -> None:
    targets = (
        {  # fresh 2h scan -> selected for discovery SPY
            "coords": "02:381:05",
            "owner": "Spacia",
            "status_color": "yellow",
            "is_spacia": True,
            "last_scanned_ts": T0 - 2 * 3600.0,
        },
        {  # stale 36h scan -> skipped by discovery_max_scan_age_hours=24
            "coords": "02:384:06",
            "owner": "Spacia",
            "status_color": "yellow",
            "is_spacia": True,
            "last_scanned_ts": T0 - 36 * 3600.0,
        },
        {  # unscanned (0.0) -> skipped when threshold > 0
            "coords": "02:382:05",
            "owner": "NoScanYellow",
            "status_color": "yellow",
            "is_spacia": False,
        },
        {  # normal stale respy (last_spied_ts=6h ago, old scan 48h ago) -> respy policy untouched
            "coords": "02:383:05",
            "owner": "Spacia",
            "status_color": "yellow",
            "is_spacia": True,
            "last_scanned_ts": T0 - 48 * 3600.0,
            "last_spied_ts": T0 - 6 * 3600.0,
            "resources": {"pig_iron": 4_000_000, "metal": 4_000_000},
        },
    )
    st = _state_with_targets(targets)
    spies_default = [
        a.target_name
        for a in plan_actions(st, config=_cfg(max_scan_age_hours=24), now_ts=T0)
        if a.kind == "SPY" and a.executable_now
    ]
    assert "02:381:05 (Spacia)" in spies_default
    assert "02:383:05 (Spacia)" in spies_default
    assert all("02:384:06" not in name and "02:382:05" not in name for name in spies_default)

    # Disabling threshold (0) allows previously stale/unscanned discovery targets
    spies_off_only_stale = [
        a.target_name
        for a in plan_actions(
            _state_with_targets((targets[1], targets[3])),
            config=_cfg(max_scan_age_hours=0),
            now_ts=T0,
        )
        if a.kind == "SPY" and a.executable_now
    ]
    assert any("02:384:06" in name for name in spies_off_only_stale)
    assert is_discovery_scan_fresh(T0 - 24 * 3600.0, max_age_hours=24, now_ts=T0)
    assert not is_discovery_scan_fresh(T0 - 25 * 3600.0, max_age_hours=24, now_ts=T0)


def test_cant_be_attacked_blocks_spy_attack_discovery_past_6h_until_attackable_rescan() -> None:
    # Expired legacy 6h block (blocked_until_ts < T0), older scan < last_blocked_ts -> stays blocked!
    # Also newer scan on protected green -> stays blocked; newer scan on yellow -> unblocked!
    targets = (
        {  # A: refused 7h ago (+6h expired!), no scan since refusal -> BLOCKED for discovery SPY & ATTACK
            "coords": "02:381:04",
            "owner": "Spacia",
            "status_color": "yellow",
            "is_spacia": True,
            "last_scanned_ts": T0 - 8 * 3600.0,
            "last_blocked_ts": T0 - 7 * 3600.0,
            "blocked_until_ts": T0 - 3600.0,
            "block_reason": "This user can't be attacked!",
        },
        {  # B: spied earlier with loot, refused 7h ago, no scan since -> BLOCKED for ATTACK and respy SPY
            "coords": "02:382:04",
            "owner": "Spacia",
            "status_color": "yellow",
            "is_spacia": True,
            "last_spied_ts": T0 - 9 * 3600.0,
            "resources": {"pig_iron": 3_000_000, "metal": 3_000_000},
            "last_scanned_ts": T0 - 8 * 3600.0,
            "last_blocked_ts": T0 - 7 * 3600.0,
            "blocked_until_ts": T0 - 3600.0,
            "block_reason": "This user can't be attacked!",
        },
        {  # C: newer scan AFTER refusal saw protected green owner -> stays BLOCKED
            "coords": "02:383:04",
            "owner": "GreenProtected",
            "status_color": "green",
            "is_spacia": False,
            "last_scanned_ts": T0 - 600.0,
            "last_blocked_ts": T0 - 7 * 3600.0,
            "blocked_until_ts": T0 + 100_000.0,
            "block_reason": "This user can't be attacked!",
        },
        {  # D: newer scan AFTER refusal saw attackable yellow owner -> UNBLOCKED
            "coords": "02:384:04",
            "owner": "ClearedTarget",
            "status_color": "yellow",
            "is_spacia": False,
            "last_scanned_ts": T0 - 300.0,
            "last_blocked_ts": T0 - 7 * 3600.0,
            "blocked_until_ts": T0 + 100_000.0,
            "block_reason": "This user can't be attacked!",
        },
    )
    st = _state_with_targets(targets)
    acts = plan_actions(st, config=_cfg(max_scan_age_hours=24), now_ts=T0)
    exec_targets = [a.target_name for a in acts if a.kind in ("SPY", "ATTACK") and a.executable_now]
    assert exec_targets == ["02:384:04 (ClearedTarget)"]
    assert not is_target_cant_attack_blocked(
        blocked_until_ts=T0 + 100_000.0,
        block_reason="This user can't be attacked!",
        last_blocked_ts=T0 - 7 * 3600.0,
        last_scanned_ts=T0 - 300.0,
        status_color="yellow",
        owner="ClearedTarget",
        is_spacia=False,
        now_ts=T0,
    )


def test_executor_sets_long_scan_gated_ttl_for_cant_be_attacked() -> None:
    parsed = parse_send_fleet_mission_block(
        "<div class='err'>Spy (forbidden): This user can't be attacked!</div>",
        "SPY",
    )
    assert parsed is not None
    assert parsed[1] == pytest.approx(CANT_BE_ATTACKED_BLOCK_SECONDS)
    assert cant_be_attacked_block_seconds("Target is in vacation mode") == pytest.approx(21_600.0)


@pytest.mark.parametrize("clock_offset_days", [0, 365, -365])
def test_db_galaxy_sync_repair_refusal_breaker_and_api_agreement(
    pg_harness: DisposablePostgresServer,
    tmp_path: Path,
    clock_offset_days: int,
) -> None:
    base_ts = T0 + float(clock_offset_days) * 86_400.0
    dsn = pg_harness.create_database(prefix=f"disc_fresh_{abs(clock_offset_days)}", from_template=True)
    with DatabaseEngine.from_dsn(dsn, pool_size=2, max_overflow=0) as db:
        with db_uow(db) as session:
            gal_repo = GalaxyRepository(session)
            raid_repo = RaidsRepository(session)
            gal_repo.record_galaxy_slots(
                [
                    GalaxySlotInput(
                        coords="02:381:05", position=5, owner="Spacia", status_color="yellow", is_spacia=True
                    ),
                    GalaxySlotInput(
                        coords="02:382:05", position=5, owner="YellowB", status_color="yellow", is_spacia=False
                    ),
                ],
                ts=base_ts - 1000.0,
            )
            # Legacy +6h block recorded AFTER scan -> active even if blocked_until_ts already passed!
            raid_repo.record_target_block(
                "02:381:05",
                blocked_until_ts=base_ts - 100.0,
                reason="This user can't be attacked!",
                is_bash=False,
                blocked_ts=base_ts - 500.0,
            )
            raid_repo.record_target_block(
                "02:382:05",
                blocked_until_ts=base_ts - 100.0,
                reason="This user can't be attacked!",
                is_bash=False,
                blocked_ts=base_ts - 500.0,
            )
            session.flush()
            session.expire_all()
            active = dict((c, u) for c, u, *_ in query_active_blocked_targets(session, now_ts=base_ts))
            assert "02:381:05" in active and active["02:381:05"] > base_ts
            assert "02:382:05" in active

            # Older scan & protected green scan must NOT clear the block; startup_repair keeps them blocked too
            gal_repo.record_galaxy_slots(
                [
                    GalaxySlotInput(
                        coords="02:381:05", position=5, owner="Spacia", status_color="yellow", is_spacia=True
                    )
                ],
                ts=base_ts - 600.0,
            )
            gal_repo.record_galaxy_slots(
                [
                    GalaxySlotInput(
                        coords="02:382:05", position=5, owner="GreenUser", status_color="green", is_spacia=False
                    )
                ],
                ts=base_ts - 100.0,
            )
            repair_spy_targets_sql(session, is_non_spy_fn=lambda _: False, ts=base_ts)
            session.expire_all()
            t381 = session.get(SpyTarget, "02:381:05")
            t382 = session.get(SpyTarget, "02:382:05")
            assert t381 is not None and t381.block_reason == "This user can't be attacked!"
            assert t382 is not None and t382.block_reason == "This user can't be attacked!"

            # Newer scan with attackable owner clears 02:381:05 cleanly
            gal_repo.record_galaxy_slots(
                [
                    GalaxySlotInput(
                        coords="02:381:05", position=5, owner="Spacia", status_color="yellow", is_spacia=True
                    )
                ],
                ts=base_ts - 10.0,
            )
            session.expire_all()
            t381_clr = session.get(SpyTarget, "02:381:05")
            assert t381_clr is not None and t381_clr.block_reason == ""
            assert t381_clr.blocked_until_ts == 0.0

            # Refusal breaker: 2 refusals -> False; executed resets; 3 refusals in same UTC hour -> True; next UTC hour -> False
            h0 = base_ts + 120.0
            session.add_all(
                [
                    ActionHistory(
                        ts=h0,
                        source="commander",
                        command="spy",
                        priority="P1",
                        kind="SPY",
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_name="02:390:01 (Spacia)",
                        reason="Aborted: fleet step 1 rejected by server (This user can't be attacked!).",
                        message="Aborted",
                        executed=0,
                        dry_run=0,
                        details_json='{"plan": {"reason": "Send Spy probe (s10) to scout Spacia 02:390:01 before raiding"}}',
                    ),
                    ActionHistory(
                        ts=h0 + 10.0,
                        source="commander",
                        command="spy",
                        priority="P1",
                        kind="SPY",
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_name="02:390:02 (Spacia)",
                        reason="Aborted: fleet step 1 rejected by server (This user can't be attacked!).",
                        message="Aborted",
                        executed=0,
                        dry_run=0,
                        details_json='{"plan": {"reason": "Send Spy probe (s10) to scout Spacia 02:390:02 before raiding"}}',
                    ),
                    ActionHistory(
                        ts=h0 + 20.0,
                        source="commander",
                        command="spy",
                        priority="P1",
                        kind="SPY",
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_name="02:390:03 (Spacia)",
                        reason="Send Spy probe (s10) to scout Spacia 02:390:03 before raiding",
                        message="OK",
                        executed=1,
                        dry_run=0,
                    ),
                ]
            )
            session.flush()
            st_reset = query_discovery_refusal_state(session, now=h0 + 25.0)
            assert st_reset["paused"] is False and st_reset["consecutive_refusals"] == 0

            for idx in range(3):
                session.add(
                    ActionHistory(
                        ts=h0 + 30.0 + idx * 5.0,
                        source="commander",
                        command="spy",
                        priority="P1",
                        kind="SPY",
                        planet_id=1,
                        planet_coords="02:380:12",
                        target_name=f"02:391:0{idx + 1} (Spacia)",
                        reason="Aborted: This user can't be attacked!.",
                        message="Aborted",
                        executed=0,
                        dry_run=0,
                        details_json='{"plan": {"reason": "Send Spy probe (s10) to scout Spacia before raiding"}}',
                    )
                )
            session.flush()
            st_tripped = query_discovery_refusal_state(session, now=h0 + 50.0)
            assert st_tripped["paused"] is True and st_tripped["consecutive_refusals"] == 3
            assert st_tripped["paused_until_ts"] == pytest.approx(base_ts + 3600.0)
            detailed = query_raid_stats_detailed(session, now=h0 + 50.0, include_telemetry_summary=False)
            assert detailed["discovery_refusal_state"]["paused"] is True  # type: ignore[index]

            # Next UTC hour resets cleanly
            st_next_h = query_discovery_refusal_state(session, now=base_ts + 3605.0)
            assert st_next_h["paused"] is False and st_next_h["consecutive_refusals"] == 0

    # End-to-end bridge check for runtime_event dedupe (1 per UTC hour) & API spy/attack cooldown agreement
    if clock_offset_days == 0:
        bridge_dsn = pg_harness.create_database(prefix="disc_bridge", from_template=True)
        fake_client = MagicMock()
        bridge = GameApiBridge(
            debug_port=19997,
            config_path=tmp_path / "cfg.json",
            db_path=bridge_dsn,
            log_dir=None,
            client_factory=lambda *_a, **_kw: nullcontext(fake_client),
            ensure_session_fn=lambda: None,
        )
        try:
            assert bridge.ctx.db is not None
            wall_now = time.time()
            bridge.ctx.db.record_galaxy_slots(
                [
                    GalaxySlot(
                        position=4,
                        coords="02:385:04",
                        name="P",
                        owner="TargetX",
                        status_color="yellow",
                        is_spacia=False,
                    )
                ],
                ts=wall_now - 10.0,
            )
            fake_exec = MagicMock()
            fake_exec.allow_raids = True
            fake_exec.last_observed_active_planet_id = None
            fake_exec.last_observed_active_planet_confirmed = None
            fake_exec.last_economy_rates = {}
            fake_exec.last_galaxy_slots = []
            fake_exec.last_building_upgrades = {}
            fake_exec.drain_fallback_notices.return_value = []
            bridge.ctx.live_executor = fake_exec
            st_live = replace(
                _state_with_targets(
                    (
                        {
                            "coords": "02:385:04",
                            "owner": "TargetX",
                            "status_color": "yellow",
                            "is_spacia": False,
                            "last_scanned_ts": wall_now - 10.0,
                        },
                    ),
                ),
            )
            bridge.ctx.last_state = st_live
            bridge.ctx.last_state_ts = wall_now
            fake_client.read_full_snapshot.return_value = st_live

            # Ensure reserved slot guard won't block mock dispatch during bridge test
            bridge.ctx.strategy_config = replace(bridge.ctx.strategy_config, spy_reserved_slots_only=False)
            # Emit 4 refusals on the bridge -> runtime_events has ONLY 1 row for the UTC hour
            for i in range(4):
                act_disc = PlannedAction(
                    priority="P1",
                    kind="SPY",
                    planet_id=1,
                    planet_coords="02:380:12",
                    target_id=10,
                    target_level=1,
                    target_name=f"02:385:0{i + 4} (Spacia)",
                    reason=f"Send Spy probe (s10) to scout Spacia 02:385:0{i + 4} before raiding",
                    executable_now=True,
                )
                res_ref = ExecutionResult(
                    executed=False,
                    dry_run=False,
                    action=act_disc,
                    message="Aborted: fleet step 1 rejected by server (This user can't be attacked!).",
                    target_cooldown_seconds=CANT_BE_ATTACKED_BLOCK_SECONDS,
                    target_block_reason="This user can't be attacked!",
                )
                fake_exec.execute_action.return_value = res_ref
                out_exec = bridge.execution.execute_and_summarize(
                    "spy", None, st_live, act_disc, dry_run=False, source="commander"
                )
                assert out_exec["executed"] is False

            with DatabaseEngine.from_dsn(bridge_dsn, pool_size=2, max_overflow=0) as dbe:
                with db_uow(dbe) as sess:
                    evs = sess.query(RuntimeEvent).filter(RuntimeEvent.kind == DISCOVERY_PAUSED_REFUSALS_EVENT).all()
                    assert len(evs) == 1

            # Verify API spy and API attack both honor the block and unblock once re-scanned as yellow
            assert "02:385:04" in bridge.ctx.target_blocks
            spy_res = bridge.handle_command(
                {"command": "spy", "target_coords": "02:385:04", "quantity": 1, "dry_run": False, "refresh": False}
            )
            assert spy_res["executed"] is False and "can't be attacked" in str(spy_res["message"]).lower()
            atk_res = bridge.handle_command(
                {"command": "attack", "target_coords": "02:385:04", "dry_run": False, "refresh": False}
            )
            assert atk_res["executed"] is False and "can't be attacked" in str(atk_res["message"]).lower()

            # Refresh galaxy slot with attackable owner clears ctx.target_blocks & DB block
            bridge.intel_sync.persist_galaxy_slots(
                [
                    GalaxySlot(
                        position=4,
                        coords="02:385:04",
                        name="P",
                        owner="TargetX",
                        status_color="yellow",
                        is_spacia=False,
                    )
                ]
            )
            assert "02:385:04" not in bridge.ctx.target_blocks
            # With paused discovery breaker in raid_stats, planner holds discovery spies cleanly
            st_paused = _state_with_targets(
                (
                    {
                        "coords": "02:389:05",
                        "owner": "Spacia",
                        "status_color": "yellow",
                        "is_spacia": True,
                        "last_scanned_ts": T0 - 60.0,
                    },
                ),
                raid_stats={
                    "discovery_refusal_state": {
                        "paused": True,
                        "paused_until_ts": T0 + 3600.0,
                        "consecutive_refusals": 3,
                        "utc_hour_end": T0 + 3600.0,
                    }
                },
            )
            held_disc = [
                a
                for a in plan_actions(st_paused, config=_cfg(), now_ts=T0)
                if a.kind == "SPY" and "before raiding" in a.reason
            ]
            assert held_disc and not held_disc[0].executable_now
            assert "3 consecutive refusals" in held_disc[0].reason
        finally:
            bridge.close()
