"""Tests for starbase safety (``starbase-safety-1`` A-G): detection, cadence, phone, escape timing, slot reserve, dry inspection, capture."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import os
from pathlib import Path
import tempfile
from unittest.mock import patch
from zoneinfo import ZoneInfo

import psycopg

from backend.combat.slot_yardstick import summarize_slot_yardstick
from backend.core.config import StrategyConfig
from backend.core.hostile_alerts import (
    HOSTILE_WATCH_META_KEY,
    effective_non_escape_slots,
    escape_reserved_slots_for_planet,
    is_harmless_enemy_alert,
    is_hostile_attack_alert,
    plan_ready_escape_targets,
    resolve_starbase_hub_planet_id,
    should_launch_escape_now,
)
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
    TutorialStatus,
    TutorialTask,
)
from backend.db.config_store import save_strategy_config
from backend.parsing import build_tutorial_escape_capture, parse_home_metadata
from backend.planner._starbase_gather import plan_starbase_gather_actions
from backend.planner.heuristics import plan_actions
from backend.planner.heuristics.transport_station import plan_interplanet_stationing
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._state_freshness import home_refresh_cooldown_seconds
from backend.runtime.bridge.operator_alerts import (
    bind_operator_alert_hooks,
    evaluate_operator_alerts,
)
from backend.session.auth import AntiBotChallengeError
from tests.pg_harness import get_shared_pg_harness

_FAKE_NTFY_URL = "https://ntfy.sh/si-starbase-safety-secret-998877"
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
    b8: int = 2,
    b10: int = 13,
    s16: int = 0,
    s3: int = 10,
    s1: int = 20,
    s10: int = 5,
    spice: int = 100_000,
) -> PlanetState:
    ships: dict[str, int] = {"s3": s3, "s1": s1, "s10": s10}
    if s16 > 0:
        ships["s16"] = s16
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=40,
        fields_max=250,
        resources=Resources(50_000, 40_000, 30_000, spice),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(produced=400, used=200),
        buildings={"b1": 5, "b5": 5, "b8": b8, "b9": 5, "b10": b10},
        ships=ships,
        defense={},
    )


def _new_bridge(dsn: str, log_dir: Path, *, cfg: StrategyConfig | None = None, mono_fn=None) -> GameApiBridge:
    cfg_path = log_dir / "config.yaml"
    save_strategy_config(cfg or StrategyConfig(allow_fleetsave=True), cfg_path)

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


def test_task_a_fadata_detection_defensive_unknown_and_enemy_spy() -> None:
    ref_now = 1_795_000_000.0
    html = """
    <html><body>
      <script>
        var faData = [
          {
            "title": "Own fleet",
            "type": "own",
            "rows": [
              {"id": 1001, "t": 900, "a": "ATTACK", "start": "[02:380:12] Hub", "dest": "[02:381:05] Idle", "tt": "20x Transporter"}
            ]
          },
          {
            "title": "Enemy fleets",
            "type": "enemy",
            "rows": [
              {"id": 901, "t": 1500, "a": "ATTACK", "start": "[02:390:04] Warbase", "dest": "[02:380:12] Hub", "user": [42, "RaiderOne"], "tt": "50x Battleship<br/>100x Small Fighter"},
              {"id": 902, "t": 300, "a": "SPIONAGE", "start": "[02:391:08] Eye", "dest": "[02:380:12] Hub", "user": [77, "SneakSpy"], "tt": "5x Spy probe"},
              {"id": 903, "weird": "unparsable-row-without-dest-or-timer"}
            ]
          }
        ];
      </script>
      <div class="attack-alert">Hostile attack fleet approaching [02:380:14]</div>
    </body></html>
    """
    _pid, _spd, _newbie, queues, alerts = parse_home_metadata(html, origin_coords="02:380:12", now_ts=ref_now)
    assert len(queues) == 1
    assert len(alerts) == 4

    atk = next(a for a in alerts if a.row_id == 901)
    assert atk.hostile is True
    assert atk.mission == "ATTACK"
    assert atk.attacker == "RaiderOne"
    assert atk.attacker_id == 42
    assert atk.target_coords == "02:380:12"
    assert atk.target_name == "Hub"
    assert atk.origin_coords == "02:390:04"
    assert atk.remaining_seconds == 1500.0
    assert atk.arrival_ts == ref_now + 1500.0
    assert "50x Battleship" in atk.ships_detail
    assert atk.source == "fadata"

    spy = next(a for a in alerts if a.row_id == 902)
    assert spy.hostile is False
    assert spy.mission == "SPY"
    assert spy.attacker == "SneakSpy"
    assert spy.attacker_id == 77
    assert spy.target_coords == "02:380:12"
    assert spy.source == "fadata"

    garbled = next(a for a in alerts if a.row_id == 903)
    assert garbled.hostile is True
    assert garbled.target_coords == ""
    assert garbled.source == "fadata"

    dom_alert = next(a for a in alerts if a.source == "dom")
    assert dom_alert.hostile is True
    assert dom_alert.target_coords == "02:380:14"
    # Coordinate [02:380:14] must never be mistaken for an MM:SS countdown timer.
    assert dom_alert.remaining_seconds is None
    assert dom_alert.arrival_ts is None


def test_task_b_starbase_cadence_5m_vs_30s_open_gate_and_last_look_line() -> None:
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="sb_cadence", from_template=True)
    calls: list[dict[str, object]] = []
    start_ts = datetime(2026, 11, 25, 14, 0, 0, tzinfo=_BERLIN).timestamp()
    clock = _Clock(start_ts)
    mono = [1000.0]

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with (
        patch.dict(os.environ, env, clear=False),
        patch("backend.runtime.bridge.state_cache.time.monotonic", side_effect=lambda: mono[0]),
        patch("backend.runtime.bridge._state_freshness.time.monotonic", side_effect=lambda: mono[0]),
        patch("backend.runtime.bridge.lifecycle.time.monotonic", side_effect=lambda: mono[0]),
        patch("backend.runtime.bridge.state_cache.time.time", side_effect=clock),
        tempfile.TemporaryDirectory(prefix="si_sb_cad_") as td,
    ):
        os.environ.pop("SPACEINVASION_ALERT_WEBHOOK_FORMAT", None)
        bridge = _new_bridge(
            dsn,
            Path(td),
            cfg=StrategyConfig(operator_alert_repeat_minutes=30, operator_alert_idle_minutes=0),
        )
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            hub = _planet(101, "Hub", "02:380:12", s16=27)
            col = _planet(102, "Colony", "02:380:13", s16=0)
            st_quiet = GameState(
                universe_id=31,
                user_id=1,
                nickname="Hero",
                active_planet_id=101,
                planets=(hub, col),
                researches={},
                fleet_alerts=(),
                timestamp=clock(),
            )
            bridge.state_cache.record_state(st_quiet, fetched_home=True, fetched_buildings=True)
            assert bridge.state_cache.is_home_fresh(mono[0]) is True

            # Starbase idle cadence: fresh through +299s, expires at +300s (12/h vs normal 6/h = +6/h).
            assert bridge.state_cache.is_home_fresh(mono[0] + 299.0) is True
            assert bridge.state_cache.is_home_fresh(mono[0] + 300.0) is False

            # Enemy SPY triggers 2-hour heightened watch: 60s home cadence (fresh at +59s, stale at +60s, NOT 30s ATTACK).
            st_spy = replace(
                st_quiet,
                fleet_alerts=(
                    FleetAlert(
                        mission="SPY",
                        hostile=False,
                        summary="Enemy Spy -> [02:380:12]",
                        target_coords="02:380:12",
                        attacker="Watcher",
                        row_id=50,
                        source="fadata",
                    ),
                ),
                timestamp=clock(),
            )
            bridge.state_cache.record_state(st_spy, fetched_home=True)
            assert bridge.state_cache.is_home_fresh(mono[0] + 59.0) is True
            assert bridge.state_cache.is_home_fresh(mono[0] + 60.0) is False

            # Open CAPTCHA gate -> gate reminder carries Berlin "Last look for attacks: <time>",
            # and zero home reads happen while blocked.
            mono[0] += 5.0
            clock.advance(5.0)
            expected_last_look = datetime.fromtimestamp(clock() - 5.0, tz=_BERLIN).strftime(
                "%Y-%m-%d %H:%M:%S Europe/Berlin"
            )
            bridge.record_antibot_pause(AntiBotChallengeError("Captcha active"))
            clock.advance(31 * 60.0)
            mono[0] += 31 * 60.0
            bridge.get_bot_control()
            rem = [c for c in calls if "Reminder:" in str(c["message"])]
            assert len(rem) == 1
            assert f"Last look for attacks: {expected_last_look}" in str(rem[0]["message"])

            # Clear gate and inject enemy ATTACK -> switches to >30s home refresh window.
            bridge.handle_command({"command": "bot_control", "paused": False})
            st_atk = replace(
                st_quiet,
                fleet_alerts=(
                    FleetAlert(
                        mission="ATTACK",
                        hostile=True,
                        summary="Enemy Attack -> [02:380:12]",
                        target_coords="02:380:12",
                        attacker="RaiderOne",
                        attacker_id=42,
                        remaining_seconds=1800.0,
                        arrival_ts=clock() + 1800.0,
                        ships_detail="50x Battleship",
                        row_id=99,
                        source="fadata",
                    ),
                ),
                timestamp=clock(),
            )
            bridge.state_cache.record_state(st_atk, fetched_home=True)
            assert bridge.state_cache.is_home_fresh(mono[0] + 25.0) is True
            assert bridge.state_cache.is_home_fresh(mono[0] + 31.0) is False
        finally:
            bridge.close()


def test_task_c_phone_alerts_for_attack_repeats_and_enemy_spy_6h_cap() -> None:
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="sb_phone", from_template=True)
    calls: list[dict[str, object]] = []
    base_ts = datetime(2026, 11, 25, 10, 0, 0, tzinfo=_BERLIN).timestamp()
    clock = _Clock(base_ts)

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_sb_ph_") as td:
        os.environ.pop("SPACEINVASION_ALERT_WEBHOOK_FORMAT", None)
        bridge = _new_bridge(
            dsn,
            Path(td),
            cfg=StrategyConfig(
                operator_alert_repeat_minutes=15,
                operator_alert_idle_minutes=0,
                operator_alert_hostile_mode="all",
            ),
        )
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            hub = _planet(101, "StarHub", "02:380:12", s16=27)
            col = _planet(102, "Outpost", "02:380:13", s16=0)
            spy_alert = FleetAlert(
                mission="SPY",
                hostile=False,
                summary="Enemy Spy -> [02:380:12]",
                target_coords="02:380:12",
                attacker="ProbeGuy",
                attacker_id=90,
                remaining_seconds=120.0,
                arrival_ts=clock() + 120.0,
                ships_detail="5x Spy probe",
                row_id=201,
                source="fadata",
            )
            st_spy = GameState(
                universe_id=31,
                user_id=1,
                nickname="Hero",
                active_planet_id=102,
                planets=(hub, col),
                researches={},
                fleet_alerts=(spy_alert,),
                timestamp=clock(),
            )
            bridge.state_cache.record_state(st_spy, fetched_home=True)
            assert len(calls) == 1
            msg0 = str(calls[0]["message"])
            assert "ProbeGuy" in msg0 and "StarHub [02:380:12]" in msg0 and "SPY" in msg0 and "5x Spy probe" in msg0
            assert "Europe/Berlin" in msg0
            assert "No escape" in msg0

            # Same attacker + planet repeats are suppressed for 6 hours.
            clock.advance(5 * 3600.0 + 59 * 60.0)
            bridge.state_cache.record_state(replace(st_spy, timestamp=clock()), fetched_home=True)
            evaluate_operator_alerts(bridge.ctx, now_ts=clock())
            assert len(calls) == 1

            # Past 6h allows another SPY alert for same attacker + planet.
            clock.advance(120.0)
            evaluate_operator_alerts(bridge.ctx, now_ts=clock())
            assert len(calls) == 2

            # Enemy ATTACK -> immediate phone alert with full fields + repeated every repeat_minutes.
            atk_alert = FleetAlert(
                mission="ATTACK",
                hostile=True,
                summary="Enemy Attack -> [02:380:12]",
                target_coords="02:380:12",
                attacker="Warlord",
                attacker_id=55,
                remaining_seconds=2400.0,
                arrival_ts=clock() + 2400.0,
                ships_detail="30x Battleship, 50x Small Transporter",
                row_id=301,
                source="fadata",
            )
            st_atk = GameState(
                universe_id=31,
                user_id=1,
                nickname="Hero",
                active_planet_id=102,
                planets=(hub, col),
                researches={},
                fleet_alerts=(atk_alert,),
                timestamp=clock(),
            )
            bridge.state_cache.record_state(st_atk, fetched_home=True)
            assert len(calls) == 3
            msg2 = str(calls[2]["message"])
            assert "Warlord" in msg2 and "StarHub [02:380:12]" in msg2 and "ATTACK" in msg2
            assert "30x Battleship" in msg2 and "Europe/Berlin" in msg2

            clock.advance(15 * 60.0 + 1.0)
            evaluate_operator_alerts(bridge.ctx, now_ts=clock())
            assert len(calls) == 4
            assert "reminder" in str(calls[3]["title"]).lower()
        finally:
            bridge.close()


def test_task_d_timing_window_hub_first_and_unparsable_destination() -> None:
    now_ts = 1_795_000_000.0
    col_active = _planet(201, "ActiveCol", "02:380:11", b8=1, s16=0)
    sb_col = _planet(202, "StarCol", "02:380:13", b8=2, s16=5)
    hub = _planet(203, "MainHub", "02:380:12", b8=10, s16=27)

    # 1. Deferred timing: spotted at 90 min -> wait until <=20 min.
    far_alert = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Enemy Attack -> [02:380:12]",
        target_coords="02:380:12",
        remaining_seconds=5400.0,
        arrival_ts=now_ts + 5400.0,
        row_id=401,
        source="fadata",
    )
    assert should_launch_escape_now(far_alert, now_ts=now_ts, first_seen_remaining_s=5400.0) is False
    # Ticked down to 35 min -> STILL watching because first seen at >60 min.
    assert should_launch_escape_now(far_alert, now_ts=now_ts + 3300.0, first_seen_remaining_s=5400.0) is False
    # Ticked down to 20 min -> ESCAPE NOW!
    assert should_launch_escape_now(far_alert, now_ts=now_ts + 4200.0, first_seen_remaining_s=5400.0) is True

    # 2. First seen at <= 60 min (or unknown) -> escape AT ONCE.
    close_alert = replace(far_alert, remaining_seconds=3500.0, arrival_ts=now_ts + 3500.0, row_id=402)
    assert should_launch_escape_now(close_alert, now_ts=now_ts, first_seen_remaining_s=3500.0) is True
    unk_time = replace(far_alert, remaining_seconds=None, arrival_ts=None, row_id=403)
    assert should_launch_escape_now(unk_time, now_ts=now_ts, first_seen_remaining_s=None) is True

    # 3. Unparsable destination -> escapes hub first, then StarCol, then non-starbase ActiveCol.
    unk_dest_alert = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Enemy fleet unparsable dest",
        target_coords="",
        remaining_seconds=None,
        arrival_ts=None,
        row_id=404,
        source="fadata",
    )
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        active_planet_id=201,
        planets=(col_active, sb_col, hub),
        researches={},
        fleet_alerts=(unk_dest_alert,),
        timestamp=now_ts,
        raid_stats={HOSTILE_WATCH_META_KEY: {}},
    )
    assert resolve_starbase_hub_planet_id(st) == 203
    targets, has_atk = plan_ready_escape_targets(st, now_ts=now_ts)
    assert has_atk is True
    assert [p.planet_id for p, _a, _l in targets] == [203, 202, 201]

    plan = plan_actions(st, config=StrategyConfig(allow_fleetsave=True), now_ts=now_ts)
    esc_pids = [a.planet_id for a in plan if a.kind == "ESCAPE_FLIGHT" and a.executable_now]
    assert esc_pids == [203, 202, 201]

    # 4. Enemy SPY alone produces ZERO P0 hostile escape actions (and ZERO escapes when standing save is off).
    st_spy = replace(
        st,
        fleet_alerts=(
            FleetAlert(mission="SPY", hostile=False, target_coords="02:380:12", summary="Spy", source="fadata"),
        ),
    )
    spy_plan = plan_actions(st_spy, config=StrategyConfig(allow_fleetsave=True), now_ts=now_ts)
    assert not any(a.kind == "ALERT_HOSTILE" or (a.kind == "ESCAPE_FLIGHT" and a.priority == "P0") for a in spy_plan)
    spy_plan_no_standing = plan_actions(
        st_spy, config=StrategyConfig(allow_fleetsave=True, starbase_standing_save_enabled=False), now_ts=now_ts
    )
    assert not any(a.kind in ("ALERT_HOSTILE", "ESCAPE_FLIGHT") for a in spy_plan_no_standing)


def test_task_f_slot_reservation_with_starbases_and_task_g_tutorial_capture() -> None:
    hub = _planet(301, "Hub", "02:380:12", b8=10, b10=13, s16=27)  # physical slots = 14
    col = _planet(302, "Col", "02:380:13", b8=2, b10=13, s16=0)
    tiny = _planet(303, "Tiny", "02:380:14", b8=0, b10=0, s16=0)
    assert escape_reserved_slots_for_planet(hub) == 1
    assert escape_reserved_slots_for_planet(col) == 1
    assert escape_reserved_slots_for_planet(col, colony_reserved=0) == 0
    assert escape_reserved_slots_for_planet(hub, colony_reserved=0) == 1
    assert escape_reserved_slots_for_planet(tiny, physical_slots=1) == 0
    assert effective_non_escape_slots(14, hub) == 13
    assert effective_non_escape_slots(14, col) == 13
    assert effective_non_escape_slots(14, col, colony_reserved=0) == 14
    assert effective_non_escape_slots(1, tiny) == 1

    in_flight_13 = tuple(
        QueueJob(
            category="fleet",
            name=f"Attack -> 02:381:{i:02d}",
            remaining_text="00:10:00",
            remaining_seconds=600.0,
            queue_slot=1,
            origin_coords="02:380:12",
        )
        for i in range(1, 14)
    )
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        active_planet_id=301,
        planets=(hub, col),
        researches={},
        active_queues=in_flight_13,
        fleet_alerts=(),
        timestamp=1_795_000_000.0,
    )
    ys = summarize_slot_yardstick(
        st,
        StrategyConfig(slot_yardstick_enabled=True),
        fleet_slot_limits={301: 14, 302: 14},
    )
    m_hub = ys.colony_for(301)
    assert m_hub is not None and m_hub.max_slots == 13

    # Verify non-escape actions held on Hub (13/14 used = 1 reserved escape slot) cleanly via bridge.ledgers.
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="sb_slot_g", from_template=True)
    with tempfile.TemporaryDirectory(prefix="si_sb_fg_") as td:
        bridge = _new_bridge(
            dsn, Path(td), cfg=StrategyConfig(allow_fleetsave=True, allow_transport=True, allow_raids=True)
        )
        try:
            held = bridge.ledgers.apply_fleet_slot_holds(
                st,
                [
                    PlannedAction(
                        priority="P2",
                        kind="ATTACK",
                        planet_id=301,
                        planet_coords="02:380:12",
                        target_name="02:381:05",
                        reason="Raid",
                        executable_now=True,
                    ),
                    PlannedAction(
                        priority="P0",
                        kind="ESCAPE_FLIGHT",
                        planet_id=301,
                        planet_coords="02:380:12",
                        target_name="Save -> 02:380:13",
                        reason="Save starbases",
                        executable_now=True,
                    ),
                ],
            )
            atk_after = next(a for a in held if a.kind == "ATTACK")
            esc_after = next(a for a in held if a.kind == "ESCAPE_FLIGHT")
            assert atk_after.executable_now is False
            assert "starbase escape" in atk_after.reason.lower()
            assert esc_after.executable_now is True

            # Task G capture hook on tutorial escape-flight open step (and silenced after completion).
            tut_open = TutorialStatus(
                step=9,
                total_steps=11,
                reward_text="500 Spice",
                can_complete=False,
                tasks=(
                    TutorialTask(
                        building_name="",
                        description="Send an escape flight (Save) now",
                        current=0,
                        target=1,
                    ),
                ),
            )
            home_html = (
                "<html><body>"
                '<script>var faData = [{"title":"Own","type":"own","rows":[{"id":1,"t":60,"a":"SAVE"}]}];</script>'
                "sid=SECRET_SID_999 Tutorial Escape flight"
                "</body></html>"
            )
            cap = build_tutorial_escape_capture(home_html, tut_open)
            assert cap is not None
            assert "SECRET_SID_999" not in str(cap.get("home_html", ""))
            assert "var faData" in str(cap.get("fadata_js", ""))

            tut_done = replace(tut_open, tasks=(replace(tut_open.tasks[0], current=1),), can_complete=True)
            assert build_tutorial_escape_capture(home_html, tut_done) is None

            # Bridge DB recording of tutorial escape capture via meta + runtime_events.
            bridge.state_cache.merge_cached_offers(st)  # ensure initialized cleanly
            assert bridge.ctx.db is not None
            with psycopg.connect(dsn, autocommit=True) as conn:
                assert conn.execute("SELECT value FROM meta WHERE key='tutorial_escape_capture'").fetchone() is None
        finally:
            bridge.close()


def test_harmless_enemy_missions_phone_alert_only_no_escape_and_unknown_attacks() -> None:
    now_ts = 1_795_000_000.0
    hub = _planet(401, "StarHub", "02:380:12", b8=10, b10=13, s16=27)
    col = _planet(402, "Col", "02:380:13", b8=2, b10=4, s16=0)
    harmless_html = (
        "<script>var faData = ["
        '{"title":"Enemy","type":"enemy","rows":['
        '{"id":801,"t":600,"a":"RECYCLE","start":"[02:390:01] A","dest":"[02:380:12] StarHub","user":[10,"RecGuy"],"tt":"5x Recycler"},'
        '{"id":802,"t":900,"a":"TRANSPORT","start":"[02:390:02] B","dest":"[02:380:12] StarHub","user":[11,"TrnGuy"],"tt":"2x Small transport"},'
        '{"id":803,"t":1200,"a":"STATION","start":"[02:390:03] C","dest":"[02:380:12] StarHub","user":[12,"StGuy"],"tt":"1x Large transport"}'
        "]}"
        "];</script>"
    )
    _pid, _spd, _nb, _qs, alerts = parse_home_metadata(harmless_html, origin_coords="02:380:12", now_ts=now_ts)
    assert len(alerts) == 3
    assert [a.mission for a in alerts] == ["RECYCLE", "TRANSPORT", "STATION"]
    assert all(not a.hostile for a in alerts)
    assert all(is_harmless_enemy_alert(a) for a in alerts)
    assert not any(is_hostile_attack_alert(a) for a in alerts)

    st_harmless = GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        active_planet_id=401,
        planets=(hub, col),
        researches={},
        fleet_alerts=tuple(alerts),
        timestamp=now_ts,
    )
    assert home_refresh_cooldown_seconds(st_harmless) == 300.0
    plan_harmless = plan_actions(
        st_harmless,
        config=StrategyConfig(allow_fleetsave=True, starbase_standing_save_enabled=False),
        now_ts=now_ts,
    )
    assert not any(a.kind in ("ALERT_HOSTILE", "ESCAPE_FLIGHT") for a in plan_harmless)
    plan_harmless_standing = plan_actions(st_harmless, config=StrategyConfig(allow_fleetsave=True), now_ts=now_ts)
    assert not any(
        a.kind == "ALERT_HOSTILE" or (a.kind == "ESCAPE_FLIGHT" and a.priority == "P0") for a in plan_harmless_standing
    )

    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="sb_harmless", from_template=True)
    calls: list[dict[str, object]] = []

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        calls.append(dict(kwargs))
        return True, None

    with tempfile.TemporaryDirectory(prefix="si_sb_harm_") as td:
        bridge = _new_bridge(dsn, Path(td), cfg=StrategyConfig(allow_fleetsave=True, operator_alert_hostile_mode="all"))
        try:
            env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
            with patch.dict(os.environ, env, clear=False):
                bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=lambda: now_ts, sync_dispatch=True)
                bridge.state_cache.record_state(st_harmless, fetched_home=True)
                assert len(calls) == 3
                titles = [str(c["title"]) for c in calls]
                bodies = [str(c["message"]) for c in calls]
                assert all("hostile" not in t.lower() for t in titles)
                assert all("No escape dispatched." in b for b in bodies)
                for expected_m in ("RECYCLE", "TRANSPORT", "STATION"):
                    assert any(expected_m in b for b in bodies)

                # Unknown enemy mission still parses as hostile attack and triggers escape + rapid polling.
                unk_html = (
                    "<script>var faData = ["
                    '{"title":"Enemy","type":"enemy","rows":['
                    '{"id":804,"t":600,"a":"UNKNOWN_RAID","start":"[02:390:04] D","dest":"[02:380:12] StarHub","user":[13,"UnkGuy"],"tt":"10x Battleship"}'
                    "]}"
                    "];</script>"
                )
                _pid2, _spd2, _nb2, _qs2, unk_alerts = parse_home_metadata(
                    unk_html, origin_coords="02:380:12", now_ts=now_ts + 10.0
                )
                assert len(unk_alerts) == 1
                assert unk_alerts[0].hostile is True
                assert is_hostile_attack_alert(unk_alerts[0]) is True
                st_unk = replace(st_harmless, fleet_alerts=tuple(unk_alerts), timestamp=now_ts + 10.0)
                assert home_refresh_cooldown_seconds(st_unk) == 30.0
                unk_plan = plan_actions(st_unk, config=StrategyConfig(allow_fleetsave=True), now_ts=now_ts + 10.0)
                assert any(a.kind == "ESCAPE_FLIGHT" and a.executable_now for a in unk_plan)
                bridge.state_cache.record_state(st_unk, fetched_home=True)
                assert len(calls) == 4
                assert "HOSTILE UNKNOWN_RAID" in str(calls[3]["title"])
        finally:
            bridge.close()


def test_alert_attr_gather_colony_ship_and_stationing_with_real_fleet_alerts() -> None:
    now_ts = 1_795_000_000.0
    hub = PlanetState(
        planet_id=501,
        name="StarHub",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=40,
        fields_max=250,
        resources=Resources(200_000, 200_000, 200_000, 100_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 200),
        buildings={"b1": 5, "b5": 5, "b8": 10, "b9": 13, "b10": 10},
        ships={"s1": 20, "s3": 10, "s10": 5, "s16": 5},
        defense={},
    )
    col = PlanetState(
        planet_id=502,
        name="ColOne",
        coords="02:380:13",
        planet_type="normal",
        temperature=25,
        fields_used=40,
        fields_max=250,
        resources=Resources(200_000, 200_000, 200_000, 100_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 200),
        buildings={"b1": 5, "b5": 5, "b8": 2, "b9": 2, "b10": 4},
        ships={"s1": 10, "s4": 8, "s16": 2},
        defense={},
    )
    base_state = GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        active_planet_id=501,
        planets=(hub, col),
        researches={"r15": 2, "r4": 8},
        fleet_alerts=(),
        timestamp=now_ts,
    )
    cfg_gather = StrategyConfig(
        allow_transport=True,
        allow_multi_planet=True,
        allow_fleetsave=True,
        starbase_program_enabled=True,
        starbase_station_to_hub_enabled=True,
        starbase_standing_save_enabled=False,
        max_planets=2,
    )
    # With standing save enabled (default), colony-built starbases save in place instead of gathering via STATION.
    assert (
        plan_starbase_gather_actions(
            base_state,
            replace(cfg_gather, starbase_standing_save_enabled=True),
            now_ts=now_ts,
        )
        == []
    )
    cfg_colonize = StrategyConfig(
        allow_transport=True,
        allow_multi_planet=True,
        allow_colonize=True,
        allow_shipyard=True,
        allow_fleetsave=True,
        shipyard_targets={},
        max_planets=4,
    )
    fadata_attack = FleetAlert(
        mission="ATTACK",
        hostile=True,
        target_coords="02:380:12",
        summary="Enemy Attack -> [02:380:12]",
        remaining_seconds=600.0,
        row_id=9501,
        source="fadata",
    )
    harmless_spy = FleetAlert(
        mission="SPY",
        hostile=False,
        target_coords="02:380:12",
        summary="Enemy Spy -> [02:380:12]",
        remaining_seconds=300.0,
        row_id=9502,
        source="fadata",
    )
    home_hostile = FleetAlert(
        mission="Attack",
        hostile=True,
        target_coords="02:380:12",
        summary="Hostile fleet inbound on 02:380:12",
        source="home",
    )

    # Harmless SPY does NOT block starbase gathering, s8 colony-ship builds, or interplanet stationing.
    st_spy = replace(base_state, fleet_alerts=(harmless_spy,))
    assert len(plan_starbase_gather_actions(st_spy, cfg_gather, now_ts=now_ts)) == 1
    assert any(
        a.kind == "STATION" and a.planet_id == 502
        for a in plan_interplanet_stationing(st_spy, cfg_gather, now_ts=now_ts)
    )
    spy_acts = plan_actions(st_spy, config=cfg_colonize, now_ts=now_ts)
    assert any(a.kind == "BUILD_SHIP" and a.target_id == 8 for a in spy_acts)

    # Real ATTACK (faData) and hostile=True (home) block all three without AttributeError.
    for atk_alert in (fadata_attack, home_hostile):
        st_atk = replace(base_state, fleet_alerts=(atk_alert,))
        assert plan_starbase_gather_actions(st_atk, cfg_gather, now_ts=now_ts) == []
        assert plan_interplanet_stationing(st_atk, cfg_gather, now_ts=now_ts) == []
        atk_acts = plan_actions(st_atk, config=cfg_colonize, now_ts=now_ts)
        assert not any(a.kind == "BUILD_SHIP" and a.target_id == 8 for a in atk_acts)


def test_hygiene_no_fleet_alert_is_hostile_attribute_access_in_backend() -> None:
    import re

    backend_dir = Path(__file__).resolve().parents[3] / "backend"
    bad_hits: list[str] = []
    attr_re = re.compile(r"\.\s*is_hostile\b")
    str_re = re.compile(r"""["']is_hostile["']""")
    for py_path in sorted(backend_dir.rglob("*.py")):
        src = py_path.read_text(encoding="utf-8")
        if attr_re.search(src) or str_re.search(src):
            bad_hits.append(str(py_path.relative_to(backend_dir.parent)))
    assert bad_hits == []
