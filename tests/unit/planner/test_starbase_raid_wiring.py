"""Real-dataclass integration tests for live Starbase raid-weights wiring (`starbase-raid-wire`)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    Resources,
)
from backend.core.raid_ships import parse_raid_fleet_note
from backend.planner.heuristics import (
    compute_raid_cargo_target,
    plan_actions,
    plan_fleet_and_attack_actions,
    summarize_raid_cargo,
)

_BASE_TS = 1_795_640_000.0
_YEAR_S = 365.0 * 86_400.0
_NEUTRAL_WEIGHTS: dict[str, float] = {"pig_iron": 1.0, "metal": 1.0, "kryptonite": 1.0, "spice": 1.0}


def _hub_and_colony(
    *,
    now: float = _BASE_TS,
    r15_level: int = 2,
    s16_owned: int = 0,
    targets: tuple[dict[str, object], ...] = (),
    raid_stats: dict[str, object] | None = None,
    hub_ships: dict[str, int] | None = None,
    hub_b10: int = 10,
) -> GameState:
    """Build a real-dataclass two-planet empire with saturated Pig and Metal-binding hub stock."""
    ships = dict(hub_ships) if hub_ships is not None else {"s3": 20}
    if s16_owned > 0:
        ships["s16"] = s16_owned
    hub = PlanetState(
        planet_id=101,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=120,
        fields_max=300,
        energy=EnergyBalance(50_000, 40_000),
        buildings={
            "b1": 28,
            "b2": 26,
            "b3": 28,
            "b4": 25,
            "b5": 28,
            "b8": 12,
            "b9": 14,
            "b10": hub_b10,
            "b12": 14,
            "b13": 14,
            "b14": 14,
            "b15": 14,
        },
        resources=Resources(2_000_000, 4_000_000, 40_000_000, 40_000_000),
        storage=Resources(80_000_000, 80_000_000, 80_000_000, 80_000_000),
        ships=ships,
    )
    col = PlanetState(
        planet_id=102,
        name="Colony",
        coords="02:379:06",
        planet_type="normal",
        temperature=20,
        fields_used=100,
        fields_max=300,
        energy=EnergyBalance(50_000, 35_000),
        buildings={
            "b1": 28,
            "b2": 26,
            "b3": 28,
            "b4": 25,
            "b5": 28,
            "b8": 8,
            "b9": 10,
            "b10": 8,
            "b12": 14,
            "b13": 14,
            "b14": 14,
            "b15": 14,
        },
        resources=Resources(500_000, 500_000, 500_000, 500_000),
        storage=Resources(60_000_000, 60_000_000, 60_000_000, 60_000_000),
        ships={},
    )
    researches: dict[str, int] = {
        "r1": 10,
        "r2": 10,
        "r4": 8,
        "r5": 8,
        "r6": 8,
        "r8": 4,
        "r9": 4,
        "r10": 4,
    }
    if r15_level > 0:
        researches["r15"] = r15_level
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now,
        planets=(hub, col),
        active_planet_id=101,
        researches=researches,
        specs={"fleeter": 2},
        raid_targets=targets,
        raid_stats=dict(raid_stats) if raid_stats else {},
    )


def _raid_targets(now: float) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
    t_pig: dict[str, object] = {
        "coords": "02:381:01",
        "owner": "Spacia",
        "planet_name": "Spacia Pig",
        "is_spacia": True,
        "is_inactive": True,
        "status_color": "yellow",
        "last_spied_ts": now - 60.0,
        "resources": {"pig_iron": 2_000_000, "metal": 100_000, "kryptonite": 100_000, "spice": 100_000},
    }
    t_metal: dict[str, object] = {
        "coords": "02:381:02",
        "owner": "Spacia",
        "planet_name": "Spacia Metal",
        "is_spacia": True,
        "is_inactive": True,
        "status_color": "yellow",
        "last_spied_ts": now - 60.0,
        "resources": {"pig_iron": 100_000, "metal": 1_000_000, "kryptonite": 100_000, "spice": 100_000},
    }
    t_pig_only: dict[str, object] = {
        "coords": "02:381:03",
        "owner": "Spacia",
        "planet_name": "Spacia Pig Only",
        "is_spacia": True,
        "is_inactive": True,
        "status_color": "yellow",
        "last_spied_ts": now - 60.0,
        "resources": {"pig_iron": 5_000_000, "metal": 0, "kryptonite": 0, "spice": 0},
    }
    return t_pig, t_metal, t_pig_only


def _raid_cfg(
    *,
    starbase_value_enabled: bool = True,
    max_planets: int = 2,
    allow_shipyard: bool = False,
    raid_cargo_auto: bool = False,
) -> StrategyConfig:
    return StrategyConfig(
        planner_mode="priority",
        max_planets=max_planets,
        starbase_value_enabled=starbase_value_enabled,
        allow_multi_planet=False,
        allow_raids=True,
        allow_galaxy_scan=False,
        allow_colonize=False,
        allow_transport=False,
        allow_shipyard=allow_shipyard,
        raid_cargo_auto=raid_cargo_auto,
        auto_throttle_blast_furnace=False,
        reserved_spy_slots=0,
    )


def test_live_starbase_weights_wire_into_raid_ranking_sizing_and_zero_weight_drop() -> None:
    """Unlocked Starbase state automatically applies live Metal-binding weights without explicit kwargs."""
    targets = _raid_targets(_BASE_TS)
    st = _hub_and_colony(now=_BASE_TS, r15_level=2, targets=targets, hub_ships={"s3": 20}, hub_b10=10)
    cfg_on = _raid_cfg(starbase_value_enabled=True)
    cfg_off = _raid_cfg(starbase_value_enabled=False)

    # Without explicit weights, both `plan_fleet_and_attack_actions` and `plan_actions` rank Metal-rich first
    # and drop the Pig-only zero-weight target.
    fleet_on = [
        a
        for a in plan_fleet_and_attack_actions(st, config=cfg_on, now_ts=_BASE_TS)
        if a.kind == "ATTACK" and a.executable_now
    ]
    full_on = [a for a in plan_actions(st, config=cfg_on, now_ts=_BASE_TS) if a.kind == "ATTACK" and a.executable_now]
    assert fleet_on and full_on
    assert fleet_on[0].target_name.startswith("02:381:02")
    assert full_on[0].target_name.startswith("02:381:02")
    assert all(not a.target_name.startswith("02:381:03") for a in fleet_on)
    assert all(not a.target_name.startswith("02:381:03") for a in full_on)

    # Disabling `starbase_value_enabled` or passing explicit neutral weights reverts to raw 1:1:1:1 ranking.
    fleet_off = [
        a
        for a in plan_fleet_and_attack_actions(st, config=cfg_off, now_ts=_BASE_TS)
        if a.kind == "ATTACK" and a.executable_now
    ]
    fleet_override = [
        a
        for a in plan_fleet_and_attack_actions(st, config=cfg_on, now_ts=_BASE_TS, resource_weights=_NEUTRAL_WEIGHTS)
        if a.kind == "ATTACK" and a.executable_now
    ]
    assert fleet_off[0].target_name.startswith("02:381:03")
    assert fleet_override[0].target_name.startswith("02:381:03")

    # Mixed hull sizing (`s3` + slow `s2`): live weights trim slow `s2` hulls on Pig-heavy targets instead of hauling Pig.
    st_mixed = _hub_and_colony(
        now=_BASE_TS, r15_level=2, targets=(targets[0],), hub_ships={"s3": 1, "s2": 20}, hub_b10=10
    )
    mix_on = [
        a
        for a in plan_fleet_and_attack_actions(st_mixed, config=cfg_on, now_ts=_BASE_TS)
        if a.kind == "ATTACK" and a.executable_now
    ]
    mix_off = [
        a
        for a in plan_fleet_and_attack_actions(st_mixed, config=cfg_off, now_ts=_BASE_TS)
        if a.kind == "ATTACK" and a.executable_now
    ]
    assert mix_on and mix_off
    assert parse_raid_fleet_note(mix_on[0].reason).get("s2", 0) < parse_raid_fleet_note(mix_off[0].reason).get("s2", 0)


def test_live_starbase_weights_wire_into_s3_raid_cargo_payback_and_summary() -> None:
    """Unlocked Starbase state automatically weights `compute_raid_cargo_target` and `summarize_raid_cargo`."""
    sf_pig_only = [
        {
            "ts": _BASE_TS - 3600.0,
            "rt_s": 4.0 * 3600.0,
            "ships": {"s3": 4},
            "remaining_stock": {"pig_iron": 10_000_000, "metal": 0, "kryptonite": 0, "spice": 0},
            "won_total": 1_000_000,
        }
    ]
    st = _hub_and_colony(now=_BASE_TS, r15_level=2, raid_stats={"raid_shortfalls": sf_pig_only}, hub_ships={"s3": 10})
    cfg_on = StrategyConfig(
        planner_mode="priority",
        max_planets=2,
        starbase_value_enabled=True,
        raid_cargo_auto=True,
        allow_shipyard=True,
        allow_multi_planet=True,
    )
    cfg_off = replace(cfg_on, starbase_value_enabled=False)

    # Live weights (`w_pig == 0.0`) reject Pig-only shortfall expansion; neutral orders extra `s3`.
    plan_live = compute_raid_cargo_target(st, cfg_on, now_ts=_BASE_TS)
    summ_live = summarize_raid_cargo(st, cfg_on, now_ts=_BASE_TS)
    plan_off = compute_raid_cargo_target(st, cfg_off, now_ts=_BASE_TS)
    plan_override = compute_raid_cargo_target(st, cfg_on, now_ts=_BASE_TS, resource_weights=_NEUTRAL_WEIGHTS)

    assert plan_live.want == 0 and plan_live.block == 0 and not plan_live.actions
    assert summ_live["want"] == 0 and summ_live["block"] == 0
    assert plan_off.want > plan_off.cargo_have
    assert plan_override.want > plan_override.cargo_have


def test_pre_unlock_account_stays_neutral_and_byte_identical() -> None:
    """Before `r15 >= 2` (and with zero `s16`), live wiring stays neutral 1:1:1:1 and byte-identical (#595c)."""
    targets = _raid_targets(_BASE_TS)
    sf_pig_only = [
        {
            "ts": _BASE_TS - 3600.0,
            "rt_s": 4.0 * 3600.0,
            "ships": {"s3": 4},
            "remaining_stock": {"pig_iron": 10_000_000, "metal": 0, "kryptonite": 0, "spice": 0},
            "won_total": 1_000_000,
        }
    ]
    st_pre = _hub_and_colony(
        now=_BASE_TS,
        r15_level=0,
        s16_owned=0,
        targets=targets,
        raid_stats={"raid_shortfalls": sf_pig_only},
        hub_ships={"s3": 10},
    )
    cfg_on = _raid_cfg(starbase_value_enabled=True, max_planets=2, raid_cargo_auto=True, allow_shipyard=True)
    cfg_off = replace(cfg_on, starbase_value_enabled=False)

    assert plan_fleet_and_attack_actions(st_pre, config=cfg_on, now_ts=_BASE_TS) == plan_fleet_and_attack_actions(
        st_pre, config=cfg_off, now_ts=_BASE_TS
    )
    assert plan_actions(st_pre, config=cfg_on, now_ts=_BASE_TS) == plan_actions(st_pre, config=cfg_off, now_ts=_BASE_TS)
    assert compute_raid_cargo_target(st_pre, cfg_on, now_ts=_BASE_TS) == compute_raid_cargo_target(
        st_pre, cfg_off, now_ts=_BASE_TS
    )


def test_starbase_raid_wiring_clock_shift_invariance_365d() -> None:
    """Shifting wall clock and state timestamps by +-365d yields identical raid selection and s3 sizing."""
    cfg_base = _raid_cfg(starbase_value_enabled=True, max_planets=2, raid_cargo_auto=True, allow_shipyard=True)

    def _run_at(ts: float, *, with_end_utc: bool) -> tuple[list[tuple[str, str]], int, int, int]:
        sf = [
            {
                "ts": ts - 3600.0,
                "rt_s": 4.0 * 3600.0,
                "ships": {"s3": 4},
                "remaining_stock": {"pig_iron": 10_000_000, "metal": 0, "kryptonite": 0, "spice": 0},
                "won_total": 1_000_000,
            }
        ]
        st = _hub_and_colony(now=ts, r15_level=2, targets=_raid_targets(ts), raid_stats={"raid_shortfalls": sf})
        end_utc = (
            datetime.fromtimestamp(ts + 96.0 * 3600.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
            if with_end_utc
            else ""
        )
        cfg = replace(cfg_base, account_end_utc=end_utc)
        attacks = [
            (a.target_name, str(parse_raid_fleet_note(a.reason)))
            for a in plan_fleet_and_attack_actions(st, config=cfg, now_ts=ts)
            if a.kind == "ATTACK" and a.executable_now
        ]
        cp = compute_raid_cargo_target(st, cfg, now_ts=ts)
        return attacks, cp.want, cp.block, cp.order_qty

    for with_end in (False, True):
        base = _run_at(_BASE_TS, with_end_utc=with_end)
        assert base[0][0][0].startswith("02:381:02")
        assert base[2] == 0 and base[3] == 0
        assert _run_at(_BASE_TS - _YEAR_S, with_end_utc=with_end) == base
        assert _run_at(_BASE_TS + _YEAR_S, with_end_utc=with_end) == base
