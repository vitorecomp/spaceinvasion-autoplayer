"""Hermetic & disposable-PostgreSQL tests for post-gate probation (`gate_probation_minutes`) and `/bot_status`."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
import datetime as dt
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest

from backend.core.config import StrategyConfig
from backend.core.gate_probation import (
    PROBATION_HOLD_MARKER,
    compute_gate_probation_status,
    filter_actions_for_gate_probation,
    resolve_seconds_since_gate_cleared,
)
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    ResearchOffer,
    Resources,
)
from backend.core.standing_save import STANDING_SAVE_REASON_PREFIX
from backend.db.config_store import save_strategy_config
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._intel_spio_sync import is_overdue_fleet_sync_due
from backend.runtime.bridge._message_budget import overdue_fleet_catchup_scope
from backend.runtime.commander.executor import run_commander_tick
from backend.runtime.commander.wakeup import (
    FILLER_WAKE_SECONDS,
    HIGH_VALUE_WAKE_SECONDS,
    QUIET_FILLER_WAKE_SECONDS,
    compute_next_wakeup_seconds,
    parse_bot_control_snapshot,
)
from backend.session.auth import AntiBotChallengeError


def _parse_utc(iso_ts: str) -> float:
    return dt.datetime.fromisoformat(iso_ts.replace("Z", "+00:00")).timestamp()


def _make_state(
    ts: float,
    *,
    fleet_alerts: tuple[FleetAlert, ...] = (),
    unread_messages: Mapping[str, int] | None = None,
    with_payable_build: bool = False,
    with_due_research: bool = False,
) -> GameState:
    offers = (
        (
            BuildingOffer(
                building_id=1,
                name="Pig iron mine",
                current_level=10,
                target_level=11,
                cost=Resources(10_000, 0, 2_000, 0),
                can_build=True,
                status_text="Build",
                build_href="indexInternal.es?action=internalBuildings&bau=1",
            ),
        )
        if with_payable_build
        else ()
    )
    res_offers = (
        (
            ResearchOffer(
                research_id=6,
                research_key="r6",
                name="Engine research",
                current_level=7,
                target_level=8,
                cost=Resources(5_000, 5_000, 5_000, 1_000),
                can_research=True,
                status_text="Research",
                research_href="indexInternal.es?action=internalResearch&forschen=6",
            ),
        )
        if with_due_research
        else ()
    )
    return GameState(
        timestamp=ts,
        universe_id=31,
        user_id=101,
        nickname="Commander",
        active_planet_id=801,
        planets=(
            PlanetState(
                planet_id=801,
                name="Hub",
                coords="02:380:12",
                planet_type="normal",
                temperature=20,
                fields_used=50,
                fields_max=300,
                energy=EnergyBalance(produced=2000, used=1200),
                resources=Resources(400_000, 300_000, 250_000, 120_000),
                storage=Resources(5_000_000, 5_000_000, 5_000_000, 2_000_000),
                buildings={"b1": 10, "b2": 8, "b5": 12, "b9": 10, "b10": 6},
                ships={"s16": 2, "s8": 20, "s4": 30},
                building_offers=offers,
            ),
            PlanetState(
                planet_id=802,
                name="Colony-West",
                coords="02:380:14",
                planet_type="normal",
                temperature=22,
                fields_used=45,
                fields_max=300,
                energy=EnergyBalance(produced=1800, used=1000),
                resources=Resources(250_000, 200_000, 180_000, 90_000),
                storage=Resources(4_000_000, 4_000_000, 4_000_000, 1_500_000),
                buildings={"b1": 9, "b2": 7, "b5": 10, "b9": 8, "b10": 4},
                ships={"s1": 12, "s8": 15, "s4": 10},
            ),
        ),
        research_offers=res_offers,
        fleet_alerts=fleet_alerts,
        unread_messages=dict(unread_messages or {}),
    )


def _open_bridge(tmp_path: Path, *, pg_dsn: str, client_factory: object | None = None) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    if not cfg_path.exists():
        save_strategy_config(StrategyConfig(galaxy_block_max_age_minutes=60), cfg_path)
    return GameApiBridge(
        client_factory=client_factory or (lambda _p: None),  # type: ignore[arg-type]
        config_path=cfg_path,
        db_path=pg_dsn,
        log_dir=None,
    )


@contextmanager
def _patch_probation_clock(clock_ts: float) -> Iterator[None]:
    targets = (
        "backend.core.gate_probation.time.time",
        "backend.runtime.bridge._lifecycle_gates.time.time",
        "backend.runtime.bridge._gate_probation.time.time",
        "backend.runtime.bridge._gate_hygiene.time.time",
        "backend.runtime.bridge._sweep_guards.time.time",
        "backend.runtime.bridge._sweep_need.time.time",
        "backend.runtime.bridge._views_cache.time.time",
        "backend.runtime.bridge._views_envelope.time.time",
        "backend.runtime.bridge._views_assembly.time.time",
        "backend.runtime.bridge._ledgers_plan_eval.time.time",
        "backend.runtime.bridge.lifecycle.time.time",
        "backend.runtime.commander._executor_plan.time.time",
    )
    with ExitStack() as stack:
        for tgt in targets:
            stack.enter_context(patch(tgt, return_value=clock_ts))
        yield


def test_gate_probation_minutes_setting_validation_and_zero_off(tmp_path: Path, pg_dsn: str) -> None:
    assert StrategyConfig().gate_probation_minutes == 45
    assert resolve_seconds_since_gate_cleared(0.0) is None

    bridge = _open_bridge(tmp_path, pg_dsn=pg_dsn)
    try:
        assert bridge.get_bot_control()["seconds_since_gate_cleared"] is None
        with pytest.raises(ApiRequestError):
            bridge.handle_command({"command": "update_config", "config": {"gate_probation_minutes": -1}})
        with pytest.raises(ApiRequestError):
            bridge.handle_command({"command": "update_config", "config": {"gate_probation_minutes": 241}})

        res_off = bridge.handle_command({"command": "update_config", "config": {"gate_probation_minutes": 0}})
        assert cast(dict[str, object], res_off["config"])["gate_probation_minutes"] == 0

        cleared_ts = _parse_utc("2026-11-28T00:51:52Z")
        with _patch_probation_clock(cleared_ts):
            bridge.record_antibot_pause(AntiBotChallengeError("Turnstile"))
            bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})

        with _patch_probation_clock(cleared_ts + 120.0):
            bc = bridge.get_bot_control()
            assert bc["seconds_since_gate_cleared"] == pytest.approx(120.0)
            gp = cast(dict[str, object], bc["gate_probation"])
            assert gp["enabled"] is False
            assert gp["active"] is False

        # With gate_probation_minutes=0, optional raid/spy/transport/throttle stay runnable immediately
        filler_spy = PlannedAction(
            priority="P1",
            kind="SPY",
            planet_id=801,
            planet_coords="02:380:12",
            target_name="[02:379:04] Spacia",
            reason="Discovery spy",
            executable_now=True,
        )
        raid = PlannedAction(
            priority="P2",
            kind="ATTACK",
            planet_id=801,
            planet_coords="02:380:12",
            target_name="[02:379:04] Inactive",
            reason="Raid 400k (120,000 res/h)",
            executable_now=True,
        )
        st_off = compute_gate_probation_status(cleared_ts, 0, now_ts=cleared_ts + 120.0)
        filtered = filter_actions_for_gate_probation([raid, filler_spy], st_off)
        assert filtered[0].executable_now is True
        assert filtered[1].executable_now is True
        wake_s, _ = compute_next_wakeup_seconds(
            _make_state(cleared_ts + 120.0),
            filler_spy,
            min_interval_s=120.0,
            quiet_hours_active=False,
            gate_probation_active=False,
        )
        assert wake_s == pytest.approx(FILLER_WAKE_SECONDS)
    finally:
        bridge.close()


def test_shape_1_re490_probation_keeps_essentials_holds_optionals_and_hygiene_and_exposes_console_label(
    tmp_path: Path, pg_dsn: str
) -> None:
    """RE#490 shape: after spy -> internalFleet gate clears at 00:51:52Z, 45m probation runs until 01:36 UTC."""
    cleared_ts = _parse_utc("2026-11-28T00:51:52Z")  # +45m = 01:36:52 UTC -> "probation until 01:36"
    check_ts = cleared_ts + 15 * 60.0  # 01:06:52Z
    msg_opens: list[str] = []
    sweep_scans: list[tuple[int, int]] = []

    class _MockClient:
        driver = None
        last_galaxy_nav_method = "arrow"

        def __enter__(self) -> _MockClient:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def ensure_in_game(self, **_kw: object) -> None:
            return None

        def open_messages(self, folder: str = "", **_kw: object) -> str:
            msg_opens.append(folder or "inbox")
            return "<html><body></body></html>"

        def step_galaxy_system(self, *, galaxy: int, system: int, **_kw: object) -> tuple[str, int, int]:
            sweep_scans.append((galaxy, system))
            return f"<html><body>{galaxy}:{system}</body></html>", galaxy, system

    @contextmanager
    def _factory(_port: int) -> Iterator[_MockClient]:
        yield _MockClient()

    bridge = _open_bridge(tmp_path, pg_dsn=pg_dsn, client_factory=_factory)
    try:
        bridge.handle_command(
            {
                "command": "update_config",
                "config": {
                    "allow_galaxy_scan": True,
                    "allow_raids": True,
                    "allow_transport": True,
                    "auto_throttle_blast_furnace": True,
                    "gate_probation_minutes": 45,
                },
            }
        )
        assert bridge.ctx.db is not None
        bridge.ctx.db.record_galaxy_scan(2, 10, [], ts=cleared_ts - 9000.0)

        with _patch_probation_clock(cleared_ts - 60.0):
            bridge.record_antibot_pause(AntiBotChallengeError("Turnstile on spy -> internalFleet"))
        with _patch_probation_clock(cleared_ts):
            bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})

        with _patch_probation_clock(check_ts):
            bc = bridge.get_bot_control()
            assert bc["seconds_since_gate_cleared"] == pytest.approx(900.0)
            gp = cast(dict[str, object], bc["gate_probation"])
            assert gp["active"] is True
            assert gp["label"] == "probation until 01:36"
            assert "01:36" in str(gp["until_hhmm_utc"])
            assert "sweeps" in str(gp["reason"]).lower()
            assert "message hygiene" in str(gp["reason"]).lower()

            dash = bridge.dashboard(refresh=False)
            dash_gp = cast(dict[str, object], cast(dict[str, object], dash["bot_control"])["gate_probation"])
            assert dash_gp["label"] == "probation until 01:36"

            # Essential vs optional actions classification during probation
            state = _make_state(
                check_ts,
                unread_messages={"total": 5, "spio": 2, "battle": 1, "fleet": 2},
                with_payable_build=True,
                with_due_research=True,
            )
            sample_actions = [
                PlannedAction(
                    "P0", "ESCAPE_FLIGHT", 801, "02:380:12", "Escape", "Hostile inbound", executable_now=True
                ),
                PlannedAction(
                    "P1", "RECALL_FLEET", 801, "02:380:12", "Recall [02:379:04]", "Recall", executable_now=True
                ),
                PlannedAction(
                    "P1",
                    "ESCAPE_FLIGHT",
                    801,
                    "02:380:12",
                    "Standing save -> 02:380:14",
                    f"{STANDING_SAVE_REASON_PREFIX} 80% [Standing save]",
                    executable_now=True,
                ),
                PlannedAction(
                    "P1", "RESEARCH", 801, "02:380:12", "Engine research Lv.8", "Due research", executable_now=True
                ),
                PlannedAction(
                    "P2",
                    "BUILD",
                    801,
                    "02:380:12",
                    "Pig iron mine",
                    "Affordable mine",
                    target_id=1,
                    target_level=11,
                    executable_now=True,
                ),
                PlannedAction(
                    "P2",
                    "BUILD",
                    801,
                    "02:380:12",
                    "Metal mine (short)",
                    "Waiting on transport",
                    target_id=3,
                    target_level=11,
                    missing=Resources(metal=50_000),
                    executable_now=True,
                ),
                PlannedAction(
                    "P1",
                    "THROTTLE_BUILDING",
                    801,
                    "02:380:12",
                    "Blast furnace",
                    "Throttle pig surplus",
                    executable_now=True,
                ),
                PlannedAction(
                    "P1", "TRANSPORT", 801, "02:380:12", "Hub convoy -> Hub", "Hub convoy", executable_now=True
                ),
                PlannedAction(
                    "P2", "TRANSPORT", 802, "02:380:14", "Hub loan -> Colony", "Hub loan", executable_now=True
                ),
                PlannedAction(
                    "P1", "SPY", 801, "02:380:12", "[02:379:04] Spacia", "Discovery spy", executable_now=True
                ),
                PlannedAction(
                    "P2", "ATTACK", 801, "02:380:12", "[02:379:04] Inactive", "Raid 500k", executable_now=True
                ),
                PlannedAction(
                    "P2", "RECYCLE", 801, "02:380:12", "[02:379:09] Debris", "Harvest debris", executable_now=True
                ),
                PlannedAction("P3", "SCAN_GALAXY", 801, "02:380:12", "Galaxy sweep", "Auto sweep", executable_now=True),
            ]
            status = compute_gate_probation_status(cleared_ts, 45, now_ts=check_ts, state=state)
            filtered = filter_actions_for_gate_probation(sample_actions, status)
            by_tname = {a.target_name: a for a in filtered}
            for must_run in (
                "Escape",
                "Recall [02:379:04]",
                "Standing save -> 02:380:14",
                "Engine research Lv.8",
                "Pig iron mine",
            ):
                assert by_tname[must_run].executable_now is True, f"{must_run} must stay runnable"
            for must_wait in (
                "Metal mine (short)",
                "Blast furnace",
                "Hub convoy -> Hub",
                "Hub loan -> Colony",
                "[02:379:04] Spacia",
                "[02:379:04] Inactive",
                "[02:379:09] Debris",
                "Galaxy sweep",
            ):
                assert by_tname[must_wait].executable_now is False, f"{must_wait} should wait"
                assert PROBATION_HOLD_MARKER in by_tname[must_wait].reason

            # Galaxy sweep defers during probation
            bridge.ctx.last_state = state
            sw = bridge.galaxy_sweep.run_galaxy_sweep(
                mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
            )
            assert sw["executed"] is False
            assert sw["post_gate_cooldown"] is True
            assert "probation until 01:36" in str(sw["message"])
            assert sweep_scans == []

            # Message hygiene waits during probation (automatic force=False does 0 opens)
            with _MockClient() as mc:
                ing = bridge.intel_sync.sync_spio_if_unread(mc, state, force=False)
                assert ing == 0
                assert msg_opens == []

            # Filler wake uses quiet-hours interval (300s) for both held optionals and ready filler actions
            wake_held, wake_held_rsn = compute_next_wakeup_seconds(
                state,
                by_tname["[02:379:04] Inactive"],
                min_interval_s=60.0,
                max_idle_s=900.0,
                quiet_hours_active=False,
                gate_probation_active=True,
            )
            assert wake_held == pytest.approx(QUIET_FILLER_WAKE_SECONDS)
            assert "probation" in wake_held_rsn.lower()

            wake_filler, wake_rsn = compute_next_wakeup_seconds(
                state,
                sample_actions[9],  # P1 SPY filler action
                min_interval_s=60.0,
                max_idle_s=900.0,
                quiet_hours_active=False,
                gate_probation_active=True,
            )
            assert wake_filler == pytest.approx(QUIET_FILLER_WAKE_SECONDS)
            assert "probation" in wake_rsn.lower()

            wake_res, _ = compute_next_wakeup_seconds(
                state,
                by_tname["Engine research Lv.8"],
                min_interval_s=60.0,
                max_idle_s=900.0,
                quiet_hours_active=False,
                gate_probation_active=True,
            )
            assert wake_res == pytest.approx(HIGH_VALUE_WAKE_SECONDS)

        with _patch_probation_clock(cleared_ts + 5 * 60.0):
            sw_early = bridge.galaxy_sweep.run_galaxy_sweep(
                mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
            )
            assert sw_early["executed"] is False
            assert sw_early["post_gate_cooldown"] is True
            assert "probation until 01:36" in str(sw_early["message"])

        with _patch_probation_clock(cleared_ts + 26 * 60.0):
            sw_mid = bridge.galaxy_sweep.run_galaxy_sweep(
                mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
            )
            assert sw_mid["executed"] is False
            assert sw_mid["post_gate_cooldown"] is True
            assert "probation until 01:36" in str(sw_mid["message"])

        # Shorter probation (5m) still respects the 10-minute baseline sweep hold until +10m, then allows at +11m
        bridge.handle_command({"command": "update_config", "config": {"gate_probation_minutes": 5}})
        with _patch_probation_clock(cleared_ts + 9 * 60.0):
            sw_floor = bridge.galaxy_sweep.run_galaxy_sweep(
                mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
            )
            assert sw_floor["executed"] is False
            assert sw_floor["post_gate_cooldown"] is True
        with _patch_probation_clock(cleared_ts + 11 * 60.0):
            sw_after_floor = bridge.galaxy_sweep.run_galaxy_sweep(
                mode="home", dry_run=False, automatic=True, manual=False, delay_range=(0.0, 0.0)
            )
            assert sw_after_floor.get("post_gate_cooldown") is not True
        bridge.handle_command({"command": "update_config", "config": {"gate_probation_minutes": 45}})

        # Past 45m -> probation clears cleanly and message hygiene resumes
        with _patch_probation_clock(cleared_ts + 45 * 60.0 + 1.0):
            assert bridge.get_bot_control()["gate_probation"]["active"] is False  # type: ignore[index]
            with _MockClient() as mc:
                bridge.intel_sync.sync_spio_if_unread(
                    mc, _make_state(cleared_ts + 2701.0, unread_messages={"total": 2, "spio": 2}), force=False
                )
                assert msg_opens == ["spio"]
    finally:
        bridge.close()


def test_shape_2_re498_open_hostile_alert_overrides_probation_for_target_planet_and_escapes_normally() -> None:
    """RE#498 shape: open hostile alert on Colony-West (802) during probation overrides 802 only & escapes fast."""
    cleared_ts = _parse_utc("2026-11-28T00:51:52Z")
    alert_ts = cleared_ts + 20 * 60.0  # inside 45m probation
    alert = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Attack on 02:380:14",
        target_coords="02:380:14",
        target_name="Colony-West",
        origin_coords="02:381:09",
        attacker="Raider",
        remaining_seconds=180.0,
        arrival_ts=alert_ts + 180.0,
    )
    state = _make_state(alert_ts, fleet_alerts=(alert,))
    status = compute_gate_probation_status(cleared_ts, 45, now_ts=alert_ts, state=state)
    assert status.active is True
    assert status.hostile_override_planet_ids == (802,)

    acts = [
        PlannedAction(
            "P2", "ATTACK", 801, "02:380:12", "[02:379:04] SafeRaid", "Optional raid on Hub", executable_now=True
        ),
        PlannedAction(
            "P1", "THROTTLE_BUILDING", 801, "02:380:12", "Blast furnace", "Hub throttle", executable_now=True
        ),
        PlannedAction(
            "P1",
            "THROTTLE_BUILDING",
            802,
            "02:380:14",
            "Blast furnace",
            "Colony emergency throttle",
            executable_now=True,
        ),
        PlannedAction(
            "P0", "ESCAPE_FLIGHT", 802, "02:380:14", "Escape -> [02:380:12]", "Hostile incoming", executable_now=True
        ),
    ]
    filtered = filter_actions_for_gate_probation(acts, status)
    by_p = {(a.planet_id, a.kind): a for a in filtered}
    assert by_p[(801, "ATTACK")].executable_now is False
    assert by_p[(801, "THROTTLE_BUILDING")].executable_now is False
    # Overridden on planet 802 + P0 escape executable immediately
    assert by_p[(802, "THROTTLE_BUILDING")].executable_now is True
    assert by_p[(802, "ESCAPE_FLIGHT")].executable_now is True

    # End-to-end commander tick dispatches P0 ESCAPE_FLIGHT immediately despite active probation!
    sent_commands: list[dict[str, object]] = []
    raw_state_dict = {
        "timestamp": alert_ts,
        "universe_id": 31,
        "user_id": 101,
        "nickname": "Commander",
        "active_planet_id": 802,
        "planets": [
            {
                "planet_id": p.planet_id,
                "name": p.name,
                "coords": p.coords,
                "planet_type": p.planet_type,
                "temperature": p.temperature,
                "fields_used": p.fields_used,
                "fields_max": p.fields_max,
                "energy": {"produced": p.energy.produced, "used": p.energy.used},
                "resources": {
                    "pig_iron": p.resources.pig_iron,
                    "metal": p.resources.metal,
                    "kryptonite": p.resources.kryptonite,
                    "spice": p.resources.spice,
                },
                "storage": {
                    "pig_iron": p.storage.pig_iron,
                    "metal": p.storage.metal,
                    "kryptonite": p.storage.kryptonite,
                    "spice": p.storage.spice,
                },
                "buildings": dict(p.buildings),
                "ships": dict(p.ships),
            }
            for p in state.planets
        ],
        "fleet_alerts": [
            {
                "mission": "ATTACK",
                "hostile": True,
                "summary": alert.summary,
                "target_coords": alert.target_coords,
                "target_name": alert.target_name,
                "origin_coords": alert.origin_coords,
                "attacker": alert.attacker,
                "remaining_seconds": alert.remaining_seconds,
                "arrival_ts": alert.arrival_ts,
            }
        ],
    }

    class _MockCommanderApi:
        def health(self) -> Mapping[str, object]:
            return {"ok": True}

        def get_bot_control(self) -> Mapping[str, object]:
            return {"paused": False, "last_gate_cleared_ts": cleared_ts, "seconds_since_gate_cleared": 1200.0}

        def get_state(self, *, include_buildings: bool = True) -> GameState:
            _ = include_buildings
            return state

        def send_command(self, payload: dict[str, object]) -> Mapping[str, object]:
            sent_commands.append(dict(payload))
            if payload.get("command") == "escape_flight":
                return {"ok": True, "executed": True, "command": "escape_flight", "message": "Escaped"}
            return {"ok": True, "executed": False, "state": raw_state_dict}

        def close(self) -> None:
            return None

    with _patch_probation_clock(alert_ts):
        _, actual, _, next_act, outcomes = run_commander_tick(
            _MockCommanderApi(),
            live=True,
            max_actions=5,
            config=StrategyConfig(
                allow_fleetsave=True, allow_raids=True, allow_transport=True, gate_probation_minutes=45
            ),
            include_buildings=False,
            last_gate_cleared_ts=cleared_ts,
        )
    # P0 escape executes FIRST immediately under alert override; allowed payable build on Hub follows in same batch
    assert sent_commands
    assert sent_commands[0].get("command") == "escape_flight"
    assert outcomes and outcomes[0].get("executed") is True
    assert actual is not None

    # Normal hostile wakeup timer stays fast (not slowed to 300s quiet wake)
    wake_s, _ = compute_next_wakeup_seconds(
        state,
        next_act or by_p[(802, "ESCAPE_FLIGHT")],
        min_interval_s=60.0,
        max_idle_s=900.0,
        gate_probation_active=True,
    )
    assert wake_s <= 60.0


def test_shape_3_re503_post_boot_probation_and_bot_status_reload_guard(tmp_path: Path, pg_dsn: str) -> None:
    """RE#503 shape: reboot (`api_boot`) 25m after 02:02:31Z clear keeps probation & `/bot_status` < 3600s guard."""
    cleared_ts = _parse_utc("2026-11-28T02:02:31Z")
    boot2_ts = _parse_utc("2026-11-28T02:27:28Z")  # 1497s = 24.95m later (within 45m & <60m landing guard)

    bridge1 = _open_bridge(tmp_path, pg_dsn=pg_dsn)
    try:
        bridge1.handle_command(
            {"command": "update_config", "config": {"allow_transport": True, "gate_probation_minutes": 45}}
        )
        with _patch_probation_clock(cleared_ts - 88.0):
            bridge1.record_antibot_pause(AntiBotChallengeError("Turnstile 2"))
        with _patch_probation_clock(cleared_ts):
            bridge1.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})
        bridge1.lifecycle.persist_runtime_state()
    finally:
        bridge1.close()

    # Reboot new bridge instance 25m later (RE#503 api_boot)
    bridge2 = _open_bridge(tmp_path, pg_dsn=pg_dsn)
    try:
        with _patch_probation_clock(boot2_ts):
            bc2 = bridge2.get_bot_control()
            assert bc2["seconds_since_gate_cleared"] == pytest.approx(1497.0, abs=0.2)
            assert float(cast(float, bc2["seconds_since_gate_cleared"])) < 3600.0
            gp2 = cast(dict[str, object], bc2["gate_probation"])
            assert gp2["active"] is True
            assert gp2["label"] == "probation until 02:47"

            # Busy `/bot_status` fallback (while bridge lock is held) still reports live seconds_since_gate_cleared!
            bridge2.ctx.lock.acquire()
            try:
                bc_busy = bridge2.get_bot_control()
                assert bc_busy["seconds_since_gate_cleared"] == pytest.approx(1497.0, abs=0.2)
                assert cast(dict[str, object], bc_busy["gate_probation"])["active"] is True
            finally:
                bridge2.ctx.lock.release()

            # BotControlSnapshot consumed by Commander preserves cleared ts across reboot
            snap = parse_bot_control_snapshot(bc2, bridge2.ctx.strategy_config, run_loop=True, effective_live=True)
            assert snap.seconds_since_gate_cleared == pytest.approx(1497.0, abs=0.2)
            assert snap.last_gate_cleared_ts == pytest.approx(cleared_ts, abs=0.1)

            # Routine convoy/transport planned via bridge stays held after reboot so RE#503 transport blast waits
            convoy_state = _make_state(boot2_ts)
            with patch("backend.runtime.bridge.plan_assembly.plan_actions") as m_plan:
                m_plan.return_value = [
                    PlannedAction(
                        priority="P1",
                        kind="TRANSPORT",
                        planet_id=802,
                        planet_coords="02:380:14",
                        target_name="Hub convoy -> [02:380:12]",
                        reason="Hub convoy",
                        executable_now=True,
                    )
                ]
                planned, _ = bridge2.plan_assembly.plan_with_summary(
                    convoy_state, include_manual_queue=False, record_summary=False
                )
            assert len(planned) == 1
            assert planned[0].executable_now is False
            assert PROBATION_HOLD_MARKER in planned[0].reason
    finally:
        bridge2.close()


class _StubFleetCatchupClient:
    def __init__(self) -> None:
        self.driver = None
        self.last_message_ui_warnings: tuple[str, ...] = ()
        self.opened: list[str] = []

    def open_messages(self, folder: str = "", **_kw: object) -> str:
        self.opened.append(folder or "inbox")
        return (
            "<html><body><form name='messages'><table>"
            "<tr><td><input type='checkbox' name='check_991001' value='1'></td>"
            "<td>2026-11-28 19:00:00</td><td>System</td>"
            "<td>Home [02:380:12] transport report</td></tr>"
            "</table></form></body></html>"
        )


def test_probation_holds_overdue_fleet_catchup_and_resumes_after_expiry(tmp_path: Path, pg_dsn: str) -> None:
    """Overdue-fleet message catch-up stays suppressed during calm post-gate probation and resumes afterward."""
    cleared_ts = _parse_utc("2026-11-28T19:08:03Z")
    during_probation_ts = cleared_ts + 600.0
    after_probation_ts = cleared_ts + 2760.0

    bridge = _open_bridge(tmp_path, pg_dsn=pg_dsn)
    try:
        with _patch_probation_clock(cleared_ts - 60.0):
            bridge.record_antibot_pause(AntiBotChallengeError("Turnstile 3"))
        with _patch_probation_clock(cleared_ts):
            bridge.handle_command({"command": "bot_control", "paused": False, "captcha_solved": True})

        client = _StubFleetCatchupClient()
        st_during = _make_state(during_probation_ts, unread_messages={"total": 250, "fleet": 250})
        with _patch_probation_clock(during_probation_ts):
            assert is_overdue_fleet_sync_due(bridge.ctx, st_during) is False
            with overdue_fleet_catchup_scope():
                ingested_during = bridge.intel_sync.sync_spio_if_unread(client, st_during, force=False)
            assert ingested_during == 0
            assert client.opened == []

        st_after = _make_state(after_probation_ts, unread_messages={"total": 250, "fleet": 250})
        with _patch_probation_clock(after_probation_ts):
            assert is_overdue_fleet_sync_due(bridge.ctx, st_after) is True
            with overdue_fleet_catchup_scope():
                ingested_after = bridge.intel_sync.sync_spio_if_unread(client, st_after, force=False)
            assert ingested_after >= 1
            assert client.opened == ["fleet"]
    finally:
        bridge.close()
