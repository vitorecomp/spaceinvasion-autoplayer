"""Tests for value/browser-s ranking of first-seen discovery `SPY` actions (`spy-rank`)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from backend.core.action_priority import (
    action_value_tier,
    ai_tick_rank_key,
    collect_waiting_raid_coords,
    is_pre_raid_safety_spy,
)
from backend.core.catch_up_value import value_per_browser_second
from backend.core.config import StrategyConfig
from backend.core.hub_slot_pricing import is_ranked_discovery_spy, p2_value_sort_key, unified_high_value_fleet_rph
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
)
from backend.planner.heuristics import plan_actions
from backend.runtime.commander import action_dedup_key, pick_next_ready_action

NOW_DAY = datetime(2026, 11, 30, 15, 52, tzinfo=timezone.utc).timestamp()


def _active_open_price_stats(
    *,
    day_spy: float = 17_978.0,
    avg_loot_wtd: float = 1_295_676.0,
    unspied_conv: float = 0.3125,
    respy_conv: float = 0.4186,
) -> dict[str, object]:
    return {
        "open_price_economics": {
            "using_default_open_price": False,
            "lookback_days": 14,
            "lull_window_utc": "23:00-06:00",
            "gates_used": 18,
            "day_stop_hours": 0.828,
            "night_stop_hours": 3.713,
            "stop_hour_rate_wtd": 5_437_423.10,
            "stop_hour_rate_raw": 6_647_082.06,
            "weights": {"pig_iron": 0.226417, "metal": 0.829376, "kryptonite": 1.0, "spice": 0.021926},
            "opens": {"day_ordinary": 1694, "day_spy": 263, "night_ordinary": 778, "night_spy": 102},
            "fleet_gates": {"day_ordinary": 3, "day_spy": 1, "night_ordinary": 2, "night_spy": 3},
            "hazard": {"day_ordinary": 0.00177, "day_spy": 0.004, "night_ordinary": 0.003, "night_spy": 0.02941},
            "open_price_wtd": {
                "day_ordinary": 7_969,
                "day_spy": day_spy,
                "night_ordinary": 60_567,
                "night_spy": 593_763,
            },
            "avg_battle_loot_wtd": avg_loot_wtd,
            "avg_battle_loot_raw": round(avg_loot_wtd / 0.652),
            "spy_conversion": {"unspied": unspied_conv, "respy": respy_conv},
        },
        "page_cost_economics": {
            "est_pages": {"ATTACK": 5.06, "SPY": 4.07, "RECYCLE": 4.80, "TRANSPORT": 4.12},
        },
        "spy_budget_24h": {"unspied": 0, "respy": 0, "discovery_spies_1h": 0},
    }


def _planet(
    pid: int,
    coords: str,
    name: str,
    *,
    ships: dict[str, int] | None = None,
    fleet_base: int = 13,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=60,
        fields_max=300,
        energy=EnergyBalance(produced=6_000, used=3_000),
        buildings={"b1": 10, "b2": 10, "b3": 10, "b4": 10, "b7": 10, "b8": 12, "b9": 12, "b10": fleet_base},
        resources=Resources(500_000, 500_000, 500_000, 500_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships=dict(ships or {}),
    )


def _raid_target(
    coords: str,
    *,
    owner: str = "InactiveTarget",
    is_spacia: bool = False,
    last_scanned_ts: float = NOW_DAY - 12 * 3600.0,
    last_spied_ts: float = 0.0,
    loot_each: int = 0,
) -> dict[str, object]:
    return {
        "coords": coords,
        "owner": "Spacia" if is_spacia else owner,
        "planet_name": "Spacia" if is_spacia else owner,
        "status_color": "yellow",
        "is_inactive": True,
        "is_spacia": is_spacia,
        "has_debris": False,
        "last_scanned_ts": last_scanned_ts,
        "last_spied_ts": last_spied_ts,
        "has_spy_intel": last_spied_ts > 0.0,
        "pig_iron": loot_each,
        "metal": loot_each,
        "kryptonite": loot_each,
        "spice": loot_each,
        "fleet": {},
        "defense": {},
    }


def _live_like_state(
    *,
    raid_targets: tuple[dict[str, object], ...],
    raid_stats: dict[str, object] | None = None,
    alerts: tuple[FleetAlert, ...] = (),
    queues: tuple[QueueJob, ...] = (),
    probe_slots_in_flight: int = 0,
) -> GameState:
    p_spy = _planet(12476, "02:380:06", "SpyOrigin", ships={"s10": 851, "s3": 120}, fleet_base=13)
    p_atk = _planet(12485, "02:381:05", "Raider1", ships={"s3": 300}, fleet_base=16)
    p_atk2 = _planet(12487, "02:381:07", "Raider2", ships={"s3": 200}, fleet_base=13)
    p_atk3 = _planet(12488, "02:381:08", "Raider3", ships={"s3": 200}, fleet_base=13)
    probe_queues = tuple(
        QueueJob("fleet", f"Transport -> 02:380:12 {i}", remaining_seconds=600.0, origin_coords="02:380:06")
        for i in range(probe_slots_in_flight)
    )
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW_DAY,
        active_planet_id=12476,
        planets=(p_spy, p_atk, p_atk2, p_atk3),
        researches={"r4": 12, "r5": 11, "r6": 11, "r15": 1},
        active_queues=(*probe_queues, *queues),
        fleet_alerts=alerts,
        raid_targets=raid_targets,
        raid_stats=raid_stats if raid_stats is not None else _active_open_price_stats(),
    )


def _live_cfg(**overrides: object) -> StrategyConfig:
    base = StrategyConfig(
        planner_mode="ai_planner",
        allow_raids=True,
        allow_galaxy_scan=True,
        allow_transport=False,
        allow_research=False,
        allow_shipyard=False,
        allow_colonize=False,
        reserved_spy_slots=1,
        spy_reserved_slots_only=True,
        discovery_spies_per_hour=10,
        discovery_max_scan_age_hours=24,
        inactive_raid_stage="off",
        operator_quiet_hours_utc="03:00-13:30",
        open_price_night_pricing=False,
    )
    return replace(base, **overrides) if overrides else base


def test_game_stats_02_121_03_discovery_spy_competes_inside_p2_raid_band_not_dead_last() -> None:
    """Reproduce `@game-stats` (#1807): `02:121:03` executable vs 12 `P2 ATTACK`s ranks by EV/browser-s."""
    # Exact spread of 12 spied raids matching live PG: 6 high-yield raids + 6 weak tail raids.
    strong_specs = [
        ("02:156:07", 20_750_000),  # long RT jackpot
        ("02:379:10", 3_500_000),  # close
        ("02:378:09", 2_200_000),  # close
        ("02:375:05", 1_800_000),
        ("02:370:04", 1_600_000),
        ("02:360:04", 1_500_000),
    ]
    tail_specs = [
        ("02:194:10", 500_000),
        ("02:225:16", 320_000),
        ("02:120:09", 210_000),
        ("02:239:01", 185_000),
        ("02:089:15", 150_000),
        ("02:192:06", 145_000),
    ]
    fresh_spied_ts = NOW_DAY - 1_800.0
    targets = [
        _raid_target("02:121:03", owner="Frostedshot", last_spied_ts=0.0),
        _raid_target("02:121:04", owner="Frostedshot", last_spied_ts=0.0),
        *(
            _raid_target(c, owner=f"Strong{i}", is_spacia=False, last_spied_ts=fresh_spied_ts, loot_each=loot)
            for i, (c, loot) in enumerate(strong_specs)
        ),
        *(
            _raid_target(c, owner="Spacia", is_spacia=True, last_spied_ts=fresh_spied_ts, loot_each=loot)
            for c, loot in tail_specs
        ),
    ]
    scanned = {"02:121": NOW_DAY - 12 * 3600.0}
    st = _live_like_state(raid_targets=tuple(targets))
    cfg = _live_cfg()

    actions = plan_actions(st, config=cfg, scanned_systems=scanned, now_ts=NOW_DAY)
    exec_attacks = [a for a in actions if a.executable_now and a.kind == "ATTACK"]
    exec_spies = [a for a in actions if a.executable_now and a.kind == "SPY"]
    held_spies = [a for a in actions if not a.executable_now and a.kind == "SPY"]

    assert len(exec_attacks) == 12
    assert len(exec_spies) == 1
    spy_02_121_03 = exec_spies[0]
    assert "02:121:03" in spy_02_121_03.target_name
    assert "before raiding" in spy_02_121_03.reason
    assert "res/h)" in spy_02_121_03.reason
    assert is_ranked_discovery_spy(spy_02_121_03) is True
    assert p2_value_sort_key(spy_02_121_03, state=st) is not None
    assert any("02:121:04" in a.target_name and "reserved slot" in a.reason.lower() for a in held_spies)

    ordered: list[PlannedAction] = []
    attempted: set[tuple[str, int, int | None, int | None, str]] = set()
    ready_pool = [a for a in actions if a.executable_now]
    while (nxt := pick_next_ready_action(ready_pool, attempted, set(), is_ai_planner=True, state=st)) is not None:
        ordered.append(nxt)
        attempted.add(action_dedup_key(nxt))

    spy_pos = ordered.index(spy_02_121_03)
    attack_positions = [ordered.index(a) for a in ordered if a.kind == "ATTACK"]
    assert min(attack_positions) < spy_pos < max(attack_positions)
    spy_rph = unified_high_value_fleet_rph(spy_02_121_03, state=st)
    assert spy_rph is not None and spy_rph > 0.0
    spy_vbs = value_per_browser_second(spy_rph, "SPY", state=st)
    for atk in ordered[:spy_pos]:
        if atk.kind == "ATTACK":
            atk_rph = unified_high_value_fleet_rph(atk, state=st)
            assert atk_rph is not None
            assert value_per_browser_second(atk_rph, "ATTACK", state=st) >= spy_vbs - 1e-9
    for atk in ordered[spy_pos + 1 :]:
        if atk.kind == "ATTACK":
            atk_rph = unified_high_value_fleet_rph(atk, state=st)
            assert atk_rph is not None
            assert value_per_browser_second(atk_rph, "ATTACK", state=st) <= spy_vbs + 1e-9


def test_nearby_discovery_spy_outranks_far_discovery_spy_by_ev_per_browser_second() -> None:
    st = _live_like_state(
        raid_targets=(
            _raid_target("02:381:01", is_spacia=True, last_spied_ts=0.0),
            _raid_target("02:020:01", is_spacia=True, last_spied_ts=0.0),
        ),
    )
    cfg = _live_cfg(reserved_spy_slots=2)
    actions = plan_actions(
        st,
        config=cfg,
        scanned_systems={"02:381": NOW_DAY - 3600.0, "02:020": NOW_DAY - 3600.0},
        now_ts=NOW_DAY,
    )
    near_spy = next(a for a in actions if a.kind == "SPY" and "02:381:01" in a.target_name)
    far_spy = next(a for a in actions if a.kind == "SPY" and "02:020:01" in a.target_name)
    assert near_spy.executable_now and far_spy.executable_now
    assert ai_tick_rank_key(near_spy, set(), state=st) < ai_tick_rank_key(far_spy, set(), state=st)


def test_respy_of_clear_target_stays_at_bottom_and_pre_raid_safety_stays_tier2() -> None:
    st = _live_like_state(
        raid_targets=(
            # Stale (>4h) already-clear Spacia -> refresh spy must stay at the bottom (`tier = 3`).
            _raid_target("02:010:09", is_spacia=True, last_spied_ts=NOW_DAY - 6 * 3600.0, loot_each=500_000),
            # Fresh weak raid (`tier = 2` P2 ATTACK) that must outrank a re-spy of a clear target.
            _raid_target("02:192:06", is_spacia=True, last_spied_ts=NOW_DAY - 1_200.0, loot_each=140_000),
        ),
    )
    cfg = _live_cfg()
    actions = plan_actions(st, config=cfg, scanned_systems={"02:010": NOW_DAY - 3600.0}, now_ts=NOW_DAY)
    respy = next(a for a in actions if a.kind == "SPY" and "02:010:09" in a.target_name)
    weak_atk = next(a for a in actions if a.kind == "ATTACK" and "02:192:06" in a.target_name)

    assert "refresh stale intel" in respy.reason.lower()
    assert is_ranked_discovery_spy(respy) is False
    assert action_value_tier(respy) == 3
    assert ai_tick_rank_key(weak_atk, set(), state=st) < ai_tick_rank_key(respy, set(), state=st)

    waiting_raid = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=12485,
        planet_coords="02:381:05",
        target_name="[02:360:07] GuardedTarget",
        reason="Waiting on fresh safety spy",
        executable_now=False,
    )
    safety_spy = PlannedAction(
        priority="P1",
        kind="SPY",
        planet_id=12476,
        planet_coords="02:380:06",
        target_name="[02:360:07] GuardedTarget",
        reason="Verify defenses before launch",
        executable_now=True,
    )
    wait_coords = collect_waiting_raid_coords([waiting_raid, safety_spy, respy])
    assert is_pre_raid_safety_spy(safety_spy, waiting_raid_coords=wait_coords) is True
    assert action_value_tier(safety_spy, waiting_raid_coords=wait_coords) == 2
    assert is_ranked_discovery_spy(safety_spy) is False
    assert ai_tick_rank_key(safety_spy, set(), waiting_raid_coords=wait_coords, state=st) < ai_tick_rank_key(
        respy, set(), waiting_raid_coords=wait_coords, state=st
    )


def test_no_change_for_bot_with_no_raid_targets() -> None:
    """A bot with `raid_targets=()` keeps identical plan output and `tier=3` ordering."""
    home = _planet(101, "02:380:12", "Homeworld", ships={"s10": 10, "s3": 5, "s8": 1}, fleet_base=5)
    st_no_raids = GameState(
        universe_id=31,
        user_id=1,
        nickname="Builder",
        timestamp=NOW_DAY,
        active_planet_id=101,
        planets=(home,),
        researches={"r4": 8, "r5": 8, "r6": 8},
        raid_targets=(),
        raid_stats=_active_open_price_stats(),
    )
    cfg = _live_cfg(allow_galaxy_scan=True, allow_colonize=True)
    plan = plan_actions(st_no_raids, config=cfg, scanned_systems={"02:380": NOW_DAY - 60.0}, now_ts=NOW_DAY)

    assert not any(is_ranked_discovery_spy(a) for a in plan)
    colony_spy = PlannedAction(
        priority="P1",
        kind="SPY",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="02:380:04 (free slot)",
        reason="Probe uninhabited colony slot",
        executable_now=True,
    )
    assert is_ranked_discovery_spy(colony_spy) is False
    assert action_value_tier(colony_spy) == 3
    assert ai_tick_rank_key(colony_spy, set(), state=st_no_raids) == (3, 1, 0, 0.0, 0)

    # Also verify allow_raids=False emits no EV-promoted SPY even with an unspied target present.
    st_disabled = _live_like_state(raid_targets=(_raid_target("02:121:03", is_spacia=True, last_spied_ts=0.0),))
    plan_disabled = plan_actions(
        st_disabled,
        config=_live_cfg(allow_raids=False),
        scanned_systems={"02:121": NOW_DAY - 3600.0},
        now_ts=NOW_DAY,
    )
    spies_disabled = [a for a in plan_disabled if a.kind == "SPY"]
    assert all(not is_ranked_discovery_spy(a) and action_value_tier(a) == 3 for a in spies_disabled)


def test_open_price_cap_quiet_reserved_and_hostile_guards_still_hold_discovery_spy() -> None:
    tgt = (_raid_target("02:121:03", owner="Frostedshot", is_spacia=False, last_spied_ts=0.0),)
    scanned = {"02:121": NOW_DAY - 3600.0}

    # 1. Failing open_price holds SPY
    st_low_ev = _live_like_state(
        raid_targets=tgt,
        raid_stats=_active_open_price_stats(day_spy=50_000.0, avg_loot_wtd=80_000.0, unspied_conv=0.25),
    )
    p_low = plan_actions(st_low_ev, config=_live_cfg(), scanned_systems=scanned, now_ts=NOW_DAY)
    spy_low = next(a for a in p_low if a.kind == "SPY" and "02:121:03" in a.target_name)
    assert spy_low.executable_now is False
    assert "[Hold: open price" in spy_low.reason
    assert is_ranked_discovery_spy(spy_low) is False

    # 2. discovery_spies_per_hour cap exhausted holds SPY
    stats_capped = _active_open_price_stats()
    stats_capped["spy_budget_24h"] = {"unspied": 10, "respy": 0, "discovery_spies_1h": 10}
    p_cap = plan_actions(
        _live_like_state(raid_targets=tgt, raid_stats=stats_capped),
        config=_live_cfg(discovery_spies_per_hour=10),
        scanned_systems=scanned,
        now_ts=NOW_DAY,
    )
    spy_cap = next(a for a in p_cap if a.kind == "SPY" and "02:121:03" in a.target_name)
    assert spy_cap.executable_now is False
    assert "Discovery cap" in spy_cap.reason
    assert is_ranked_discovery_spy(spy_cap) is False

    # 3. Quiet hours active holds SPY
    now_quiet = datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc).timestamp()
    st_quiet = _live_like_state(
        raid_targets=(_raid_target("02:121:03", last_scanned_ts=now_quiet - 3600.0, last_spied_ts=0.0),),
    )
    st_quiet = replace(st_quiet, timestamp=now_quiet)
    p_quiet = plan_actions(
        st_quiet, config=_live_cfg(), scanned_systems={"02:121": now_quiet - 3600.0}, now_ts=now_quiet
    )
    spy_quiet = next(a for a in p_quiet if a.kind == "SPY" and "02:121:03" in a.target_name)
    assert spy_quiet.executable_now is False
    assert "Quiet hours" in spy_quiet.reason
    assert is_ranked_discovery_spy(spy_quiet) is False

    # 4. reserved_spy_slots exhausted (`1/1` in flight) holds SPY
    in_flight_spy = QueueJob(
        "fleet",
        "Spy -> [02:121:05]",
        detail="Outbound · 1 Spy probe",
        origin_coords="02:380:06",
        remaining_seconds=300.0,
    )
    p_res = plan_actions(
        _live_like_state(raid_targets=tgt, queues=(in_flight_spy,)),
        config=_live_cfg(),
        scanned_systems=scanned,
        now_ts=NOW_DAY,
    )
    spy_res = next(a for a in p_res if a.kind == "SPY" and "02:121:03" in a.target_name)
    assert spy_res.executable_now is False
    assert "reserved slot" in spy_res.reason.lower()
    assert is_ranked_discovery_spy(spy_res) is False

    # 5. Hostile alert on probe origin holds SPY (`hostile_locked_fleet_actions`)
    alert = FleetAlert(
        mission="ATTACK",
        hostile=True,
        summary="Enemy Attack -> [02:380:06]",
        target_coords="02:380:06",
        target_name="SpyOrigin",
        remaining_seconds=600.0,
        arrival_ts=NOW_DAY + 600.0,
        source="fadata",
    )
    st_hostile = _live_like_state(raid_targets=tgt, alerts=(alert,))
    p_hostile = plan_actions(
        st_hostile,
        config=_live_cfg(),
        scanned_systems=scanned,
        now_ts=NOW_DAY,
    )
    spies_hostile = [a for a in p_hostile if a.kind == "SPY" and "02:121:03" in a.target_name]
    assert all(not a.executable_now and not is_ranked_discovery_spy(a) for a in spies_hostile)
