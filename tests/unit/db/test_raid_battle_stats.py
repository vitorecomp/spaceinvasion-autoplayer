"""Tests that raid statistics count wins, losses, pending launches, and loot from `battle_reports`."""

from __future__ import annotations

import time

import pytest

from backend.db.queries import (
    query_full_history_summary,
    query_galaxy_sector_intel_detailed,
    query_raid_stats,
    query_raid_stats_detailed,
)
from backend.db.repos import BattleReportInput, GalaxyRepository, GalaxySlotInput, RaidsRepository
from backend.db.session import DatabaseEngine, db_uow
from backend.parsing.models import InboxMessage, SpyReport
from backend.planner.ai.telemetry import compute_attack_telemetry
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from backend.runtime.bridge._state_raid_targets import enrich_raid_target_rows
from tests.pg_harness import DisposablePostgresServer

T0: float = 1_732_250_000.0


def test_raid_stats_count_battles_won_lost_pending_and_manual_battles(
    pg_harness: DisposablePostgresServer,
) -> None:
    """Verify 12 lost battles, 2 won + 1 pending, and battles with no launches on disposable PostgreSQL."""
    dsn = pg_harness.create_database(prefix="raid_battle_stats", from_template=True)
    with DatabaseEngine.from_dsn(dsn, pool_size=2, max_overflow=0) as db:
        with db_uow(db) as session:
            raids = RaidsRepository(session)
            # 1) Target 02:380:04: 12 launches ("Dispatched attack...") and 12 lost battles -> 0 wins.
            for idx in range(12):
                raids.record_raid(
                    "02:380:04",
                    attacked_ts=T0 + idx * 60.0,
                    outcome=f"Dispatched attack (8x s2) to [02:380:04] #{idx + 1}.",
                )
            raids.upsert_battle_reports(
                [
                    BattleReportInput(
                        msg_uid=f"lost-12-{idx}",
                        target_coords="02:380:04",
                        outcome="loss" if idx < 11 else "draw",  # anything not 'win' is not won
                        attacker_lost_spice=50_000,
                        ts=T0 + 30.0 + idx * 60.0,
                    )
                    for idx in range(12)
                ]
            )

            # 2) Target 02:380:05: 3 launches and 2 won battles -> 2 wins, 1 pending.
            for idx in range(3):
                raids.record_raid(
                    "02:380:05",
                    attacked_ts=T0 + 1000.0 + idx * 60.0,
                    outcome="OK: Attack fleet dispatched.",
                )
            raids.upsert_battle_reports(
                [
                    BattleReportInput(
                        msg_uid="won-3-0",
                        target_coords="02:380:05",
                        outcome="win",
                        pig_iron=6_000,
                        metal=2_500,
                        kryptonite=3_000,
                        spice=1_000,
                        ts=T0 + 1030.0,
                    ),
                    BattleReportInput(
                        msg_uid="won-3-1",
                        target_coords="02:380:05",
                        outcome="win",
                        pig_iron=12_000,
                        metal=5_000,
                        kryptonite=6_000,
                        spice=2_000,
                        ts=T0 + 1090.0,
                    ),
                ]
            )

            # 3) Target 02:380:06: battles with NO launches (manual operator attacks: 2 won, 1 lost).
            raids.upsert_battle_reports(
                [
                    BattleReportInput(
                        msg_uid="manual-0",
                        target_coords="02:380:06",
                        outcome="win",
                        spice=3_000,
                        ts=T0 + 2000.0,
                    ),
                    BattleReportInput(
                        msg_uid="manual-1",
                        target_coords="02:380:06",
                        outcome="loss",
                        ts=T0 + 2060.0,
                    ),
                    BattleReportInput(
                        msg_uid="manual-2",
                        target_coords="02:380:06",
                        outcome="win",
                        spice=1_500,
                        ts=T0 + 2120.0,
                    ),
                ]
            )

        with db_uow(db) as session:
            summary_dto = query_raid_stats(session, now_ts=T0 + 3000.0)
            detailed = query_raid_stats_detailed(session, now=T0 + 3000.0)
            full_hist = query_full_history_summary(session)["raid_history"]

    dto_by_coord = {t.target_coords: t for t in summary_dto.per_target}
    det_by_coord = detailed["per_target"]
    assert isinstance(det_by_coord, dict)
    assert isinstance(full_hist, dict)

    # Target 1: 12 launches, 12 lost battles -> 0 wins, 12 losses, 0 pending, 0% success rate
    t_lost_dto = dto_by_coord["02:380:04"]
    assert (t_lost_dto.attacks, t_lost_dto.attempts, t_lost_dto.battles) == (12, 12, 12)
    assert (t_lost_dto.attack_wins, t_lost_dto.wins) == (0, 0)
    assert (t_lost_dto.attack_losses, t_lost_dto.losses) == (12, 12)
    assert t_lost_dto.attacks_pending == 0
    assert t_lost_dto.attack_success_rate == 0.0 and t_lost_dto.success_rate == 0.0
    assert t_lost_dto.total_loot_spice_eq == 0.0

    t_lost = det_by_coord["02:380:04"]
    assert (t_lost["attacks"], t_lost["attempts"], t_lost["battles"]) == (12, 12, 12)
    assert (t_lost["attack_wins"], t_lost["wins"]) == (0, 0)
    assert (t_lost["attack_losses"], t_lost["losses"]) == (12, 12)
    assert t_lost["attacks_pending"] == 0
    assert t_lost["attack_success_rate"] == 0.0 and t_lost["success_rate"] == 0.0

    # Target 2: 3 launches, 2 won battles -> 2 wins, 0 losses, 1 pending, 100% success rate
    t_pend_dto = dto_by_coord["02:380:05"]
    assert (t_pend_dto.attacks, t_pend_dto.battles) == (3, 2)
    assert (t_pend_dto.attack_wins, t_pend_dto.attack_losses, t_pend_dto.attacks_pending) == (2, 0, 1)
    assert t_pend_dto.attack_success_rate == 1.0
    assert t_pend_dto.total_loot_spice_eq == 12_000.0  # 4,000 + 8,000 SpiceEq

    t_pend = det_by_coord["02:380:05"]
    assert (t_pend["attacks"], t_pend["battles"], t_pend["attack_wins"], t_pend["attacks_pending"]) == (3, 2, 2, 1)
    assert t_pend["attack_success_rate"] == 1.0
    assert t_pend["total_loot_spice_eq"] == 12_000.0

    # Target 3: 0 launches, 3 battles (2 won, 1 lost) -> 2 wins, 1 loss, 0 pending (never negative!)
    t_man_dto = dto_by_coord["02:380:06"]
    assert (t_man_dto.attacks, t_man_dto.battles) == (0, 3)
    assert (t_man_dto.attack_wins, t_man_dto.attack_losses, t_man_dto.attacks_pending) == (2, 1, 0)
    assert t_man_dto.attack_success_rate == round(2 / 3, 6)
    assert t_man_dto.total_loot_spice_eq == 4_500.0

    t_man = det_by_coord["02:380:06"]
    assert (t_man["attacks"], t_man["battles"], t_man["attack_wins"], t_man["attack_losses"]) == (0, 3, 2, 1)
    assert t_man["attacks_pending"] == 0
    assert t_man["attack_success_rate"] == round(2 / 3, 6)

    # Overall: 15 launches, 17 battles (4 won, 13 not won), pending = max(0, 15 - 17) = 0
    ov = detailed["overall"]
    assert isinstance(ov, dict)
    assert (ov["attacks"], ov["attempts"], ov["battles"]) == (15, 15, 17)
    assert (ov["attack_wins"], ov["wins"], ov["attack_losses"], ov["losses"]) == (4, 4, 13, 13)
    assert ov["attacks_pending"] == 0
    assert ov["attack_success_rate"] == round(4 / 17, 6)
    assert ov["total_loot_spice_eq"] == 16_500.0
    assert full_hist["attacks"] == 15 and full_hist["battles"] == 17 and full_hist["attack_wins"] == 4


def test_enrich_raid_targets_and_sector_intel_never_treat_launches_as_wins(
    pg_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify bridge target enrichment, sector intel, and AI telemetry never count launches as wins."""
    monkeypatch.setattr(time, "time", lambda: T0 + 300.0)
    gw = RuntimeDatabaseGateway.from_dsn(pg_dsn, pool_size=2, max_overflow=0, ensure_ready=True)
    try:
        for coords in ("02:380:04", "02:380:05", "02:380:06", "02:380:09"):
            gw.record_spy_report(SpyReport(target_coords=coords, owner="Rival"), is_inactive=True, ts=T0)
        # 02:380:04: 3 launches, 0 battles yet -> pending=3, wins=0, success_rate=0.0
        for idx in range(3):
            gw.record_raid("02:380:04", attacked_ts=T0 + idx * 30.0, outcome="Dispatched attack fleet")
        # 02:380:06: 0 launches, 2 manual battles (1 win, 1 loss)
        gw.record_game_messages(
            [
                InboxMessage(
                    msg_uid="enr-m1",
                    category="battle_report",
                    coords="02:380:06",
                    subject="Battle report",
                    body_text="Battle report",
                    parsed_data={"outcome": "win", "loot": {"spice": 2000}},
                ),
                InboxMessage(
                    msg_uid="enr-m2",
                    category="battle_report",
                    coords="02:380:06",
                    subject="Battle report",
                    body_text="Battle report Winner: 2",
                    parsed_data={"outcome": "loss", "loot": {}},
                ),
            ],
            ts=T0 + 200.0,
        )

        ctx = BridgeContext(debug_host="127.0.0.1", debug_port=9222, log_dir=None)
        ctx.db = gw
        enriched = {r["coords"]: r for r in enrich_raid_target_rows(ctx, gw.get_spy_targets(limit=20))}

        r4 = enriched["02:380:04"]
        assert (r4["attacks"], r4["battles"], r4["attack_wins"], r4["attack_losses"], r4["attacks_pending"]) == (
            3,
            0,
            0,
            0,
            3,
        )
        assert r4["attack_success_rate"] == 0.0

        r6 = enriched["02:380:06"]
        assert (r6["attacks"], r6["battles"], r6["attack_wins"], r6["attack_losses"], r6["attacks_pending"]) == (
            0,
            2,
            1,
            1,
            0,
        )
        assert r6["attack_success_rate"] == 0.5

        r9 = enriched["02:380:09"]
        assert (r9["attacks"], r9["battles"], r9["attack_wins"], r9["attacks_pending"]) == (0, 0, 0, 0)
        assert r9["attack_success_rate"] is None

        # Sector intel: 3 launches on 02:380:04 with 0 won battles -> direct_raid_wins = 1 (from 02:380:06 win only!)
        with gw._store.session() as session:
            GalaxyRepository(session).record_system_scan(
                2,
                380,
                [GalaxySlotInput(coords="02:380:04", position=4, owner="Rival", status_color="yellow")],
                ts=T0,
            )
            intel = query_galaxy_sector_intel_detailed(session, galaxies=[2], now_ts=T0 + 300.0)
        sectors = intel["sectors"]
        assert isinstance(sectors, dict)
        assert sectors["02:380"]["direct_raid_count"] == 3
        assert sectors["02:380"]["direct_raid_wins"] == 1
    finally:
        gw.close()

    # AI telemetry: launch dispatch strings do not count as wins; non-'win' battle outcomes count as losses.
    tel_launches = compute_attack_telemetry(
        [{"target_coords": "02:380:04", "attacked_ts": T0, "outcome": "Dispatched attack fleet"}],
        None,
    )
    assert tel_launches["wins"] == 0 and tel_launches["success_rate"] == 0.0
    tel_battles = compute_attack_telemetry(
        [],
        [
            {"ts": T0 + 10.0, "target_coords": "02:380:04", "outcome": "win", "spice": 1000, "loot_spice_eq": 1000.0},
            {"ts": T0 + 20.0, "target_coords": "02:380:04", "outcome": "draw", "spice": 0, "loot_spice_eq": 0.0},
        ],
    )
    assert (tel_battles["wins"], tel_battles["losses"], tel_battles["success_rate"]) == (1, 1, 0.5)
