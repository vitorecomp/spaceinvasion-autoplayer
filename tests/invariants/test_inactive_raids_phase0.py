"""Phase-0 inactive-raid safety invariants (`raid_risk`, 72h yellow AZ backoff, 24h raid stock age-out).

Tagged ``@pytest.mark.invariants``. Uses only public surfaces and must never be deleted.
"""

from __future__ import annotations

import pytest

from backend.combat.raid_risk import (
    SPY_HIDDEN_COOLDOWN_SECONDS,
    is_raid_risk_reason,
    raid_risk_reason,
    spy_cooldown_until_from_raid_risk,
)
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.core.target_blocks import (
    DEFAULT_PROTECTION_BLOCK_SECONDS,
    YELLOW_AZ_BLOCK_SECONDS,
    cant_be_attacked_block_seconds,
    did_slot_change_on_scan,
    is_attack_zone_reason,
    is_target_cant_attack_blocked,
)
from backend.planner.heuristics import plan_actions

pytestmark = pytest.mark.invariants

NOW = 1_795_400_000.0


def _home_hub() -> PlanetState:
    return PlanetState(
        planet_id=301,
        name="Homeworld",
        coords="02:380:12",
        planet_type="normal",
        temperature=25,
        fields_used=60,
        fields_max=320,
        resources=Resources(50_000, 50_000, 30_000, 40_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(1000, 400),
        buildings={"b1": 12, "b2": 10, "b3": 12, "b4": 10, "b5": 12, "b7": 6, "b9": 6, "b10": 6},
        ships={"s3": 20, "s10": 6},
    )


def _cfg(*, stage: str = "off") -> StrategyConfig:
    return StrategyConfig(
        planner_mode="priority",
        allow_multi_planet=True,
        allow_raids=True,
        inactive_raid_stage=stage,
        allow_galaxy_scan=True,
        allow_colonize=False,
        allow_transport=False,
        allow_shipyard=False,
        allow_research=False,
        allow_fleetsave=False,
        allow_free_building_upgrades=False,
        slot_yardstick_enabled=False,
        flight_page_cost_enabled=False,
    )


@pytest.mark.invariants
def test_phase0_raid_risk_blocks_hidden_and_lost_closes_battle_ge_spy_gap_and_separates_spy_cd() -> None:
    """Invariant 1: hidden report or lost battle blocks ATTACK even when last_battle_ts >= last_spy_ts; SPY is separate."""
    spy_ts = NOW - 7200.0
    for coords, last_battle_ts, met_def in (
        ("01:363:15", NOW - 3600.0, False),
        ("02:378:15", NOW - 3600.0, True),
        ("02:400:05", spy_ts, False),
    ):
        rsn = raid_risk_reason(
            last_battle_lost=False,
            last_battle_ts=last_battle_ts,
            last_battle_date="2026-11-28 12:00:00",
            last_battle_met_defence=met_def,
            defence_hidden=True,
            last_spy_ts=spy_ts,
            shows_defence=False,
        )
        assert rsn and is_raid_risk_reason(rsn), f"{coords} must remain blocked under hidden report"

    # Lost battle stays blocked until strictly newer clean non-hidden report arrives (even if old shows_defence=True).
    lost_rsn = raid_risk_reason(
        last_battle_lost=True,
        last_battle_ts=NOW - 3600.0,
        last_battle_date="2026-11-28 12:00:00",
        last_battle_met_defence=True,
        defence_hidden=False,
        last_spy_ts=NOW - 7200.0,
        shows_defence=True,
    )
    assert lost_rsn and is_raid_risk_reason(lost_rsn)
    assert (
        raid_risk_reason(
            last_battle_lost=True,
            last_battle_ts=NOW - 3600.0,
            last_battle_date="2026-11-28 12:00:00",
            last_battle_met_defence=True,
            defence_hidden=False,
            last_spy_ts=NOW - 1800.0,
            shows_defence=True,
        )
        == ""
    )

    # Separate SPY cooldown vs ATTACK block through public plan_actions:
    # (a) Non-hidden lost-battle target: ATTACK held, SPY allowed immediately once stale (> 4h).
    # (b) Hidden report target: ATTACK held, SPY held for 7d then allowed at 7d+60s while ATTACK stays blocked.
    hidden_row = {
        "coords": "02:400:05",
        "owner": "Rock",
        "planet_name": "P1",
        "status_color": "yellow",
        "is_inactive": True,
        "is_spacia": False,
        "has_spy_intel": True,
        "last_spied_ts": spy_ts,
        "last_scanned_ts": spy_ts,
        "resources": {"pig_iron": 200_000, "metal": 150_000, "kryptonite": 100_000, "spice": 50_000},
        "fleet": {},
        "defense": {},
        "defence_hidden": True,
        "ships": False,
        "blocked_until_ts": NOW + 30 * 86400.0,
        "block_reason": "The spy report hides the fleet and defence of this planet",
        "spy_blocked_until_ts": spy_cooldown_until_from_raid_risk(defence_hidden=True, last_spy_ts=spy_ts),
        "server_blocked_until_ts": 0.0,
    }
    lost_clean_row = {
        "coords": "02:390:05",
        "owner": "LostClean",
        "planet_name": "P2",
        "status_color": "yellow",
        "is_inactive": True,
        "is_spacia": False,
        "has_spy_intel": True,
        "last_spied_ts": spy_ts - 18_000.0,
        "last_scanned_ts": spy_ts,
        "last_battle_ts": NOW - 3600.0,
        "last_battle_lost": True,
        "resources": {"pig_iron": 200_000, "metal": 150_000, "kryptonite": 100_000, "spice": 50_000},
        "fleet": {},
        "defense": {},
        "defence_hidden": False,
        "blocked_until_ts": NOW + 30 * 86400.0,
        "block_reason": "Battle lost here on 2026-11-28 with no newer clean spy report",
        "spy_blocked_until_ts": 0.0,
        "server_blocked_until_ts": 0.0,
    }
    state_early = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        planets=(_home_hub(),),
        active_planet_id=301,
        researches={"r4": 8, "r5": 8, "r6": 5},
        raid_targets=(hidden_row, lost_clean_row),
    )
    acts_early = plan_actions(state_early, config=_cfg(stage="stage0"), now_ts=NOW)
    assert [a for a in acts_early if a.kind == "ATTACK"] == []
    spy_early = {a.target_name.split(" ")[0] for a in acts_early if a.kind == "SPY"}
    assert "02:390:05" in spy_early
    assert "02:400:05" not in spy_early

    later_7d = spy_ts + SPY_HIDDEN_COOLDOWN_SECONDS + 60.0
    state_7d = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=later_7d,
        planets=(_home_hub(),),
        active_planet_id=301,
        researches={"r4": 8, "r5": 8, "r6": 5},
        raid_targets=(hidden_row,),
    )
    acts_7d = plan_actions(state_7d, config=_cfg(stage="stage0"), now_ts=later_7d)
    assert [a for a in acts_7d if a.kind == "ATTACK"] == []
    assert any(a.kind == "SPY" and "02:400:05" in a.target_name for a in acts_7d)


@pytest.mark.invariants
def test_phase0_yellow_outside_attack_zone_72h_backoff_and_scan_change_predicate() -> None:
    """Invariant 2: yellow AZ refusal backs off 72h and clears only on slot change (not unchanged rescans)."""
    reason = "This player is outside your attack zone."
    assert is_attack_zone_reason(reason)
    assert YELLOW_AZ_BLOCK_SECONDS == 72.0 * 3600.0
    assert cant_be_attacked_block_seconds(reason, is_yellow=True) == YELLOW_AZ_BLOCK_SECONDS
    assert cant_be_attacked_block_seconds(reason, is_yellow=False) == DEFAULT_PROTECTION_BLOCK_SECONDS

    blocked_at = NOW
    until_ts = blocked_at + YELLOW_AZ_BLOCK_SECONDS
    assert is_target_cant_attack_blocked(
        blocked_until_ts=until_ts,
        block_reason=reason,
        last_blocked_ts=blocked_at,
        last_scanned_ts=blocked_at + 12 * 3600.0,
        status_color="yellow",
        owner="Frostedshot",
        is_spacia=False,
        now_ts=blocked_at + 36 * 3600.0,
    )
    assert not is_target_cant_attack_blocked(
        blocked_until_ts=until_ts,
        block_reason=reason,
        last_blocked_ts=blocked_at,
        last_scanned_ts=blocked_at + 12 * 3600.0,
        status_color="yellow",
        owner="Frostedshot",
        is_spacia=False,
        now_ts=until_ts + 1.0,
    )
    assert not did_slot_change_on_scan(
        prev_owner="Frostedshot",
        prev_planet_name="Colony",
        prev_status_color="yellow",
        prev_is_inactive=True,
        prev_is_spacia=False,
        prev_points=100,
        owner="Frostedshot",
        planet_name="Colony",
        status_color="yellow",
        is_inactive=True,
        is_spacia=False,
        points=100,
    )
    assert did_slot_change_on_scan(
        prev_owner="Frostedshot",
        prev_planet_name="Colony",
        prev_status_color="yellow",
        prev_is_inactive=True,
        prev_is_spacia=False,
        owner="Frostedshot",
        planet_name="Colony",
        status_color="light_red",
        is_inactive=False,
        is_spacia=False,
    )


@pytest.mark.invariants
def test_phase0_stock_after_own_raids_ages_out_after_24h_on_non_hidden_known_mines() -> None:
    """Invariant 3: own raids age out after 24h on non-hidden known-mine targets so mined-back targets re-spy."""
    spied_ts = NOW - 48 * 3600.0
    raid_25h_ago = NOW - 25 * 3600.0
    drained_target_known_mines = {
        "coords": "02:320:13",
        "owner": "Miner",
        "planet_name": "Mineworld",
        "status_color": "yellow",
        "is_inactive": True,
        "is_spacia": False,
        "has_spy_intel": True,
        "last_spied_ts": spied_ts,
        "last_scanned_ts": NOW - 3600.0,
        "resources": {"pig_iron": 300_000, "metal": 200_000, "kryptonite": 100_000, "spice": 50_000},
        "buildings": {"b1": 24, "b2": 20, "b3": 18, "b4": 16},
        "fleet": {},
        "defense": {},
        "defence_hidden": False,
        "has_known_mines": True,
    }
    no_mines_target = {
        **drained_target_known_mines,
        "coords": "02:321:13",
        "owner": "NoMines",
        "buildings": {},
        "has_known_mines": False,
    }
    raid_stats = {
        "history": [
            {
                "target_coords": "02:320:13",
                "attacked_ts": raid_25h_ago,
                "loot": {"pig_iron": 300_000, "metal": 200_000, "kryptonite": 100_000, "spice": 50_000},
            },
            {
                "target_coords": "02:321:13",
                "attacked_ts": raid_25h_ago,
                "loot": {"pig_iron": 300_000, "metal": 200_000, "kryptonite": 100_000, "spice": 50_000},
            },
        ]
    }
    state = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        planets=(_home_hub(),),
        active_planet_id=301,
        researches={"r4": 8, "r5": 8, "r6": 5},
        raid_targets=(drained_target_known_mines, no_mines_target),
        raid_stats=raid_stats,
    )
    actions = plan_actions(state, config=_cfg(stage="stage0"), now_ts=NOW)
    spy_coords = {a.target_name.split(" ")[0] for a in actions if a.kind == "SPY"}
    atk_coords = {a.target_name.split(" ")[0] for a in actions if a.kind == "ATTACK"}
    assert "02:320:13" in spy_coords
    assert "02:321:13" not in spy_coords
    # Aged-out stale estimate triggers re-spy first rather than blindly attacking stale 48h intel.
    assert "02:320:13" not in atk_coords
    assert "02:321:13" not in atk_coords


@pytest.mark.invariants
def test_phase0_partial_raid_24h_age_out_only_respy_never_allows_or_upsizes_attack_even_stage_off() -> None:
    """Finding 2: 24h raid age-out may re-enable re-spy only and never allows or upsizes an ATTACK (even stage='off')."""
    spied_ts = NOW - 26 * 3600.0
    raid_25h_ago = NOW - 25 * 3600.0
    partially_raided_known_mines = {
        "coords": "02:320:13",
        "owner": "Miner",
        "planet_name": "Mineworld",
        "status_color": "yellow",
        "is_inactive": True,
        "is_spacia": False,
        "has_spy_intel": True,
        "last_spied_ts": spied_ts,
        "last_scanned_ts": NOW - 3600.0,
        "resources": {"pig_iron": 145_000, "metal": 100_000, "kryptonite": 50_000, "spice": 50_000},
        "buildings": {"b1": 24, "b2": 20, "b3": 18, "b4": 16},
        "fleet": {},
        "defense": {},
        "defence_hidden": False,
        "has_known_mines": True,
    }
    raid_stats = {
        "history": [
            {
                "target_coords": "02:320:13",
                "attacked_ts": raid_25h_ago,
                "loot": {"pig_iron": 145_000, "metal": 100_000, "kryptonite": 50_000, "spice": 5_000},
            }
        ],
        "page_cost_economics": {
            "night_view_price_res": 150_000,
            "day_view_price_res": 14_000,
            "using_default_view_price": False,
            "quiet_bucket_window_utc": "00:00-23:59",
            "page_price_res": 0,
            "est_pages": {"ATTACK": 0.0, "RECYCLE": 0.0},
        },
    }
    hub_with_probes = _home_hub()
    hub_no_probes = PlanetState(
        planet_id=301,
        name="Homeworld",
        coords="02:380:12",
        planet_type="normal",
        temperature=25,
        fields_used=60,
        fields_max=320,
        resources=hub_with_probes.resources,
        storage=hub_with_probes.storage,
        energy=hub_with_probes.energy,
        buildings=hub_with_probes.buildings,
        ships={"s3": 20, "s10": 0},
    )
    st_no_probes = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        planets=(hub_no_probes,),
        active_planet_id=301,
        researches={"r4": 8, "r5": 8, "r6": 5},
        raid_targets=(partially_raided_known_mines,),
        raid_stats=raid_stats,
    )
    acts_no_probes = plan_actions(st_no_probes, config=_cfg(stage="off"), now_ts=NOW)
    assert [a for a in acts_no_probes if a.kind == "ATTACK" and a.executable_now and "02:320:13" in a.target_name] == []

    st_with_probes = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=NOW,
        planets=(hub_with_probes,),
        active_planet_id=301,
        researches={"r4": 8, "r5": 8, "r6": 5},
        raid_targets=(partially_raided_known_mines,),
        raid_stats=raid_stats,
    )
    acts_with_probes = plan_actions(st_with_probes, config=_cfg(stage="off"), now_ts=NOW)
    assert any(a.kind == "SPY" and "02:320:13" in a.target_name for a in acts_with_probes)
    assert not any(a.kind == "ATTACK" and a.executable_now and "02:320:13" in a.target_name for a in acts_with_probes)
