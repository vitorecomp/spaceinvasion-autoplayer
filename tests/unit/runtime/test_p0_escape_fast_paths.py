"""Unit & PG-integration tests for `escape-fast` Package 1 (readback abort, fallback, and non-P0 isolation)."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
import json

import pytest

from backend.core.config import StrategyConfig
from backend.core.hostile_fast import p0_escape_fast_scope
from backend.core.model import PlannedAction
from backend.session.executor import ActionExecutor
from tests.e2e.harness import E2ETestHarness, FakeClock, FakeSpaceInvasionServer


def _enemy_fadata_row(target_coords: str, target_name: str, *, rem_s: int = 900) -> str:
    return json.dumps(
        {
            "id": 9901,
            "t": rem_s,
            "a": "ATTACK",
            "start": "[02:378:01] EnemyBase",
            "dest": f"[{target_coords}] {target_name}",
            "user": [9001, "EnemyOne"],
            "tt": "100x Battleship",
        }
    )


def _build_two_planet_hostile_server(
    clock: FakeClock,
    *,
    colony_ships: Mapping[str, int] | None = None,
    colony_resources: list[int] | None = None,
    fleet_step2_speed_select: bool = True,
) -> tuple[FakeSpaceInvasionServer, list[str]]:
    visited_urls: list[str] = []
    planets: dict[int, dict[str, object]] = {
        101: {
            "planet_id": 101,
            "name": "StarHub",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 22,
            "fields_used": 90,
            "fields_max": 310,
            "resources": [1_000_000, 1_000_000, 1_000_000, 300_000],
            "storage": [50_000_000, 50_000_000, 50_000_000, 50_000_000],
            "energy": {"produced": 600, "used": 300},
            "buildings": {"b1": 20, "b2": 18, "b3": 16, "b4": 16, "b5": 8, "b8": 10, "b9": 12, "b10": 10},
            "ships": {"s9": 40},
            "defense": {},
        },
        102: {
            "planet_id": 102,
            "name": "#TG",
            "coords": "02:379:06",
            "planet_type": "normal",
            "temperature": 18,
            "fields_used": 60,
            "fields_max": 280,
            "resources": list(colony_resources or [100_000, 100_000, 100_000, 100_000]),
            "storage": [20_000_000, 20_000_000, 20_000_000, 20_000_000],
            "energy": {"produced": 400, "used": 200},
            "buildings": {"b1": 18, "b2": 16, "b3": 14, "b4": 14, "b5": 6, "b8": 4, "b9": 6, "b10": 5},
            "ships": dict(colony_ships or {"s1": 25, "s4": 18, "s11": 20}),
            "defense": {},
        },
    }
    srv = FakeSpaceInvasionServer(
        planets=planets,
        active_planet_id=101,
        researches={"r2": 10, "r3": 10, "r6": 10, "r7": 8, "r13": 10, "r14": 6, "r15": 2},
        clock=clock,
        include_planet_switcher=True,
        deduct_dispatched_ships=True,
        newbie_protection=False,
        spy_reports={
            "02:381:09": {
                "owner": "InactiveTarget",
                "resources": {"pig_iron": 50_000, "metal": 40_000, "kryptonite": 20_000, "spice": 10_000},
                "fleet": {},
                "defense": {},
                "buildings": {"b1": 10},
            }
        },
    )
    srv.fleet_step2_speed_select = fleet_step2_speed_select
    srv.enemy_fadata_rows = [_enemy_fadata_row("02:379:06", "#TG", rem_s=900)]
    orig_render = srv.render_frame

    def _recording_render(frame_id: str, url: str, form_data: dict[str, str] | None = None) -> tuple[str, str]:
        if frame_id == "F_Hauptframe":
            visited_urls.append(url)
        return orig_render(frame_id, url, form_data=form_data)

    srv.render_frame = _recording_render  # type: ignore[method-assign]
    return srv, visited_urls


@contextmanager
def _p0_harness(srv: FakeSpaceInvasionServer, clock: FakeClock) -> Iterator[E2ETestHarness]:
    cfg = StrategyConfig(
        allow_fleetsave=True,
        allow_multi_planet=True,
        planner_mode="priority",
        operator_quiet_hours_utc="03:30-13:30",
    )
    with E2ETestHarness(server=srv, clock=clock, config=cfg) as h:
        h.api.get_state(include_buildings=True)
        yield h


@pytest.mark.parametrize("tamper_mode", ["ship_mismatch", "target_mismatch"])
def test_p0_step1_readback_mismatch_aborts_without_continue_or_fallback(tamper_mode: str) -> None:
    """Mutating Step 1 ships or coords in single readback must abort before Continue and never fall back."""
    clock = FakeClock(initial=datetime(2026, 11, 26, 16, 0, 0, tzinfo=timezone.utc).timestamp())
    srv, visited_urls = _build_two_planet_hostile_server(clock)
    js_counts: dict[str, int] = {}

    def _hook(tag: str, _spec: object, _frame: object, out: dict[str, object] | None) -> dict[str, object] | None:
        js_counts[tag] = js_counts.get(tag, 0) + 1
        if tag == "__SI_P0_STEP1_READBACK__" and isinstance(out, dict):
            corrupted = dict(out)
            if tamper_mode == "ship_mismatch":
                ships = dict(corrupted.get("ships") or {})  # type: ignore[call-overload]
                ships["s4"] = "999"
                corrupted["ships"] = ships
            else:
                targets = dict(corrupted.get("targets") or {})  # type: ignore[call-overload]
                targets["pla"] = "99"
                corrupted["targets"] = targets
            return corrupted
        return out

    srv.p0_fast_batch_js_hook = _hook
    with _p0_harness(srv, clock) as h:
        visited_urls.clear()
        res = h.api.send_command(
            {
                "command": "escape_flight",
                "planet_id": 102,
                "target_coords": "02:380:12",
                "speed_pct": 100,
                "reason": "Hostile attack inbound (urgent escape)",
            }
        )
        assert res["executed"] is False
        assert "readback mismatch" in str(res.get("message") or "").lower()
        assert srv.launched_fleets == []
        assert js_counts == {"__SI_P0_STEP1_FILL__": 1, "__SI_P0_STEP1_READBACK__": 1}
        assert not any("internalSendFleet" in u for u in visited_urls)


@pytest.mark.parametrize("tamper_mode", ["radio_unchecked", "wrong_speed", "wrong_cargo"])
def test_p0_step2_readback_mismatch_aborts_without_launch_or_fallback(tamper_mode: str) -> None:
    """Mutating Step 2 mission radio, speed, or cargo in readback must abort before LAUNCH and never fall back."""
    clock = FakeClock(initial=datetime(2026, 11, 26, 16, 0, 0, tzinfo=timezone.utc).timestamp())
    srv, visited_urls = _build_two_planet_hostile_server(clock)
    js_counts: dict[str, int] = {}

    def _hook(tag: str, _spec: object, _frame: object, out: dict[str, object] | None) -> dict[str, object] | None:
        js_counts[tag] = js_counts.get(tag, 0) + 1
        if tag == "__SI_P0_STEP2_READBACK__" and isinstance(out, dict):
            corrupted = dict(out)
            if tamper_mode == "radio_unchecked":
                corrupted["radio_checked"] = False
            elif tamper_mode == "wrong_speed":
                corrupted["speed_value"] = "50"
            else:
                cargo = {str(k): "1" for k in (corrupted.get("cargo") or {})}  # type: ignore[attr-defined]
                corrupted["cargo"] = cargo or {"pig_iron": "1"}
            return corrupted
        return out

    srv.p0_fast_batch_js_hook = _hook
    with _p0_harness(srv, clock) as h:
        visited_urls.clear()
        res = h.api.send_command(
            {
                "command": "escape_flight",
                "planet_id": 102,
                "target_coords": "02:380:12",
                "speed_pct": 100,
                "reason": "Hostile attack inbound (urgent escape)",
            }
        )
        assert res["executed"] is False
        assert "readback" in str(res.get("message") or "").lower()
        assert srv.launched_fleets == []
        assert js_counts == {
            "__SI_P0_STEP1_FILL__": 1,
            "__SI_P0_STEP1_READBACK__": 1,
            "__SI_P0_STEP2_FILL__": 1,
            "__SI_P0_STEP2_READBACK__": 1,
        }
        assert not any("step=launch" in u for u in visited_urls)


def test_p0_batch_js_failure_falls_back_once_and_non_p0_keeps_standard_path() -> None:
    """Failed batched JS falls back natively once; non-P0 actions preserve legacy pacing and zero batch JS."""
    clock = FakeClock(initial=datetime(2026, 11, 26, 16, 0, 0, tzinfo=timezone.utc).timestamp())
    srv, visited_urls = _build_two_planet_hostile_server(clock)
    js_counts: dict[str, int] = {}

    def _fail_batch_once(
        tag: str, _spec: object, _frame: object, out: dict[str, object] | None
    ) -> dict[str, object] | None:
        js_counts[tag] = js_counts.get(tag, 0) + 1
        if tag in ("__SI_P0_STEP1_FILL__", "__SI_P0_STEP2_FILL__") and js_counts[tag] == 1:
            return None
        return out

    srv.p0_fast_batch_js_hook = _fail_batch_once
    with _p0_harness(srv, clock) as h:
        assert h.bridge is not None
        sleeps: list[float] = []

        def _rec_sleep(sec: float) -> None:
            if sec > 0.0:
                sleeps.append(round(float(sec), 3))
            clock.sleep(sec)

        h.bridge._live_executor = ActionExecutor(
            dry_run=False,
            max_actions_per_hour=100,
            enforce_hourly_cap=False,
            action_delay_range=(0.25, 0.25),
            allow_fleetsave=True,
            allow_raids=True,
            allow_transport=True,
            page_limiter=h.bridge.ctx.page_limiter,
            max_limiter_wait=h.bridge.ctx.executor_max_limiter_wait,
            clock=clock.monotonic,
            sleeper=_rec_sleep,
        )

        visited_urls.clear()
        res_p0 = h.api.send_command(
            {
                "command": "escape_flight",
                "planet_id": 102,
                "target_coords": "02:380:12",
                "speed_pct": 100,
                "reason": "Hostile attack inbound (urgent escape)",
            }
        )
        assert res_p0["executed"] is True
        assert len(srv.launched_fleets) == 1
        assert js_counts == {"__SI_P0_STEP1_FILL__": 1, "__SI_P0_STEP2_FILL__": 1}
        fleet_urls = [u for u in visited_urls if "internalFleet" in u]
        assert len(fleet_urls) == 1
        assert "newPlanet=102" in fleet_urls[0]
        assert len([u for u in visited_urls if "action=internalSendFleet" in u and "step=launch" not in u]) == 1
        assert 0.25 not in sleeps
        assert 0.15 not in sleeps

        # Non-P0 isolation (`fleet-dom-fast`): standing save (P1), tutorial ESCAPE_FLIGHT, and ATTACK
        # use batched JS DOM fill + readback (with native fallback on error) while keeping action_delay_range sleeps
        # and never invoking P0-only interactive/shell bypasses or P0 fallback notices.
        client = h._make_client(0)
        with p0_escape_fast_scope(False):
            exec_p1 = ActionExecutor(
                dry_run=False,
                enforce_hourly_cap=False,
                action_delay_range=(0.25, 0.25),
                allow_fleetsave=True,
                allow_raids=True,
                allow_transport=True,
                clock=clock.monotonic,
                sleeper=_rec_sleep,
            )
            for action_obj, reset_ships in (
                (
                    PlannedAction(
                        priority="P1",
                        kind="ESCAPE_FLIGHT",
                        planet_id=102,
                        planet_coords="02:379:06",
                        target_name="Save -> [02:380:12]",
                        reason="Standing fleet save [standing-save]",
                        executable_now=True,
                    ),
                    (102, {"s1": 10, "s4": 10}),
                ),
                (
                    PlannedAction(
                        priority="P0",
                        kind="ESCAPE_FLIGHT",
                        planet_id=102,
                        planet_coords="02:379:06",
                        target_name="Save -> [02:380:12]",
                        reason="Tutorial fleetsave drill",
                        executable_now=True,
                    ),
                    (102, {"s1": 10}),
                ),
                (
                    PlannedAction(
                        priority="P0",
                        kind="ATTACK",
                        planet_id=101,
                        planet_coords="02:380:12",
                        target_name="[02:381:09]",
                        reason="Raid test",
                        executable_now=True,
                    ),
                    (101, {"s4": 10}),
                ),
            ):
                js_counts.clear()
                sleeps.clear()
                srv.planets[reset_ships[0]]["ships"] = dict(reset_ships[1])
                st_cur = h.bridge.state_cache.read_snapshot(client)
                res_non_p0 = exec_p1.execute_action(client, st_cur, action_obj)
                assert res_non_p0.executed is True
                assert js_counts == {"__SI_P0_STEP1_FILL__": 1, "__SI_P0_STEP2_FILL__": 1}
                assert 0.25 in sleeps
