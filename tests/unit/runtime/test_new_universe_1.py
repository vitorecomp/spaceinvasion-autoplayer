"""Unit tests for new-universe-1: autonomy profiles, DB hydration, and 5 cold-start stall fixes."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
import time
from unittest.mock import patch

import pytest

from backend.core.config import StrategyConfig, apply_autonomy_profile
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    QueueJob,
    Resources,
    TutorialStatus,
    TutorialTask,
)
from backend.core.settings import AUTONOMY_PROFILES, PROFILE_MANAGED_KEYS
from backend.db.config_store import load_strategy_config as load_strategy_config_from_postgres
from backend.db.config_store import save_strategy_config as save_strategy_config_to_postgres
from backend.planner import research_program, starbase_program
from backend.planner.heuristics import plan_actions
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import GameApiBridge
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from tests.pg_harness import DisposablePostgresServer, open_test_db


def _make_planet(
    pid: int,
    coords: str,
    *,
    wf: int = 0,
    ships: dict[str, int] | None = None,
    buildings: dict[str, int] | None = None,
    planet_type: str = "normal",
) -> PlanetState:
    base_b = {"b1": 8, "b2": 6, "b3": 6, "b4": 4, "b5": 10, "b7": 4, "b8": wf, "b9": wf}
    if buildings is not None:
        base_b = dict(buildings)
    return PlanetState(
        planet_id=pid,
        name=f"Colony {pid}",
        coords=coords,
        planet_type=planet_type,
        temperature=24,
        fields_used=40,
        fields_max=250,
        resources=Resources(100_000, 100_000, 100_000, 50_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(500, 200),
        buildings=base_b,
        ships=ships or {},
    )


def _make_state(
    planets: tuple[PlanetState, ...],
    *,
    researches: dict[str, int] | None = None,
    newbie_protection: bool = False,
    active_queues: tuple[QueueJob, ...] = (),
    tutorial: TutorialStatus | None = None,
    raid_targets: tuple[dict[str, object], ...] = (),
    raid_stats: dict[str, object] | None = None,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="tester",
        timestamp=1_795_400_000.0,
        active_planet_id=planets[0].planet_id if planets else None,
        planets=planets,
        researches=researches or {},
        newbie_protection=newbie_protection,
        active_queues=active_queues,
        tutorial=tutorial,
        raid_targets=raid_targets,
        raid_stats=raid_stats or {},
    )


def test_strategy_config_defaults_and_autonomous_profile_values() -> None:
    cfg = StrategyConfig()
    assert cfg.autonomy_profile == "safe"
    assert cfg.planner_mode == "priority"
    assert cfg.allow_raids is False
    assert cfg.allow_colonize is False
    assert cfg.allow_galaxy_scan is False

    auto_cfg = apply_autonomy_profile(cfg, "autonomous")
    assert auto_cfg.autonomy_profile == "autonomous"
    expected_auto = AUTONOMY_PROFILES["autonomous"]
    assert auto_cfg.planner_mode == "ai_planner"
    assert auto_cfg.ai_adaptive_execution is True
    assert auto_cfg.allow_colonize is True
    assert auto_cfg.allow_galaxy_scan is True
    assert auto_cfg.allow_raids is True
    assert auto_cfg.allow_transport is True
    assert auto_cfg.allow_fleetsave is True
    assert auto_cfg.allow_transmitter is True
    assert auto_cfg.allow_free_building_upgrades is True
    assert auto_cfg.allow_synth_nodes is True
    assert auto_cfg.merchant_auto is True
    assert auto_cfg.spy_reserved_slots_only is True
    assert auto_cfg.forbid_planetary_solar is True
    assert auto_cfg.max_actions_per_hour == 2000
    assert auto_cfg.action_batch_interval_seconds == 60
    assert auto_cfg.shipyard_targets["destroyer"] == 0
    assert auto_cfg.shipyard_targets["stealth-bomber"] == 0
    assert auto_cfg.galaxy_sweep_pages == 20
    assert auto_cfg.home_galaxy_block_interval_minutes == 10.0
    assert auto_cfg.strategic_sweep_min_interval_minutes == 230
    assert auto_cfg.galaxy_scan_click_delay_seconds == cfg.galaxy_scan_click_delay_seconds
    assert auto_cfg.home_galaxy_min_page_delay_seconds == cfg.home_galaxy_min_page_delay_seconds
    assert auto_cfg.allow_alien_attacks is False
    assert auto_cfg.allow_pvp_in_az is False
    assert auto_cfg.solar_cells_mode == "off"
    assert set(PROFILE_MANAGED_KEYS) == set(expected_auto.keys())


def test_fresh_db_boots_autonomous_and_existing_db_becomes_custom(pg_dsn: str, tmp_path: Path) -> None:
    bridge = GameApiBridge(debug_port=0, config_path=None, db_path=pg_dsn, log_dir=tmp_path / "logs")
    try:
        assert bridge.ctx.strategy_config.autonomy_profile == "autonomous"
        assert bridge.ctx.strategy_config.planner_mode == "ai_planner"
        assert bridge.ctx.strategy_config.allow_raids is True
        assert bridge.ctx.strategy_config.max_actions_per_hour == 2000
        assert bridge.ctx.live_executor.max_actions_per_hour == 2000
        assert bridge.ctx.db is not None
        saved = bridge.ctx.db.load_strategy_config_snapshot()
        assert isinstance(saved, dict)
        assert saved["autonomy_profile"] == "autonomous"
    finally:
        bridge.close()

    # Existing DB whose stored config lacks autonomy_profile becomes 'custom' without changing values.
    db = open_test_db(pg_dsn)
    try:
        legacy_snapshot = asdict(StrategyConfig(planner_mode="priority", allow_raids=True, max_actions_per_hour=123))
        legacy_snapshot.pop("autonomy_profile", None)
        db.save_strategy_config_snapshot(legacy_snapshot)
    finally:
        db.close()

    bridge2 = GameApiBridge(debug_port=0, config_path=None, db_path=pg_dsn, log_dir=tmp_path / "logs2")
    try:
        assert bridge2.ctx.strategy_config.autonomy_profile == "custom"
        assert bridge2.ctx.strategy_config.allow_raids is True
        assert bridge2.ctx.strategy_config.planner_mode == "priority"
        assert bridge2.ctx.strategy_config.max_actions_per_hour == 123
    finally:
        bridge2.close()

    # config_store legacy fallback also tags missing autonomy_profile as 'custom'.
    save_strategy_config_to_postgres(StrategyConfig(allow_raids=True), pg_dsn)
    db_raw = open_test_db(pg_dsn)
    try:
        raw_cfg = db_raw.load_strategy_config_snapshot() or {}
        raw_cfg.pop("autonomy_profile", None)
        db_raw.save_strategy_config_snapshot(raw_cfg)
    finally:
        db_raw.close()
    loaded_pg = load_strategy_config_from_postgres(pg_dsn)
    assert loaded_pg.autonomy_profile == "custom"
    assert loaded_pg.allow_raids is True


def test_apply_profile_and_manual_update_flip_to_custom(pg_dsn: str, tmp_path: Path) -> None:
    cfg_path = tmp_path / "strategy.json"
    bridge = GameApiBridge(debug_port=0, config_path=cfg_path, db_path=pg_dsn, log_dir=tmp_path / "logs")
    try:
        assert bridge.ctx.strategy_config.autonomy_profile == "safe"

        res_auto = bridge.handle_command({"command": "apply_profile", "profile": "autonomous"})
        assert res_auto["ok"] is True
        assert res_auto["profile"] == "autonomous"
        assert res_auto["config"]["autonomy_profile"] == "autonomous"
        assert bridge.ctx.live_executor.max_actions_per_hour == 2000

        # Non-profiled setting preserves autonomous label.
        res_non_prof = bridge.handle_command({"command": "update_config", "config": {"min_colony_fields": 260}})
        assert res_non_prof["config"]["autonomy_profile"] == "autonomous"
        assert res_non_prof["config"]["min_colony_fields"] == 260

        # Editing a profiled key flips autonomy_profile to 'custom' while keeping values.
        res_edit = bridge.handle_command({"command": "update_config", "config": {"allow_raids": False}})
        assert res_edit["config"]["autonomy_profile"] == "custom"
        assert res_edit["config"]["allow_raids"] is False
        assert res_edit["config"]["allow_colonize"] is True

        res_safe = bridge.handle_command({"command": "apply_profile", "profile": "safe"})
        assert res_safe["ok"] is True
        assert res_safe["config"]["autonomy_profile"] == "safe"
        assert res_safe["config"]["allow_colonize"] is False
        assert bridge.ctx.live_executor.max_actions_per_hour == 60

        with pytest.raises(ApiRequestError):
            bridge.handle_command({"command": "apply_profile", "profile": "custom"})
    finally:
        bridge.close()


def test_s1_research_and_starbase_program_use_effective_planet_limit(
    pg_dsn: str,
    pg_harness: DisposablePostgresServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "time", lambda: 1_795_400_000.0)
    planets14 = tuple(_make_planet(100 + i, f"02:{100 + i}:05", wf=2) for i in range(14))
    planets13 = planets14[:13]
    planets9 = tuple(_make_planet(200 + i, f"02:{200 + i}:05", wf=2) for i in range(9))
    planets11 = tuple(_make_planet(300 + i, f"02:{300 + i}:05", wf=2) for i in range(11))
    planets10 = planets13[:10]
    planets3 = planets13[:3]

    # 1. With planet_limit_from_universe=True, live universe limit (14) wins over cfg.max_planets (11).
    cfg11 = StrategyConfig(max_planets=11, planet_limit_from_universe=True)
    st_u31 = _make_state(planets13, raid_stats={"universe_status": {"planet_limit": 14}})
    assert research_program.program_phase_active(st_u31, cfg11) is False
    assert starbase_program.program_unlock_active(st_u31, cfg11) is False
    st_u31_full = _make_state(planets14, raid_stats={"universe_status": {"planet_limit": 14}})
    assert research_program.program_phase_active(st_u31_full, cfg11) is True
    assert starbase_program.program_unlock_active(st_u31_full, cfg11) is True
    cfg11_manual = StrategyConfig(max_planets=11, planet_limit_from_universe=False)
    assert research_program.program_phase_active(st_u31, cfg11_manual) is True

    # 2. Limit 9 with 9 planets and max_planets 11 -> active (planet_limit=9).
    st_lim9 = _make_state(planets9, raid_stats={"universe_status": {"planet_limit": 9}})
    assert research_program.program_phase_active(st_lim9, cfg11) is True
    assert starbase_program.program_unlock_active(st_lim9, cfg11) is True

    # Refusal cap at 11 with limit 14 and max_planets 14 -> active (min(14, 11) == 11).
    cfg14 = StrategyConfig(max_planets=14, planet_limit_from_universe=True)
    st_capped = _make_state(
        planets11,
        raid_stats={"universe_status": {"planet_limit": 14}, "refusal_cap": 11},
    )
    assert research_program.program_phase_active(st_capped, cfg14) is True
    assert starbase_program.program_unlock_active(st_capped, cfg14) is True

    # 3. DB latch: 13 planets stays unlatched on a 14p universe; 14 planets latches & persists across abandon to 10.
    cfg_path = tmp_path / "cfg_u31.json"
    cfg_path.write_text('{"max_planets": 11, "planet_limit_from_universe": true}', encoding="utf-8")
    bridge = GameApiBridge(debug_port=0, config_path=cfg_path, db_path=pg_dsn, log_dir=tmp_path / "logs1")
    try:
        assert bridge.ctx.db is not None
        assert bridge.ctx.db.load_meta_json("program_phase_latched") is None
        bridge.ctx.db.save_meta_json("universe_status", {"day": "2026-11-23", "planet_limit": 14, "read_ts": 100.0})
        enriched_13 = bridge.ledgers.attach_raid_stats(_make_state(planets13))
        assert research_program.program_phase_active(enriched_13, bridge.ctx.strategy_config) is False
        assert bridge.ctx.db.load_meta_json("program_phase_latched") is None
        enriched_14 = bridge.ledgers.attach_raid_stats(_make_state(planets14))
        assert research_program.program_phase_active(enriched_14, bridge.ctx.strategy_config) is True
        assert starbase_program.program_unlock_active(enriched_14, bridge.ctx.strategy_config) is True
        assert bridge.ctx.db.load_meta_json("program_phase_latched") is True
    finally:
        bridge.close()

    bridge_restarted = GameApiBridge(debug_port=0, config_path=cfg_path, db_path=pg_dsn, log_dir=tmp_path / "logs2")
    try:
        enriched_10 = bridge_restarted.ledgers.attach_raid_stats(_make_state(planets10))
        assert research_program.program_phase_active(enriched_10, bridge_restarted.ctx.strategy_config) is True
        assert starbase_program.program_unlock_active(enriched_10, bridge_restarted.ctx.strategy_config) is True
    finally:
        bridge_restarted.close()

    # 4. Fresh DB with 3 planets starts unlatched -> inactive.
    fresh_dsn = pg_harness.create_database(prefix="fresh_prog", from_template=True)
    bridge_fresh = GameApiBridge(debug_port=0, config_path=cfg_path, db_path=fresh_dsn, log_dir=tmp_path / "logs_fresh")
    try:
        enriched_3 = bridge_fresh.ledgers.attach_raid_stats(_make_state(planets3))
        assert research_program.program_phase_active(enriched_3, bridge_fresh.ctx.strategy_config) is False
        assert starbase_program.program_unlock_active(enriched_3, bridge_fresh.ctx.strategy_config) is False
        assert bridge_fresh.ctx.db is not None
        assert bridge_fresh.ctx.db.load_meta_json("program_phase_latched") is None
    finally:
        bridge_fresh.close()


def test_s2_game_api_cli_max_per_hour_defaults_to_none(pg_dsn: str, tmp_path: Path) -> None:
    import game_api

    args = game_api._build_parser().parse_args([])  # noqa: SLF001 - inspect CLI parser defaults directly
    assert args.max_per_hour is None

    captured_bridges: list[GameApiBridge] = []
    real_create_srv = game_api.create_api_server

    def _make_bridge(*b_args: object, **b_kwargs: object) -> GameApiBridge:
        b_kwargs["db_path"] = pg_dsn
        br = GameApiBridge(*b_args, **b_kwargs)  # type: ignore[arg-type]
        captured_bridges.append(br)
        return br

    def _stop_srv(bridge_obj: GameApiBridge, *, host: str, port: int, ui_dir: object = None):  # noqa: ANN202
        srv = real_create_srv(bridge_obj, host=host, port=port, ui_dir=ui_dir)  # type: ignore[arg-type]
        srv.serve_forever = lambda: (_ for _ in ()).throw(KeyboardInterrupt())  # type: ignore[method-assign]
        return srv

    with (
        patch("game_api.ensure_debug_browser_ready", return_value=None),
        patch("game_api.GameApiBridge", side_effect=_make_bridge),
        patch("game_api.create_api_server", side_effect=_stop_srv),
    ):
        rc = game_api.main(["--host", "127.0.0.1", "--port", "0", "--log-dir", str(tmp_path / "logs")])
    assert rc == 0
    assert len(captured_bridges) == 1
    assert captured_bridges[0].ctx.strategy_config.autonomy_profile == "autonomous"
    assert captured_bridges[0].ctx.live_executor.max_actions_per_hour == 2000


def test_s3_newbie_protection_is_not_sticky_across_partial_poll(pg_dsn: str, tmp_path: Path) -> None:
    bridge = GameApiBridge(debug_port=0, config_path=None, db_path=pg_dsn, log_dir=tmp_path / "logs")
    try:
        home = _make_planet(201, "03:120:07")
        st_newbie = _make_state((home,), newbie_protection=True)
        merged_on = bridge.state_cache.record_state(st_newbie, fetched_home=True, observed_active_planet=True)
        assert merged_on.newbie_protection is True

        st_expired = _make_state((home,), newbie_protection=False)
        merged_off = bridge.state_cache.record_state(st_expired, fetched_home=False, observed_active_planet=True)
        assert merged_off.newbie_protection is False
    finally:
        bridge.close()


def test_s4_first_spy_probe_planned_p1_when_no_probe_exists() -> None:
    home = _make_planet(
        301,
        "02:380:12",
        wf=3,
        buildings={"b1": 10, "b2": 8, "b3": 8, "b4": 6, "b5": 10, "b8": 3, "b9": 3},
    )
    cfg = StrategyConfig(
        allow_shipyard=True,
        allow_galaxy_scan=True,
        allow_colonize=True,
        spy_dispatch_planet_id=0,
    )
    res_tech = {"r4": 3, "r7": 2}

    # No probe anywhere + probes wanted -> BUILD_SHIP s10 at P1.
    st_missing = _make_state((home,), researches=res_tech)
    acts_missing = plan_actions(st_missing, config=cfg)
    probe_acts = [a for a in acts_missing if a.kind == "BUILD_SHIP" and a.target_id == 10]
    assert probe_acts
    assert probe_acts[0].priority == "P1"
    assert "first spy probe" in probe_acts[0].reason.lower()

    # Tutorial spy task also triggers P1 first probe when galaxy scan is off.
    st_tut = _make_state(
        (home,),
        researches=res_tech,
        tutorial=TutorialStatus(
            step=7,
            total_steps=11,
            tasks=(TutorialTask("Spy an inactive planet", "Spy", 10, 0, 1, "milestone"),),
            reward_text="bonus",
            can_complete=False,
        ),
    )
    cfg_tut = StrategyConfig(
        allow_shipyard=True, allow_galaxy_scan=False, allow_colonize=False, spy_dispatch_planet_id=0
    )
    probe_tut = [a for a in plan_actions(st_tut, config=cfg_tut) if a.kind == "BUILD_SHIP" and a.target_id == 10]
    assert probe_tut and probe_tut[0].priority == "P1"

    # When a probe is queued or in-flight or stationed, no first-probe P1 build is emitted.
    cfg_no_target = StrategyConfig(
        allow_shipyard=True,
        allow_galaxy_scan=True,
        allow_colonize=True,
        spy_dispatch_planet_id=0,
        shipyard_targets={"spy-probe": 0},
    )
    st_queued = _make_state(
        (home,),
        researches=res_tech,
        active_queues=(QueueJob(category="ship", name="Spy probe", target_level=1),),
    )
    assert not [
        a for a in plan_actions(st_queued, config=cfg_no_target) if a.kind == "BUILD_SHIP" and a.target_id == 10
    ]

    st_flying = _make_state(
        (home,),
        researches=res_tech,
        active_queues=(QueueJob(category="fleet", name="Espionage", origin_coords="02:380:12"),),
    )
    assert not [
        a for a in plan_actions(st_flying, config=cfg_no_target) if a.kind == "BUILD_SHIP" and a.target_id == 10
    ]


def test_s6_login_pause_state_health_and_resume(pg_dsn: str, tmp_path: Path) -> None:
    bridge = GameApiBridge(
        debug_port=0,
        account="RETRO",
        config_path=None,
        db_path=pg_dsn,
        log_dir=tmp_path / "logs",
    )
    try:
        bridge.record_login_pause(SpaceInvasionAuthError("Universe picker shown"))
        bc = bridge.get_bot_control()
        assert bc["paused"] is True
        assert bc["login_blocked"] is True
        assert "Log in / join universe" in str(bc["login_message"])
        assert "Resume" in str(bc["login_message"])

        with patch.object(bridge.ctx, "is_browser_port_open", return_value=True):
            with patch.object(bridge.ctx, "client_factory", side_effect=AssertionError("Chrome must not be probed")):
                health = bridge.health()
        assert health["in_game"] is False
        assert health["bot_control"]["login_blocked"] is True

        assert bridge.ctx.db is not None
        unread = bridge.ctx.db.get_notifications(status="unread", limit=10)
        assert any(item.get("category") == "login_gate" for item in unread)

        resumed = bridge.handle_command({"command": "bot_control", "paused": False})
        assert resumed["ok"] is True
        res_bc = resumed["bot_control"]
        assert res_bc["paused"] is False
        assert "login_blocked" not in res_bc
        assert "login_message" not in res_bc
        assert res_bc["resuming_from_gate"] is True
        assert set(res_bc.keys()) == {
            "paused",
            "mode_override",
            "captcha_blocked",
            "captcha_message",
            "resuming_from_gate",
            "resuming_started_ts",
            "resuming_until_ts",
        }
        assert not [
            item
            for item in bridge.ctx.db.get_notifications(status="unread", limit=10)
            if item.get("category") == "login_gate"
        ]
    finally:
        bridge.close()


def test_s6_game_api_container_startup_records_login_pause_on_auth_error(pg_dsn: str, tmp_path: Path) -> None:
    import game_api

    captured_bridges: list[GameApiBridge] = []
    real_create_srv = game_api.create_api_server

    def _make_bridge(*b_args: object, **b_kwargs: object) -> GameApiBridge:
        b_kwargs["db_path"] = pg_dsn
        br = GameApiBridge(*b_args, **b_kwargs)  # type: ignore[arg-type]
        captured_bridges.append(br)
        return br

    def _stop_srv(bridge_obj: GameApiBridge, *, host: str, port: int, ui_dir: object = None):  # noqa: ANN202
        srv = real_create_srv(bridge_obj, host=host, port=port, ui_dir=ui_dir)  # type: ignore[arg-type]
        srv.serve_forever = lambda: (_ for _ in ()).throw(KeyboardInterrupt())  # type: ignore[method-assign]
        return srv

    with (
        patch("game_api.ensure_debug_browser_ready", side_effect=SpaceInvasionAuthError("Redirected to portal")),
        patch("game_api.is_container_runtime", return_value=True),
        patch("game_api.is_debug_port_open", return_value=True),
        patch("game_api.GameApiBridge", side_effect=_make_bridge),
        patch("game_api.create_api_server", side_effect=_stop_srv),
    ):
        rc = game_api.main(["--host", "127.0.0.1", "--port", "0", "--account", "Nexus", "--log-dir", str(tmp_path)])
    assert rc == 0
    assert len(captured_bridges) == 1
    bc = captured_bridges[0].get_bot_control()
    assert bc["paused"] is True
    assert bc["login_blocked"] is True
    assert "Log in / join universe Nexus in the browser, then Resume." in str(bc["login_message"])

    # Anti-bot startup pause continues to route through record_antibot_pause.
    captured_ab: list[GameApiBridge] = []

    def _make_bridge_ab(*b_args: object, **b_kwargs: object) -> GameApiBridge:
        b_kwargs["db_path"] = pg_dsn
        br = GameApiBridge(*b_args, **b_kwargs)  # type: ignore[arg-type]
        captured_ab.append(br)
        return br

    with (
        patch("game_api.ensure_debug_browser_ready", side_effect=AntiBotChallengeError("Turnstile challenge")),
        patch("game_api.is_container_runtime", return_value=True),
        patch("game_api.is_debug_port_open", return_value=True),
        patch("game_api.GameApiBridge", side_effect=_make_bridge_ab),
        patch("game_api.create_api_server", side_effect=_stop_srv),
    ):
        rc_ab = game_api.main(["--host", "127.0.0.1", "--port", "0", "--log-dir", str(tmp_path / "ab")])
    assert rc_ab == 0
    assert captured_ab[0].get_bot_control()["captcha_blocked"] is True
