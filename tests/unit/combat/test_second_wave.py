"""Unit tests for `second-wave`: knee stop, mine refill, Wave-2 ranking, bash arrival caps, and ±365d invariance."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from backend.combat.raid_fleet import select_raid_fleet
from backend.combat.simulator import CombatReport
from backend.core.action_priority import ai_tick_rank_key, extract_attack_rph
from backend.core.catalog.formulas import blast_furnace_pig_iron_used, mine_production_per_hour
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.core.raid_ships import parse_raid_fleet_note
from backend.planner.heuristics import plan_actions, plan_fleet_and_attack_actions

_BERLIN = ZoneInfo("Europe/Berlin")
_RESEARCH = {"r4": 10, "r5": 10, "r6": 12, "r8": 4, "r9": 4, "r10": 4}
_W_LOW_PIG = {"pig_iron": 0.05, "metal": 1.0, "kryptonite": 0.05, "spice": 0.02}
_W_STARBASE = {"pig_iron": 0.0, "metal": 1.0, "kryptonite": 0.093, "spice": 0.02}


def _colony(
    pid: int,
    coords: str,
    *,
    ships: dict[str, int],
    b10: int = 8,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Colony-{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=60,
        fields_max=300,
        resources=Resources(50_000, 50_000, 50_000, 50_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(5_000, 2_000),
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 10, "b9": 10, "b10": b10},
        ships=ships,
    )


def _raid_cfg(*, allow_pvp: bool = False) -> StrategyConfig:
    return StrategyConfig(
        planner_mode="priority",
        allow_multi_planet=True,
        allow_raids=True,
        allow_galaxy_scan=False,
        allow_colonize=False,
        allow_transport=False,
        allow_shipyard=False,
        allow_pvp_in_az=allow_pvp,
        reserved_spy_slots=0,
        raid_min_loot_spice_eq=0.0,
        attack_min_res_per_hour=0.0,
        flight_page_cost_enabled=False,
        harvest_floor_r_hi_share=0.0,
        harvest_floor_raid_share=0.0,
    )


def test_select_raid_fleet_knee_stop_and_neutral_immunity() -> None:
    # Stock: 50% plunder => avail = (3,000,000 P, 500,000 M, 50,000 K, 25,000 S) -> sum 3,575,000.
    # Saturation knee of (M, K, S): cap = 25k*4 + (50k-25k)*3 + (500k-50k)*2 = 1,075,000 (~5x s3 = 1.25M).
    # Past 1.25M, extra s3 hulls carry ONLY Pig iron at 0.05 M_eq/cap.
    rep = CombatReport(
        target_coords="02:303:03",
        resources=Resources(pig_iron=6_000_000, metal=1_000_000, kryptonite=100_000, spice=50_000),
        is_spacia=True,
    )
    docked = {"s3": 20}
    full = select_raid_fleet(
        docked, rep, "02:380:12", "02:303:03", researches=_RESEARCH, plunder_percent=50, resource_weights=_W_LOW_PIG
    )
    knee_35 = select_raid_fleet(
        docked,
        rep,
        "02:380:12",
        "02:303:03",
        researches=_RESEARCH,
        plunder_percent=50,
        resource_weights=_W_LOW_PIG,
        min_marginal_loot_per_cap=0.35,
    )
    knee_10 = select_raid_fleet(
        docked,
        rep,
        "02:380:12",
        "02:303:03",
        researches=_RESEARCH,
        plunder_percent=50,
        resource_weights=_W_LOW_PIG,
        min_marginal_loot_per_cap=0.10,
    )
    assert full["s3"] >= 14
    # At 4x s3 (1.0M cap), 462.5k of 500k Metal is already loaded; hull #5 earns only 0.158 M_eq/cap
    # (> 0.10 so knee_10 takes it, < 0.35 so knee_35 stops at 4x s3).
    assert knee_10 == {"s3": 5}
    assert knee_35 == {"s3": 4}

    # Neutral `resource_weights=None` OR explicit 1:1:1:1 neutral dict completely ignores `min_marginal_loot_per_cap`.
    neutral_default = select_raid_fleet(docked, rep, "02:380:12", "02:303:03", researches=_RESEARCH, plunder_percent=50)
    neutral_with_opp = select_raid_fleet(
        docked,
        rep,
        "02:380:12",
        "02:303:03",
        researches=_RESEARCH,
        plunder_percent=50,
        min_marginal_loot_per_cap=0.90,
    )
    neutral_map_with_opp = select_raid_fleet(
        docked,
        rep,
        "02:380:12",
        "02:303:03",
        researches=_RESEARCH,
        plunder_percent=50,
        resource_weights={"pig_iron": 1.0, "metal": 1.0, "kryptonite": 1.0, "spice": 1.0},
        min_marginal_loot_per_cap=0.90,
    )
    assert neutral_default == neutral_with_opp == neutral_map_with_opp == {"s3": 15}


def test_mine_and_blast_furnace_refill_since_spy_with_storage_caps() -> None:
    now = datetime(2026, 11, 25, 19, 0, tzinfo=_BERLIN).timestamp()
    # Spied 4h ago with 0 Metal; has Pig mine L28, Blast furnace L18 (2:1 Pig -> Metal, NO Mining tech),
    # and Metal warehouse L10 (102.4M cap >> 4h prod). Neutral mode adds zero refill.
    buildings = {"1": 28, "2": 18, "3": 24, "4": 18, "11": 10, "12": 10, "13": 10, "14": 10}
    target = {
        "coords": "02:380:15",
        "owner": "Spacia",
        "planet_name": "Spacia Mine",
        "is_spacia": True,
        "is_inactive": True,
        "status_color": "yellow",
        "last_spied_ts": now - 4 * 3600.0,
        "resources": {"pig_iron": 400_000, "metal": 0, "kryptonite": 0, "spice": 0},
        "buildings": buildings,
    }
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now,
        planets=(_colony(101, "02:380:12", ships={"s3": 4}),),
        active_planet_id=101,
        researches=dict(_RESEARCH),
        specs={"fleeter": 2},
        raid_targets=(target,),
    )
    cfg = _raid_cfg()
    acts_neutral = [a for a in plan_fleet_and_attack_actions(st, config=cfg, now_ts=now) if a.kind == "ATTACK"]
    acts_sb = [
        a
        for a in plan_fleet_and_attack_actions(st, config=cfg, now_ts=now, resource_weights=_W_STARBASE)
        if a.kind == "ATTACK"
    ]
    assert len(acts_neutral) >= 1 and len(acts_sb) >= 1
    # Blast furnace L18 hourly Metal > 0; check BF rate matches exact catalog 2:1 formula.
    bf_m_h = mine_production_per_hour(2, 18)
    assert bf_m_h * 2.0 == blast_furnace_pig_iron_used(18)
    # Neutral mode saw zero Metal (400k Pig only -> max 200k plunder = 1x s3),
    # while live weights with refill saw Metal + K + S produced over 4h+flight and upgraded cargo hull count.
    assert parse_raid_fleet_note(acts_neutral[0].reason) == {"s3": 1}
    assert parse_raid_fleet_note(acts_sb[0].reason)["s3"] >= 1
    assert "~" in acts_sb[0].reason


def test_wave_2_ranked_by_meq_per_slot_hour_and_neutral_unchanged() -> None:
    now = datetime(2026, 11, 25, 19, 0, tzinfo=_BERLIN).timestamp()
    p1 = _colony(101, "02:380:12", ships={"s3": 30}, b10=10)
    p2 = _colony(102, "02:380:13", ships={"s3": 30}, b10=10)
    # Near high-Metal Spacia A (`02:381:02`): 5M Metal, 500k K, 200k S. Wave 2 still yields > 1.2M Metal fast!
    sp_near = {
        "coords": "02:381:02",
        "owner": "Spacia",
        "planet_name": "Spacia NearRich",
        "is_spacia": True,
        "is_inactive": True,
        "status_color": "yellow",
        "last_spied_ts": now - 60.0,
        "resources": {"pig_iron": 6_000_000, "metal": 5_000_000, "kryptonite": 400_000, "spice": 200_000},
    }
    # Distant low-Metal Spacia B (`02:100:05`): much lower M_eq/slot-h than Spacia A Wave 2.
    sp_far = {
        "coords": "02:100:05",
        "owner": "Spacia",
        "planet_name": "Spacia FarTiny",
        "is_spacia": True,
        "is_inactive": True,
        "status_color": "yellow",
        "last_spied_ts": now - 60.0,
        "resources": {"pig_iron": 500_000, "metal": 220_000, "kryptonite": 50_000, "spice": 20_000},
    }
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now,
        planets=(p1, p2),
        active_planet_id=101,
        researches=dict(_RESEARCH),
        specs={"fleeter": 2},
        raid_targets=(sp_near, sp_far),
    )
    cfg = _raid_cfg()

    # Neutral `resource_weights=None`, explicit 1:1:1:1, and uniform 2.5:2.5:2.5:2.5 produce identical Wave 1 only.
    neutral_dict = {"pig_iron": 1.0, "metal": 1.0, "kryptonite": 1.0, "spice": 1.0}
    uniform_scaled = {"pig_iron": 2.5, "metal": 2.5, "kryptonite": 2.5, "spice": 2.5}
    sp_near_bld = {**sp_near, "buildings": {"1": 28, "2": 18, "3": 24, "4": 18, "11": 10, "12": 10}}
    st_bld = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now,
        planets=(p1, p2),
        active_planet_id=101,
        researches=dict(_RESEARCH),
        specs={"fleeter": 2},
        raid_targets=(sp_near_bld, sp_far),
    )
    plan_none = plan_actions(st_bld, config=cfg, now_ts=now)
    plan_uniform = plan_actions(st_bld, config=cfg, now_ts=now, resource_weights=neutral_dict)
    plan_scaled = plan_actions(st_bld, config=cfg, now_ts=now, resource_weights=uniform_scaled)
    assert plan_none == plan_uniform
    atks_neutral = [a for a in plan_none if a.kind == "ATTACK" and a.executable_now]
    atks_scaled = [a for a in plan_scaled if a.kind == "ATTACK" and a.executable_now]
    assert [a.target_level for a in atks_neutral] == [None, None]
    assert [(a.planet_id, a.target_name, a.target_level) for a in atks_scaled] == [
        (a.planet_id, a.target_name, a.target_level) for a in atks_neutral
    ]
    assert len({a.target_name.split()[0] for a in atks_neutral}) == 2

    # Starbase weights: Spacia A emits Wave 1 (None) AND Wave 2 (target_level=2), ranked BEFORE un-hit FarTiny.
    atks_sb = [
        a
        for a in plan_actions(st, config=cfg, now_ts=now, resource_weights=_W_STARBASE)
        if a.kind == "ATTACK" and a.executable_now
    ]
    a_waves = [a for a in atks_sb if a.target_name.startswith("02:381:02")]
    far_idx = next(i for i, a in enumerate(atks_sb) if a.target_name.startswith("02:100:05"))
    w2_idx = next(i for i, a in enumerate(atks_sb) if a.target_name.startswith("02:381:02") and a.target_level == 2)
    assert len(a_waves) >= 2
    assert any(a.target_level is None for a in a_waves)
    assert any(a.target_level == 2 and "[Wave 2]" in a.reason for a in a_waves)
    assert w2_idx < far_idx


def test_knee_saves_hulls_for_wave_2_when_hulls_are_scarce() -> None:
    now = datetime(2026, 11, 25, 19, 0, tzinfo=_BERLIN).timestamp()
    # Colony has only 8x s3 (2.0M cargo), 6 open slots. Spacia: 50% plunder => avail (2.5M P, 500k M, 50k K, 25k S).
    # Knee of Wave 1 sits at 5x s3 (1.25M cap, capturing ~100% of Metal+K+S). Without knee trim, Wave 1 takes
    # all 8x s3 (`+0.75M Pig` tail at 0.05 M_eq/cap) and leaves 0 hulls for Wave 2 (`250k M`).
    p1 = _colony(101, "02:380:12", ships={"s3": 8}, b10=6)
    sp = {
        "coords": "02:381:02",
        "owner": "Spacia",
        "planet_name": "Spacia Knee",
        "is_spacia": True,
        "is_inactive": True,
        "status_color": "yellow",
        "last_spied_ts": now - 60.0,
        "resources": {"pig_iron": 5_000_000, "metal": 1_000_000, "kryptonite": 100_000, "spice": 50_000},
    }
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now,
        planets=(p1,),
        active_planet_id=101,
        researches=dict(_RESEARCH),
        specs={"fleeter": 2},
        raid_targets=(sp,),
    )
    cfg = _raid_cfg()
    atks = [
        a
        for a in plan_fleet_and_attack_actions(st, config=cfg, now_ts=now, resource_weights=_W_LOW_PIG)
        if a.kind == "ATTACK" and a.executable_now
    ]
    assert len(atks) >= 2 and any(a.target_level == 2 for a in atks)
    w1_ships = parse_raid_fleet_note(atks[0].reason)["s3"]
    later_ships = sum(parse_raid_fleet_note(a.reason)["s3"] for a in atks[1:])
    assert atks[0].target_level is None and w1_ships <= 5
    assert later_ships >= 3
    assert w1_ships + later_ships <= 8


def test_bash_limits_arrival_indexed_across_waves_and_exempt_yellow() -> None:
    now = datetime(2026, 11, 25, 19, 0, tzinfo=_BERLIN).timestamp()
    sp = {
        "coords": "02:381:02",
        "owner": "Spacia",
        "planet_name": "Spacia Capped",
        "is_spacia": True,
        "is_inactive": True,
        "status_color": "yellow",
        "last_spied_ts": now - 60.0,
        "resources": {"pig_iron": 10_000_000, "metal": 10_000_000, "kryptonite": 2_000_000, "spice": 1_000_000},
    }
    active_pvp = {
        "coords": "02:381:03",
        "owner": "Rival",
        "planet_name": "Rival Planet",
        "is_spacia": False,
        "is_inactive": False,
        "status_color": "light_red",
        "last_spied_ts": now - 60.0,
        "resources": {"pig_iron": 8_000_000, "metal": 8_000_000, "kryptonite": 1_000_000, "spice": 500_000},
    }
    in_flight = QueueJob(
        category="fleet",
        name="Attack Spacia 02:381:02",
        remaining_seconds=900.0,
        finish_ts=now + 900.0,
        origin_coords="02:380:12",
    )
    history = [
        {"target_coords": "02:381:02", "attacked_ts": now - 3600.0, "arrival_ts": now - 1800.0},
        {"target_coords": "02:381:02", "attacked_ts": now - 900.0, "arrival_ts": now + 900.0},
    ]

    # 1) Tier-0 Spacia limit = 3/24h: 2 active (1 landed + 1 in flight) => only 1 new wave (#3) allowed.
    st_t0 = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now,
        planets=(_colony(101, "02:380:12", ships={"s3": 40}, b10=10),),
        active_planet_id=101,
        researches=dict(_RESEARCH),
        specs={},
        active_queues=(in_flight,),
        raid_targets=(sp,),
        raid_stats={"history": history},
    )
    atks_t0 = [
        a
        for a in plan_fleet_and_attack_actions(st_t0, config=_raid_cfg(), now_ts=now, resource_weights=_W_STARBASE)
        if a.kind == "ATTACK" and a.executable_now
    ]
    assert len(atks_t0) == 1

    # 2) Fleeter-2 limit = 4/24h: 2 active => at most 2 new waves (#3, #4), never a 5th hit!
    st_f2 = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now,
        planets=(_colony(101, "02:380:12", ships={"s3": 80}, b10=10),),
        active_planet_id=101,
        researches=dict(_RESEARCH),
        specs={"fleeter": 2},
        active_queues=(in_flight,),
        raid_targets=(sp,),
        raid_stats={"history": history},
    )
    atks_f2 = [
        a
        for a in plan_fleet_and_attack_actions(st_f2, config=_raid_cfg(), now_ts=now, resource_weights=_W_STARBASE)
        if a.kind == "ATTACK" and a.executable_now
    ]
    assert len(atks_f2) == 2 and {a.target_level for a in atks_f2} == {None, 2}

    # 3) Active light_red planet stops cleanly at 3/24h under Fleeter-2 too.
    st_pvp = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now,
        planets=(_colony(101, "02:380:12", ships={"s3": 60}, b10=10),),
        active_planet_id=101,
        researches=dict(_RESEARCH),
        specs={"fleeter": 2},
        raid_targets=(active_pvp,),
    )
    atks_pvp = [
        a
        for a in plan_fleet_and_attack_actions(
            st_pvp, config=_raid_cfg(allow_pvp=True), now_ts=now, resource_weights=_W_STARBASE
        )
        if a.kind == "ATTACK" and a.executable_now
    ]
    assert len(atks_pvp) == 3 and {a.target_level for a in atks_pvp} == {None, 2, 3}


def test_clock_shift_365d_invariance() -> None:
    base_now = datetime(2026, 11, 25, 19, 0, tzinfo=_BERLIN).timestamp()

    def _run(offset_s: float) -> list[tuple[str, int | None, dict[str, int]]]:
        t = base_now + offset_s
        sp = {
            "coords": "02:381:02",
            "owner": "Spacia",
            "planet_name": "Spacia Clock",
            "is_spacia": True,
            "is_inactive": True,
            "status_color": "yellow",
            "last_spied_ts": t - 3 * 3600.0,
            "resources": {"pig_iron": 6_000_000, "metal": 4_000_000, "kryptonite": 400_000, "spice": 100_000},
            "buildings": {"1": 28, "2": 18, "3": 24, "4": 18, "11": 10, "12": 10, "13": 10, "14": 10},
        }
        st = GameState(
            universe_id=31,
            user_id=1,
            nickname="Cmdr",
            timestamp=t,
            planets=(
                _colony(101, "02:380:12", ships={"s3": 20}, b10=8),
                _colony(102, "02:380:13", ships={"s3": 20}, b10=8),
            ),
            active_planet_id=101,
            researches=dict(_RESEARCH),
            specs={"fleeter": 2},
            raid_targets=(sp,),
            raid_stats={"history": [{"target_coords": "02:381:02", "attacked_ts": t - 1800.0}]},
        )
        acts = [
            a
            for a in plan_fleet_and_attack_actions(st, config=_raid_cfg(), now_ts=t, resource_weights=_W_STARBASE)
            if a.kind == "ATTACK" and a.executable_now
        ]
        return [(a.target_name, a.target_level, parse_raid_fleet_note(a.reason)) for a in acts]

    ref = _run(0.0)
    assert len(ref) >= 2 and any(lvl == 2 for _tn, lvl, _ships in ref)
    assert _run(365.0 * 86400.0) == ref
    assert _run(-365.0 * 86400.0) == ref


def test_causal_wave_order_preserved_when_spice_drain_raises_wave_2_concentration() -> None:
    now = datetime(2026, 11, 25, 19, 0, tzinfo=_BERLIN).timestamp()
    # Spice/Kry-heavy stock causes Wave 1 to exhaust low-weight Pig/Spice before Wave 2/3 hit richer Metal share;
    # Wave 1 MUST stay strictly ahead of Wave 2 -> Wave 3 across both planner sort and Commander ai_tick_rank_key.
    sp = {
        "coords": "02:273:06",
        "owner": "Spacia",
        "planet_name": "Spacia KrySpice",
        "is_spacia": True,
        "is_inactive": True,
        "status_color": "yellow",
        "last_spied_ts": now - 120.0,
        "resources": {"pig_iron": 3_634_028, "metal": 12_717_175, "kryptonite": 14_837_070, "spice": 8_084_433},
    }
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now,
        planets=(
            _colony(101, "02:381:07", ships={"s3": 60}, b10=14),
            _colony(102, "02:381:08", ships={"s3": 60}, b10=14),
            _colony(103, "02:381:10", ships={"s3": 60}, b10=14),
        ),
        active_planet_id=101,
        researches=dict(_RESEARCH),
        specs={"fleeter": 2},
        raid_targets=(sp,),
    )
    atks = [
        a
        for a in plan_fleet_and_attack_actions(st, config=_raid_cfg(), now_ts=now, resource_weights=_W_LOW_PIG)
        if a.kind == "ATTACK" and a.executable_now
    ]
    assert [a.target_level for a in atks[:3]] == [None, 2, 3]
    rphs = [extract_attack_rph(a) for a in atks[:3]]
    assert rphs[0] > rphs[1] > rphs[2]
    cmd_ordered = sorted(atks[:3], key=lambda a: ai_tick_rank_key(a, set()))
    assert [a.target_level for a in cmd_ordered] == [None, 2, 3]
