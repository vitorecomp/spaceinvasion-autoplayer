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
from backend.runtime.bridge import GameApiBridge, ModularGameApiBridge
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from backend.runtime.bridge._helpers_sig import automation_caller_scope
from backend.runtime.bridge._raid_risk import apply_raid_risk_blocks
from backend.session.executor import ActionExecutor, ExecutionResult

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
    for coords in (SWAN, ROCK, NEW):
        assert (
            now + RAID_RISK_BLOCK_SECONDS - 5.0
            < float(str(rows[coords]["blocked_until_ts"]))
            < now + RAID_RISK_BLOCK_SECONDS + 60.0
        )
    assert str(rows[SWAN]["block_reason"]).startswith(
        "Battle lost here on 2026-11-22 12:17:26 and the latest spy report"
    )
    assert str(rows[ROCK]["block_reason"]).startswith("The spy report hides the fleet and defence of this planet")
    assert str(rows[NEW]["block_reason"]).startswith("The spy report hides the fleet and defence of this planet")
    for coords in (OPEN, FORT):  # OPEN never lost/hidden; FORT has a fresh READ report AFTER fort-1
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

    # Winning battles on SWAN does NOT clear its hidden report: only a clean READ spy report opens SWAN and NEW.
    _battle(store, "swan-3", SWAN, "2026-11-23 02:00:00", "win", now + 10.0, their_loss=40_000)
    assert "destroyed defender units" in str(_rows(bridge)[SWAN]["block_reason"])
    _battle(store, "swan-4", SWAN, "2026-11-23 03:00:00", "win", now + 20.0)
    assert str(_rows(bridge)[SWAN]["block_reason"]).startswith("The spy report hides the fleet and defence")
    _spy(_db(bridge), SWAN, READ, now + 30.0)
    _spy(_db(bridge), NEW, READ, now + 30.0)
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

    # With reports a minute old: OPEN and FORT (fresh clean report after fort-1) raid; ROCK/SWAN/NEW stay blocked.
    assert targets("ATTACK", now, tuple(rows.values())) == {OPEN, FORT}

    held = tuple(rows[coords] for coords in (SWAN, ROCK, NEW))
    # Clear all block & risk flags on a pair of targets to verify the block is the only gate
    # (_assemble_fleet_output emits top 2 SPY actions alongside ready ATTACK actions).
    without_block = tuple(
        {
            **row,
            "blocked_until_ts": 0.0,
            "block_reason": "",
            "server_blocked_until_ts": 0.0,
            "spy_blocked_until_ts": 0.0,
            "raid_risk_reason": "",
            "defence_hidden": False,
            "last_battle_lost": False,
            "ships": True,
        }
        for row in (rows[SWAN], rows[NEW])
    )
    later = now + 5 * 3600.0  # stale for normal targets, still inside 7d hidden-probe SPY cooldown
    much_later = now + 7 * 86400.0 + 60.0  # 7d SPY cooldown elapsed while ATTACK remains blocked
    assert targets("ATTACK", now, without_block) == {SWAN, NEW}
    assert targets("SPY", later, without_block) == {SWAN, NEW}
    assert targets("ATTACK", now, held) == set() and targets("ATTACK", later, held) == set()
    assert targets("SPY", later, held) == set()  # inside 7d hidden-report SPY cooldown
    assert targets("ATTACK", much_later, held) == set()
    assert targets("SPY", much_later, held) == {SWAN, ROCK, NEW}  # SPY cooldown independent of ATTACK block

    # Lost battle with a clean (non-hidden) report: ATTACK blocked, SPY allowed immediately once stale.
    _battle(store, "open-loss", OPEN, "2026-11-23 04:00:00", "loss", now - 30.0, own_loss=10_000)
    open_row = _rows(bridge)[OPEN]
    assert targets("ATTACK", later, (open_row,)) == set()
    assert targets("SPY", later, (open_row,)) == {OPEN}


def _galaxy_slot_html(gal: int, sys_num: int, slots: list[tuple[int, str, str, str, bool]]) -> str:
    rows = "".join(
        f"<tr class='{col}'><td>{pos}</td><td>{pname}</td><td>{own}{' [Spacia]' if is_sp else ''}</td>"
        f"<td><a href='indexInternal.es?page=galaxy&p={gal}:{sys_num}:{pos}'>x</a></td></tr>"
        for pos, pname, own, col, is_sp in slots
    )
    return f"<html><body><div>Galaxy [{gal}:{sys_num}]</div><table>{rows}</table></body></html>"


def _raid_bridge(
    pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    cfg: StrategyConfig,
    ships: dict[str, int],
    open_galaxy_fn: object,
) -> tuple[GameApiBridge, list[tuple[str, object]]]:
    from backend.core.config import save_strategy_config

    cfg_path = tmp_path / "cfg.json"
    save_strategy_config(cfg, cfg_path)

    class _Client:
        driver = None

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def ensure_in_game(self, priority: str = "normal") -> None:
            _ = priority

        def read_full_snapshot(self, **kwargs: object) -> GameState:
            _ = kwargs
            return state

        def open_galaxy(self, *, galaxy: int, system: int, priority: str = "interactive") -> str:
            _ = priority
            return str(open_galaxy_fn(galaxy, system))

    bridge = GameApiBridge(
        debug_port=9222,
        config_path=cfg_path,
        db_path=pg_dsn,
        log_dir=tmp_path / "logs",
        client_factory=lambda _p: _Client(),
        ensure_session_fn=lambda: None,
    )
    now = time.time()
    planet = PlanetState(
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
        buildings={"b1": 12, "b2": 10, "b3": 12, "b4": 10, "b5": 12, "b7": 6, "b9": 6, "b10": 10},
        ships=ships,
    )
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=now,
        account_points=100_000,
        newbie_protection=False,
        planets=(planet,),
        active_planet_id=301,
        researches={"r4": 8, "r5": 8, "r6": 5, "r8": 4, "r9": 4, "r10": 4},
        raid_stats={
            "page_cost_economics": {
                "day_view_price_res": 150_000,
                "night_view_price_res": 150_000,
                "using_default_view_price": False,
                "quiet_bucket_window_utc": "00:00-23:59",
            }
        },
    )
    bridge.ctx.last_state = state
    bridge.ctx.last_state_fetched_mono = time.monotonic()
    bridge.ctx.raid_stats_cache = dict(state.raid_stats)
    dispatched: list[tuple[str, object]] = []

    def _fake_execute_action(
        _self: ActionExecutor,
        _cli: object,
        _st: GameState,
        planned: PlannedAction,
        active_planet_confirmed: bool | None = None,
    ) -> ExecutionResult:
        _ = active_planet_confirmed
        dispatched.append((planned.kind, planned))
        return ExecutionResult(executed=True, dry_run=False, action=planned, message=f"ok {planned.reason}")

    monkeypatch.setattr(ActionExecutor, "execute_action", _fake_execute_action)
    return bridge, dispatched


def test_automated_attack_confirms_live_slot_runs_view_price_and_fails_closed(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 1: automated `cmd='attack'` checks view-price, calls open_galaxy, fails closed on missing, and aborts active targets."""
    galaxy_html_box = {"html": ""}
    galaxy_calls: list[tuple[int, int]] = []

    def _open_gal(g: int, s: int) -> str:
        galaxy_calls.append((g, s))
        return galaxy_html_box["html"]

    cfg = StrategyConfig(
        allow_raids=True,
        allow_pvp_in_az=True,
        inactive_raid_stage="stage0",
        spy_via_galaxy_bar=True,
    )
    bridge, dispatched = _raid_bridge(
        pg_dsn,
        tmp_path,
        monkeypatch,
        cfg=cfg,
        ships={"s3": 10, "s10": 5},
        open_galaxy_fn=_open_gal,
    )
    try:
        db = bridge.ctx.db
        assert db is not None
        now = time.time()
        db.record_galaxy_slots([GalaxySlot("02:381:05", 5, "LowY", "IdleLow", "yellow")], ts=now - 600.0)
        db.record_spy_report(
            SpyReport(target_coords="02:381:05", owner="IdleLow", resources=Resources(10_000, 0, 0, 0)),
            is_inactive=True,
            status_color="yellow",
            ts=now - 600.0,
        )
        db.record_galaxy_slots([GalaxySlot("02:381:06", 6, "RichY", "IdleRich", "yellow")], ts=now - 600.0)
        db.record_spy_report(
            SpyReport(target_coords="02:381:06", owner="IdleRich", resources=Resources(400_000, 100_000, 0, 0)),
            is_inactive=True,
            status_color="yellow",
            points=100_000,
            ts=now - 600.0,
        )
        db.record_galaxy_slots([GalaxySlot("02:381:07", 7, "RichY2", "IdleRich2", "yellow")], ts=now - 600.0)
        db.record_spy_report(
            SpyReport(target_coords="02:381:07", owner="IdleRich2", resources=Resources(400_000, 100_000, 0, 0)),
            is_inactive=True,
            status_color="yellow",
            points=100_000,
            ts=now - 600.0,
        )
        bridge.ctx.raid_targets = tuple(bridge.state_cache.enrich_raid_targets(db.get_spy_targets(limit=50)))

        with automation_caller_scope("commander"):
            # 1) Automated yellow attack below view-price (10k < 150k) holds BEFORE opening galaxy!
            vp_res = bridge.handle_command({"command": "attack", "target_coords": "02:381:05", "dry_run": False})
            assert vp_res["executed"] is False
            assert "view-price" in str(vp_res["message"]).lower()
            assert galaxy_calls == []

            # 2) Unreadable/empty live galaxy HTML (has_live_slots=False, live_slot=None) fails closed!
            galaxy_html_box["html"] = "<html><body><div>empty</div></body></html>"
            miss_res = bridge.handle_command({"command": "attack", "target_coords": "02:381:06", "dry_run": False})
            assert miss_res["executed"] is False
            assert "could not confirm target" in str(miss_res["message"]).lower()
            assert galaxy_calls == [(2, 381)]

            # 3) Live galaxy now shows active light_red (even with allow_pvp_in_az=True): MUST abort!
            bridge.ctx.preflight_galaxy_system_cache.clear()
            galaxy_html_box["html"] = _galaxy_slot_html(2, 381, [(6, "RichY", "IdleRich", "light_red", False)])
            act_res = bridge.handle_command({"command": "attack", "target_coords": "02:381:06", "dry_run": False})
            assert act_res["executed"] is False
            assert "yellow" in str(act_res["message"]).lower()
            assert dispatched == []

            # 4) Live galaxy confirms yellow slot: passes preflight & dispatches s3 fleet!
            bridge.ctx.preflight_galaxy_system_cache.clear()
            galaxy_html_box["html"] = _galaxy_slot_html(2, 381, [(7, "RichY2", "IdleRich2", "yellow", False)])
            ok_res = bridge.handle_command({"command": "attack", "target_coords": "02:381:07", "dry_run": False})
            assert ok_res["executed"] is True
            assert len(dispatched) == 1
    finally:
        bridge.close()


def test_cmd_spy_ignores_30d_raid_risk_block_on_lost_battle_and_elapsed_hidden_target(
    pg_dsn: str, tmp_path: Path, store: DatabaseStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 3: `cmd='spy'` consults `spy_blocked_until_ts` instead of 30d `raid_risk` ATTACK block."""
    bridge, dispatched = _raid_bridge(
        pg_dsn,
        tmp_path,
        monkeypatch,
        cfg=StrategyConfig(allow_raids=True, spy_via_galaxy_bar=False),
        ships={"s3": 5, "s10": 10},
        open_galaxy_fn=lambda _g, _s: "",
    )
    try:
        db = bridge.ctx.db
        assert db is not None
        now = time.time()
        # OPEN: lost battle + older clean READ report -> 30d ATTACK block, 0d SPY block.
        _spy(db, OPEN, READ, now - 7200.0)
        _battle(store, "lost-open", OPEN, "2026-11-29 10:00:00", "loss", now - 4000.0, own_loss=50_000)
        # SWAN: >7d old HIDDEN report -> 30d ATTACK block, 7d SPY cooldown elapsed.
        _spy(db, SWAN, HIDDEN, now - (7 * 86400.0 + 4000.0))
        # NEW: <7d old HIDDEN report -> active 7d SPY cooldown holds SPY.
        _spy(db, NEW, HIDDEN, now - 3600.0)
        rows = db.get_spy_targets(limit=50)
        apply_raid_risk_blocks(bridge.ctx, rows, now=now)
        bridge.ctx.raid_targets = tuple(rows)

        res_open = bridge.handle_command({"command": "spy", "target_coords": OPEN, "dry_run": False})
        assert res_open["executed"] is True
        res_swan = bridge.handle_command({"command": "spy", "target_coords": SWAN, "dry_run": False})
        assert res_swan["executed"] is True
        res_new = bridge.handle_command({"command": "spy", "target_coords": NEW, "dry_run": False})
        assert res_new["executed"] is False
        assert "cooldown" in str(res_new["message"]).lower()
        assert len(dispatched) == 2
    finally:
        bridge.close()


def test_automated_non_spacia_attack_enforces_stage0_guards_and_docked_s3_only(
    pg_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 4: automated non-Spacia `cmd='attack'` enforces home galaxy, clean zero-fleet/zero-def report, and s3-only hulls."""
    slots_by_sys = {
        (2, 381): _galaxy_slot_html(
            2,
            381,
            [
                (4, "HiddenP", "HideOwn", "yellow", False),
                (5, "DefP", "DefOwn", "yellow", False),
                (6, "FleetP", "FleetOwn", "yellow", False),
                (7, "CleanG2", "CleanOwn", "yellow", False),
            ],
        ),
        (1, 100): _galaxy_slot_html(1, 100, [(5, "OutG1", "OutOwn", "yellow", False)]),
    }
    bridge, dispatched = _raid_bridge(
        pg_dsn,
        tmp_path,
        monkeypatch,
        cfg=StrategyConfig(allow_raids=True, inactive_raid_stage="stage0", spy_via_galaxy_bar=True),
        ships={"s1": 50, "s2": 40, "s3": 0, "s10": 5, "s12": 5},
        open_galaxy_fn=lambda g, s: slots_by_sys.get((g, s), ""),
    )
    try:
        db = bridge.ctx.db
        assert db is not None
        now = time.time()
        for c, own, rep_kwargs, raw_txt in (
            ("02:381:04", "HideOwn", {"resources": STOCK, "raw_text": HIDDEN}, HIDDEN),
            ("02:381:05", "DefOwn", {"resources": STOCK, "defense": {"d1": 2}, "raw_text": READ}, READ),
            ("02:381:06", "FleetOwn", {"resources": STOCK, "fleet": {"s1": 3}, "raw_text": READ}, READ),
            ("02:381:07", "CleanOwn", {"resources": STOCK, "raw_text": READ}, READ),
            ("01:100:05", "OutOwn", {"resources": STOCK, "raw_text": READ}, READ),
        ):
            g, s_n, p_n = [int(x) for x in c.split(":")]
            db.record_galaxy_slots([GalaxySlot(c, p_n, f"P{p_n}", own, "yellow")], ts=now - 600.0)
            db.record_spy_report(
                SpyReport(target_coords=c, owner=own, **rep_kwargs),
                is_inactive=True,
                status_color="yellow",
                ts=now - 600.0,
            )
            if raw_txt == HIDDEN:
                db.record_galaxy_slots([GalaxySlot(c, p_n, f"P{p_n}", own, "yellow")], ts=now - 600.0)
        rows = db.get_spy_targets(limit=50)
        for row in rows:
            if row["coords"] == "02:381:04":
                row["defence_hidden"] = True
                row["ships"] = False
        bridge.ctx.raid_targets = tuple(rows)

        with automation_caller_scope("commander"):
            # Out-of-galaxy, hidden, defended, and unit-fleet targets MUST abort before launch.
            for blocked_tgt in ("01:100:05", "02:381:04", "02:381:05", "02:381:06"):
                res_b = bridge.handle_command({"command": "attack", "target_coords": blocked_tgt, "dry_run": False})
                assert res_b["executed"] is False, blocked_tgt
            # Clean G2 yellow with 0 docked s3 (even though s1/s2/s12 are docked!) MUST abort.
            res_nos3 = bridge.handle_command({"command": "attack", "target_coords": "02:381:07", "dry_run": False})
            assert res_nos3["executed"] is False
            assert dispatched == []

            # Docked 3x s3 alongside s1/s2/s12 -> launches strictly s3 only (no s1/s2/s12).
            cur_st = bridge.ctx.last_state
            assert cur_st is not None
            updated_p = PlanetState(
                planet_id=cur_st.planets[0].planet_id,
                name=cur_st.planets[0].name,
                coords=cur_st.planets[0].coords,
                planet_type=cur_st.planets[0].planet_type,
                temperature=cur_st.planets[0].temperature,
                fields_used=cur_st.planets[0].fields_used,
                fields_max=cur_st.planets[0].fields_max,
                resources=cur_st.planets[0].resources,
                storage=cur_st.planets[0].storage,
                energy=cur_st.planets[0].energy,
                buildings=cur_st.planets[0].buildings,
                ships={"s1": 50, "s2": 40, "s3": 3, "s10": 5, "s12": 5},
            )
            bridge.ctx.last_state = GameState(
                universe_id=cur_st.universe_id,
                user_id=cur_st.user_id,
                nickname=cur_st.nickname,
                timestamp=cur_st.timestamp,
                account_points=cur_st.account_points,
                newbie_protection=False,
                planets=(updated_p,),
                active_planet_id=301,
                researches=cur_st.researches,
                raid_stats=cur_st.raid_stats,
            )
            res_ok = bridge.handle_command({"command": "attack", "target_coords": "02:381:07", "dry_run": False})
            assert res_ok["executed"] is True
            assert len(dispatched) == 1
            reason_sent = str(getattr(dispatched[0][1], "reason", ""))
            assert "3x s3" in reason_sent
            for forbidden in ("s1,", "s2,", "s2]", "s12"):
                assert forbidden not in reason_sent
    finally:
        bridge.close()
