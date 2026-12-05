"""Unit & bridge tests for Raid Colony (`[RK]`) Phase 1 (Gaps 2-4) and Fleeter specialization math."""

from __future__ import annotations

import json
import math
from pathlib import Path
from unittest.mock import MagicMock

from backend.combat.flight import estimate_fleet_flight_seconds, ship_effective_speed
from backend.combat.fuel import (
    RAID_COLONY_ESCAPE_FUEL_PAD_FLOOR_SPICE,
    compute_planet_escape_fuel_floor,
    estimate_escape_fuel_spice,
)
from backend.combat.raid_fleet import select_raid_fleet
from backend.combat.scanner import collect_sweep_coords, collect_sweep_galaxies, select_strategic_spacia_sectors
from backend.combat.simulator import score_raid_target
from backend.combat.specs import fleeter_engine_level_bonus, fleeter_fuel_multiplier, fleeter_inactive_speed_multiplier
from backend.combat.target_discovery import rank_and_filter_raid_targets
from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import EnergyBalance, FleetAlert, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.parsing.models import GalaxySlot, SpyReport
from backend.planner.heuristics import plan_actions, plan_hub_convoys
from backend.runtime.bridge import GameApiBridge
from backend.session.client import GameBrowserClient
from backend.session.executor import ActionExecutor


def _planet(
    pid: int,
    name: str,
    coords: str,
    *,
    planet_type: str = "normal",
    resources: Resources | None = None,
    buildings: dict[str, int] | None = None,
    ships: dict[str, int] | None = None,
    fields_used: int = 40,
    fields_max: int = 320,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type=planet_type,
        temperature=20,
        fields_used=fields_used,
        fields_max=fields_max,
        resources=resources or Resources(50_000, 50_000, 50_000, 50_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(1000, 300),
        buildings=buildings if buildings is not None else {"b8": 10, "b9": 10, "b10": 6},
        ships=ships if ships is not None else {},
    )


def _render_galaxy_html(galaxy: int, system: int) -> str:
    planets = {str(p): {"pla": p, "uid": 0, "name": "", "uname": "", "temperature": 20} for p in range(1, 17)}
    payload = json.dumps({"position": {"galaxy": galaxy, "system": system}, "planets": planets})
    return f'<html><body><textarea id="json-element">{payload}</textarea></body></html>'


def test_fleeter_t3_speed_inactive_and_fuel_math() -> None:
    researches = {"r4": 15, "r5": 17, "r6": 12}
    specs_t0, specs_t3 = {"fleeter": 0}, {"fleeter": 3}

    assert fleeter_engine_level_bonus(specs_t3) == 3.0
    assert fleeter_engine_level_bonus(specs_t3, is_recycler=True) == 1.5
    assert fleeter_inactive_speed_multiplier(specs_t3) == 1.20
    assert fleeter_fuel_multiplier(specs_t3) == 0.75

    # Transmitter (`s3` base=7000, r5=17): +3 engine -> 21,000; +20% inactive -> 25,200. Recycler gets +1.5.
    assert ship_effective_speed("s3", researches, specs=specs_t0) == 18_900.0
    assert ship_effective_speed("s3", researches, specs=specs_t3) == 21_000.0
    assert ship_effective_speed("s3", researches, specs=specs_t3, is_inactive=True) == 25_200.0
    assert ship_effective_speed("s11", researches, specs=specs_t0) == 5_400.0
    assert ship_effective_speed("s11", researches, specs=specs_t3) == 5_700.0

    rt_t0 = estimate_fleet_flight_seconds("02:100:01", "03:100:01", {"s3": 10}, researches=researches, specs=specs_t0)
    rt_t3 = estimate_fleet_flight_seconds("02:100:01", "03:100:01", {"s3": 10}, researches=researches, specs=specs_t3)
    rt_t3_in = estimate_fleet_flight_seconds(
        "02:100:01", "03:100:01", {"s3": 10}, researches=researches, specs=specs_t3, is_inactive=True
    )
    assert rt_t3_in < rt_t3 < rt_t0

    fuel_t0 = estimate_escape_fuel_spice(
        {"s3": 200}, origin_coords="02:100:01", dest_coords="03:100:01", researches=researches, specs=specs_t0
    )
    fuel_t3 = estimate_escape_fuel_spice(
        {"s3": 200}, origin_coords="02:100:01", dest_coords="03:100:01", researches=researches, specs=specs_t3
    )
    # Discount applies before `math.ceil`: raw=66666.67 -> ceil(66666.67)=66667, ceil(50000.0)=50000.
    assert math.floor(fuel_t0 * 0.75) <= fuel_t3 <= math.ceil(fuel_t0 * 0.75)
    assert fuel_t3 == 50_000


def test_fleeter_t3_speeds_up_raid_scoring_target_discovery_and_plan_actions() -> None:
    researches = {"r4": 15, "r5": 17, "r8": 10}
    specs_t0, specs_t3 = {"fleeter": 0}, {"fleeter": 3}
    loot = Resources(400_000, 400_000, 400_000, 200_000)

    slot_inact = GalaxySlot(coords="02:200:05", position=5, name="Idle", owner="Sleepy", status_color="yellow")
    rep_inact = SpyReport(target_coords="02:200:05", owner="Sleepy", resources=loot)
    slot_sp = GalaxySlot(
        coords="02:200:06", position=6, name="Spacia", owner="Spacia", status_color="yellow", is_spacia=True
    )
    rep_sp = SpyReport(target_coords="02:200:06", owner="Spacia", resources=loot, is_spacia=True)

    rec_t0 = score_raid_target(
        "02:100:01", slot_inact, rep_inact, {"s3": 10}, attacker_researches=researches, specs=specs_t0
    )
    rec_t3 = score_raid_target(
        "02:100:01", slot_inact, rep_inact, {"s3": 10}, attacker_researches=researches, specs=specs_t3
    )
    rec_sp = score_raid_target("02:100:01", slot_sp, rep_sp, {"s3": 10}, attacker_researches=researches, specs=specs_t3)
    assert rec_t0 is not None and rec_t3 is not None and rec_sp is not None
    assert rec_t3.flight_seconds < rec_t0.flight_seconds and rec_t3.resources_per_hour > rec_t0.resources_per_hour
    assert rec_t3.flight_seconds < rec_sp.flight_seconds  # Inactive bonus skips Spacia.

    fleet = select_raid_fleet(
        {"s3": 12, "s10": 5},
        rep_inact,
        "02:100:01",
        "02:200:05",
        researches=researches,
        specs=specs_t3,
        is_inactive=True,
    )
    assert fleet.get("s3", 0) > 0

    rows = [
        {
            "coords": "02:200:05",
            "status_color": "yellow",
            "is_spacia": False,
            "is_inactive": True,
            "spied": True,
            "resources": loot.to_dict(),
        }
    ]
    r_t0 = rank_and_filter_raid_targets(
        rows, origin_coords=["02:100:01"], raid_ships={"s3": 10}, researches=researches, specs=specs_t0
    )
    r_t3 = rank_and_filter_raid_targets(
        rows, origin_coords=["02:100:01"], raid_ships={"s3": 10}, researches=researches, specs=specs_t3
    )
    assert float(r_t3[0]["expected_rt_seconds"]) < float(r_t0[0]["expected_rt_seconds"])
    assert float(r_t3[0]["expected_loot_per_hour"]) > float(r_t0[0]["expected_loot_per_hour"])

    p_home = _planet(101, "Home", "02:100:01", ships={"s3": 20, "s10": 10})
    r_tgts = (
        {
            "coords": "02:105:05",
            "owner": "Sleepy",
            "status_color": "yellow",
            "is_spacia": False,
            "is_inactive": True,
            "spied": True,
            "resources": loot.to_dict(),
            "fleet": {},
            "defense": {},
            "spy_age_seconds": 30.0,
        },
    )
    cfg = StrategyConfig(
        allow_raids=True,
        allow_research=False,
        allow_shipyard=False,
        allow_colonize=False,
        allow_transport=False,
        allow_galaxy_scan=False,
    )
    st_t3 = GameState(
        31,
        7,
        "cmdr",
        1_760_000_000.0,
        (p_home,),
        active_planet_id=101,
        researches=researches,
        specs=specs_t3,
        raid_targets=r_tgts,
    )
    attacks = [
        a for a in plan_actions(st_t3, config=cfg, now_ts=1_760_000_000.0) if a.kind == "ATTACK" and a.executable_now
    ]
    assert attacks and "02:105:05" in attacks[0].target_name


def test_raid_colony_unlocks_galaxy_sweep_and_strategic_sectors(pg_dsn: str, tmp_path: Path) -> None:
    p_home = _planet(101, "Homeworld", "02:100:01")
    p_ast = _planet(102, "Rock", "04:050:01", planet_type="asteroid", fields_max=20)
    p_rk = _planet(103, "Outpost [RK]", "06:200:05", planet_type="raid", buildings={}, fields_used=0, fields_max=200)

    state_no_rk = GameState(31, 7, "cmdr", 1_760_000_000.0, (p_home, p_ast), active_planet_id=101)
    state_with_rk = GameState(31, 7, "cmdr", 1_760_000_000.0, (p_home, p_ast, p_rk), active_planet_id=101)

    assert collect_sweep_galaxies(state_with_rk, include_raid=False) == [2]
    assert collect_sweep_galaxies(state_with_rk, include_raid=True) == [2, 6]
    assert collect_sweep_coords(state_with_rk, include_raid=False) == ["02:100:01"]
    assert collect_sweep_coords(state_with_rk, include_raid=True) == ["02:100:01", "06:200:05"]

    now = 1_760_000_000.0
    intel = {
        "sectors": {
            "06:150": {"galaxy": 6, "system": 150, "last_scanned_ts": now - 7200.0, "spacia_count": 3},
            "07:080": {"galaxy": 7, "system": 80, "last_scanned_ts": now - 7200.0, "spacia_count": 2},
            "13:010": {"galaxy": 13, "system": 10, "last_scanned_ts": now - 7200.0, "spacia_count": 2},
        }
    }
    strat = select_strategic_spacia_sectors(
        home_galaxy=2,
        owned_galaxies=[2, 6],
        sector_intel=intel,
        budget=2,
        min_interval_seconds=3600.0,
        min_spacia=2,
        smooth_walk=False,
        now_ts=now,
    )
    assert [it["sector"] for it in strat["selected_sectors"]] == ["06:150", "07:080"]

    cfg_path = tmp_path / "config.json"
    save_strategy_config(
        StrategyConfig(
            allow_galaxy_scan=True,
            home_galaxy_sweeps_per_day=3,
            strategic_sweep_budget=5,
            strategic_sweep_min_interval_minutes=60,
            strategic_sweep_min_spacia=2,
            targeted_spacia_max_galaxy_delta=13,
        ),
        cfg_path,
    )

    class _FakeSweepClient:
        def __enter__(self) -> _FakeSweepClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def step_galaxy_system(self, *, galaxy: int, system: int, **_kw: object) -> tuple[str, int, int]:
            return _render_galaxy_html(galaxy, system), galaxy, system

    bridge = GameApiBridge(
        debug_port=9222,
        config_path=cfg_path,
        db_path=pg_dsn,
        log_dir=None,
        client_factory=lambda _p: _FakeSweepClient(),
        ensure_session_fn=lambda: None,
    )
    try:
        assert bridge.ctx.db is not None
        for g_s, s_s in ((5, 90), (7, 40)):
            slots = [
                GalaxySlot(
                    coords=f"{g_s:02d}:{s_s:03d}:0{p}",
                    position=p,
                    name="Spacia Planet",
                    owner="Spacia",
                    status_color="yellow",
                    is_spacia=True,
                )
                for p in (1, 2)
            ]
            bridge.ctx.db.record_galaxy_scan(g_s, s_s, slots, ts=now - 7200.0)
            bridge.ctx.db.record_galaxy_slots(slots, ts=now - 7200.0)

        bridge.ctx.last_state = state_no_rk
        assert bridge.handle_command({"command": "scanned_sectors"})["summary"]["queue_galaxies"] == [2]

        bridge.ctx.last_state = state_with_rk
        assert bridge.handle_command({"command": "scanned_sectors"})["summary"]["queue_galaxies"] == [2, 6]
        strat_resp = bridge.handle_command({"command": "scanned_sectors", "queue_mode": "strategic"})
        assert {q["sector"] for q in strat_resp["scan_queue"]} == {"05:090", "07:040"}
    finally:
        bridge.close()


def test_raid_colony_hub_convoy_preserves_escape_spice_floor() -> None:
    researches = {"r4": 15, "r5": 17, "r8": 10, "r15": 2}
    cfg = StrategyConfig(
        allow_transport=True,
        allow_multi_planet=True,
        max_planets=1,
        starbase_program_enabled=True,
        hub_convoy_enabled=True,
        hub_convoy_min_load=100_000,
        hub_convoy_spice_floor=1_000,
    )
    hub = _planet(101, "Hub", "02:100:01", buildings={"b8": 12, "b9": 13, "b10": 8, "b13": 12}, ships={"s3": 20})
    rk_rich = _planet(
        201,
        "Hunter [RK]",
        "06:200:05",
        planet_type="raid",
        buildings={},
        fields_used=0,
        fields_max=200,
        resources=Resources(0, 1_200_000, 800_000, 40_000),
        ships={"s3": 12},
    )
    st_rich = GameState(
        31,
        7,
        "cmdr",
        1_760_000_000.0,
        (hub, rk_rich),
        active_planet_id=101,
        researches=researches,
        specs={"fleeter": 3},
    )
    floor_rich = compute_planet_escape_fuel_floor(st_rich, rk_rich, cfg, now_ts=1_760_000_000.0)
    assert floor_rich.floor_spice >= RAID_COLONY_ESCAPE_FUEL_PAD_FLOOR_SPICE

    rk_convoys = [
        a
        for a in plan_hub_convoys(st_rich, cfg, now_ts=1_760_000_000.0)
        if a.planet_id == 201 and a.kind == "TRANSPORT"
    ]
    assert len(rk_convoys) == 1 and rk_convoys[0].executable_now is True
    assert rk_convoys[0].cost.metal + rk_convoys[0].cost.kryptonite > 0
    assert rk_rich.resources.spice - rk_convoys[0].cost.spice >= floor_rich.floor_spice

    rk_pad = _planet(
        201,
        "Hunter [RK]",
        "06:200:05",
        planet_type="raid",
        buildings={},
        fields_used=0,
        fields_max=200,
        resources=Resources(0, 1_200_000, 800_000, RAID_COLONY_ESCAPE_FUEL_PAD_FLOOR_SPICE),
        ships={"s3": 12},
    )
    st_pad = GameState(
        31, 7, "cmdr", 1_760_000_000.0, (hub, rk_pad), active_planet_id=101, researches=researches, specs={"fleeter": 3}
    )
    convoys_pad = [a for a in plan_hub_convoys(st_pad, cfg, now_ts=1_760_000_000.0) if a.planet_id == 201]
    assert (
        len(convoys_pad) == 1
        and convoys_pad[0].cost.spice == 0
        and convoys_pad[0].cost.metal + convoys_pad[0].cost.kryptonite > 0
    )


def test_raid_colony_probe_stationing_and_local_spy_origin() -> None:
    researches = {"r4": 15, "r5": 17, "r8": 10}
    cfg = StrategyConfig(
        allow_transport=True,
        allow_multi_planet=True,
        allow_raids=True,
        allow_research=False,
        allow_shipyard=False,
        allow_colonize=False,
        allow_galaxy_scan=False,
        min_colony_fields=300,
    )
    hub = _planet(101, "Hub", "02:100:01", buildings={"b8": 12, "b9": 12, "b10": 8}, ships={"s10": 60, "s3": 10})
    cols = (
        _planet(102, "C2", "02:150:01", ships={"s10": 20}),
        _planet(103, "C3", "02:200:01", ships={"s10": 20}),
        _planet(104, "C4", "02:250:01", ships={"s10": 20}),
    )
    rk_empty = _planet(
        201, "Outpost [RK]", "06:200:05", planet_type="raid", buildings={}, fields_used=0, fields_max=200
    )
    rk_home_gal = _planet(
        202, "Parked [RK]", "02:390:09", planet_type="raid", buildings={}, fields_used=0, fields_max=200
    )

    st_station = GameState(
        31, 7, "cmdr", 1_760_000_000.0, (hub, *cols, rk_empty, rk_home_gal), active_planet_id=101, researches=researches
    )
    rk_stations = [
        a
        for a in plan_actions(st_station, config=cfg, now_ts=1_760_000_000.0)
        if a.kind == "STATION" and "s10" in a.reason
    ]
    assert {a.target_id for a in rk_stations} == {201}
    assert rk_stations[0].executable_now is True

    # Executor accepts the planner-emitted [RK] probe STATION (`[20x s10]`) end-to-end while blocking manual `s3` Station.
    def _mk_input(val: str) -> MagicMock:
        el = MagicMock()
        el.value = val
        el.is_displayed.return_value = True
        el.is_enabled.return_value = True
        el.clear.side_effect = lambda: setattr(el, "value", "")
        el.send_keys.side_effect = lambda txt: setattr(el, "value", el.value + str(txt))
        el.get_attribute.side_effect = lambda k: el.value if k == "value" else ""
        return el

    ship_10_el = _mk_input("0")
    gal_el, sun_el, pla_el = _mk_input("2"), _mk_input("100"), _mk_input("1")
    r_station, cont_btn, launch_btn = MagicMock(), MagicMock(), MagicMock()
    r_station.get_attribute.side_effect = lambda k: {"name": "todo", "value": "STATION", "id": ""}.get(k, "")
    r_station.is_selected.return_value = False
    drv = MagicMock()
    drv.find_elements.side_effect = lambda by, sel: (
        ([ship_10_el] if sel == "ship_10" else []) if by == "name" else ([r_station] if "radio" in str(sel) else [])
    )
    drv.find_element.side_effect = lambda by, sel: (
        {"gal": gal_el, "sun": sun_el, "pla": pla_el}[sel]
        if by == "name"
        else (launch_btn if "goButton" in str(sel) else cont_btn)
    )
    step1_html = (
        '<html><body><div id="planet-coords">02:100:01</div>'
        '<form name="fleet" action="indexInternal.es?action=internalSendFleet" method="POST">'
        '<table><tr><td>60</td><td><input type="text" name="ship_10" value="0"/></td></tr></table>'
        '<input type="text" name="gal" value="2"/><input type="text" name="sun" value="100"/>'
        '<input type="text" name="pla" value="1"/><input type="submit" value="Continue"/></form>'
        '<script>SI_TPL.fleetShips={"ship_10":60};</script></body></html>'
    )
    step2_html = (
        '<html><body><div id="spice">50.000</div>'
        '<form id="fleet" action="indexInternal.es?action=internalSendFleetFinish" method="POST">'
        '<input type="hidden" name="capacity" value="2000"/>'
        '<input type="radio" name="todo" value="STATION"/> Station'
        '<input id="goButton" type="button" value="LAUNCH"/></form>'
        '<script>SI_TPL.sendFleet={"fuel":250,"capacity":2000};</script></body></html>'
    )
    cli = MagicMock(spec=GameBrowserClient)
    cli.driver = drv
    cli.navigate_menu.return_value = step1_html
    cli._wait_frame_ready.side_effect = [step2_html, "<html><body>Fleet launched</body></html>"]
    cli.read_planets_overview.return_value = st_station
    ex = ActionExecutor(dry_run=False, allow_transport=True, action_delay_range=(0.0, 0.0))
    exec_probe = ex.execute_action(cli, st_station, rk_stations[0])
    assert exec_probe.executed is True, exec_probe.message
    assert ship_10_el.value == "20"

    manual_s3 = PlannedAction(
        priority="P2",
        kind="STATION",
        planet_id=101,
        planet_coords="02:100:01",
        target_id=201,
        target_name="Station -> 06:200:05 (Outpost [RK]) [5x s3]",
        reason="Manual station [5x s3]",
        executable_now=True,
    )
    aborted_s3 = ex.execute_action(MagicMock(spec=GameBrowserClient), st_station, manual_s3)
    assert aborted_s3.executed is False and "raid colony" in aborted_s3.message.lower()

    st_in = GameState(
        31,
        7,
        "cmdr",
        1_760_000_000.0,
        (hub, *cols, rk_empty),
        active_planet_id=101,
        researches=researches,
        active_queues=(
            QueueJob(category="fleet", name="Station → 06:200:05", detail="15x Spy probe", origin_coords="02:100:01"),
        ),
    )
    assert not [
        a
        for a in plan_actions(st_in, config=cfg, now_ts=1_760_000_000.0)
        if a.kind == "STATION" and a.target_id == 201 and "s10" in a.reason
    ]

    rk_armed = _planet(
        201,
        "Outpost [RK]",
        "06:200:05",
        planet_type="raid",
        buildings={},
        fields_used=0,
        fields_max=200,
        ships={"s10": 15},
    )
    cfg_spy = StrategyConfig(
        allow_transport=True,
        allow_multi_planet=True,
        allow_raids=True,
        allow_galaxy_scan=True,
        galaxy_scan_block_other_actions=False,
        allow_research=False,
        allow_shipyard=False,
        allow_colonize=False,
    )
    targets = (
        {
            "coords": "06:205:09",
            "owner": "NearIdle",
            "status_color": "yellow",
            "spied": False,
            "last_scanned_ts": 1_759_999_900.0,
        },
        {
            "coords": "02:102:04",
            "owner": "HomeIdle",
            "status_color": "yellow",
            "spied": False,
            "last_scanned_ts": 1_759_999_900.0,
        },
    )
    st_spy = GameState(
        31,
        7,
        "cmdr",
        1_760_000_000.0,
        (hub, rk_armed),
        active_planet_id=101,
        researches=researches,
        raid_targets=targets,
    )
    acts_spy = [
        a for a in plan_actions(st_spy, config=cfg_spy, now_ts=1_760_000_000.0) if a.kind == "SPY" and a.executable_now
    ]
    spy_by_tgt = {tgt: a.planet_id for a in acts_spy for tgt in ("06:205:09", "02:102:04") if tgt in a.target_name}
    assert spy_by_tgt.get("06:205:09") == 201 and spy_by_tgt.get("02:102:04") == 101


def test_p0_hostile_escape_on_zero_spice_raid_colony_fallbacks() -> None:
    researches = {"r4": 15, "r5": 17, "r8": 10}
    cfg = StrategyConfig(allow_fleetsave=True, allow_research=False, allow_shipyard=False, allow_raids=False)
    alert = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Hostile on 06:200:05",
        target_coords="06:200:05",
        origin_coords="06:210:01",
        attacker="raider",
        remaining_seconds=600.0,
    )
    hub_g2 = _planet(101, "Hub", "02:100:01", buildings={"b8": 12, "b9": 12, "b10": 8})
    ally_g6 = _planet(102, "Neighbor", "06:201:02", buildings={"b10": 6})
    fleet_heavy = {"s3": 40, "s10": 10}
    rk_orig = _planet(
        201,
        "Outpost [RK]",
        "06:200:05",
        planet_type="raid",
        buildings={},
        fields_used=0,
        fields_max=200,
        resources=Resources(0, 100_000, 100_000, 1_500),
        ships=fleet_heavy,
    )
    cost_hub = estimate_escape_fuel_spice(
        fleet_heavy, origin_coords="06:200:05", dest_coords="02:100:01", researches=researches
    )
    cost_g6 = estimate_escape_fuel_spice(
        fleet_heavy, origin_coords="06:200:05", dest_coords="06:201:02", researches=researches
    )
    assert cost_hub > 1_500 >= cost_g6

    st_near = GameState(
        31,
        7,
        "cmdr",
        1_760_000_000.0,
        (hub_g2, ally_g6, rk_orig),
        active_planet_id=201,
        researches=researches,
        fleet_alerts=(alert,),
    )
    acts_near = [
        a
        for a in plan_actions(st_near, config=cfg, now_ts=1_760_000_000.0)
        if a.kind == "ESCAPE_FLIGHT" and a.planet_id == 201
    ]
    assert len(acts_near) == 1 and acts_near[0].executable_now is True and "06:201:02" in acts_near[0].target_name

    # Partial Spice insufficient for full fleet to G6 neighbor still packs largest `s3` subset to closest neighbor `06:201:02` (NOT `02:100:01`).
    fleet_wing = {"s3": 60, "s10": 10}
    cost_wing_g6 = estimate_escape_fuel_spice(
        fleet_wing, origin_coords="06:200:05", dest_coords="06:201:02", researches=researches
    )
    cost_5s3_g6 = estimate_escape_fuel_spice(
        {"s3": 5}, origin_coords="06:200:05", dest_coords="06:201:02", researches=researches
    )
    cost_one_s3_hub = estimate_escape_fuel_spice(
        {"s3": 1}, origin_coords="06:200:05", dest_coords="02:100:01", researches=researches
    )
    sub_g6_spice = min(cost_wing_g6 - 1, max(cost_5s3_g6, cost_wing_g6 // 2))
    assert cost_5s3_g6 <= sub_g6_spice < cost_wing_g6 and sub_g6_spice < cost_hub
    assert sub_g6_spice < cost_one_s3_hub
    rk_sub_g6 = _planet(
        201,
        "Outpost [RK]",
        "06:200:05",
        planet_type="raid",
        buildings={},
        fields_used=0,
        fields_max=200,
        resources=Resources(0, 100_000, 100_000, sub_g6_spice),
        ships=fleet_wing,
    )
    st_sub_g6 = GameState(
        31,
        7,
        "cmdr",
        1_760_000_000.0,
        (hub_g2, ally_g6, rk_sub_g6),
        active_planet_id=201,
        researches=researches,
        fleet_alerts=(alert,),
    )
    acts_sub_g6 = [
        a
        for a in plan_actions(st_sub_g6, config=cfg, now_ts=1_760_000_000.0)
        if a.kind == "ESCAPE_FLIGHT" and a.planet_id == 201
    ]
    assert len(acts_sub_g6) == 1 and acts_sub_g6[0].executable_now is True
    assert "06:201:02" in acts_sub_g6[0].target_name
    assert "s3" in acts_sub_g6[0].reason and not acts_sub_g6[0].cost.is_zero()

    cost_one_s3 = cost_one_s3_hub
    partial_spice = max(cost_one_s3 * 2, 100)
    assert partial_spice < cost_hub
    rk_partial = _planet(
        201,
        "Outpost [RK]",
        "06:200:05",
        planet_type="raid",
        buildings={},
        fields_used=0,
        fields_max=200,
        resources=Resources(0, 100_000, 100_000, partial_spice),
        ships=fleet_heavy,
    )
    st_sub = GameState(
        31,
        7,
        "cmdr",
        1_760_000_000.0,
        (hub_g2, rk_partial),
        active_planet_id=201,
        researches=researches,
        fleet_alerts=(alert,),
    )
    acts_sub = [
        a
        for a in plan_actions(st_sub, config=cfg, now_ts=1_760_000_000.0)
        if a.kind == "ESCAPE_FLIGHT" and a.planet_id == 201
    ]
    assert len(acts_sub) == 1 and acts_sub[0].executable_now is True and "[Ships: 2x s3" in acts_sub[0].reason

    rk_zero = _planet(
        201,
        "Outpost [RK]",
        "06:200:05",
        planet_type="raid",
        buildings={},
        fields_used=0,
        fields_max=200,
        resources=Resources(0, 100_000, 100_000, 0),
        ships=fleet_heavy,
    )
    st_zero = GameState(
        31,
        7,
        "cmdr",
        1_760_000_000.0,
        (hub_g2, rk_zero),
        active_planet_id=201,
        researches=researches,
        fleet_alerts=(alert,),
    )
    acts_zero = [
        a
        for a in plan_actions(st_zero, config=cfg, now_ts=1_760_000_000.0)
        if a.kind == "ESCAPE_FLIGHT" and a.planet_id == 201
    ]
    assert (
        len(acts_zero) == 1
        and acts_zero[0].executable_now is False
        and acts_zero[0].missing.spice > 0
        and "not enough spice" in acts_zero[0].reason.lower()
    )
