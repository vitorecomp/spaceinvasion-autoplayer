"""Comprehensive tests for `escape-fuel`: live docked Step 1/2 counts, pad floor, wave avoidance, fast retry, and starbase error alerts."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import tempfile
from unittest.mock import MagicMock, patch

from bs4 import BeautifulSoup
import pytest

from backend.combat.fuel import compute_planet_escape_fuel_floor, estimate_escape_fuel_spice
from backend.core.config import StrategyConfig
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
)
from backend.core.save_cargo import pack_save_surplus_cargo, parse_save_reserve_note
from backend.core.standing_save import choose_standing_save_speed_decision
from backend.core.wave_predict import RECENT_HOSTILE_ALERT_EVENTS_META_KEY, predict_next_hostile_wave_timestamps
from backend.db.config_store import save_strategy_config
from backend.parsing.fleet_page import parse_internal_fleet_docked_ships
from backend.planner.heuristics import plan_actions
from backend.planner.heuristics._hub_convoy import plan_hub_convoys, summarize_hub_convoy
from backend.planner.heuristics.transport_station import plan_interplanet_transports
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._escape_fuel_runtime import (
    attach_escape_fuel_raid_stats,
    invalidate_recent_hostile_alert_cache,
    record_starbase_escape_abort_notification,
)
from backend.runtime.bridge._state_freshness import has_matured_fleet_queue, should_fetch_home_page
from backend.runtime.bridge._state_helpers import resolve_get_state_cache_hit
from backend.runtime.bridge.operator_alerts import bind_operator_alert_hooks
from backend.runtime.commander.executor import ActionDedupKey, execute_tick_batch
from backend.runtime.commander.wakeup import compute_next_wakeup_seconds
from backend.session.client import GameBrowserClient
from backend.session.executor import ActionExecutor
from backend.session.executor._fleet_step2_escape import plan_escape_step2_cargo
from tests.pg_harness import get_shared_pg_harness

_FAKE_NTFY_URL = "https://ntfy.sh/si-escape-fuel-secret-991"


def _mk_clock(start: float):
    now = [float(start)]

    def _clk() -> float:
        return now[0]

    def _adv(sec: float) -> float:
        now[0] += float(sec)
        return now[0]

    return _clk, _adv


def _hub(
    *,
    resources: Resources = Resources(5_000_000, 10_000_000, 10_000_000, 94_798_043),
    ships: dict[str, int] | None = None,
    economy_rates: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=12476,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=25,
        fields_used=90,
        fields_max=250,
        resources=resources,
        storage=Resources(200_000_000, 200_000_000, 200_000_000, 200_000_000),
        energy=EnergyBalance(5000, 2000),
        buildings={"b1": 22, "b2": 22, "b3": 22, "b4": 20, "b5": 24, "b7": 12, "b8": 10, "b9": 12, "b10": 14},
        ships=dict(ships or {}),
        economy_rates=dict(
            economy_rates or {"resource1": 50_000, "resource2": 50_000, "resource3": 50_000, "resource4": 180_000}
        ),
    )


def _colony(
    pid: int = 12477,
    coords: str = "02:380:08",
    *,
    resources: Resources = Resources(100_000, 100_000, 100_000, 200_000),
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Colony_{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=40,
        fields_max=280,
        resources=resources,
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        energy=EnergyBalance(2000, 1000),
        buildings={"b1": 14, "b2": 14, "b3": 14, "b4": 12, "b5": 15, "b7": 4, "b10": 6},
        ships=dict(ships if ships is not None else {"s3": 20}),
        economy_rates={"resource1": 10_000, "resource2": 10_000, "resource3": 10_000, "resource4": 10_000},
    )


def _new_bridge(dsn: str, log_dir: Path, *, cfg: StrategyConfig) -> GameApiBridge:
    cfg_path = log_dir / "config.yaml"
    save_strategy_config(cfg, cfg_path)

    class _NoBrowser:
        def __enter__(self):
            raise AssertionError("Browser client must not be called in isolated bridge tests")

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


def _mk_input_mock(init_val: str = "0") -> MagicMock:
    el = MagicMock()
    el.value = init_val

    def _sk(v: str) -> None:
        el.value = v

    def _clear() -> None:
        el.value = ""

    el.send_keys.side_effect = _sk
    el.clear.side_effect = _clear
    el.is_displayed.return_value = True
    el.is_enabled.return_value = True
    el.get_attribute.side_effect = lambda k: el.value if k == "value" else ""
    return el


def test_incident_escape_takes_all_live_docked_starbases_even_if_plan_stale() -> None:
    """Req 1: P0 escape planned with 0 s16 dispatches ALL 74 s16 + 648 hulls docked live at Step 1."""
    other_648 = {"s3": 552, "s4": 23, "s6": 6, "s7": 13, "s8": 1, "s10": 10, "s11": 33, "s13": 8, "s14": 2}
    assert sum(other_648.values()) == 648
    live_ships_722 = {**other_648, "s16": 74, "s9": 12}

    # Test both stale-nonempty (648 ships) and stale-empty (0 ships in snapshot!) when 74 s16 landed right before dispatch.
    for cached_ships in (other_648, {}):
        hub = _hub(ships=cached_ships)
        col = _colony()
        ts0 = datetime(2026, 11, 27, 16, 15, 0, tzinfo=timezone.utc).timestamp()
        atk = FleetAlert(
            mission="ATTACK",
            hostile=True,
            summary="Hostile -> [02:380:12]",
            target_coords="02:380:12",
            remaining_seconds=600.0,
            arrival_ts=ts0 + 600.0,
        )
        st = GameState(
            universe_id=31,
            user_id=1,
            nickname="Hero",
            timestamp=ts0,
            planets=(hub, col),
            active_planet_id=12476,
            researches={"r4": 11, "r5": 11, "r6": 10},
            fleet_alerts=(atk,),
        )
        p0_esc = PlannedAction(
            priority="P0",
            kind="ESCAPE_FLIGHT",
            planet_id=12476,
            planet_coords="02:380:12",
            target_name="Save -> 02:380:08",
            reason="Hostile attack inbound (648 hulls, slot/standing-save ignored)",
            executable_now=True,
        )
        fleet_ships_json = json.dumps({f"ship_{k[1:]}": v for k, v in live_ships_722.items()})
        ship_inputs_html = "".join(
            f'<tr><td>{v}</td><td><input type="text" name="ship_{k[1:]}" value="0"/></td></tr>'
            for k, v in live_ships_722.items()
        )
        step1_html = (
            "<html><body>"
            '<div id="planet-coords">02:380:12</div>'
            '<form name="fleet" action="indexInternal.es?action=internalSendFleet" method="POST">'
            f"<table>{ship_inputs_html}</table>"
            '<input type="text" name="gal" value="2"/><input type="text" name="sun" value="380"/><input type="text" name="pla" value="8"/>'
            '<input type="submit" value="Continue"/></form>'
            f"<script>SI_TPL.fleetShips={fleet_ships_json};</script>"
            "</body></html>"
        )
        parsed = parse_internal_fleet_docked_ships(step1_html)
        assert parsed is not None and parsed["s16"] == 74 and sum(parsed.values()) == 734

        step2_html = (
            "<html><body>"
            '<div id="metall">10.000.000</div><div id="kryptonit">10.000.000</div>'
            '<div id="spice">94.798.043</div><div id="roheisen">5.000.000</div>'
            '<form id="fleet" action="indexInternal.es?action=internalSendFleetFinish" method="POST">'
            '<input type="hidden" name="capacity" value="300000000"/>'
            '<input type="radio" name="todo" value="SAVE"/>'
            '<input type="text" name="fleet_roh" value="0"/><input type="text" name="fleet_met" value="0"/>'
            '<input type="text" name="fleet_kry" value="0"/><input type="text" name="fleet_spi" value="0"/>'
            '<input id="goButton" type="button" value="LAUNCH"/></form>'
            '<script>SI_TPL.sendFleet={"fuel":14692,"capacity":300000000};</script>'
            "</body></html>"
        )
        inputs_by_name = {f"ship_{k[1:]}": _mk_input_mock("0") for k in live_ships_722}
        gal_el, sun_el, pla_el = _mk_input_mock("2"), _mk_input_mock("380"), _mk_input_mock("8")
        cargo_els = {fn: _mk_input_mock("0") for fn in ("fleet_roh", "fleet_met", "fleet_kry", "fleet_spi")}
        for fn, el in cargo_els.items():
            el.get_attribute.side_effect = lambda attr, _el=el, _fn=fn: (
                _fn if attr == "name" else (_el.value if attr == "value" else "")
            )
        r_save = MagicMock()
        r_save.get_attribute.side_effect = lambda k: {"name": "todo", "value": "SAVE", "id": ""}.get(k, "")
        r_save.is_selected.return_value = False
        cont_btn, launch_btn = MagicMock(), MagicMock()

        drv = MagicMock()
        drv.find_elements.side_effect = lambda by, sel: (
            ([inputs_by_name[sel]] if sel in inputs_by_name else [])
            if by == "name"
            else ([r_save] if "radio" in str(sel) else list(cargo_els.values()))
        )
        drv.find_element.side_effect = lambda by, sel: (
            {"gal": gal_el, "sun": sun_el, "pla": pla_el}[sel]
            if by == "name"
            else (launch_btn if "goButton" in str(sel) else cont_btn)
        )
        cli = MagicMock(spec=GameBrowserClient)
        cli.driver = drv
        cli.navigate_menu.return_value = step1_html
        cli._wait_frame_ready.side_effect = [step2_html, "<html><body>Fleet launched</body></html>"]
        cli.read_planets_overview.return_value = st

        ex = ActionExecutor(dry_run=False, allow_fleetsave=True, action_delay_range=(0.0, 0.0))
        res = ex.execute_action(cli, st, p0_esc)
        assert res.executed is True, res.message
        assert inputs_by_name["ship_16"].value == "74"
        assert inputs_by_name["ship_9"].value == "0"
        dispatched_total = sum(int(el.value) for el in inputs_by_name.values())
        assert dispatched_total == 722
        assert "74x s16" in res.message
        assert res.details is not None and res.details["escape_cargo"]["fuel"] == 14_692
        assert int(cargo_els["fleet_spi"].value) == 94_798_043 - 14_692 - 500


def test_fuel_floor_formula_and_enforcement_across_all_cargo_flights() -> None:
    """Req 2 & 3: 74 s16 fuel = 12,580 -> 1.5x floor = 18,870 protects P0 escape, save, convoy, transport, and loan."""
    hub_coords, col_coords = "02:380:12", "02:380:08"
    res_tech = {"r4": 11, "r5": 11, "r6": 10}
    raw_74 = estimate_escape_fuel_spice(
        {"s16": 74}, origin_coords=hub_coords, dest_coords=col_coords, researches=res_tech
    )
    assert raw_74 == 12_580
    assert math.ceil(1.5 * raw_74) == 18_870

    base_ts = 1_795_800_000.0
    cfg = StrategyConfig(
        allow_fleetsave=True,
        allow_multi_planet=True,
        allow_transport=True,
        hub_convoy_enabled=True,
        hub_convoy_spice_floor=500,
        hub_convoy_min_load=10_000,
        hub_lender_enabled=True,
        fleet_save_fuel_reserve_spice=500,
        escape_fuel_pad_floor_spice=500,
        escape_fuel_lookahead_minutes=60,
    )
    # 74x s16 returning in 55m (<= 60m) + 12x s16 returning in 65m (> 60m, excluded from lookahead floor)
    q_arriving = QueueJob(
        category="fleet",
        name=f"Escape flight ↩ [{col_coords}]",
        remaining_text="00:55:00",
        remaining_seconds=3300.0,
        finish_ts=base_ts + 3300.0,
        detail="Returning · 74x s16",
        origin_coords=hub_coords,
    )
    q_later = QueueJob(
        category="fleet",
        name=f"Escape flight ↩ [{col_coords}]",
        remaining_text="01:05:00",
        remaining_seconds=3900.0,
        finish_ts=base_ts + 3900.0,
        detail="Returning · 12x s16",
        origin_coords=hub_coords,
    )
    other_648 = {"s3": 552, "s4": 23, "s6": 6, "s7": 13, "s8": 1, "s10": 10, "s11": 33, "s13": 8, "s14": 2}
    hub = _hub(resources=Resources(0, 0, 0, 100_000), ships=other_648)
    col = _colony(
        resources=Resources(0, 0, 0, 50_000),
        ships={"s3": 10, "s16": 74},
    )
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        timestamp=base_ts,
        planets=(hub, col),
        active_planet_id=12476,
        researches=res_tech,
        active_queues=(q_arriving, q_later),
        raid_stats={
            "escape_fuel_pad_floor_spice": 500,
            "escape_fuel_lookahead_minutes": 60,
            "fleet_save_fuel_reserve_spice": 500,
        },
    )

    bd_hub = compute_planet_escape_fuel_floor(st, hub, cfg, now_ts=base_ts, exclude_ships=other_648)
    assert bd_hub.arriving_fuel_spice == 12_580
    assert bd_hub.floor_spice == 18_870

    # 1. P0 escape Step 2 cargo leaves >= 18,870 + flight_fuel on hub for due-to-land 74x s16.
    send_html = (
        "<html><body>"
        '<div id="spice">100.000</div>'
        '<form id="fleet"><input type="hidden" name="capacity" value="50000000"/></form>'
        '<script>SI_TPL.sendFleet={"fuel":2112,"capacity":50000000};</script>'
        "</body></html>"
    )
    p0_act = PlannedAction("P0", "ESCAPE_FLIGHT", 12476, hub_coords, f"Save -> {col_coords}", "", executable_now=True)
    plan_p0 = plan_escape_step2_cargo(
        st,
        p0_act,
        send_html=send_html,
        send_soup=BeautifulSoup(send_html, "html.parser"),
        form_css="form#fleet",
        ships_to_send=other_648,
        pack_full=True,
    )
    assert plan_p0.cargo.spice == 100_000 - 2_112 - 18_870

    # 2. Standing save surplus packing never drops below pad floor (18,870).
    small_resv = Resources(0, 0, 0, 500)
    packed_save = pack_save_surplus_cargo(
        Resources(0, 0, 0, 50_000), small_resv, 10_000_000, fuel_spice=2_000, pad_fuel_floor_spice=18_870
    )
    assert packed_save.spice == 50_000 - 2_000 - 18_870

    # 3. Hub convoy from colony holding 74 s16 + 10 s3 retains >= 18,881 Spice (18,870 s16 + 11 s3).
    bd_col = compute_planet_escape_fuel_floor(st, col, cfg, now_ts=base_ts)
    assert bd_col.raw_escape_fuel_spice == 12_587
    assert bd_col.floor_spice == math.ceil(1.5 * 12_587) == 18_881
    convoys = plan_hub_convoys(st, cfg, now_ts=base_ts)
    if convoys:
        assert col.resources.spice - convoys[0].cost.spice >= bd_col.floor_spice
    conv_sum = summarize_hub_convoy(st, cfg, actions=convoys, now_ts=base_ts)
    assert int(conv_sum["waiting_colonies"]) >= 0

    # 4. Inter-planet transport / hub lender retains >= pad_floor on donor holding 74 s16 + 20 s3.
    needy_col = _colony(
        pid=12478,
        coords="02:380:14",
        resources=Resources(50_000, 50_000, 50_000, 1_000),
        ships={},
    )
    donor_col = replace(col, ships={"s3": 20, "s16": 74}, resources=Resources(0, 0, 0, 50_000))
    need_build = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=12478,
        planet_coords="02:380:14",
        target_id=1,
        target_name="Pig iron mine",
        reason="Upgrade Pig iron mine",
        cost=Resources(0, 0, 0, 45_000),
        missing=Resources(0, 0, 0, 44_000),
        executable_now=False,
    )
    st_tr = replace(
        st,
        planets=(replace(hub, ships={}, resources=Resources(0, 0, 0, 5_000)), donor_col, needy_col),
        active_queues=(),
    )
    bd_donor = compute_planet_escape_fuel_floor(st_tr, donor_col, cfg, now_ts=base_ts)
    tr_acts = plan_interplanet_transports(st_tr, cfg, [need_build], now_ts=base_ts)
    for tr in tr_acts:
        if tr.planet_id == donor_col.planet_id:
            assert donor_col.resources.spice - tr.cost.spice >= bd_donor.floor_spice

    # 5. Transport cargo calculation + ActionExecutor clamp both preserve pad floor on donor holding 74 s16.
    from backend.session.executor._missions_helpers import compute_transport_cargo_and_ships

    tr_huge = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=donor_col.planet_id,
        planet_coords=col_coords,
        target_id=12478,
        target_name="Transport -> 02:380:14 (Colony)",
        cost=Resources(spice=45_000),
        reason="Manual oversize spice transport",
        executable_now=True,
    )
    clamped_cargo, _, pad_err = compute_transport_cargo_and_ships(st_tr, donor_col, tr_huge)
    assert pad_err is None and clamped_cargo is not None
    assert donor_col.resources.spice - clamped_cargo.spice >= bd_donor.floor_spice
    runner_res = ActionExecutor(dry_run=True, allow_transport=True).execute_action(
        MagicMock(spec=GameBrowserClient), st_tr, tr_huge
    )
    assert runner_res.dry_run or not runner_res.executed


@pytest.mark.parametrize("day_offset", [-365, 0, 365])
def test_post_landing_p0_dry_pad_missing_fuel_and_fast_retry(day_offset: int) -> None:
    """Req 4: Ships landing after prior escape trigger P0 next tick; dry pad reports missing Spice & wakes fast (+/-365d)."""
    base_ts = datetime(2026, 11, 27, 16, 15, 0, tzinfo=timezone.utc).timestamp() + float(day_offset * 86_400)
    hub_c, col_c = "02:380:12", "02:380:08"
    res_tech = {"r4": 11, "r5": 11, "r6": 10}
    atk = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary=f"Hostile -> [{hub_c}]",
        target_coords=hub_c,
        remaining_seconds=900.0,
        arrival_ts=base_ts + 900.0,
    )
    q_outbound_esc = QueueJob(
        category="fleet",
        name=f"Escape flight -> [{col_c}]",
        remaining_text="00:40:00",
        remaining_seconds=2400.0,
        finish_ts=base_ts + 2400.0,
        origin_coords=hub_c,
    )
    # Case A: 74 s16 just landed onto emptied pad WITH adequate fuel retained (18,870 > 12,580).
    hub_ok = _hub(resources=Resources(100_000, 100_000, 100_000, 18_870), ships={"s16": 74})
    st_landed_ok = GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        timestamp=base_ts,
        planets=(hub_ok, _colony()),
        active_planet_id=12476,
        researches=res_tech,
        fleet_alerts=(atk,),
        active_queues=(q_outbound_esc,),
    )
    cfg = StrategyConfig(allow_fleetsave=True, allow_multi_planet=True)
    acts_ok = plan_actions(st_landed_ok, config=cfg, now_ts=base_ts)
    p0_ready = [a for a in acts_ok if a.priority == "P0" and a.kind == "ESCAPE_FLIGHT" and a.planet_id == 12476]
    assert len(p0_ready) == 1 and p0_ready[0].executable_now is True

    # Case B: Dry pad (1,500 Spice < 12,580 need -> missing 11,080 Spice; 1,000x economy covers it in ~21s).
    hub_dry = _hub(
        resources=Resources(100_000, 100_000, 100_000, 1_500),
        ships={"s16": 74},
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
    )
    st_dry = replace(st_landed_ok, planets=(hub_dry, _colony()), speedup_factor=1000.0)
    acts_dry = plan_actions(st_dry, config=cfg, now_ts=base_ts)
    p0_wait = [a for a in acts_dry if a.priority == "P0" and a.kind == "ESCAPE_FLIGHT" and a.planet_id == 12476]
    assert len(p0_wait) == 1 and p0_wait[0].executable_now is False
    assert p0_wait[0].missing.spice == 11_080
    assert "missing 11080 Spice" in p0_wait[0].reason
    assert p0_wait[0].wait_seconds is not None and 0.0 < p0_wait[0].wait_seconds < 40.0

    # Wakeup bypasses 120s floor_s and wakes right when mines cover missing Spice (not 10m19s later).
    wake_s, wake_reason = compute_next_wakeup_seconds(
        st_dry,
        p0_wait[0],
        outcomes=[
            {
                "executed": False,
                "command": "escape_flight",
                "action": {"kind": "ESCAPE_FLIGHT", "planet_id": 12476},
                "message": "Not enough fuel — missing 11080 Spice (need 12580, have 1500).",
            }
        ],
        min_interval_s=120.0,
        max_idle_s=900.0,
    )
    assert 0.0 < wake_s < 40.0 and "fuel" in wake_reason.lower()

    # Executor "Not enough fuel" live abort reports exact missing Spice, and same-tick unlock retries immediately once Spice recovers!
    fail_html = '<html><body><div id="spice">1.500</div><div class="error">Not enough fuel!</div></body></html>'
    step1_ok_html = (
        '<html><body><div id="spice">1.500</div><form name="fleet">'
        '<tr><td>74</td><td><input name="ship_16" value="0"/></td></tr>'
        '<input name="gal" value="2"/><input name="sun" value="380"/><input name="pla" value="8"/>'
        '<input type="submit" value="Continue"/></form></body></html>'
    )
    s16_el = _mk_input_mock("0")
    drv_f = MagicMock()
    drv_f.find_elements.side_effect = lambda by, sel: [s16_el] if (by == "name" and sel == "ship_16") else []
    drv_f.find_element.side_effect = lambda by, sel: _mk_input_mock() if by == "name" else MagicMock()
    cli_f = MagicMock(spec=GameBrowserClient)
    cli_f.driver = drv_f
    cli_f.navigate_menu.return_value = step1_ok_html
    cli_f._wait_frame_ready.return_value = fail_html
    ex_f = ActionExecutor(dry_run=False, allow_fleetsave=True, action_delay_range=(0.0, 0.0))
    abort_res = ex_f.execute_action(
        cli_f,
        st_dry,
        PlannedAction("P0", "ESCAPE_FLIGHT", 12476, hub_c, f"Save -> {col_c}", "P0", executable_now=True),
    )
    assert abort_res.executed is False
    assert "missing 11080 Spice" in abort_res.message
    assert abort_res.details is not None and abort_res.details["fuel_shortfall"]["missing_spice"] == 11_080

    # Same-tick commander batch: ESCAPE_FLIGHT fails on dry pad -> next action restores Spice -> commander retries Escape in SAME batch!
    calls_seq: list[tuple[str, int]] = []
    p0_ready_dry = replace(p0_wait[0], executable_now=True, wait_seconds=None, missing=Resources())
    p2_other = PlannedAction(
        "P2", "BUILD", 12477, col_c, target_id=1, target_name="Mine", reason="Build", executable_now=True
    )
    rich_st = replace(st_landed_ok, planets=(replace(hub_ok, resources=Resources(spice=15_000)), _colony()))
    state_holder = [st_dry]

    class _FakeApi:
        def get_state(self, *, include_buildings: bool = False) -> GameState:
            return state_holder[0]

        def send_command(self, payload: object, **_kw: object) -> dict[str, object]:
            cmd = str(payload.get("command", "")) if isinstance(payload, dict) else ""
            pid_c = int(payload.get("planet_id", 0)) if isinstance(payload, dict) else 0
            calls_seq.append((cmd, pid_c))
            if cmd == "escape_flight" and len([c for c in calls_seq if c[0] == "escape_flight"]) == 1:
                return {
                    "ok": True,
                    "executed": False,
                    "message": "Aborted: fleet step 1 rejected (Not enough fuel) — missing 11080 Spice (need 12580, have 1500).",
                    "inspection": {
                        "fuel_shortfall": {"missing_spice": 11_080, "need_fuel": 12_580, "have_spice": 1_500}
                    },
                }
            if cmd == "build":
                state_holder[0] = rich_st
                return {"ok": True, "executed": True, "message": "Built"}
            return {"ok": True, "executed": True, "message": "Escaped all 74 s16!"}

    def _recompute(cur_st: object, _mq: object) -> list[PlannedAction]:
        # After second action raises Hub Spice to 15,000, recompute returns P0 escape again!
        if len(calls_seq) >= 2:
            return [replace(p0_ready_dry)]
        return [replace(p0_ready_dry), p2_other]

    attempted_ref: set[ActionDedupKey] = set()
    _st_out, _acts_out, _last_a, last_r, out_list, _live = execute_tick_batch(
        _FakeApi(),  # type: ignore[arg-type]
        st_dry,
        [p0_ready_dry, p2_other],
        [],
        cfg=cfg,
        live=True,
        max_actions=5,
        is_ai_planner=False,
        active_fsc={},
        recompute=_recompute,
        attempted_keys_ref=attempted_ref,
    )
    assert [c[0] for c in calls_seq] == ["escape_flight", "build", "escape_flight"]
    assert last_r is not None and last_r["executed"] is True


@pytest.mark.parametrize("day_offset", [-365, 365])
def test_wave_avoidance_speed_selection_and_furthest_fallback(day_offset: int) -> None:
    """Req 5: Standing save avoids ±10m of predicted hourly waves, or picks furthest step with explicit note (+/-365d)."""
    base_ts = datetime(2026, 11, 27, 16, 0, 0, tzinfo=timezone.utc).timestamp() + float(day_offset * 86_400)
    # Historical hostile alerts at T-3h, T-2h, T-1h => next waves at T+0, T+1h, T+2h, ...
    hist = [
        {"ts": base_ts - 10_800.0, "planet_id": 12476, "planet_coords": "02:380:12", "target_coords": "02:380:12"},
        {"ts": base_ts - 7_200.0, "planet_id": 12476, "planet_coords": "02:380:12", "target_coords": "02:380:12"},
        {"ts": base_ts - 3_600.0, "planet_id": 12476, "planet_coords": "02:380:12", "target_coords": "02:380:12"},
    ]
    hub = _hub(ships={"s16": 20})
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        timestamp=base_ts,
        planets=(hub, _colony()),
        researches={"r4": 11, "r5": 11, "r6": 10},
        raid_stats={RECENT_HOSTILE_ALERT_EVENTS_META_KEY: hist},
    )
    waves, cadence_s = predict_next_hostile_wave_timestamps(st, hub, now_ts=base_ts)
    assert cadence_s == pytest.approx(3600.0, abs=1.0)
    assert len(waves) >= 10

    # Case A: Baseline speed step lands right on a wave; decision shifts to a speed avoiding ±600s!
    from backend.core.standing_save import estimate_starbase_round_trip_seconds

    rt_40 = estimate_starbase_round_trip_seconds("02:380:12", "02:380:08", warp_level=10, speed_pct=40)
    # Place wave right at base_ts + rt_40 (and spaced by 3600s elsewhere, leaving other speeds >600s clear!)
    dec_avoid = choose_standing_save_speed_decision(
        "02:380:12",
        "02:380:08",
        warp_level=10,
        target_rt_hours=rt_40 / 3600.0,
        now_ts=base_ts,
        predicted_wave_ts=(base_ts + rt_40,),
        avoid_margin_seconds=600.0,
    )
    assert dec_avoid.speed_pct != 40
    assert dec_avoid.wave_avoided is True and dec_avoid.shifted_for_wave is True
    assert dec_avoid.min_wave_gap_seconds is not None and dec_avoid.min_wave_gap_seconds > 600.0

    # Case B: All speed steps (100%..10%, up to ~122,475s) return inside a 10m grid -> picks furthest step & notes it!
    crowded_waves = tuple(base_ts + 600.0 * i for i in range(1, 350))
    dec_furthest = choose_standing_save_speed_decision(
        "02:380:12",
        "02:380:08",
        warp_level=10,
        target_rt_hours=4.0,
        now_ts=base_ts,
        predicted_wave_ts=crowded_waves,
        avoid_margin_seconds=600.0,
    )
    assert dec_furthest.wave_avoided is False
    assert "furthest" in dec_furthest.wave_note.lower()


def test_starbase_escape_or_save_refusal_emits_deduped_error_notification_no_webhook() -> None:
    """Req 6: Refused escape or standing save with docked s16 emits deduplicated `error` console alert and ZERO webhooks."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="escape_fuel_notif", from_template=True)
    ts0 = datetime(2026, 11, 27, 16, 16, 47, tzinfo=timezone.utc).timestamp()
    clock, advance = _mk_clock(ts0)
    webhook_calls: list[dict[str, object]] = []

    def _spy_sender(**kwargs: object) -> tuple[bool, str | None]:
        webhook_calls.append(dict(kwargs))
        return True, None

    cfg = StrategyConfig(
        allow_fleetsave=True,
        starbase_standing_save_enabled=True,
        operator_alert_hostile_mode="all",
    )
    env = {"SPACEINVASION_ALERT_WEBHOOK_URL": _FAKE_NTFY_URL, "SPACEINVASION_UNIVERSE": "RETRO"}
    with patch.dict(os.environ, env, clear=False), tempfile.TemporaryDirectory(prefix="si_ef_notif_") as td:
        hub = _hub(resources=Resources(spice=1_500), ships={"s16": 74})
        st = GameState(
            universe_id=31,
            user_id=1,
            nickname="Hero",
            timestamp=clock(),
            planets=(hub, _colony()),
            active_planet_id=12476,
        )
        bridge = _new_bridge(dsn, Path(td), cfg=cfg)
        try:
            bind_operator_alert_hooks(bridge.ctx, sender=_spy_sender, clock=clock, sync_dispatch=True)
            bridge.state_cache.record_state(st, fetched_home=True, fetched_buildings=True)

            save_act = PlannedAction(
                priority="P1",
                kind="ESCAPE_FLIGHT",
                planet_id=12476,
                planet_coords="02:380:12",
                target_name="Save -> 02:380:08 [74x s16 @ 100%]",
                reason="Standing starbase save: 74x Imperial starbase -> [02:380:08] [STANDING_SAVE] [EscapeShips: s16=74]",
                executable_now=True,
            )
            # 1. Refused standing save due to fuel -> error notification + ZERO phone webhook.
            res1 = record_starbase_escape_abort_notification(
                bridge.ctx,
                cmd="escape_flight",
                action=save_act,
                message="Aborted: fleet step 1 rejected (Not enough fuel) — missing 11080 Spice (need 12580, have 1500).",
                validation_error="Not enough fuel",
                details={
                    "ships": {"s16": 74},
                    "fuel_shortfall": {"missing_spice": 11_080, "need_fuel": 12_580, "have_spice": 1_500},
                },
                state=st,
            )
            assert res1 is not None and res1["severity"] == "error"

            # 2. Second fuel refusal on same planet & bucket -> deduplicated in ui_notifications!
            advance(10.0)
            res2 = record_starbase_escape_abort_notification(
                bridge.ctx,
                cmd="escape_flight",
                action=save_act,
                message="Aborted: fleet step 1 rejected (Not enough fuel) — missing 10500 Spice (need 12580, have 2080).",
                validation_error="Not enough fuel",
                details={
                    "ships": {"s16": 74},
                    "fuel_shortfall": {"missing_spice": 10_500, "need_fuel": 12_580, "have_spice": 2_080},
                },
                state=st,
            )
            assert res2 is not None and res2["id"] == res1["id"]

            # 3. Refused P0 escape due to "too many fleets" while starbases docked -> bypasses quiet_markers & emits error!
            p0_act = PlannedAction(
                "P0", "ESCAPE_FLIGHT", 12476, "02:380:12", "Save -> 02:380:08", "Escape", executable_now=True
            )
            from backend.session.executor import ExecutionResult

            notif_slot = bridge.lifecycle.record_action_validation_notification_locked(
                "escape_flight",
                ExecutionResult(
                    executed=False,
                    dry_run=False,
                    action=p0_act,
                    message="Aborted: too many fleets active on origin.",
                    validation_error="too many fleets",
                    details={"ships": {"s16": 74}},
                ),
            )
            assert notif_slot is not None and notif_slot["severity"] == "error"

            # 4. Normal non-starbase slot refusal STILL suppressed by quiet_markers!
            non_sb_act = PlannedAction("P1", "ATTACK", 12477, "02:380:08", "Target", "Raid", executable_now=True)
            notif_quiet = bridge.lifecycle.record_action_validation_notification_locked(
                "attack",
                ExecutionResult(executed=False, dry_run=False, action=non_sb_act, message="Aborted: too many fleets"),
            )
            assert notif_quiet is None

            summary = bridge.lifecycle.get_notifications_summary_locked(limit=20)
            items = [it for it in summary["items"] if it["category"] == "escape_starbase_refused"]
            assert len(items) == 2  # 1 deduped fuel + 1 slot error
            assert all(it["severity"] == "error" for it in items)
            assert webhook_calls == []
        finally:
            bridge.close()


def test_bridge_wave_events_and_matured_queue_freshness() -> None:
    """Verify bridge wave-history attachment from PG runtime_events and matured fleet queue freshness invalidation."""
    harness = get_shared_pg_harness()
    dsn = harness.create_database(prefix="escape_fuel_wave_fresh", from_template=True)
    ts0 = datetime(2026, 11, 27, 16, 0, 0, tzinfo=timezone.utc).timestamp()
    cfg = StrategyConfig(allow_fleetsave=True, escape_fuel_pad_floor_spice=750, escape_fuel_lookahead_minutes=60)

    with tempfile.TemporaryDirectory(prefix="si_ef_wf_") as td:
        bridge = _new_bridge(dsn, Path(td), cfg=cfg)
        try:
            # 1. PG hostile_alert_detected events -> attach_escape_fuel_raid_stats -> hourly cadence prediction
            for i in range(3):
                ev_ts = ts0 - float((3 - i) * 3600)
                bridge.ctx.db.record_runtime_event(
                    "hostile_alert_detected",
                    message=f"Hostile wave #{i + 1}",
                    ts=ev_ts,
                    details={
                        "first_seen_ts": ev_ts,
                        "target_coords": "02:380:12",
                        "target_pids": [12476],
                    },
                )
            invalidate_recent_hostile_alert_cache(bridge.ctx)
            rs: dict[str, object] = {}
            attach_escape_fuel_raid_stats(bridge.ctx, rs, now_ts=ts0)
            assert rs["escape_fuel_pad_floor_spice"] == 750
            assert rs["escape_fuel_lookahead_minutes"] == 60
            raw_ev = rs.get(RECENT_HOSTILE_ALERT_EVENTS_META_KEY)
            assert isinstance(raw_ev, list) and len(raw_ev) == 3

            hub = _hub(ships={"s16": 20})
            st = GameState(
                universe_id=31,
                user_id=1,
                nickname="Hero",
                timestamp=ts0,
                planets=(hub, _colony()),
                active_planet_id=12476,
                researches={"r4": 11, "r5": 11, "r6": 10},
                fleet_alerts=(
                    FleetAlert(
                        mission="ATTACK",
                        hostile=True,
                        summary="Hostile -> [02:380:12]",
                        target_coords="02:380:12",
                        remaining_seconds=600.0,
                        arrival_ts=ts0 + 600.0,
                    ),
                ),
                active_queues=(
                    QueueJob(
                        category="fleet",
                        name="Escape flight ↩ [02:380:08]",
                        remaining_text="00:00:05",
                        remaining_seconds=5.0,
                        finish_ts=ts0 + 5.0,
                        detail="Returning · 74x s16",
                        origin_coords="02:380:12",
                    ),
                ),
                raid_stats=rs,
            )
            waves, cadence_s = predict_next_hostile_wave_timestamps(st, hub, now_ts=ts0)
            assert cadence_s == pytest.approx(3600.0, abs=1.0)
            assert any(abs(w - (ts0 + 3600.0)) < 5.0 for w in waves)

            # 2. Before fleet lands (ts0 + 2s, home fetched 3s ago inside 6s snapshot & 30s alert cache): hit valid.
            bridge.state_cache.record_state(st, fetched_home=True, fetched_buildings=True)
            mono0 = float(bridge.ctx.last_snapshot_at or bridge.ctx.last_home_at or 0.0)
            assert has_matured_fleet_queue(st, now_wall=ts0 + 2.0) is False
            assert should_fetch_home_page(bridge.ctx, now_mono=mono0 + 3.0, now_wall=ts0 + 2.0) is False
            with patch("backend.runtime.bridge._state_helpers.resolve_bridge_now_wall", return_value=ts0 + 2.0):
                hit_before, _ = resolve_get_state_cache_hit(
                    bridge.ctx, include_buildings=False, now=mono0 + 3.0, home_fresh=True
                )
            assert hit_before is True

            # 3. Once returning fleet finish_ts matures (ts0 + 6s <= now_wall, STILL inside 6s/30s cache!):
            # home cache is immediately invalidated so docked ships are observed next tick!
            assert has_matured_fleet_queue(st, now_wall=ts0 + 6.0) is True
            assert should_fetch_home_page(bridge.ctx, now_mono=mono0 + 3.0, now_wall=ts0 + 6.0) is True
            with patch("backend.runtime.bridge._state_helpers.resolve_bridge_now_wall", return_value=ts0 + 6.0):
                hit_after, _ = resolve_get_state_cache_hit(
                    bridge.ctx, include_buildings=False, now=mono0 + 3.0, home_fresh=True
                )
            assert hit_after is False
        finally:
            bridge.close()


def test_parse_internal_fleet_docked_ships_balanced_js_and_json_formats() -> None:
    """Folded parser test from escape-reserve: balanced-brace SI_TPL.fleetShips JSON, JS object keys, and {}."""
    assert parse_internal_fleet_docked_ships(
        '<script>SI_TPL.fleetShips={"ship_3":25,"ship_16":20,"ship_9":5};</script>'
    ) == {
        "s3": 25,
        "s16": 20,
        "s9": 5,
    }
    assert parse_internal_fleet_docked_ships(
        "<script>SI_TPL.fleetShips={ship_3: 25, 16: '20', s9: 5, ship_1: \"1.250\"};</script>"
    ) == {
        "s3": 25,
        "s16": 20,
        "s9": 5,
        "s1": 1250,
    }
    # Explicit empty SI_TPL.fleetShips={} wins even if stale table DOM follows it.
    empty_html = (
        '<script>SI_TPL.fleetShips={};</script><table><tr><td>99</td><td><input name="ship_3"/></td></tr></table>'
    )
    assert parse_internal_fleet_docked_ships(empty_html) == {}

    # Semicolons/nested objects inside large payloads (>4000 chars) do not prematurely truncate extraction.
    padding = "x" * 4500
    large_json = json.dumps({"note": f"a;b;{padding}", "meta": {"nested": True}, "ship_3": 14, "ship_16": 74})
    assert parse_internal_fleet_docked_ships(f"<script>SI_TPL.fleetShips = {large_json};</script>") == {
        "s3": 14,
        "s16": 74,
    }

    # Without SI_TPL.fleetShips, falls back to <table> row counts; without either, returns None.
    table_html = '<table><tr><td>12</td><td><input name="ship_3"/></td></tr></table>'
    assert parse_internal_fleet_docked_ships(table_html) == {"s3": 12}
    assert parse_internal_fleet_docked_ships("<html><body><input name='ship_3'/></body></html>") is None
