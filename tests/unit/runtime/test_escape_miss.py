"""Regression tests for ``escape-miss`` (#606/#608/#622): reload persistence, isolation, value cargo, battle sync, 2h SPY watch."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch
from zoneinfo import ZoneInfo

import psycopg

from backend.combat.cargo import plan_escape_flight
from backend.core.config import StrategyConfig
from backend.core.hostile_alerts import (
    HOSTILE_IMPACT_COOLDOWN_META_KEY,
    STARBASE_VALUE_WEIGHTS_META_KEY,
    extract_escape_resource_weights,
    merge_hostile_attack_alerts,
    pack_escape_cargo,
    resolve_hostile_locked_planet_ids,
)
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
)
from backend.db.config_store import save_strategy_config
from backend.parsing import InboxMessage
from backend.planner.heuristics import plan_actions
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.operator_alerts import (
    bind_operator_alert_hooks,
    notify_defense_battle_report,
)
from backend.runtime.commander.executor import pick_next_ready_action
from backend.runtime.commander.wakeup import compute_next_wakeup_seconds, parse_bot_control_snapshot
from tests.pg_harness import get_shared_pg_harness

_FAKE_NTFY_URL = "https://ntfy.sh/si-escape-miss-secret-112233"
_BERLIN = ZoneInfo("Europe/Berlin")


class _Clock:
    def __init__(self, start: float) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


def _planet(
    pid: int,
    name: str,
    coords: str,
    *,
    resources: Resources = Resources(),
    ships: dict[str, int] | None = None,
    buildings: dict[str, int] | None = None,
    b8: int = 2,
    b10: int = 4,
) -> PlanetState:
    bld = dict(buildings or {"b1": 6, "b2": 2, "b3": 3, "b5": 8, "b8": b8, "b9": 3, "b10": b10})
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        resources=resources,
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 200),
        buildings=bld,
        ships=dict(ships or {}),
        defense={},
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
        building_offers=(
            BuildingOffer(
                building_id=1,
                name="Pig iron mine",
                current_level=bld.get("b1", 1),
                target_level=bld.get("b1", 1) + 1,
                cost=Resources(50_000, 20_000, 10_000, 0),
                can_build=False,
                status_text="Not enough resources",
            ),
        ),
    )


def _new_bridge(dsn: str, log_dir: Path, *, cfg: StrategyConfig) -> GameApiBridge:
    cfg_path = log_dir / "config.yaml"
    save_strategy_config(cfg, cfg_path)

    class _NoBrowser:
        def __enter__(self):
            raise AssertionError("Browser client must not be invoked here")

        def __exit__(self, *_exc: object) -> None:
            return None

    return GameApiBridge(
        debug_port=0,
        log_dir=log_dir,
        config_path=cfg_path,
        db_backend="postgres",
        db_url=dsn,
        client_factory=lambda _p: _NoBrowser(),
        ensure_session_fn=lambda: None,
    )


def test_escape_cargo_starbase_value_weights_vs_fallback() -> None:
    """Attacked colonies rank M/K/S by live starbase weights (Pig iron forced to 0, fills only leftover hold)."""
    tc = _planet(
        12452,
        "#TC Planet",
        "02:379:04",
        resources=Resources(pig_iron=2_482_503, metal=9_454, kryptonite=209_616, spice=244_313),
        ships={"s4": 14, "s11": 22},
    )
    weights = {"metal": 1.0, "pig_iron": 0.474687, "kryptonite": 0.312172, "spice": 0.2328}

    fallback_plan = plan_escape_flight(tc, target_coords="02:380:12", fuel_reserve_spice=500)
    assert fallback_plan.feasible is True
    assert fallback_plan.ships == {"s4": 14, "s11": 22}
    assert fallback_plan.cargo == Resources(pig_iron=87_457, metal=9_454, kryptonite=209_616, spice=243_813)

    # Even with inflated pig_iron weight (0.475 > 0.312 > 0.233), M/K/S fill first and Pig iron gets only leftover 87,457.
    weighted_plan = plan_escape_flight(
        tc,
        target_coords="02:380:12",
        fuel_reserve_spice=500,
        resource_weights=weights,
    )
    assert weighted_plan.feasible is True
    assert weighted_plan.cargo == Resources(pig_iron=87_457, metal=9_454, kryptonite=209_616, spice=243_813)
    assert pack_escape_cargo(tc.resources, 100_000, fuel_reserve_spice=500, resource_weights=weights) == Resources(
        pig_iron=0, metal=9_454, kryptonite=90_046, spice=0
    )

    # Live M/K/S scarcity order is respected (not hardcoded): Kryptonite-scarce vs Spice-scarce vs Pig-only weights.
    tg_stock = Resources(pig_iron=2_892_553, metal=500_000, kryptonite=600_000, spice=400_000)
    assert pack_escape_cargo(
        tg_stock,
        650_500,
        fuel_reserve_spice=500,
        resource_weights={"metal": 0.4, "pig_iron": 2.0, "kryptonite": 1.6, "spice": 0.2},
    ) == Resources(pig_iron=0, metal=50_000, kryptonite=600_000, spice=0)
    assert pack_escape_cargo(
        tg_stock,
        450_500,
        fuel_reserve_spice=500,
        resource_weights={"metal": 0.1, "pig_iron": 2.0, "kryptonite": 0.3, "spice": 1.8},
    ) == Resources(pig_iron=0, metal=0, kryptonite=50_500, spice=399_500)
    assert pack_escape_cargo(
        tg_stock,
        650_500,
        fuel_reserve_spice=500,
        resource_weights={"metal": 0.0, "pig_iron": 1.5, "kryptonite": 0.0, "spice": 0.0},
    ) == Resources(pig_iron=0, metal=500_000, kryptonite=150_000, spice=0)

    extracted = extract_escape_resource_weights(
        GameState(
            universe_id=31,
            user_id=1,
            nickname="player",
            timestamp=1_795_642_260.0,
            planets=(tc,),
            raid_stats={STARBASE_VALUE_WEIGHTS_META_KEY: weights},
        )
    )
    assert extracted == {"metal": 1.0, "kryptonite": 0.312172, "spice": 0.2328, "pig_iron": 0.0}


def test_alert_persists_across_rebuilds_and_api_reload_until_arrival_or_clear() -> None:
    """Hostile ATTACK survives non-home rebuilds, action-page parses, and full bridge reload + logs runtime_events."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="esc_persist", from_template=True)
    base_ts = datetime(2026, 11, 25, 21, 31, 0, tzinfo=_BERLIN).timestamp()
    clock = _Clock(base_ts)
    calls: list[dict[str, object]] = []

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    cfg = StrategyConfig(
        allow_fleetsave=True,
        operator_alert_repeat_minutes=30,
        operator_alert_idle_minutes=0,
        operator_alert_hostile_mode="all",
    )
    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_em_rel_") as td:
        tc = _planet(12452, "#TC", "02:379:04", resources=Resources(500_000, 10_000, 10_000, 50_000), ships={"s11": 22})
        tf = _planet(
            12484, "#TF", "02:380:12", resources=Resources(100_000, 100_000, 100_000, 100_000), ships={"s2": 5}
        )
        atk = FleetAlert(
            mission="ATTACK",
            hostile=True,
            summary="Enemy Attack by Ferengi__Quark -> [02:379:04] in 00:11:00",
            target_coords="02:379:04",
            target_name="#TC",
            origin_coords="04:130:09",
            attacker="Ferengi__Quark",
            attacker_id=3034,
            remaining_seconds=660.0,
            arrival_ts=clock() + 660.0,
            ships_detail="2.227 Spaceships",
            row_id=1900420474,
            source="fadata",
        )
        st = GameState(
            universe_id=31,
            user_id=1,
            nickname="Hero",
            active_planet_id=12452,
            planets=(tc, tf),
            researches={},
            fleet_alerts=(atk,),
            timestamp=clock(),
        )
        bridge = _new_bridge(dsn, Path(td), cfg=cfg)
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            bridge.state_cache.record_state(st, fetched_home=True, fetched_buildings=True)
            bridge.lifecycle.persist_runtime_state()
            # Phone alert includes planned escape time clause (2d).
            assert len(calls) == 1
            assert "escape planned: immediate" in str(calls[0]["message"])

            # Non-home rebuild (even with unrelated SPY row) preserves active ATTACK alert.
            clock.advance(30.0)
            spy_only = FleetAlert(
                mission="SPY",
                hostile=False,
                summary="Enemy Spy -> [02:380:12]",
                target_coords="02:380:12",
                source="fadata",
            )
            st_non_home = replace(st, fleet_alerts=(spy_only,), timestamp=clock())
            merged_partial = bridge.state_cache.record_state(st_non_home, fetched_home=False, fetched_buildings=True)
            assert any(a.row_id == 1900420474 for a in merged_partial.fleet_alerts)

            # Pure alert merge preserves active ATTACK alert across non-home page rebuilds.
            preserved = merge_hostile_attack_alerts(
                (),
                merged_partial.fleet_alerts,
                fetched_home=False,
                now_ts=clock(),
            )
            assert any(a.row_id == 1900420474 for a in preserved)
        finally:
            bridge.close()

        # Simulate full API restart/reload from PostgreSQL.
        bridge2 = _new_bridge(dsn, Path(td), cfg=cfg)
        try:
            bind_operator_alert_hooks(bridge2.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            assert bridge2.ctx.last_state is not None
            assert any(a.row_id == 1900420474 for a in bridge2.ctx.last_state.fleet_alerts)

            # Advance past arrival_ts -> active attack expires, post-impact 5m lock arms.
            clock.advance(640.0)
            post_imp = bridge2.state_cache.record_state(
                replace(st, fleet_alerts=(), timestamp=clock()),
                fetched_home=False,
            )
            assert not any(a.row_id == 1900420474 for a in post_imp.fleet_alerts)
            enriched = bridge2.ledgers.attach_raid_stats(post_imp)
            assert 12452 in resolve_hostile_locked_planet_ids(enriched, now_ts=clock())
        finally:
            bridge2.close()

    with psycopg.connect(dsn, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT kind, message, details_json FROM runtime_events WHERE kind = 'hostile_alert_detected'"
        ).fetchall()
    assert len(rows) >= 1
    raw_det = rows[0][2]
    det = raw_det if isinstance(raw_det, dict) else json.loads(str(raw_det))
    assert det["target_coords"] == "02:379:04"
    assert det["first_seen_ts"] == base_ts
    assert det["arrival_ts"] == base_ts + 660.0


def test_escape_executes_first_ahead_of_parallel_builds_and_isolates_planet_until_5m_post_impact() -> None:
    """ESCAPE_FLIGHT beats only_parallel_builds and blocks ALL fleet missions from/to locked planet until +300s."""
    now_ts = 1_795_642_260.0
    tc = _planet(
        12452,
        "#TC",
        "02:379:04",
        resources=Resources(2_482_503, 0, 0, 50_000),
        ships={"s4": 14, "s11": 22, "s10": 5},
    )
    tf = _planet(
        12484,
        "#TF",
        "02:380:12",
        resources=Resources(1_500_000, 1_500_000, 1_500_000, 500_000),
        ships={"s2": 100, "s4": 40, "s10": 10, "s11": 10, "s8": 1},
    )
    gg = _planet(
        12454,
        "#GG",
        "02:381:05",
        resources=Resources(50_000, 0, 0, 10_000),
        ships={"s1": 5},
    )
    atk = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Enemy Attack by Ferengi__Quark -> [02:379:04] in 00:11:00",
        target_coords="02:379:04",
        remaining_seconds=660.0,
        arrival_ts=now_ts + 660.0,
        row_id=1900420474,
        source="fadata",
    )
    raid_tgt: dict[str, object] = {
        "coords": "02:381:11",
        "name": "Spacia",
        "owner": "Spacia",
        "planet_type": "normal",
        "status_color": "yellow",
        "is_spacia": True,
        "has_debris": True,
        "resources": {"pig_iron": 200_000, "metal": 200_000, "kryptonite": 200_000, "spice": 50_000},
        "loot_score": 500_000.0,
        "can_attack_safe": True,
        "spied_at": now_ts,
        "spy_reports": 1,
    }
    st_active = GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        active_planet_id=12452,
        planets=(tc, tf, gg),
        researches={"r1": 4, "r2": 4, "r7": 2},
        fleet_alerts=(atk,),
        raid_targets=(raid_tgt,),
        timestamp=now_ts,
    )
    cfg = StrategyConfig(
        allow_fleetsave=True,
        allow_transport=True,
        allow_multi_planet=True,
        allow_raids=True,
        allow_galaxy_scan=True,
        min_colony_fields=100,
    )

    acts = plan_actions(st_active, config=cfg, now_ts=now_ts)
    assert any(a.kind == "ESCAPE_FLIGHT" and a.planet_id == 12452 and a.executable_now for a in acts)
    # Zero non-escape fleet actions originating from or targeting #TC (02:379:04).
    fleet_kinds = {"ATTACK", "ALIEN_ATTACK", "RECYCLE", "SPY", "TRANSPORT", "STATION", "COLONIZE"}
    for a in acts:
        if a.kind in fleet_kinds:
            assert a.planet_id != 12452, f"unexpected outbound {a}"
            assert a.target_id != 12452, f"unexpected inbound {a}"
            assert "02:379:04" not in a.target_name, f"unexpected coord target {a}"
    # Healthy pair (#TF -> #GG) still gets planned.
    assert any(a.kind == "TRANSPORT" and a.planet_id == 12484 and a.target_id == 12454 for a in acts)

    # Commander pick_next_ready_action must choose ESCAPE_FLIGHT even when only_parallel_builds=True!
    b_act = PlannedAction("P1", "BUILD", 12484, "02:380:12", "Pig iron mine", "build", executable_now=True)
    t_to_tc = PlannedAction(
        "P1",
        "TRANSPORT",
        12484,
        "02:380:12",
        "Transport -> 02:379:04 (#TC)",
        "supply",
        target_id=12452,
        executable_now=True,
    )
    esc_act = next(a for a in acts if a.kind == "ESCAPE_FLIGHT" and a.executable_now)
    picked = pick_next_ready_action(
        [b_act, t_to_tc, esc_act],
        attempted=set(),
        built_pids=set(),
        is_ai_planner=True,
        only_parallel_builds=True,
    )
    assert picked is not None and picked.kind == "ESCAPE_FLIGHT" and picked.planet_id == 12452

    # 5m post-impact lock holds through +299s even without fleet_alerts, and clears at +301s.
    imp_ts = now_ts + 660.0
    st_299 = replace(
        st_active,
        fleet_alerts=(),
        timestamp=imp_ts + 299.0,
        raid_stats={HOSTILE_IMPACT_COOLDOWN_META_KEY: {12452: imp_ts + 300.0}},
    )
    acts_299 = plan_actions(st_299, config=cfg, now_ts=imp_ts + 299.0)
    assert not any(
        a.kind in fleet_kinds and (a.planet_id == 12452 or a.target_id == 12452 or "02:379:04" in a.target_name)
        for a in acts_299
    )

    st_301 = replace(st_299, timestamp=imp_ts + 301.0)
    acts_301 = plan_actions(st_301, config=cfg, now_ts=imp_ts + 301.0)
    assert any(a.kind in fleet_kinds and (a.planet_id == 12452 or a.target_id == 12452) for a in acts_301)


def test_phone_alert_deferred_escape_and_defense_battle_report_plus_recalled_event() -> None:
    """Phone alerts carry deferred (arrival-20m) timing and defense battle outcome; recalled & landed log events."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="esc_alerts", from_template=True)
    base_ts = datetime(2026, 11, 25, 18, 0, 0, tzinfo=_BERLIN).timestamp()
    clock = _Clock(base_ts)
    calls: list[dict[str, object]] = []

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    cfg = StrategyConfig(
        allow_fleetsave=True,
        operator_alert_repeat_minutes=30,
        operator_alert_idle_minutes=0,
        operator_alert_hostile_mode="all",
    )
    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_em_al_") as td:
        tc = _planet(12452, "#TC", "02:379:04", resources=Resources(10_000, 10_000, 10_000, 10_000), ships={"s4": 5})
        tf = _planet(12484, "#TF", "02:380:12")
        far_atk = FleetAlert(
            mission="ATTACK",
            hostile=True,
            summary="Enemy Attack -> [02:379:04] in 01:30:00",
            target_coords="02:379:04",
            attacker="FarFoe",
            attacker_id=901,
            remaining_seconds=5400.0,
            arrival_ts=clock() + 5400.0,
            ships_detail="100x Battleship",
            row_id=8801,
            source="fadata",
        )
        st = GameState(
            universe_id=31,
            user_id=1,
            nickname="Hero",
            active_planet_id=12452,
            planets=(tc, tf),
            researches={},
            fleet_alerts=(far_atk,),
            timestamp=clock(),
        )
        bridge = _new_bridge(dsn, Path(td), cfg=cfg)
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            bridge.state_cache.record_state(st, fetched_home=True)
            assert len(calls) == 1
            body = str(calls[0]["message"])
            expected_clk = datetime.fromtimestamp(base_ts + 4200.0, tz=_BERLIN).strftime("%H:%M")
            assert "arrival - 20m" in body and expected_clk in body

            # Early recall -> home confirms gone before arrival -> logs outcome="recalled".
            clock.advance(600.0)
            bridge.state_cache.record_state(replace(st, fleet_alerts=(), timestamp=clock()), fetched_home=True)

            # 0-loot defense battle report -> writes `attack_loss` event + console notification, 0 phone alerts.
            bat_msg = InboxMessage(
                msg_uid="bat:def:991",
                server_msg_id="991",
                folder_type="battle",
                category="battle_report",
                coords="02:379:04",
                subject="Combat report [02:379:04]",
                parsed_data={
                    "battle_id": "991",
                    "coords": "02:379:04",
                    "attacker": "FarFoe",
                    "defender": "Hero",
                    "outcome": "loss",
                    "rounds": 2,
                    "defender_lost_spice": 0,
                    "attacker_lost_spice": 120000,
                    "loot": {},
                    "loot_spice_eq": 0.0,
                },
            )
            sent = notify_defense_battle_report(bridge.ctx, msg=bat_msg, defense_coords="02:379:04", state=st)
            assert sent == 0
            assert len(calls) == 1
            # Repeat dedupe + >1M loss sends 1 low-priority phone alert.
            big_loss_msg = InboxMessage(
                msg_uid="bat:def:992",
                server_msg_id="992",
                folder_type="battle",
                category="battle_report",
                coords="02:379:04",
                msg_date_text="2026-11-26 09:05:00",
                subject="Combat report [02:379:04]",
                parsed_data={
                    "battle_id": "992",
                    "coords": "02:379:04",
                    "attacker": "FarFoe",
                    "defender": "Hero",
                    "outcome": "win",
                    "rounds": 2,
                    "defender_lost_spice": 0,
                    "attacker_lost_spice": 0,
                    "loot": {"pig_iron": 600_000, "metal": 500_000},
                    "loot_spice_eq": 300_000.0,
                },
            )
            sent_big = notify_defense_battle_report(bridge.ctx, msg=big_loss_msg, defense_coords="02:379:04", state=st)
            assert sent_big == 1
            assert len(calls) == 2
            assert calls[1]["priority"] == "low"
            assert "FarFoe" in str(calls[1]["message"])
        finally:
            bridge.close()

    with psycopg.connect(dsn, autocommit=True) as conn:
        ev_rows = conn.execute(
            "SELECT details_json FROM runtime_events WHERE kind = 'hostile_alert_resolved' ORDER BY id ASC"
        ).fetchall()
        loss_ev_cnt = int(conn.execute("SELECT COUNT(*) FROM runtime_events WHERE kind = 'attack_loss'").fetchone()[0])
    assert loss_ev_cnt == 2
    assert len(ev_rows) >= 1
    raw_ev = ev_rows[0][0]
    ev_det = raw_ev if isinstance(raw_ev, dict) else json.loads(str(raw_ev))
    assert ev_det["outcome"] == "recalled"


def test_enemy_spy_2h_watch_keeps_60s_home_cadence_and_commander_wake() -> None:
    """Enemy SPY keeps 60s home cadence & <=60s commander wake for 2h even after probe alert disappears (#622)."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="esc_spy2h", from_template=True)
    base_ts = datetime(2026, 11, 25, 18, 0, 0, tzinfo=_BERLIN).timestamp()
    clock = _Clock(base_ts)
    mono = [1000.0]
    cfg = StrategyConfig(allow_fleetsave=True, operator_alert_repeat_minutes=30, operator_alert_idle_minutes=0)
    with (
        patch("backend.runtime.bridge._state_freshness.time.monotonic", side_effect=lambda: mono[0]),
        tempfile.TemporaryDirectory(prefix="si_em_spy_") as td,
    ):
        bridge = _new_bridge(dsn, Path(td), cfg=cfg)
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=lambda **_: (True, None), clock=clock, sync_dispatch=True)
            hub = _planet(101, "Hub", "02:380:12")
            spy_st = GameState(
                universe_id=31,
                user_id=1,
                nickname="Hero",
                active_planet_id=101,
                planets=(hub,),
                researches={},
                fleet_alerts=(
                    FleetAlert(
                        mission="SPY",
                        hostile=False,
                        summary="Enemy Spy -> [02:380:12]",
                        target_coords="02:380:12",
                        attacker="Peeker",
                        source="fadata",
                    ),
                ),
                timestamp=clock(),
            )
            bridge.state_cache.record_state(spy_st, fetched_home=True)

            # Even 30m later after spy probe left home alerts, watch remains active for 2h!
            clock.advance(1800.0)
            mono[0] += 1800.0
            cleared_st = bridge.state_cache.record_state(
                replace(spy_st, fleet_alerts=(), timestamp=clock()), fetched_home=True
            )
            assert bridge.state_cache.is_home_fresh(mono[0] + 59.0) is True
            assert bridge.state_cache.is_home_fresh(mono[0] + 60.0) is False

            bc = bridge.get_bot_control()
            assert bc["enemy_spy_watch_active"] is True
            snap = parse_bot_control_snapshot(bc, cfg, run_loop=True, effective_live=True)
            assert snap.enemy_spy_watch_active is True

            # Commander idle / quiet-hours / long-interval wake all clamp <= 57s (<=60s with max 2.5s jitter).
            enriched = bridge.ledgers.attach_raid_stats(cleared_st)
            wait_act = PlannedAction(
                "P2", "BUILD", 101, "02:380:12", "Mine", "wait", executable_now=False, wait_seconds=900.0
            )
            wake_s, wake_reason = compute_next_wakeup_seconds(
                enriched,
                wait_act,
                min_interval_s=120.0,
                max_idle_s=900.0,
                quiet_hours_active=True,
                enemy_spy_watch_active=snap.enemy_spy_watch_active,
            )
            assert wake_s <= 57.0
            assert "SPY" in wake_reason

            # Past 2h (+7200s total) expires cleanly back to 600s normal cadence & normal wake.
            clock.advance(5405.0)
            mono[0] += 5405.0
            bridge.state_cache.record_state(replace(spy_st, fleet_alerts=(), timestamp=clock()), fetched_home=True)
            assert bridge.state_cache.is_home_fresh(mono[0] + 120.0) is True
            bc2 = bridge.get_bot_control()
            assert bc2["enemy_spy_watch_active"] is False
            wake2, _ = compute_next_wakeup_seconds(
                bridge.ledgers.attach_raid_stats(replace(spy_st, fleet_alerts=(), timestamp=clock())),
                None,
                min_interval_s=120.0,
                max_idle_s=900.0,
                quiet_hours_active=True,
                enemy_spy_watch_active=False,
            )
            assert wake2 >= 120.0
        finally:
            bridge.close()
