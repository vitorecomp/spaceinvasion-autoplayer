"""Tests for untimed hostile alert unseen-TTL (`alert-ttl`) and `/bot_status` valid home observation age."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import threading
import urllib.request
from unittest.mock import patch

import psycopg
import pytest

from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.hostile_alerts import resolve_hostile_locked_planet_ids
from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, Resources
from backend.planner.heuristics import plan_actions
from backend.runtime.api.http_server import create_api_server
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.operator_alerts import bind_operator_alert_hooks, evaluate_operator_alerts
from backend.runtime.bridge._hostile_lifecycle import UNTIMED_ALERT_UNSEEN_TTL_SECONDS
from tests.pg_harness import get_shared_pg_harness

_FAKE_NTFY_URL = "https://ntfy.example.invalid/spaceinvasion-alert-ttl-test"


class _Clock:
    def __init__(self, ts: float) -> None:
        self.ts = float(ts)

    def __call__(self) -> float:
        return self.ts

    def advance(self, seconds: float) -> float:
        self.ts += float(seconds)
        return self.ts


def _planet(
    planet_id: int,
    name: str,
    coords: str,
    *,
    resources: Resources | None = None,
    buildings: dict[str, int] | None = None,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=planet_id,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=60,
        fields_max=350,
        resources=resources or Resources(50_000, 50_000, 50_000, 10_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 200),
        buildings=buildings or {"b1": 10, "b2": 8, "b3": 8, "b4": 8, "b5": 10, "b8": 5, "b10": 10},
        ships=ships or {"s4": 10, "s11": 10},
        defense={},
    )


def _untimed_attack(*, target_coords: str = "02:379:04", row_id: int = 9101) -> FleetAlert:
    return FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary=f"Incoming hostile fleet -> [{target_coords}]",
        target_coords=target_coords,
        target_name="#TC",
        origin_coords="04:130:09",
        attacker="Ferengi__Raider",
        attacker_id=4040,
        remaining_seconds=None,
        arrival_ts=None,
        ships_detail="500 Battle cruisers",
        row_id=row_id,
        source="home",
    )


def _new_bridge(dsn: str, log_dir: Path, *, cfg: StrategyConfig) -> GameApiBridge:
    cfg_path = log_dir / "config.yaml"
    save_strategy_config(cfg, cfg_path)

    class _NoBrowser:
        def __enter__(self) -> _NoBrowser:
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


@contextmanager
def _http_server(bridge: GameApiBridge) -> Iterator[str]:
    srv = create_api_server(bridge, host="127.0.0.1", port=0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2.0)


def _get_json(url: str) -> dict[str, object]:
    with urllib.request.urlopen(url, timeout=5.0) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        assert isinstance(data, dict)
        return data


@pytest.mark.parametrize("delta_days", [-365, 0, 365])
def test_untimed_alert_unseen_ttl_reobserve_expiry_lock_release_event_phone_and_bot_status(delta_days: int) -> None:
    """Untimed alerts survive re-observation past 15m total age, expire 15m after last valid home read, release lock, log reason=expired_unseen, and notify once."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="alert_ttl", from_template=True)
    base_ts = datetime(2026, 11, 25, 18, 0, 0, tzinfo=timezone.utc).timestamp() + delta_days * 86400.0
    clock = _Clock(base_ts)
    phone_calls: list[dict[str, object]] = []

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        phone_calls.append(dict(kwargs))
        return True, None

    cfg = StrategyConfig(
        allow_fleetsave=True,
        allow_raids=False,
        operator_alert_repeat_minutes=120,
        operator_alert_idle_minutes=0,
        operator_alert_hostile_mode="all",
    )
    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "SIRIUS"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_attl_") as td:
        tc = _planet(12452, "#TC", "02:379:04", resources=Resources(400_000, 10_000, 10_000, 20_000), ships={"s11": 20})
        tf = _planet(
            12484, "#TF", "02:380:12", resources=Resources(100_000, 100_000, 100_000, 100_000), ships={"s4": 10}
        )
        untimed = _untimed_attack()
        st_alert = GameState(
            universe_id=32,
            user_id=1,
            nickname="Hero",
            active_planet_id=12452,
            planets=(tc, tf),
            researches={},
            fleet_alerts=(untimed,),
            timestamp=clock(),
        )
        bridge = _new_bridge(dsn, Path(td), cfg=cfg)
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            with _http_server(bridge) as base_url:
                # Before any valid home read, seconds_since_last_valid_home_observation is None.
                bc0 = _get_json(f"{base_url}/bot_status")
                assert bc0["seconds_since_last_valid_home_observation"] is None

                # t=0: Valid home read observes the untimed attack -> locks planet 12452.
                bridge.state_cache.record_state(st_alert, fetched_home=True)
                assert bridge.ctx.last_state is not None
                assert 12452 in resolve_hostile_locked_planet_ids(bridge.ctx.last_state, now_ts=clock())
                bc1 = _get_json(f"{base_url}/bot_status")
                assert bc1["seconds_since_last_valid_home_observation"] == pytest.approx(0.0, abs=0.05)

                # t=600 (10 min): Another valid home read re-observes the untimed alert -> resets unseen timer!
                clock.advance(600.0)
                bridge.state_cache.record_state(replace(st_alert, timestamp=clock()), fetched_home=True)
                assert 12452 in resolve_hostile_locked_planet_ids(bridge.ctx.last_state, now_ts=clock())

                # t=1200 (20 min total lifetime > 15m TTL, only 10m since last valid home read at t=600):
                # Partial/invalid-home poll (fetched_home=False) MUST keep the alert active and NOT bump last_seen_ts.
                clock.advance(600.0)
                partial_clean = replace(st_alert, fleet_alerts=(), timestamp=clock())
                merged_mid = bridge.state_cache.record_state(partial_clean, fetched_home=False)
                assert any(a.row_id == 9101 for a in merged_mid.fleet_alerts)
                assert 12452 in resolve_hostile_locked_planet_ids(merged_mid, now_ts=clock())
                bc_mid = _get_json(f"{base_url}/bot_status")
                assert bc_mid["seconds_since_last_valid_home_observation"] == pytest.approx(600.0, abs=0.05)

                # Busy lock-free /bot_status fallback also updates seconds_since_last_valid_home_observation live.
                clock.advance(100.0)  # t=1300 (700s since t=600)
                hold_ev = threading.Event()
                rel_ev = threading.Event()

                def _hold_lock() -> None:
                    with bridge.ctx.lock:
                        hold_ev.set()
                        rel_ev.wait(timeout=2.0)

                holder = threading.Thread(target=_hold_lock, daemon=True)
                holder.start()
                hold_ev.wait(timeout=2.0)
                try:
                    bc_busy = _get_json(f"{base_url}/bot_status")
                    assert bc_busy.get("busy") is True
                    assert bc_busy["seconds_since_last_valid_home_observation"] == pytest.approx(700.0, abs=0.05)
                finally:
                    rel_ev.set()
                    holder.join(timeout=2.0)

                # t=1501 (901s >= 900s since last valid home observation at t=600):
                # Partial/failed-home read expires the untimed alert, drops lock, logs reason=expired_unseen, tells phone ONCE.
                clock.advance(201.0)
                phone_calls.clear()
                after_ttl = bridge.state_cache.record_state(
                    replace(st_alert, fleet_alerts=(), timestamp=clock()),
                    fetched_home=False,
                )
                assert not any(a.row_id == 9101 for a in after_ttl.fleet_alerts)
                assert bridge.ctx.last_state is not None
                assert not any(a.row_id == 9101 for a in bridge.ctx.last_state.fleet_alerts)
                assert 12452 not in resolve_hostile_locked_planet_ids(bridge.ctx.last_state, now_ts=clock())

                # Verify planet 12452 is unblocked for normal planning (no P0 escape / attack alert).
                acts = plan_actions(bridge.ctx.last_state, config=cfg, now_ts=clock())
                assert not any(a.kind in ("ALERT_HOSTILE", "ESCAPE_FLIGHT") for a in acts)

                # Phone alert delivered ONCE for expired_unseen.
                assert len(phone_calls) == 1
                assert "expired unseen" in str(phone_calls[0]["title"]).lower()
                assert "validator" in str(phone_calls[0]["message"]).lower()

                # Re-running partial polls, carried-alert state, and /bot_status never resurrects or double-alerts.
                clock.advance(60.0)
                no_resurrect = bridge.state_cache.record_state(
                    replace(st_alert, timestamp=clock()),
                    fetched_home=False,
                )
                assert not any(a.row_id == 9101 for a in no_resurrect.fleet_alerts)
                evaluate_operator_alerts(bridge.ctx, now_ts=clock())
                bc_exp = _get_json(f"{base_url}/bot_status")
                assert bc_exp["seconds_since_last_valid_home_observation"] == pytest.approx(961.0, abs=0.05)
                assert len(phone_calls) == 1

                # Genuine valid home observation (fetched_home=True) later resets last_home_check_ts and tracks cleanly.
                clock.advance(30.0)
                reobs = bridge.state_cache.record_state(replace(st_alert, timestamp=clock()), fetched_home=True)
                assert any(a.row_id == 9101 for a in reobs.fleet_alerts)
                bc_reobs = _get_json(f"{base_url}/bot_status")
                assert bc_reobs["seconds_since_last_valid_home_observation"] == pytest.approx(0.0, abs=0.05)
        finally:
            bridge.close()

    with psycopg.connect(dsn, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT message, details_json FROM runtime_events WHERE kind = 'hostile_alert_resolved'"
        ).fetchall()
    assert len(rows) == 1
    det = rows[0][1] if isinstance(rows[0][1], dict) else json.loads(str(rows[0][1]))
    assert det["reason"] == "expired_unseen"
    assert det["outcome"] == "expired_unseen"
    assert det["ttl_seconds"] == int(UNTIMED_ALERT_UNSEEN_TTL_SECONDS)
    assert det["unseen_seconds"] == pytest.approx(901.0, abs=0.1)


def test_bot_status_poll_triggers_unseen_ttl_and_timed_alerts_stay_exempt() -> None:
    """`/bot_status` (`evaluate_operator_alerts`) expires stale untimed alerts even without `record_state`, while timed alerts stay active."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="alert_ttl_poll", from_template=True)
    base_ts = datetime(2026, 11, 25, 20, 0, 0, tzinfo=timezone.utc).timestamp()
    clock = _Clock(base_ts)
    phone_calls: list[dict[str, object]] = []

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        phone_calls.append(dict(kwargs))
        return True, None

    cfg = StrategyConfig(
        allow_fleetsave=True,
        operator_alert_repeat_minutes=120,
        operator_alert_idle_minutes=0,
        operator_alert_hostile_mode="all",
    )
    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "SIRIUS"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_attl_p_") as td:
        tc = _planet(12452, "#TC", "02:379:04")
        tf = _planet(12484, "#TF", "02:380:12")
        untimed = _untimed_attack(target_coords="02:379:04", row_id=9201)
        timed_2h = FleetAlert(
            mission="ATTACK",
            hostile=True,
            summary="Timed attack -> [02:380:12] in 02:00:00",
            target_coords="02:380:12",
            target_name="#TF",
            origin_coords="04:130:09",
            attacker="Klingon_D7",
            attacker_id=5050,
            remaining_seconds=7200.0,
            arrival_ts=base_ts + 7200.0,
            ships_detail="100 Battleships",
            row_id=9202,
            source="fadata",
        )
        st = GameState(
            universe_id=32,
            user_id=1,
            nickname="Hero",
            active_planet_id=12452,
            planets=(tc, tf),
            researches={},
            fleet_alerts=(untimed, timed_2h),
            timestamp=clock(),
        )
        bridge = _new_bridge(dsn, Path(td), cfg=cfg)
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            bridge.state_cache.record_state(st, fetched_home=True)
            phone_calls.clear()

            # Advance 905s with zero further record_state calls -> evaluate_operator_alerts / /bot_status drops ONLY untimed!
            clock.advance(905.0)
            bc = bridge.get_bot_control()
            assert bc["seconds_since_last_valid_home_observation"] == pytest.approx(905.0, abs=0.05)
            assert bridge.ctx.last_state is not None
            locked = resolve_hostile_locked_planet_ids(bridge.ctx.last_state, now_ts=clock())
            assert 12452 not in locked
            assert 12484 in locked
            assert [a.row_id for a in bridge.ctx.last_state.fleet_alerts] == [9202]
            assert len(phone_calls) == 1
            assert "expired unseen" in str(phone_calls[0]["title"]).lower()
        finally:
            bridge.close()


def test_persisted_untimed_alert_expires_across_restart_and_never_re_alerts() -> None:
    """Reloading a persisted untimed alert past 15m unseen drops it cleanly on boot/first tick without double alerts."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="alert_ttl_reload", from_template=True)
    base_ts = datetime(2026, 11, 25, 20, 0, 0, tzinfo=timezone.utc).timestamp()
    clock = _Clock(base_ts)
    phone_calls: list[dict[str, object]] = []

    def _sender(**kwargs: object) -> tuple[bool, str | None]:
        phone_calls.append(dict(kwargs))
        return True, None

    cfg = StrategyConfig(
        allow_fleetsave=True,
        operator_alert_repeat_minutes=120,
        operator_alert_idle_minutes=0,
        operator_alert_hostile_mode="all",
    )
    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "SIRIUS"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_attl_r_") as td:
        tc = _planet(12452, "#TC", "02:379:04")
        tf = _planet(12484, "#TF", "02:380:12")
        untimed = _untimed_attack(row_id=9301)
        st = GameState(
            universe_id=32,
            user_id=1,
            nickname="Hero",
            active_planet_id=12452,
            planets=(tc, tf),
            researches={},
            fleet_alerts=(untimed,),
            timestamp=clock(),
        )
        b1 = _new_bridge(dsn, Path(td), cfg=cfg)
        try:
            bind_operator_alert_hooks(b1.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            b1.state_cache.record_state(st, fetched_home=True)
        finally:
            b1.close()

        # Restart 950s later -> expires on clock check without duplicate alerts after reload.
        clock.advance(950.0)
        phone_calls.clear()
        b2 = _new_bridge(dsn, Path(td), cfg=cfg)
        try:
            bind_operator_alert_hooks(b2.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            bc2 = b2.get_bot_control()
            assert bc2["seconds_since_last_valid_home_observation"] == pytest.approx(950.0, abs=0.05)
            assert b2.ctx.last_state is not None
            assert 12452 not in resolve_hostile_locked_planet_ids(b2.ctx.last_state, now_ts=clock())
            assert not any(a.row_id == 9301 for a in b2.ctx.last_state.fleet_alerts)
            assert len(phone_calls) == 1
        finally:
            b2.close()

        b3 = _new_bridge(dsn, Path(td), cfg=cfg)
        try:
            bind_operator_alert_hooks(b3.ctx, sender=_sender, clock=clock, sync_dispatch=True)
            b3.get_bot_control()
            assert len(phone_calls) == 1
        finally:
            b3.close()


def test_uninjected_clock_synthetic_epoch_stays_alive_and_monotonic_stall_expires() -> None:
    """Without rt.clock, epoch-1970 fixtures stay alive while real monotonic stalls >15m expire accurately."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="alert_ttl_mono", from_template=True)
    mono = [10_000.0]
    cfg = StrategyConfig(
        allow_fleetsave=True,
        operator_alert_repeat_minutes=120,
        operator_alert_idle_minutes=0,
        operator_alert_hostile_mode="all",
    )
    with tempfile.TemporaryDirectory(prefix="si_attl_m_") as td:
        tc = _planet(12452, "#TC", "02:379:04")
        tf = _planet(12484, "#TF", "02:380:12")
        st_epoch = GameState(
            universe_id=32,
            user_id=1,
            nickname="Hero",
            active_planet_id=12452,
            planets=(tc, tf),
            researches={},
            fleet_alerts=(_untimed_attack(row_id=9401),),
            timestamp=1000.0,
        )
        bridge = _new_bridge(dsn, Path(td), cfg=cfg)
        try:
            with patch("backend.runtime.bridge._hostile_lifecycle.time.monotonic", side_effect=lambda: mono[0]):
                bridge.state_cache.record_state(st_epoch, fetched_home=True)
                # Immediate /bot_status without rt.clock keeps synthetic 1000.0 untimed alert alive.
                bc0 = bridge.get_bot_control()
                assert bc0["seconds_since_last_valid_home_observation"] == pytest.approx(0.0, abs=0.05)
                assert bridge.ctx.last_state is not None
                assert any(a.row_id == 9401 for a in bridge.ctx.last_state.fleet_alerts)

                # Even past 300s (which would trip >300s state.timestamp snap), age climbs honestly via monotonic.
                mono[0] = 10_400.0
                bc_mid = bridge.get_bot_control()
                assert bc_mid["seconds_since_last_valid_home_observation"] == pytest.approx(400.0, abs=0.05)
                assert any(a.row_id == 9401 for a in bridge.ctx.last_state.fleet_alerts)

                # At +905s monotonic stall with stalled st_epoch.timestamp=1000.0 -> expires unseen and clears lock.
                mono[0] = 10_905.0
                bc_exp = bridge.get_bot_control()
                assert bc_exp["seconds_since_last_valid_home_observation"] == pytest.approx(905.0, abs=0.05)
                assert 12452 not in resolve_hostile_locked_planet_ids(bridge.ctx.last_state, now_ts=1905.0)
                assert not any(a.row_id == 9401 for a in bridge.ctx.last_state.fleet_alerts)
        finally:
            bridge.close()
