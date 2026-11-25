"""Unit tests for bounded one-way `STATION` recycler deployments and anti-loop guards."""

from __future__ import annotations

from dataclasses import replace

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.parsing.fleet_page import parse_station_ships_spec
from backend.planner.heuristics._station_rules import donor_keep_min_s11, has_recycler_work, owned_recyclers
from backend.planner.heuristics.transport_station import plan_interplanet_stationing

NOW = 1_700_000_000.0


def _planet(
    pid: int,
    coords: str,
    *,
    b9: int = 0,
    b10: int = 8,
    res: Resources = Resources(0, 0, 0, 10_000),
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Colony-{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=300,
        energy=EnergyBalance(10_000, 4_000),
        buildings={"b1": 12, "b2": 12, "b3": 12, "b4": 12, "b9": b9, "b10": b10},
        resources=res,
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships=ships or {},
    )


def _cfg(**overrides: object) -> StrategyConfig:
    base: dict[str, object] = {
        "allow_transport": True,
        "allow_multi_planet": True,
        "max_planets": 2,
        "min_colony_fields": 300,
        "hub_convoy_enabled": True,
        "hub_convoy_min_load": 400_000,
        "hub_convoy_spice_floor": 100_000,
        "starbase_program_enabled": True,
        "starbase_min_weapons_factory_level": 13,
    }
    base.update(overrides)
    return StrategyConfig(**base)  # type: ignore[arg-type]


def _state(
    *planets: PlanetState,
    queues: tuple[QueueJob, ...] = (),
    raid_targets: tuple[dict[str, object], ...] = (),
    raid_stats: dict[str, object] | None = None,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        speedup_factor=20.0,
        active_planet_id=planets[0].planet_id,
        planets=planets,
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 8},
        active_queues=queues,
        raid_targets=raid_targets,
        raid_stats=raid_stats or {},
    )


def test_owned_recyclers_includes_round_trip_and_inbound_station_and_blocks_fake_shortage() -> None:
    hub = _planet(101, "02:380:12", b9=13, ships={"s11": 80, "s4": 10})
    col = _planet(102, "02:380:06", ships={"s11": 0, "s4": 4})
    q_ret = QueueJob(
        category="fleet", name="Recycle ↩ [02:380:20]", detail="Returning · 3 Recycler", origin_coords="02:380:06"
    )
    q_out_st = QueueJob(
        category="fleet", name="Station → [02:380:09]", detail="Outbound · 5 Recycler", origin_coords="02:380:06"
    )
    q_in_st = QueueJob(
        category="fleet", name="Station → [02:380:06]", detail="Outbound · 2 Recycler", origin_coords="02:380:12"
    )
    st_work = _state(
        hub,
        col,
        queues=(q_ret, q_out_st),
        raid_targets=({"coords": "02:380:21", "has_debris": True, "debris_metal": 50_000},),
    )
    assert owned_recyclers(st_work, col) == 3  # ignores outbound STATION from col
    assert plan_interplanet_stationing(st_work, _cfg(), now_ts=NOW) == []

    # Returning transport with 1 s11 + inbound 1 s11 == 2 -> still >= 2.
    q_ret_1 = replace(q_ret, detail="Outbound · 1 Recycler")
    q_in_st_1 = replace(q_in_st, detail="Outbound · 1 Recycler")
    st_in = _state(
        hub,
        col,
        queues=(q_ret_1, q_in_st_1),
        raid_targets=({"coords": "02:380:21", "has_debris": True, "debris_metal": 50_000},),
    )
    assert owned_recyclers(st_in, col) == 2


def test_station_requires_work_caps_topup_at_4_and_enforces_6h_no_chain_and_48h_peak() -> None:
    hub = _planet(101, "02:380:12", b9=13, ships={"s11": 120, "s4": 10})
    col_no_work = _planet(102, "02:380:06", ships={"s4": 4})
    assert not has_recycler_work(_state(hub, col_no_work), col_no_work, _cfg())
    assert plan_interplanet_stationing(_state(hub, col_no_work), _cfg(), now_ts=NOW) == []

    # Debris in reach -> qualifies, topped up to at most 4 (never pool // 3 == 40).
    st_deb = _state(
        hub, col_no_work, raid_targets=({"coords": "02:380:21", "has_debris": True, "debris_metal": 80_000},)
    )
    acts_deb = plan_interplanet_stationing(st_deb, _cfg(), now_ts=NOW)
    assert len(acts_deb) == 1
    assert parse_station_ships_spec(acts_deb[0].target_name) == {"s11": 4}

    # Stock to ship (convoy surplus >= 400k) with 0 transport hulls -> qualifies!
    col_stock = _planet(103, "02:380:07", res=Resources(0, 600_000, 0, 200_000), ships={"s4": 4})
    acts_st = plan_interplanet_stationing(_state(hub, col_stock), _cfg(), now_ts=NOW)
    assert len(acts_st) == 1
    assert parse_station_ships_spec(acts_st[0].target_name) == {"s11": 4}

    # 6h recipient cooldown blocks re-stationing; 6h no-chain blocks col_chain from donating even with 60 docked s11.
    col_chain = _planet(104, "02:380:08", b9=13, ships={"s11": 60, "s4": 10})
    st_cd = _state(
        col_chain,
        col_stock,
        raid_stats={"station_s11_received_6h": {"103": NOW - 3600.0}},
    )
    assert plan_interplanet_stationing(st_cd, _cfg(), now_ts=NOW) == []
    st_chain = _state(
        col_chain,
        col_stock,
        raid_stats={"station_s11_received_6h": {"104": NOW - 3600.0}},
    )
    assert plan_interplanet_stationing(st_chain, _cfg(), now_ts=NOW) == []

    # Donor 48h peak protection: hub has 50 docked + 0 in flight with 48h peak == 49 -> keeps 49, surplus == 1 (< 2).
    hub_busy = _planet(101, "02:380:12", b9=13, ships={"s11": 50, "s4": 10})
    st_peak = _state(hub_busy, col_stock, raid_stats={"station_s11_peak_48h": {"101": 49}})
    assert donor_keep_min_s11(st_peak, hub_busy) == 49
    assert plan_interplanet_stationing(st_peak, _cfg(), now_ts=NOW) == []
