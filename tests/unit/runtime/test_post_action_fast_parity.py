"""Focused `#1716` regressions: transport/hub reserves, Rubblefields, restart throttle, hot readers, and error persists."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
import threading
from unittest import mock

import pytest
import requests

from backend.core.colony_escape_reserve import compute_colony_escape_reserves, reserved_s3_for_planet
from backend.core.model import GameState
from backend.parsing.models import GalaxySlot
from backend.runtime.bridge.bridge import ModularGameApiBridge
from backend.session.auth import AntiBotChallengeError
from backend.session.client import RateLimitError
from tests.e2e.harness import E2ETestHarness, FakeClock
from tests.goldens.api_scenario import FORGE_ID, HOME_ID, OUTPOST_ID, build_config, build_planets, build_server
from tests.goldens.scenarios import GOLDEN_EPOCH


def _post_cmd(base_url: str, command: str, *, bot: bool = True, **params: object) -> dict[str, object]:
    headers = {"X-SpaceInvasion-Summary": "bot", "X-SpaceInvasion-State": "delta"} if bot else {}
    resp = requests.post(f"{base_url}/command", json={"command": command, **params}, headers=headers, timeout=30.0)
    assert resp.status_code == 200, f"{command} -> {resp.status_code}: {resp.text}"
    body = resp.json()
    assert isinstance(body, dict)
    return body


@contextmanager
def _open_harness(
    *,
    cfg_overrides: dict[str, object] | None = None,
    planets_override: dict[int, dict[str, object]] | None = None,
) -> Iterator[tuple[E2ETestHarness, FakeClock, object]]:
    clock = FakeClock(GOLDEN_EPOCH + 10_000.0)
    srv = build_server(clock)
    if planets_override is not None:
        srv.planets = planets_override
    cfg = build_config()
    if cfg_overrides:
        cfg = replace(cfg, **cfg_overrides)
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as harness:
        assert harness.bridge is not None
        assert requests.get(f"{harness.base_url}/state?refresh=1", timeout=30.0).status_code == 200
        yield harness, clock, srv


@pytest.mark.usefixtures("pg_dsn")
def test_hub_transport_attack_station_preserve_staged_s3_and_rubble_recycler_block() -> None:
    """Hub TRANSPORT/ATTACK/STATION preserve staged escape `s3` and Rubblefields blocks `s11` with 0 full raid_stats."""
    planets = build_planets()
    # Hub has 20 s3 (10 staged via reserve ledger + 10 for raids), excess s1, and s11 Recyclers.
    planets[HOME_ID]["ships"] = {"s1": 1, "s3": 20, "s4": 10, "s10": 5, "s11": 50}
    planets[HOME_ID]["resources"] = [2_000_000, 1_000_000, 500_000, 500_000]
    planets[FORGE_ID]["ships"] = {"s3": 0}
    planets[FORGE_ID]["resources"] = [100_000, 100_000, 100_000, 50_000]
    planets[OUTPOST_ID]["ships"] = {"s3": 0}
    planets[OUTPOST_ID]["resources"] = [100_000, 100_000, 100_000, 50_000]
    cfg_overrides = {
        "colony_escape_reserve_max_per_planet": 10,
        "event_calendar_enabled": True,
        "rubble_event_enabled": True,
    }
    with _open_harness(cfg_overrides=cfg_overrides, planets_override=planets) as (h, clock, srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        db = bridge.ctx.db
        base_state = bridge.ctx.last_state
        assert db is not None and base_state is not None

        # Seed high trailing-24h peak MKS on colony FORGE_ID -> total colony reserve deficit >= 10 s3.
        forge_idx = next(i for i, p in enumerate(base_state.planets) if p.planet_id == FORGE_ID)
        peak_planets = list(base_state.planets)
        peak_planets[forge_idx] = replace(
            peak_planets[forge_idx],
            resources=peak_planets[forge_idx].resources.__class__(
                pig_iron=1_500_000, metal=1_500_000, kryptonite=1_000_000, spice=200_000
            ),
        )
        db.record_state_snapshot(
            replace(base_state, timestamp=clock.time() - 20_000.0, planets=tuple(peak_planets)),
            planet_min_interval_seconds=0.0,
            rank_min_interval_seconds=0.0,
        )
        # Seed 10 staged colony-escape reserve Transmitters in ActionHistory + active Rubblefields week in meta.
        db.record_action(
            source="commander",
            command="build_ship",
            action={
                "kind": "BUILD_SHIP",
                "planet_id": HOME_ID,
                "target_id": 3,
                "target_level": 10,
                "reason": "[Colony escape reserve] stage 10x s3 for colonies",
            },
            executed=True,
            dry_run=False,
            message="Ordered 10x s3",
            details={"ship_id": 3, "quantity": 10},
            ts=clock.time() - 20_000.0,
        )
        db.save_meta_json(
            "universe_status",
            {
                "day": 10,
                "planet_limit": 15,
                "read_ts": clock.time(),
                "event_calendar": {
                    "active_event": "rubblefields",
                    "entries": [{"slug": "rubblefields", "name": "Rubblefields", "active": True}],
                },
            },
            ts=clock.time(),
        )
        full_state = bridge.ledgers.attach_raid_stats(base_state)
        expected_hub_resv = reserved_s3_for_planet(full_state, bridge.ctx.strategy_config, HOME_ID)
        assert expected_hub_resv == 10, f"expected 10 staged s3 reserved on Hub, got {expected_hub_resv}"
        full_plan = compute_colony_escape_reserves(full_state, bridge.ctx.strategy_config)
        assert full_plan.hub_staged_s3 == 10

        with mock.patch.object(bridge.ledgers, "attach_raid_stats", wraps=bridge.ledgers.attach_raid_stats) as rs_spy:
            # Hub TRANSPORT requesting more cargo than unreserved s3 + s1 can carry must NOT touch the 10 staged s3 or s11.
            clock.advance(5.0)
            tr = _post_cmd(
                h.base_url,
                "transport",
                bot=True,
                planet_id=HOME_ID,
                dest_planet_id=FORGE_ID,
                resources={"pig_iron": 300_000},
            )
            assert tr["executed"] is True
            assert rs_spy.call_count == 0
            hub_ships = srv.planets[HOME_ID]["ships"]  # type: ignore[attr-defined]
            assert int(hub_ships["s3"]) >= 10, f"Hub TRANSPORT leaked staged reserve s3: left {hub_ships['s3']}"
            assert int(hub_ships["s11"]) == 50, f"Rubblefields Hub TRANSPORT shipped s11: left {hub_ships['s11']}"

            # Hub ATTACK without fleet tag leaves the staged s3 reserve alone.
            srv.planets[HOME_ID]["ships"]["s3"] = 12  # type: ignore[index]
            clock.advance(5.0)
            atk = _post_cmd(h.base_url, "attack", bot=True, planet_id=HOME_ID, target_coords="03:120:03")
            assert atk["executed"] is True
            assert rs_spy.call_count == 0
            assert int(srv.planets[HOME_ID]["ships"]["s3"]) >= 10  # type: ignore[attr-defined]

            # Hub non-reserve STATION requesting 5x s3 caps to unreserved s3 without touching staged 10x s3.
            srv.planets[HOME_ID]["ships"]["s3"] = 12  # type: ignore[index]
            srv.colonize_step2_extra_html = (  # type: ignore[attr-defined]
                '<label><input type="radio" id="mission_4" name="mission" value="4"/> Station</label>'
            )
            clock.advance(5.0)
            st = _post_cmd(
                h.base_url,
                "station",
                bot=True,
                planet_id=HOME_ID,
                dest_planet_id=OUTPOST_ID,
                ships={"s3": 5},
            )
            assert st["executed"] is True
            assert rs_spy.call_count == 0
            assert int(srv.planets[HOME_ID]["ships"]["s3"]) >= 10  # type: ignore[attr-defined]


@pytest.mark.usefixtures("pg_dsn")
def test_full_snapshot_interval_survives_restart_without_resetting_timestamp() -> None:
    """Restarting within 600s preserves original snapshot timestamp & row-id parity and writes on T+605s."""
    with _open_harness() as (h, clock, _srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        db = bridge.ctx.db
        base = bridge.ctx.last_state
        assert db is not None and base is not None
        assert db.flush_pending_state_writes(timeout_s=5.0) is True

        t0 = clock.time() + 5_000.0
        row1 = db.record_full_state_snapshot(
            replace(base, timestamp=t0), (), source="bridge", min_interval_seconds=600.0
        )
        assert row1 > 0

        # Simulate a fresh process restart with empty RAM interval cache at T=t0+590s.
        db_restarted = type(db).from_dsn(db.postgres_url, ensure_ready=False, run_startup_maintenance=False)
        try:
            row_restart_skip = db_restarted.record_full_state_snapshot(
                replace(base, timestamp=t0 + 590.0), (), source="bridge", min_interval_seconds=600.0
            )
            assert row_restart_skip == row1

            # Second call within 600s hits RAM cache with 0 DB repository sessions and returns row1 parity ID.
            with mock.patch("backend.db.store.DatabaseStore.repositories", autospec=True) as repo_mock:
                row_ram_skip = db_restarted.record_full_state_snapshot(
                    replace(base, timestamp=t0 + 595.0), (), source="bridge", min_interval_seconds=600.0
                )
                assert row_ram_skip == row1
                assert repo_mock.call_count == 0

            # Call at t0 + 605s must NOT be silently skipped (t0 was preserved, not overwritten with t0+590).
            row2 = db_restarted.record_full_state_snapshot(
                replace(base, timestamp=t0 + 605.0), (), source="bridge", min_interval_seconds=600.0
            )
            assert row2 > row1

            # Separate source maintains its own independent interval cache.
            row_cmd = db_restarted.record_full_state_snapshot(
                replace(base, timestamp=t0 + 610.0), (), source="commander", min_interval_seconds=600.0
            )
            assert row_cmd > row2
        finally:
            db_restarted.close()


@pytest.mark.usefixtures("pg_dsn")
def test_pending_hot_snapshot_flushes_on_spy_target_readers_and_discarded_coords() -> None:
    """spy_targets readers, get_raid_stats(include_telemetry_summary=False), and discarded_colony_coords flush hot writes."""
    with _open_harness() as (h, clock, _srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        db = bridge.ctx.db
        base = bridge.ctx.last_state
        assert db is not None and base is not None

        new_own_coords = "03:120:15"
        db.record_galaxy_slots(
            [
                GalaxySlot(
                    coords=new_own_coords,
                    position=15,
                    name="ForeignSlot",
                    owner="Enemy",
                    status_color="inactive",
                    has_debris=True,
                )
            ],
            ts=clock.time(),
        )
        assert db.get_spy_target_by_coords(new_own_coords) is not None

        orig_record = db.record_state_snapshot
        entered = threading.Event()
        release = threading.Event()

        def _blocked_record(st: GameState, **kw: object) -> list[dict[str, object]]:
            entered.set()
            assert release.wait(timeout=5.0)
            return orig_record(st, **kw)  # type: ignore[arg-type]

        new_planet = replace(base.planets[-1], planet_id=99_915, coords=new_own_coords, name="NewColony15")
        colonized_state = replace(base, timestamp=clock.time() + 10.0, planets=(*base.planets, new_planet))
        with mock.patch.object(db, "record_state_snapshot", side_effect=_blocked_record):
            db.submit_hot_snapshot_task(lambda: db.record_state_snapshot(colonized_state))
            assert entered.wait(timeout=5.0)
            release.set()

            assert db.get_spy_target_by_coords(new_own_coords) is None
            assert all(t.get("coords") != new_own_coords for t in db.get_spy_targets(limit=50, include_own=False))
            assert all(t.get("coords") != new_own_coords for t in db.get_planner_raid_targets())
            deb_rows, _stats = db.get_active_debris_targets_with_stats(include_own=False)
            assert all(t.get("coords") != new_own_coords for t in deb_rows)
            rs_min = db.get_raid_stats(include_telemetry_summary=False)
            assert isinstance(rs_min.get("colony_peak_mks_24h"), dict)
            db.save_meta_json("discarded_colony_coords", {"03:120:14": clock.time()}, ts=clock.time() + 12.0)


@pytest.mark.usefixtures("pg_dsn")
def test_cold_state_refresh_runs_synchronously_and_gate_error_persists() -> None:
    """GET /state?refresh=1 populates rank_samples synchronously; preflight abort/429 persist 0x; antibot persists 1x."""
    with _open_harness() as (h, clock, srv):
        bridge = h.bridge
        assert isinstance(bridge, ModularGameApiBridge)
        db = bridge.ctx.db
        assert db is not None

        before_len = len(bridge.ctx.rank_samples)
        with mock.patch.object(db, "submit_hot_snapshot_task", wraps=db.submit_hot_snapshot_task) as q_spy:
            clock.advance(2_000.0)
            assert requests.get(f"{h.base_url}/state?refresh=1", timeout=30.0).status_code == 200
            assert q_spy.call_count == 0
            assert len(bridge.ctx.rank_samples) == before_len + 1
            assert abs(float(bridge.ctx.rank_samples[-1]["ts"]) - clock.time()) < 5.0

        # Async live-action rank_samples callback also marks snapshot_dirty=True.
        assert db.flush_pending_state_writes(timeout_s=5.0) is True
        bridge.publish_snapshot()
        assert bridge.ctx.snapshot_dirty is False
        clock.advance(5.0)
        assert _post_cmd(h.base_url, "build", bot=True, planet_id=HOME_ID, building_id=1)["executed"] is True
        assert db.flush_pending_state_writes(timeout_s=5.0) is True
        assert bridge.ctx.snapshot_dirty is True

        with mock.patch.object(
            bridge.lifecycle, "persist_runtime_state", wraps=bridge.lifecycle.persist_runtime_state
        ) as p_spy:
            # Read-only origin fleet-slot cooldown preflight abort triggers 0 runtime persists.
            bridge.ctx.fleet_slot_cooldown_until[HOME_ID] = clock.monotonic() + 60.0
            try:
                clock.advance(1.0)
                abort_res = _post_cmd(
                    h.base_url,
                    "transport",
                    bot=True,
                    planet_id=HOME_ID,
                    dest_planet_id=FORGE_ID,
                    resources={"pig_iron": 5_000},
                )
            finally:
                bridge.ctx.fleet_slot_cooldown_until.pop(HOME_ID, None)
            assert abort_res["executed"] is False
            assert p_spy.call_count == 0

            live_exec = bridge.ctx.live_executor
            assert live_exec is not None

            # RateLimitError triggers 0 runtime persists.
            with mock.patch.object(live_exec, "execute_action", side_effect=RateLimitError("429", retry_after=1.0)):
                clock.advance(2.0)
                r429 = requests.post(
                    f"{h.base_url}/command",
                    json={"command": "build", "planet_id": HOME_ID, "building_id": 1},
                    timeout=30.0,
                )
                assert r429.status_code == 429
            assert p_spy.call_count == 0

            # AntiBotChallengeError persists runtime state exactly once (via record_antibot_pause).
            with mock.patch.object(live_exec, "execute_action", side_effect=AntiBotChallengeError("captcha")):
                clock.advance(2.0)
                r_cap = requests.post(
                    f"{h.base_url}/command",
                    json={"command": "build", "planet_id": HOME_ID, "building_id": 1},
                    timeout=30.0,
                )
                assert r_cap.status_code == 503
            assert p_spy.call_count == 1
