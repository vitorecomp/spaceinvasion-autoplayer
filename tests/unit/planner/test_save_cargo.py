"""Unit tests for `save-cargo` (#771/#776): hub standing-save surplus reserve, packing, executor wiring, telemetry."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from pathlib import Path
import tempfile
from typing import Any

from bs4 import BeautifulSoup
import psycopg
import pytest

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.save_cargo import (
    compute_save_cargo_reserve,
    expected_starbases_during_flight,
    format_save_reserve_note,
    format_save_rt_note,
    pack_save_surplus_cargo,
    parse_save_reserve_note,
    parse_save_rt_note,
)
from backend.core.standing_save import STANDING_SAVE_MARKER
from backend.planner._save_cargo import attach_save_cargo_reserves, forecast_starbases_per_hour
from backend.planner.heuristics import plan_actions
from backend.runtime.bridge._save_cargo_events import build_escape_left_behind_details
from backend.runtime.commander.payloads import action_to_command_payload
from backend.session.executor import ExecutionResult
from backend.session.executor._fleet_step2_escape import plan_escape_step2_cargo
from backend.session.executor._protocols import ExecutorContext
from backend.session.executor.missions import MissionRunner

_BASE_TS: float = datetime(2026, 11, 26, 10, 0, 0, tzinfo=timezone.utc).timestamp()
_HUB_STOCK = Resources(pig_iron=5_929_527, metal=10_820_195, kryptonite=4_630_644, spice=62_889_516)


def _planet(pid: int, coords: str, *, ships: dict[str, int], res: Resources, b8: int = 0) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=60,
        fields_max=280,
        resources=res,
        storage=Resources(90_000_000, 90_000_000, 90_000_000, 90_000_000),
        energy=EnergyBalance(500, 200),
        buildings={"b1": 20, "b2": 20, "b3": 18, "b4": 18, "b5": 10, "b8": b8, "b9": 13, "b10": 13},
        ships=dict(ships),
        defense={},
    )


def _state() -> GameState:
    hub = _planet(101, "02:380:12", ships={"s16": 7}, res=_HUB_STOCK, b8=12)
    col = _planet(102, "02:380:08", ships={"s16": 2}, res=Resources(1_000_000, 9_000_000, 9_000_000, 9_000_000))
    return GameState(
        universe_id=31,
        user_id=101,
        nickname="Commander",
        active_planet_id=101,
        planets=(hub, col),
        researches={"r1": 10, "r2": 10, "r6": 10, "r7": 8, "r14": 6, "r15": 2},
        timestamp=_BASE_TS,
    )


def _standing_save(pid: int, coords: str, *, rt_s: float, n_s16: int = 7) -> PlannedAction:
    return PlannedAction(
        priority="P1",
        kind="ESCAPE_FLIGHT",
        planet_id=pid,
        planet_coords=coords,
        target_name="Save -> 02:380:08",
        reason=(
            f"Standing starbase save: {n_s16}x Imperial starbase -> [02:380:08] at 100% (~2h RT, fuel only) "
            f"{STANDING_SAVE_MARKER} [Ships: {n_s16}x s16] [Speed: 100%] {format_save_rt_note(rt_s)}"
        ),
        executable_now=True,
    )


def test_reserve_formula_matches_the_771_numbers_for_both_slots() -> None:
    # Slot 1: 2.08 s16/h x 8 h x 1.25 = 20.8 -> 21 starbases; Slot 2: x 2.6 h -> 6.76 -> 7; floor 2.
    assert expected_starbases_during_flight(50.0 / 24.0, 8.0 * 3600.0) == 21
    assert expected_starbases_during_flight(50.0 / 24.0, 2.6 * 3600.0) == 7
    assert expected_starbases_during_flight(0.0, 8.0 * 3600.0) == 2
    slot1 = compute_save_cargo_reserve(s16_per_hour=50.0 / 24.0, flight_seconds=8.0 * 3600.0)
    assert (slot1.metal, slot1.kryptonite, slot1.spice, slot1.pig_iron) == (63_000_000, 42_000_000, 11_000_000, 0)
    slot2 = compute_save_cargo_reserve(
        s16_per_hour=50.0 / 24.0,
        flight_seconds=2.6 * 3600.0,
        planned_costs=[Resources(0, 512_000, 2_048_000, 307_200)],
    )
    assert (slot2.metal, slot2.kryptonite, slot2.spice) == (21_512_000, 16_048_000, 4_307_200)


def test_packing_order_pig_never_fuel_deducted_and_smaller_hold_packs_less() -> None:
    reserve = Resources(0, 63_000_000, 42_000_000, 11_000_000)
    full = pack_save_surplus_cargo(_HUB_STOCK, reserve, 51 * 3_500_000, fuel_spice=20_000)
    assert full.pig_iron == 0 and full.metal == 0 and full.kryptonite == 0
    assert full.spice == _HUB_STOCK.spice - 20_000 - 11_000_000  # 51.87M of the 62.89M lifted
    small = pack_save_surplus_cargo(_HUB_STOCK, reserve, 10_000_000, fuel_spice=20_000)
    assert small.spice == 10_000_000 - 20_000  # hold smaller than planned: pack less, never refuse
    rich = Resources(pig_iron=50_000_000, metal=30_000_000, kryptonite=30_000_000, spice=30_000_000)
    order = pack_save_surplus_cargo(rich, Resources(0, 10_000_000, 10_000_000, 10_000_000), 30_000_000)
    assert (order.kryptonite, order.metal, order.spice, order.pig_iron) == (20_000_000, 10_000_000, 0, 0)
    assert parse_save_reserve_note(f"x {format_save_reserve_note(reserve)} y") == reserve
    assert parse_save_reserve_note("fuel only") is None
    assert parse_save_rt_note(format_save_rt_note(9_360.4)) == 9_360.0


def test_hook_adds_reserve_only_to_the_hub_with_planned_builds_inside_the_flight() -> None:
    st = _state()
    rt_s = 2.6 * 3600.0
    hub_save = _standing_save(101, "02:380:12", rt_s=rt_s)
    col_save = _standing_save(102, "02:380:08", rt_s=rt_s, n_s16=2)
    p0 = PlannedAction(
        priority="P0", kind="ESCAPE_FLIGHT", planet_id=101, planet_coords="02:380:12",
        target_name="Save -> 02:380:08", reason="Escape flight packs everything", executable_now=True,
    )  # fmt: skip
    inside = PlannedAction(
        priority="P1", kind="RESEARCH", planet_id=101, planet_coords="02:380:12", target_id=7,
        target_name="Spy technology", reason="", cost=Resources(0, 512_000, 2_048_000, 307_200), wait_seconds=600.0,
    )  # fmt: skip
    outside = PlannedAction(
        priority="P2", kind="BUILD", planet_id=101, planet_coords="02:380:12", target_id=1,
        target_name="Pig iron mine", reason="", cost=Resources(5_000_000, 0, 9_000_000, 0), wait_seconds=rt_s + 60.0,
    )  # fmt: skip
    s16_order = PlannedAction(
        priority="P2", kind="BUILD_SHIP", planet_id=101, planet_coords="02:380:12", target_id=16,
        target_level=2, target_name="Imperial starbase", reason="", cost=Resources(0, 6_000_000, 4_000_000, 1_000_000),
    )  # fmt: skip
    out = attach_save_cargo_reserves(
        st, [p0, hub_save, col_save, inside, outside, s16_order], StrategyConfig(allow_fleetsave=True)
    )
    rate = forecast_starbases_per_hour(
        st, StrategyConfig(allow_fleetsave=True), existing_plan=[p0, hub_save, col_save, inside, outside, s16_order]
    )
    want = compute_save_cargo_reserve(s16_per_hour=rate, flight_seconds=rt_s, planned_costs=[inside.cost])
    assert parse_save_reserve_note(out[1].reason) == want
    assert "hub surplus above reserve" in out[1].reason and "fuel only" not in out[1].reason
    assert parse_save_reserve_note(out[2].reason) is None  # colony saves stay fuel only
    assert parse_save_reserve_note(out[0].reason) is None  # P0 escape keeps full packing
    # Idempotent: a second pass never stacks a second note.
    again = attach_save_cargo_reserves(st, out, StrategyConfig(allow_fleetsave=True))
    assert again[1].reason.count("[Reserve:") == 1
    payload = action_to_command_payload(out[1], dry_run=False)
    assert payload["pack_cargo"] is False and parse_save_reserve_note(payload["reason"]) == want


def test_plan_actions_emits_the_hub_save_with_its_reserve() -> None:
    st = _state()
    cfg = StrategyConfig(allow_fleetsave=True, allow_multi_planet=True, starbase_save_round_trip_hours=8.0)
    acts = plan_actions(st, config=cfg, now_ts=_BASE_TS)
    hub_saves = [a for a in acts if a.kind == "ESCAPE_FLIGHT" and a.planet_id == 101]
    assert len(hub_saves) == 1
    reserve = parse_save_reserve_note(hub_saves[0].reason)
    assert reserve is not None and reserve.pig_iron == 0
    n_min = math.ceil(
        forecast_starbases_per_hour(st, cfg) * (parse_save_rt_note(hub_saves[0].reason) or 0) / 3600 * 1.25
    )
    assert reserve.kryptonite >= max(2, n_min) * 2_000_000


def test_step2_plan_modes_full_surplus_fuel_only_and_live_hold_guard() -> None:
    st = _state()
    act = _standing_save(101, "02:380:12", rt_s=9_360.0)
    send_html = (
        '<html><script>SI_TPL.sendFleet = {"fuel": 20000};</script>'
        '<form id="fleet"><input name="capacity" value="10000000"/></form></html>'
    )
    soup = BeautifulSoup(send_html, "html.parser")
    reserve = Resources(0, 21_000_000, 14_000_000, 4_000_000)
    common: dict[str, Any] = {"send_html": send_html, "send_soup": soup, "form_css": "form#fleet"}
    sur = plan_escape_step2_cargo(st, act, ships_to_send={"s16": 7}, pack_full=False, surplus_reserve=reserve, **common)
    assert sur.mode == "surplus" and sur.capacity == 10_000_000 and sur.fuel == 20_000
    assert sur.cargo == Resources(0, 0, 0, 10_000_000 - 20_000)  # live hold 10M < 24.5M planned: packs less
    assert sur.as_details()["reserve"] == {
        "pig_iron": 0,
        "metal": 21_000_000,
        "kryptonite": 14_000_000,
        "spice": 4_000_000,
    }
    fuel_only = plan_escape_step2_cargo(st, act, ships_to_send={"s16": 7}, pack_full=False, **common)
    assert fuel_only.mode == "fuel_only" and fuel_only.cargo.is_zero()
    full = plan_escape_step2_cargo(st, act, ships_to_send={"s16": 7}, pack_full=True, **common)
    assert full.mode == "full" and not full.cargo.is_zero()


class _FakeDispatcher:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def dispatch_fleet_mission(self, client: object, state: object, action: object, **kwargs: Any) -> ExecutionResult:
        self.calls.append(dict(kwargs))
        return ExecutionResult(executed=False, dry_run=True, action=action, message="fake")  # type: ignore[arg-type]


def test_mission_runner_passes_the_reserve_only_for_standing_saves_carrying_one() -> None:
    st = _state()
    fake = _FakeDispatcher()
    runner = MissionRunner(
        ExecutorContext(dry_run=True),
        fake,  # type: ignore[arg-type]
        navigate_and_select_fn=lambda *a, **k: "",
        build_updated_state_fn=lambda *a, **k: None,
    )
    with_note = attach_save_cargo_reserves(st, [_standing_save(101, "02:380:12", rt_s=9_360.0)], StrategyConfig())[0]
    runner.execute_escape_flight(object(), st, with_note)  # type: ignore[arg-type]
    runner.execute_escape_flight(object(), st, _standing_save(102, "02:380:08", rt_s=9_360.0, n_s16=2))  # type: ignore[arg-type]
    p0 = PlannedAction(
        priority="P0", kind="ESCAPE_FLIGHT", planet_id=101, planet_coords="02:380:12",
        target_name="Save -> 02:380:08", reason="Escape flight", executable_now=True,
    )  # fmt: skip
    runner.execute_escape_flight(object(), st, p0)  # type: ignore[arg-type]
    assert fake.calls[0]["pack_escape_cargo"] is False
    assert fake.calls[0]["surplus_reserve"] == parse_save_reserve_note(with_note.reason)
    assert fake.calls[1]["pack_escape_cargo"] is False and fake.calls[1]["surplus_reserve"] is None
    assert fake.calls[2]["pack_escape_cargo"] is True and fake.calls[2]["surplus_reserve"] is None


def _p0_res(pid: int, *, reason: str = "Escape flight") -> ExecutionResult:
    act = PlannedAction(
        priority="P0", kind="ESCAPE_FLIGHT", planet_id=pid, planet_coords="02:380:12",
        target_name="Save -> 02:380:08", reason=reason, executable_now=True,
    )  # fmt: skip
    det = {
        "escape_cargo": {
            "mode": "full",
            "cargo": {"pig_iron": 0, "metal": 10_000_000, "kryptonite": 4_630_644, "spice": 9_869_356},
            "stock_before": {"pig_iron": 5_929_527, "metal": 10_820_195, "kryptonite": 4_630_644, "spice": 62_889_516},
            "capacity": 24_520_000,
            "fuel": 20_000,
        }
    }
    return ExecutionResult(executed=True, dry_run=False, action=act, message="Dispatched", details=det)


def test_escape_left_behind_counts_the_hub_tail_only_for_live_p0_escapes() -> None:
    st = _state()
    det = build_escape_left_behind_details(st, _p0_res(101))
    assert det is not None
    assert det["left_behind"] == {"pig_iron": 5_929_527, "metal": 820_195, "kryptonite": 0, "spice": 53_000_160}
    assert det["left_behind_mks"] == 820_195 + 53_000_160
    assert build_escape_left_behind_details(st, _p0_res(102)) is None  # colony escapes are escape-reserve's
    assert build_escape_left_behind_details(st, _p0_res(101, reason=f"Standing {STANDING_SAVE_MARKER}")) is None


def test_escape_left_behind_row_is_written_to_runtime_events() -> None:
    from backend.db.config_store import save_strategy_config
    from backend.runtime.bridge import GameApiBridge
    from backend.runtime.bridge._save_cargo_events import record_escape_left_behind
    from tests.pg_harness import get_shared_pg_harness

    dsn = get_shared_pg_harness().create_database()
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "config.yaml"
        save_strategy_config(StrategyConfig(allow_fleetsave=True), cfg_path)
        bridge = GameApiBridge(
            debug_port=0, log_dir=Path(td), config_path=cfg_path, db_backend="postgres", db_url=dsn,
            client_factory=lambda _p: None, ensure_session_fn=lambda: None,  # type: ignore[arg-type,return-value]
        )  # fmt: skip
        try:
            record_escape_left_behind(bridge.ctx, _state(), _p0_res(101))
            record_escape_left_behind(bridge.ctx, _state(), _p0_res(102))
        finally:
            bridge.close()
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("SELECT details_json FROM runtime_events WHERE kind = 'escape_left_behind'")
        rows = cur.fetchall()
    assert len(rows) == 1
    assert rows[0][0]["left_behind"]["spice"] == 53_000_160


@pytest.mark.parametrize("offset_days", [-365, 0, 365])
def test_hub_reserve_is_clock_invariant_plus_minus_365_days(offset_days: int) -> None:
    from dataclasses import replace as dc_replace

    shift = offset_days * 86400.0
    st = dc_replace(_state(), timestamp=_BASE_TS + shift)
    cfg = StrategyConfig(allow_fleetsave=True, allow_multi_planet=True, starbase_save_round_trip_hours=8.0)
    base = [
        a
        for a in plan_actions(_state(), config=cfg, now_ts=_BASE_TS)
        if a.kind == "ESCAPE_FLIGHT" and a.planet_id == 101
    ]
    moved = [
        a
        for a in plan_actions(st, config=cfg, now_ts=_BASE_TS + shift)
        if a.kind == "ESCAPE_FLIGHT" and a.planet_id == 101
    ]
    assert len(base) == 1 and len(moved) == 1
    assert parse_save_reserve_note(moved[0].reason) == parse_save_reserve_note(base[0].reason)
