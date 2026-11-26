"""Planner tests for circular wrap SPY ordering, >=50% never-spied budget, dedup, and selective re-spy."""

from __future__ import annotations

from dataclasses import replace

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.planner.heuristics import plan_actions

T0: float = 1_795_626_810.0


def _base_state(
    raid_targets: tuple[dict[str, object], ...],
    *,
    ships: dict[str, int] | None = None,
    active_queues: tuple[QueueJob, ...] = (),
    raid_stats: dict[str, object] | None = None,
) -> GameState:
    home = PlanetState(
        planet_id=1,
        name="Home",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=40,
        fields_max=300,
        resources=Resources(50_000, 50_000, 50_000, 50_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(produced=500, used=100),
        buildings={"b1": 10, "b10": 6},
        ships=ships or {"s10": 20, "s3": 60},
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=T0,
        planets=(home,),
        active_planet_id=1,
        researches={"r4": 8, "r5": 8, "r6": 10, "r7": 8},
        specs={"fleeter": 2},
        active_queues=active_queues,
        raid_targets=raid_targets,
        raid_stats=raid_stats or {},
    )


def _cfg(*, allow_raids: bool = True, allow_pvp_in_az: bool = False) -> StrategyConfig:
    return StrategyConfig(
        planner_mode="priority",
        allow_galaxy_scan=True,
        allow_raids=allow_raids,
        allow_pvp_in_az=allow_pvp_in_az,
        allow_research=False,
        allow_shipyard=False,
        allow_colonize=False,
    )


def test_never_spied_orders_nearest_s10_wrapping_400_to_1_and_skips_in_flight_or_far() -> None:
    targets = (
        # 02:290:05 is 90 systems away; 02:008:06 wraps 28 systems; 16:100:05 is >24h away; 02:382:04 already in flight
        {
            "coords": "02:290:05",
            "owner": "LinearCloser",
            "status_color": "yellow",
            "is_spacia": False,
            "last_scanned_ts": T0 - 600.0,
        },
        {
            "coords": "02:008:06",
            "owner": "WrapTarget",
            "status_color": "yellow",
            "is_spacia": True,
            "last_scanned_ts": T0 - 600.0,
        },
        {
            "coords": "16:100:05",
            "owner": "TooFarG16",
            "status_color": "yellow",
            "is_spacia": True,
            "last_scanned_ts": T0 - 600.0,
        },
        {
            "coords": "02:382:04",
            "owner": "InFlightSpy",
            "status_color": "yellow",
            "is_spacia": True,
            "last_scanned_ts": T0 - 600.0,
        },
    )
    in_flight = (QueueJob(category="fleet", name="Espionage probe → [02:382:04]", remaining_seconds=90.0),)
    st = _base_state(targets, active_queues=in_flight)
    acts = plan_actions(st, config=_cfg(), now_ts=T0)
    spies = [a for a in acts if a.kind == "SPY" and a.executable_now]
    names = [a.target_name for a in spies]
    assert all("16:100:05" not in n and "02:382:04" not in n for n in names)
    assert any("02:008:06" in n for n in names)
    assert any("02:290:05" in n for n in names)
    assert next(i for i, n in enumerate(names) if "02:008:06" in n) < next(
        i for i, n in enumerate(names) if "02:290:05" in n
    )


def test_spy_budget_gives_never_spied_at_least_half_and_catches_up_from_respy_deficit() -> None:
    # Two never-spied reachable Spacias + two stale qualifying Spacias with huge loot
    stale_ts = T0 - 6.0 * 3600.0
    targets = (
        {
            "coords": "02:381:05",
            "owner": "Spacia",
            "status_color": "yellow",
            "is_spacia": True,
            "last_spied_ts": stale_ts,
            "resources": {"pig_iron": 5_000_000, "metal": 5_000_000},
        },
        {
            "coords": "02:382:05",
            "owner": "Spacia",
            "status_color": "yellow",
            "is_spacia": True,
            "last_spied_ts": stale_ts,
            "resources": {"pig_iron": 4_000_000, "metal": 4_000_000},
        },
        {
            "coords": "02:390:05",
            "owner": "NewA",
            "status_color": "yellow",
            "is_spacia": False,
            "last_scanned_ts": T0 - 600.0,
        },
        {
            "coords": "02:395:05",
            "owner": "NewB",
            "status_color": "yellow",
            "is_spacia": False,
            "last_scanned_ts": T0 - 600.0,
        },
    )
    # Trailing 24h had 2 unspied vs 10 respy -> catch-up pushes both NewA & NewB ahead of stale targets!
    st_deficit = _base_state(targets, raid_stats={"spy_budget_24h": {"unspied": 2, "respy": 10}})
    acts_def = [a for a in plan_actions(st_deficit, config=_cfg(), now_ts=T0) if a.kind == "SPY" and a.executable_now]
    assert len(acts_def) >= 2
    assert all("before raiding" in a.reason for a in acts_def[:2])

    # Balanced 24h still puts >=50% never-spied (first emitted SPY is never-spied)
    st_even = _base_state(targets, raid_stats={"spy_budget_24h": {"unspied": 5, "respy": 5}})
    acts_even = [a for a in plan_actions(st_even, config=_cfg(), now_ts=T0) if a.kind == "SPY" and a.executable_now]
    assert "before raiding" in acts_even[0].reason


def test_respy_only_when_raid_rule_would_attack_next_cycle() -> None:
    stale_ts = T0 - 6.0 * 3600.0
    targets = (
        # Qualifying rich undefended stale target -> re-spied
        {
            "coords": "02:381:05",
            "owner": "RichIdle",
            "status_color": "yellow",
            "is_spacia": False,
            "last_spied_ts": stale_ts,
            "resources": {"pig_iron": 500_000, "metal": 500_000},
        },
        # Low-loot stale target below min_loot=1500 -> skipped
        {
            "coords": "02:382:05",
            "owner": "PoorIdle",
            "status_color": "yellow",
            "is_spacia": False,
            "last_spied_ts": stale_ts,
            "resources": {"pig_iron": 500, "metal": 200},
        },
        # Heavily defended stale target (60x s3 cannot win cleanly) -> skipped
        {
            "coords": "02:383:05",
            "owner": "Guarded",
            "status_color": "yellow",
            "is_spacia": False,
            "last_spied_ts": stale_ts,
            "resources": {"pig_iron": 2_000_000},
            "defense": {"d6": 500},
        },
        # Probe-shot-down hidden-defence report -> skipped
        {
            "coords": "02:384:05",
            "owner": "HiddenDef",
            "status_color": "yellow",
            "is_spacia": False,
            "last_spied_ts": stale_ts,
            "ships": False,
            "resources": {"pig_iron": 2_000_000},
        },
        # Stale target already drained by own recent raid -> skipped
        {
            "coords": "02:385:05",
            "owner": "DrainedIdle",
            "status_color": "yellow",
            "is_spacia": False,
            "last_spied_ts": stale_ts,
            "resources": {"pig_iron": 20_000, "metal": 20_000},
        },
    )
    st = _base_state(
        targets,
        raid_stats={
            "history": [
                {
                    "target_coords": "02:385:05",
                    "attacked_ts": stale_ts + 60.0,
                    "outcome": "Dispatched attack (10x s3) to 02:385:05",
                    "loot": {"pig_iron": 20_000, "metal": 20_000},
                }
            ]
        },
    )
    acts = plan_actions(st, config=_cfg(allow_raids=True), now_ts=T0)
    spies = [a.target_name for a in acts if a.kind == "SPY"]
    assert spies == ["02:381:05 (RichIdle)"]

    # With allow_raids=False, raid rule will not attack next cycle -> no stale re-spies emitted
    acts_no_raid = plan_actions(replace(st, active_queues=()), config=_cfg(allow_raids=False), now_ts=T0)
    assert [a for a in acts_no_raid if a.kind == "SPY"] == []


def test_discovery_view_cap_and_system_clustering_and_quiet_hours() -> None:
    targets = (
        {
            "coords": "02:008:04",
            "owner": "Spacia",
            "status_color": "yellow",
            "is_spacia": True,
            "last_scanned_ts": T0 - 600.0,
        },
        {
            "coords": "02:008:06",
            "owner": "YellowSameSys",
            "status_color": "yellow",
            "is_spacia": False,
            "last_scanned_ts": T0 - 600.0,
        },
        {
            "coords": "02:012:04",
            "owner": "NextSys",
            "status_color": "yellow",
            "is_spacia": True,
            "last_scanned_ts": T0 - 600.0,
        },
    )
    # 9 of 10 hourly spies used: 1st discovery spy ready, 2nd & 3rd held by cap
    st = _base_state(
        targets,
        raid_stats={"spy_budget_24h": {"unspied": 10, "respy": 10, "discovery_spies_1h": 9}},
    )
    cfg_cap = replace(_cfg(), discovery_spies_per_hour=10)
    acts_cap = [a for a in plan_actions(st, config=cfg_cap, now_ts=T0) if a.kind == "SPY"]
    ready_names = [a.target_name for a in acts_cap if a.executable_now]
    held_names = [a.target_name for a in acts_cap if not a.executable_now]
    assert ready_names == ["02:008:04 (Spacia)"]
    assert held_names == ["02:008:06 (YellowSameSys)", "02:012:04 (NextSys)"]
    assert "Discovery cap" in [a for a in acts_cap if not a.executable_now][0].reason

    # Simulated quiet hours via simple dataclass proxy wrapping StrategyConfig attribute check
    from types import SimpleNamespace

    cfg_quiet = SimpleNamespace(**{**vars(cfg_cap), "operator_quiet_hours_utc": "00:00-23:59"})
    acts_quiet = [a for a in plan_actions(st, config=cfg_quiet, now_ts=T0) if a.kind == "SPY"]  # type: ignore[arg-type]
    assert all(not a.executable_now and "Quiet hours" in a.reason for a in acts_quiet)
