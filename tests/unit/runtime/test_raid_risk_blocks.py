"""Tests that a raid target is held back after a lost battle or a spy report that hides its defence.

The facts are read from `battle_reports` and `spy_reports`, the block is put on the raid target row,
and the planner and the `attack` handler act on that row.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
import time

import pytest

from backend.combat.raid_risk import RAID_RISK_BLOCK_SECONDS
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.db.queries import TargetRaidRisk, query_target_raid_risks
from backend.db.repos import BattleReportInput
from backend.db.store import DatabaseStore
from backend.parsing.models import GalaxySlot, SpyReport
from backend.planner.heuristics import plan_fleet_and_attack_actions
from backend.runtime.api.handlers._exec_fleet_helpers import lookup_target_slot_and_row
from backend.runtime.bridge import ModularGameApiBridge
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway

SWAN, ROCK, NEW, OPEN, FORT = "02:266:08", "02:400:05", "02:377:09", "02:382:07", "02:378:15"
STOCK = Resources(4_793_443, 1_534_707, 2_893_576, 389_945)

# The text the inbox stores for a report whose probe was shot down (02:266:08, 2026-11-22), shortened.
HIDDEN = (
    '2026-11-22 18:32:37 System Swan [02:266:08] spy report Spaceinvasion { "info": { "si": "classic", '
    '"type": "spy-report" }, "reportID": 24861314, "planet": { "id": 10648, "coords": "02:266:08", '
    '"type": "PLANET", "name": "Swan", "resources": [ 4793443, 1534707, 2893576, 389945 ], "energy": 261202, '
    '"buildings": false, "ships": false, "defense": false, "researches": false, "teleporter": '
    '{ "active": false, "energy": 0 } }, "chance": 100, "destroyed": 1 } '
    "Your 1 spyprobes are found and shot down! Spy report from Swan [02:266:08]"
)
# A report whose probe read every section and found neither ships nor defence.
READ = (
    '2026-11-22 18:40:02 System Colony [02:382:07] spy report Spaceinvasion { "info": { "si": "classic", '
    '"type": "spy-report" }, "planet": { "coords": "02:382:07", "type": "PLANET", "name": "Colony", '
    '"resources": [ 4793443, 1534707, 2893576, 389945 ], "buildings": { "b1": { "name": "Pig iron mine", '
    '"level": 20 } }, "ships": [], "defense": [], "researches": [], "teleporter": { "active": false, '
    '"energy": 0 } }, "chance": 0, "destroyed": 0 } Spy report from Colony [02:382:07]'
)


@pytest.fixture()
def bridge(pg_dsn: str, tmp_path: Path) -> Iterator[ModularGameApiBridge]:
    made = ModularGameApiBridge(db_url=pg_dsn, db_backend="postgres", log_dir=tmp_path / "logs")
    try:
        yield made
    finally:
        made.close()


@pytest.fixture()
def store(pg_dsn: str) -> Iterator[DatabaseStore]:
    with DatabaseStore.from_dsn(pg_dsn, pool_size=2, max_overflow=0) as opened:
        yield opened


def _db(bridge: ModularGameApiBridge) -> RuntimeDatabaseGateway:
    db = bridge.ctx.db
    assert db is not None
    return db


def _spy(
    db: RuntimeDatabaseGateway, coords: str, text: str, ts: float, *, defense: dict[str, int] | None = None
) -> None:
    db.record_galaxy_slots(
        [GalaxySlot(coords=coords, position=int(coords[-2:]), name="Dormant", owner="idler", status_color="yellow")],
        ts=ts,
    )
    report = SpyReport(target_coords=coords, owner="idler", resources=STOCK, defense=dict(defense or {}), raw_text=text)
    db.record_spy_report(report, is_inactive=True, status_color="yellow", ts=ts)


def _battle(
    store: DatabaseStore,
    uid: str,
    coords: str,
    day: str,
    outcome: str,
    ts: float,
    own_loss: int = 0,
    their_loss: int = 0,
) -> None:
    row = BattleReportInput(
        msg_uid=uid,
        target_coords=coords,
        msg_date_text=day,
        outcome=outcome,
        attacker_lost_spice=own_loss,
        defender_lost_spice=their_loss,
        ts=ts,
    )
    with store.repositories() as repos:
        repos.raids.upsert_battle_reports([row], ts=ts)


def _risks(store: DatabaseStore) -> dict[str, TargetRaidRisk]:
    with store.session() as session:
        return {risk.target_coords: risk for risk in query_target_raid_risks(session)}


def _rows(bridge: ModularGameApiBridge) -> dict[str, dict[str, object]]:
    rows = bridge.state_cache.enrich_raid_targets(_db(bridge).get_spy_targets(limit=100))
    return {str(row["coords"]): row for row in rows}


def _seed(bridge: ModularGameApiBridge, store: DatabaseStore, now: float) -> None:
    """Five inactive planets, spied a minute ago: four with a hidden defence or a lost battle, one with neither."""
    db = _db(bridge)
    _spy(db, SWAN, HIDDEN, now - 60.0)  # hidden, two fleets lost
    _spy(db, ROCK, HIDDEN, now - 60.0)  # hidden, raided twice without a loss
    _spy(db, NEW, HIDDEN, now - 60.0)  # hidden, never fought
    _spy(db, OPEN, READ, now - 60.0)  # read, never fought
    _spy(db, FORT, READ, now - 60.0, defense={"d1": 2})  # read, defence named, one battle lost
    _battle(store, "swan-1", SWAN, "2026-11-22 05:41:57", "loss", now - 9000.0, own_loss=10_400)
    _battle(store, "swan-2", SWAN, "2026-11-22 12:17:26", "loss", now - 3000.0, own_loss=10_400)
    _battle(store, "rock-1", ROCK, "2026-11-21 21:43:09", "win", now - 9000.0)
    _battle(store, "rock-2", ROCK, "2026-11-21 21:46:31", "win", now - 8000.0)
    _battle(store, "fort-1", FORT, "2026-11-16 21:59:35", "loss", now - 7000.0, own_loss=67_133, their_loss=1_266)


def test_the_query_names_the_targets_with_a_lost_battle_or_a_hidden_defence(
    bridge: ModularGameApiBridge, store: DatabaseStore
) -> None:
    now = 1_795_390_000.0
    _seed(bridge, store, now)

    risks = _risks(store)
    assert set(risks) == {SWAN, ROCK, NEW, FORT}  # OPEN was read and never lost a battle
    assert risks[SWAN] == TargetRaidRisk(SWAN, now - 3000.0, "2026-11-22 12:17:26", True, False, now - 60.0, True)
    assert risks[ROCK] == TargetRaidRisk(ROCK, now - 8000.0, "2026-11-21 21:46:31", False, False, now - 60.0, True)
    assert risks[NEW] == TargetRaidRisk(NEW, 0.0, "", False, False, now - 60.0, True)
    assert risks[FORT] == TargetRaidRisk(FORT, now - 7000.0, "2026-11-16 21:59:35", True, True, now - 60.0, False)
    assert _db(bridge).get_target_raid_risks() == risks

    # One inbox scan stores its battles newest first and in the same second: the server time decides.
    _battle(store, "rock-4", ROCK, "2026-11-22 09:10:00", "draw", now - 500.0)
    _battle(store, "rock-3", ROCK, "2026-11-22 08:00:00", "win", now - 500.0)
    assert _risks(store)[ROCK].last_battle_lost is True  # a draw brings nothing home either
    assert _risks(store)[ROCK].last_battle_date == "2026-11-22 09:10:00"
    # A battle won with ships lost counts as lost: the planet shot back.
    _battle(store, "rock-5", ROCK, "2026-11-22 10:00:00", "win", now - 400.0, own_loss=5_200)
    assert _risks(store)[ROCK].last_battle_lost is True
    _battle(store, "rock-6", ROCK, "2026-11-22 11:00:00", "win", now - 300.0, their_loss=1_266)
    assert (_risks(store)[ROCK].last_battle_lost, _risks(store)[ROCK].last_battle_met_defence) == (False, True)
    _battle(store, "rock-7", ROCK, "2026-11-22 12:00:00", "win", now - 200.0)
    assert (_risks(store)[ROCK].last_battle_lost, _risks(store)[ROCK].last_battle_met_defence) == (False, False)

    # The last report counts: once a probe reads the planet, its defence is no longer hidden.
    _spy(_db(bridge), NEW, READ, now)
    assert NEW not in _risks(store)


def test_the_target_rows_carry_the_block_and_lose_it_with_a_won_battle_or_a_read_report(
    bridge: ModularGameApiBridge, store: DatabaseStore
) -> None:
    now = time.time()
    _seed(bridge, store, now)

    rows = _rows(bridge)
    for coords in (SWAN, NEW):
        assert (
            now + RAID_RISK_BLOCK_SECONDS - 5.0
            < float(str(rows[coords]["blocked_until_ts"]))
            < now + RAID_RISK_BLOCK_SECONDS + 60.0
        )
    assert str(rows[SWAN]["block_reason"]).startswith(
        "Battle lost here on 2026-11-22 12:17:26 and the spy report shows"
    )
    assert str(rows[NEW]["block_reason"]).startswith("The spy report hides the fleet and defence of this planet")
    for coords in (ROCK, OPEN, FORT):  # won without a loss; read; defence named, so the simulator decides
        assert (rows[coords]["blocked_until_ts"], rows[coords]["block_reason"]) == (0.0, "")
    assert rows[FORT]["defense"] == {"d1": 2}

    # A row read straight from the database for the `attack` handler carries the block too.
    assert bridge.ctx.raid_targets == ()
    direct, _slot = lookup_target_slot_and_row(bridge, SWAN)
    assert direct is not None and float(str(direct["blocked_until_ts"])) > now + 86400.0
    assert str(direct["block_reason"]).startswith("Battle lost here")

    # Nothing was stored: the block lives on the row that is built from the two tables.
    with store.session() as session:
        from sqlalchemy import text

        assert session.execute(text("SELECT count(*) FROM spy_targets WHERE blocked_until_ts > 0")).scalar_one() == 0
        assert session.execute(text("SELECT count(*) FROM bash_blocks")).scalar_one() == 0

    # The operator's war fleet wins at Swan and destroys its defence: transports alone still stay away.
    _battle(store, "swan-3", SWAN, "2026-11-23 02:00:00", "win", now + 10.0, their_loss=40_000)
    assert "destroyed defender units" in str(_rows(bridge)[SWAN]["block_reason"])
    # The next battle there meets nothing; a probe reads the new planet. Both are open.
    _battle(store, "swan-4", SWAN, "2026-11-23 03:00:00", "win", now + 20.0)
    _spy(_db(bridge), NEW, READ, now + 20.0)
    rows = _rows(bridge)
    for coords in (SWAN, NEW):
        assert (rows[coords]["blocked_until_ts"], rows[coords]["block_reason"]) == (0.0, "")


def test_a_report_that_reads_no_defence_after_a_lost_battle_opens_the_target_again(
    bridge: ModularGameApiBridge, store: DatabaseStore
) -> None:
    now = time.time()
    _spy(_db(bridge), OPEN, READ, now - 7200.0)
    _battle(store, "open-1", OPEN, "2026-11-22 20:07:10", "loss", now - 3600.0, own_loss=20_800)
    assert str(_rows(bridge)[OPEN]["block_reason"]).startswith("Battle lost here on 2026-11-22 20:07:10")

    _spy(_db(bridge), OPEN, READ, now - 60.0)
    assert _rows(bridge)[OPEN]["block_reason"] == ""


def _planet() -> PlanetState:
    return PlanetState(
        planet_id=301,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=25,
        fields_used=60,
        fields_max=320,
        resources=Resources(50_000, 50_000, 30_000, 40_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(1000, 400),
        buildings={"b1": 12, "b2": 10, "b3": 12, "b4": 10, "b5": 12, "b7": 6, "b9": 6, "b10": 6},
        ships={"s2": 40, "s10": 6},
    )


def test_the_planner_neither_raids_nor_probes_a_target_that_is_held_back(
    bridge: ModularGameApiBridge, store: DatabaseStore
) -> None:
    now = time.time()
    _seed(bridge, store, now)
    rows = _rows(bridge)
    cfg = StrategyConfig(
        planner_mode="priority",
        allow_multi_planet=True,
        allow_raids=True,
        allow_galaxy_scan=True,
        allow_colonize=False,
        allow_transport=False,
        allow_shipyard=False,
    )

    def targets(kind: str, at: float, raid_targets: tuple[dict[str, object], ...]) -> set[str]:
        state = GameState(
            universe_id=31,
            user_id=1,
            nickname="cmdr",
            timestamp=now,
            planets=(_planet(),),
            active_planet_id=301,
            researches={"r4": 8, "r5": 8, "r6": 5, "r8": 4, "r9": 4, "r10": 4},
            raid_targets=raid_targets,
        )
        actions = plan_fleet_and_attack_actions(state, config=cfg, now_ts=at)
        return {a.target_name.split(" ")[0] for a in actions if a.kind == kind}

    # With reports a minute old the plan raids the three open planets and leaves the other two out.
    assert targets("ATTACK", now, tuple(rows.values())) == {ROCK, OPEN, FORT}

    held = tuple(rows[coords] for coords in (SWAN, NEW))
    without_block = tuple({**row, "blocked_until_ts": 0.0, "block_reason": ""} for row in held)
    later = now + 5 * 3600.0  # every report is stale by then, and the planner asks for new ones
    # The block is what keeps them out: the same two rows without it are raided, and probed when stale.
    assert targets("ATTACK", now, without_block) == {SWAN, NEW}
    assert targets("SPY", later, without_block) == {SWAN, NEW}
    assert targets("ATTACK", now, held) == set() and targets("ATTACK", later, held) == set()
    assert targets("SPY", later, held) == set()  # no probe is spent on a planet that shoots it down
