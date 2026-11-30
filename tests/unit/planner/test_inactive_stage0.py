"""Unit tests for Stage-0 Gal-2 undefended inactive raids, net floor, and harvest/Spacia ranking."""

from __future__ import annotations

from backend.core.config import StrategyConfig
from backend.core.escape_fuel import estimate_escape_fuel_spice
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.planner.heuristics import plan_actions

NOW = 1_795_400_000.0
DAY_NOW = NOW + 12.0 * 3600.0


def _planet(
    pid: int = 301,
    coords: str = "02:380:12",
    *,
    b10: int = 8,
    ships: dict[str, int] | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Colony-{pid}",
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=60,
        fields_max=320,
        resources=Resources(50_000, 50_000, 30_000, 40_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(1000, 400),
        buildings={"b1": 12, "b2": 10, "b3": 12, "b4": 10, "b5": 12, "b7": 6, "b9": 6, "b10": b10},
        ships=ships if ships is not None else {"s3": 20, "s10": 6, "s11": 10},
    )


def _stage0_cfg(**overrides: object) -> StrategyConfig:
    base = dict(
        planner_mode="priority",
        allow_multi_planet=True,
        allow_raids=True,
        inactive_raid_stage="stage0",
        allow_pvp_in_az=False,
        allow_galaxy_scan=True,
        allow_colonize=False,
        allow_transport=False,
        allow_shipyard=False,
        allow_research=False,
        allow_fleetsave=False,
        allow_free_building_upgrades=False,
        slot_yardstick_enabled=False,
        flight_page_cost_enabled=True,
        reserved_spy_slots=1,
    )
    base.update(overrides)
    return StrategyConfig(**base)  # type: ignore[arg-type]


def _target_row(
    coords: str,
    *,
    owner: str = "Farmer",
    status_color: str = "yellow",
    is_spacia: bool = False,
    pig: int = 120_000,
    metal: int = 100_000,
    krypt: int = 80_000,
    spice: int = 40_000,
    fleet: dict[str, int] | None = None,
    defense: dict[str, int] | None = None,
    defence_hidden: bool = False,
    has_debris: bool = False,
    debris_total: int = 0,
) -> dict[str, object]:
    return {
        "coords": coords,
        "owner": owner,
        "planet_name": f"Planet {coords}",
        "status_color": status_color,
        "is_inactive": status_color == "yellow",
        "is_spacia": is_spacia,
        "has_spy_intel": True,
        "last_spied_ts": NOW - 600.0,
        "last_scanned_ts": NOW - 600.0,
        "resources": {"pig_iron": pig, "metal": metal, "kryptonite": krypt, "spice": spice},
        "buildings": {"b1": 22, "b2": 18, "b3": 16, "b4": 14},
        "fleet": fleet or {},
        "defense": defense or {},
        "defence_hidden": defence_hidden,
        "has_debris": has_debris,
        "debris_total": debris_total,
        "debris_pig_iron": debris_total,
    }


def _page_cost_stats(
    *,
    page_price: int = 1500,
    est_atk_pages: float = 5.0,
    recycle_median_rph: float = 350_000.0,
    day_view_price: int = 14_000,
    night_view_price: int = 150_000,
    using_default_view_price: bool = True,
) -> dict[str, object]:
    return {
        "page_cost_economics": {
            "page_price_res": page_price,
            "using_default_price": False,
            "day_view_price_res": day_view_price,
            "night_view_price_res": night_view_price,
            "using_default_view_price": using_default_view_price,
            "quiet_bucket_window_utc": "00:00-08:00",
            "est_pages": {"ATTACK": est_atk_pages, "RECYCLE": 4.0},
            "sample_flights": {"ATTACK": 10, "RECYCLE": 20},
        },
        "slot_yardstick_recycle_median_rph_48h": recycle_median_rph,
    }


def test_stage0_allows_only_home_galaxy_undefended_zero_fleet_s3_only() -> None:
    hub = _planet(ships={"s1": 50, "s2": 30, "s3": 12, "s6": 20, "s10": 4})
    g2_clean = _target_row("02:381:05", owner="G2Clean")
    g2_defended = _target_row("02:203:08", owner="G2Defended", defense={"d11": 1}, pig=1_000_000)
    g2_fleet = _target_row("02:382:06", owner="G2Fleet", fleet={"s1": 2}, pig=1_000_000)
    g2_hidden = _target_row("02:383:07", owner="G2Hidden", defence_hidden=True, pig=1_000_000)
    g1_clean = _target_row("01:100:05", owner="G1Clean", pig=1_000_000)
    g4_clean = _target_row("04:100:05", owner="G4Clean", pig=1_000_000)
    active_pvp = _target_row("02:384:09", owner="ActivePvP", status_color="light_red", pig=1_000_000)

    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        planets=(hub,),
        active_planet_id=301,
        researches={"r4": 8, "r5": 8, "r6": 5, "r11": 5, "r12": 5, "r13": 5},
        raid_targets=(g2_clean, g2_defended, g2_fleet, g2_hidden, g1_clean, g4_clean, active_pvp),
        raid_stats=_page_cost_stats(recycle_median_rph=500_000.0),
    )
    actions = plan_actions(state, config=_stage0_cfg(), now_ts=NOW)
    attacks = [a for a in actions if a.kind == "ATTACK"]
    assert [a.target_name.split(" ")[0] for a in attacks] == ["02:381:05"]
    assert attacks[0].executable_now is True
    assert "x s3" in attacks[0].reason
    for combat_hull in ("x s1,", "x s2,", "x s6", "x s12", "x s13"):
        assert combat_hull not in attacks[0].reason


def test_stage0_requires_docked_transmitters_s3_not_small_or_large_transports() -> None:
    colony_no_s3 = _planet(ships={"s1": 100, "s2": 80, "s6": 20, "s10": 4})
    g2_clean = _target_row("02:381:05", pig=600_000)
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        planets=(colony_no_s3,),
        active_planet_id=301,
        researches={"r4": 8, "r5": 8, "r6": 5},
        raid_targets=(g2_clean,),
        raid_stats=_page_cost_stats(),
    )
    actions = plan_actions(state, config=_stage0_cfg(), now_ts=NOW)
    assert [a for a in actions if a.kind == "ATTACK"] == []


def test_stage0_enforces_page_price_plus_fuel_net_floor_and_bypasses_recycle_median_floor() -> None:
    hub = _planet(ships={"s3": 20, "s10": 4})
    # Distance 02:380:12 -> 02:050:05 requires substantial s3 fuel + 5 * 1500 = 7500 page cost.
    far_target = "02:050:05"
    fuel_1_s3 = estimate_escape_fuel_spice(
        {"s3": 1}, origin_coords=hub.coords, dest_coords=far_target, researches={"r4": 8, "r5": 8, "r6": 5}
    )
    page_cost = 5.0 * 1500.0
    net_floor = page_cost + fuel_1_s3

    # Tiny target: expected 50% plunder = 5,000 <= page_cost + fuel -> held!
    too_small = _target_row(far_target, owner="TooSmall", pig=10_000, metal=0, krypt=0, spice=0)
    # Profitable target: 200k stock -> 100k plunder > day_view_price (14k) & page_cost + fuel,
    # even when RPH (~30k/h) < recycle_median (400k/h)!
    mid_target = _target_row("02:381:05", owner="MidFarm", pig=200_000, metal=0, krypt=0, spice=0)
    assert 10_000 * 0.5 < net_floor
    assert 200_000 * 0.5 > page_cost + estimate_escape_fuel_spice(
        {"s3": 1}, origin_coords=hub.coords, dest_coords="02:381:05", researches={"r4": 8, "r5": 8, "r6": 5}
    )

    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=DAY_NOW,
        planets=(hub,),
        active_planet_id=301,
        researches={"r4": 8, "r5": 8, "r6": 5},
        raid_targets=(too_small, mid_target),
        raid_stats=_page_cost_stats(page_price=1500, est_atk_pages=5.0, recycle_median_rph=400_000.0),
    )
    actions = plan_actions(state, config=_stage0_cfg(), now_ts=DAY_NOW)
    exec_attacks = [a for a in actions if a.kind == "ATTACK" and a.executable_now]
    assert [a.target_name.split(" ")[0] for a in exec_attacks] == ["02:381:05"]

    # High page_price * est_atk (30k > 14k day_view_price) still holds a 50k stock (25k plunder) Stage-0 target!
    above_vp_below_pc = _target_row("02:381:06", owner="MidCost", pig=50_000, metal=0, krypt=0, spice=0)
    state_hi_pc = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=DAY_NOW,
        planets=(hub,),
        active_planet_id=301,
        researches={"r4": 8, "r5": 8, "r6": 5},
        raid_targets=(above_vp_below_pc, mid_target),
        raid_stats=_page_cost_stats(page_price=6_000, est_atk_pages=5.0, recycle_median_rph=400_000.0),
    )
    acts_hi_pc = [
        a
        for a in plan_actions(state_hi_pc, config=_stage0_cfg(), now_ts=DAY_NOW)
        if a.kind == "ATTACK" and a.executable_now
    ]
    assert [a.target_name.split(" ")[0] for a in acts_hi_pc] == ["02:381:05"]

    # During quiet hours (NOW ~ 02:13 UTC), night_view_price (150k) + fuel holds the 100k-loot target!
    state_night = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        planets=(hub,),
        active_planet_id=301,
        researches={"r4": 8, "r5": 8, "r6": 5},
        raid_targets=(mid_target,),
        raid_stats=_page_cost_stats(
            page_price=1500,
            est_atk_pages=5.0,
            recycle_median_rph=400_000.0,
            using_default_view_price=False,
        ),
    )
    acts_night = [a for a in plan_actions(state_night, config=_stage0_cfg(), now_ts=NOW) if a.kind == "ATTACK"]
    assert len(acts_night) == 1
    assert acts_night[0].executable_now is False


def test_harvests_and_spacia_keep_rank_slots_and_s3_before_stage0_idle_raids() -> None:
    # Colony has b10=3 => 4 max slots, 1 reserved for spy => 3 non-spy slots total.
    # Docked: 5x s11, 5x s3. 1 RECYCLE + 1 Spacia (needs 3x s3) leave only 1 idle slot & 2x s3 for Stage 0!
    hub = _planet(b10=3, ships={"s3": 5, "s10": 2, "s11": 5})
    debris = _target_row(
        "02:381:04", owner="Rubble", pig=0, metal=0, krypt=0, spice=0, has_debris=True, debris_total=120_000
    )
    spacia = _target_row(
        "04:200:05",
        owner="SpaciaNPC",
        status_color="purple",
        is_spacia=True,
        pig=600_000,
        metal=600_000,
        krypt=0,
        spice=0,
    )
    # 2 Stage-0 Gal-2 targets: close one wants all remaining s3/slot, second should not preempt Spacia/RECYCLE.
    inactive_a = _target_row("02:380:10", owner="CloseG2A", pig=400_000, metal=400_000, krypt=0, spice=0)
    inactive_b = _target_row("02:380:11", owner="CloseG2B", pig=350_000, metal=350_000, krypt=0, spice=0)

    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        planets=(hub,),
        active_planet_id=301,
        researches={"r4": 8, "r5": 8, "r6": 5},
        raid_targets=(debris, spacia, inactive_a, inactive_b),
        raid_stats=_page_cost_stats(page_price=1500, est_atk_pages=5.0, recycle_median_rph=50_000.0),
    )
    actions = plan_actions(state, config=_stage0_cfg(), now_ts=NOW)
    exec_harvests = [
        (a.kind, f"{a.target_name} {a.reason}") for a in actions if a.executable_now and a.kind in ("RECYCLE", "ATTACK")
    ]
    # RECYCLE (slot 1) + Spacia (slot 2, 3x s3) both execute ahead of Stage-0 (slot 3, remaining 2x s3); 2nd inactive cannot launch!
    assert any(k == "RECYCLE" and "02:381:04" in desc for k, desc in exec_harvests)
    spacia_idx = next(i for i, (k, desc) in enumerate(exec_harvests) if k == "ATTACK" and "04:200:05" in desc)
    stage0_idx = next(i for i, (k, desc) in enumerate(exec_harvests) if k == "ATTACK" and "02:380:10" in desc)
    assert spacia_idx < stage0_idx
    assert len(exec_harvests) == 3


def test_stage0_survives_harvest_cap_when_primary_spacia_exceeds_cap() -> None:
    # Even when >=16 executable Spacia raids exceed _keep_harvest_actions' primary cap (12 + 3 = 15),
    # Stage-0 idle-slot raids on remaining docked s3 survive cleanly behind the primary Spacia raids.
    colonies = tuple(
        _planet(pid=301 + idx, coords=f"02:380:{idx + 1:02d}", b10=8, ships={"s3": 40, "s10": 5}) for idx in range(6)
    )
    spacia_targets = tuple(
        _target_row(
            f"02:{100 + idx:03d}:05",
            owner="SpaciaNPC",
            status_color="purple",
            is_spacia=True,
            pig=1_000_000,
            metal=1_000_000,
            krypt=500_000,
            spice=200_000,
        )
        for idx in range(16)
    )
    stage0_idle = _target_row("02:320:13", owner="IdleMiner", pig=400_000, metal=200_000, krypt=200_000, spice=0)
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        planets=colonies,
        active_planet_id=301,
        researches={"r4": 8, "r5": 14, "r6": 5},
        raid_targets=spacia_targets + (stage0_idle,),
        raid_stats=_page_cost_stats(page_price=1500, est_atk_pages=5.0, recycle_median_rph=50_000.0),
    )
    actions = plan_actions(state, config=_stage0_cfg(), now_ts=NOW)
    exec_atks = [a for a in actions if a.executable_now and a.kind == "ATTACK"]
    stage0_idx = next(i for i, a in enumerate(exec_atks) if "02:320:13" in a.target_name)
    # All kept primary Spacia raids stay ranked strictly ahead of Stage-0.
    assert stage0_idx >= 12
    assert all("Spacia" in a.reason for a in exec_atks[:stage0_idx])


def test_profiles_keep_inactive_raid_stage_off_opt_in() -> None:
    """Finding 6: every built-in profile keeps `inactive_raid_stage='off'` so Stage-0 stays operator opt-in."""
    from backend.core.settings.profiles import AUTONOMOUS_PROFILE_VALUES, AUTONOMY_PROFILES, SAFE_PROFILE_VALUES

    assert SAFE_PROFILE_VALUES["inactive_raid_stage"] == "off"
    assert AUTONOMOUS_PROFILE_VALUES["inactive_raid_stage"] == "off"
    for profile_vals in AUTONOMY_PROFILES.values():
        assert profile_vals["inactive_raid_stage"] == "off"
