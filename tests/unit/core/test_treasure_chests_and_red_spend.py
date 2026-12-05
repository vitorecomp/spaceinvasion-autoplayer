"""Unit tests for Tier-4 Red EV auto-spend, Treasure Chests pace, and G2 hunt activation."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from backend.core.christmas_spend_policy import choose_christmas_shop_auto_spend
from backend.core.config import StrategyConfig
from backend.core.event_rules import EVENT_RUBBLEFIELDS, EVENT_TREASURE_CHESTS, summarize_event_rubble
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.core.treasure_chests_rules import (
    DEFAULT_TREASURE_CHESTS_GOAL,
    DEFAULT_TREASURE_WEEKLY_MAX,
    find_treasure_chests_space_pass_task,
    resolve_treasure_chests_event_state,
)
from backend.planner.heuristics import plan_actions
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._event_planet_hunt import (
    is_event_planet_hunt_active,
    is_event_planet_hunt_debris_bypass,
)

_NOW: float = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc).timestamp()


def _red_enabled_offers() -> list[dict[str, object]]:
    return [
        {"tier": 1, "tier_color": "green", "name": "4 hours (active) research time reduction", "cost": 300, "idx": 14},
        {"tier": 1, "tier_color": "green", "name": "Inactive Farmer (+50% steal) (24 hours)", "cost": 1000, "idx": 15},
        {"tier": 1, "tier_color": "green", "name": "20% faster flights (24 hours)", "cost": 500, "idx": 17},
        {"tier": 2, "tier_color": "blue", "name": "Int. Transmitter Free-Game", "cost": 150, "idx": 20},
        {"tier": 2, "tier_color": "blue", "name": "10 hours (active) research time reduction", "cost": 300, "idx": 25},
        {"tier": 2, "tier_color": "blue", "name": "Inactive Farmer (+50% steal) (24 hours)", "cost": 500, "idx": 26},
        {"tier": 2, "tier_color": "blue", "name": "20% faster flights (24 hours)", "cost": 300, "idx": 28},
        {
            "tier": 3,
            "tier_color": "yellow",
            "name": "48 hours (active) research time reduction",
            "cost": 300,
            "idx": 35,
        },
        {"tier": 3, "tier_color": "yellow", "name": "Inactive Farmer (+50% steal) (24 hours)", "cost": 100, "idx": 36},
        {"tier": 3, "tier_color": "yellow", "name": "20% faster flights (24 hours)", "cost": 50, "idx": 38},
        {"tier": 4, "tier_color": "red", "name": "96 hours (active) research time reduction", "cost": 300, "idx": 45},
        {"tier": 4, "tier_color": "red", "name": "Inactive Farmer (+50% steal) (24 hours)", "cost": 50, "idx": 46},
        {"tier": 4, "tier_color": "red", "name": "20% faster flights (24 hours)", "cost": 25, "idx": 48},
    ]


def _treasure_state(
    *,
    event_slug: str = EVENT_TREASURE_CHESTS,
    sp_done: int | None = 120,
    sp_goal: int = 400,
    free_collected: bool = False,
    weekly_count: int = 320,
    weekly_max: int = 1400,
    include_target: bool = True,
) -> GameState:
    p1 = PlanetState(
        planet_id=101,
        name="Hub",
        coords="02:380:01",
        planet_type="normal",
        temperature=20,
        fields_used=100,
        fields_max=300,
        energy=EnergyBalance(5_000, 3_000),
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 10, "b8": 5, "b9": 12, "b10": 10},
        resources=Resources(0, 500_000, 500_000, 500_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships={"s10": 10, "s11": 10, "s3": 50},
    )
    raid_stats: dict[str, object] = {
        "event_calendar": {
            "entries": [
                {
                    "slug": event_slug,
                    "name": "Treasure Chests" if event_slug == EVENT_TREASURE_CHESTS else "Rubblefields",
                    "start_date": "2026-12-01",
                    "end_date": "2026-12-08",
                    "active": True,
                }
            ]
        },
        "christmas_event": {
            "treasure_hunt": {"weekly_count": weekly_count, "weekly_max": weekly_max},
        },
    }
    if sp_done is not None:
        raid_stats["space_pass_status"] = {
            "read_ts": _NOW - 30.0,
            "tasks": [
                {
                    "name": "Treasure Hunt",
                    "description": f"Collect {sp_goal} Gold chests",
                    "done": sp_done,
                    "goal": sp_goal,
                    "free_collected": free_collected,
                }
            ],
        }
    targets: tuple[dict[str, object], ...] = ()
    if include_target:
        targets = (
            {
                "coords": "02:380:04",
                "status_color": "free",
                "owner": "",
                "has_debris": False,
                "is_event_planet": True,
                "event_planet_image": "/img/planet/planet_71_small.gif",
                "event_cooldown_until_ts": 0.0,
            },
        )
    return GameState(
        universe_id=31,
        user_id=9,
        nickname="cmdr",
        active_planet_id=101,
        speedup_factor=20.0,
        planets=(p1,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 0},
        raid_targets=targets,
        raid_stats=raid_stats,
        timestamp=_NOW,
    )


def test_christmas_red_96h_research_cut_priority_and_no_overburn() -> None:
    offers = _red_enabled_offers()
    healthy = {"faster_flights_until_ts": _NOW + 13 * 3600.0, "inactive_farmer_until_ts": _NOW + 13 * 3600.0}

    # Tier 4 (96h Red) takes priority over Tier 3 (48h Yellow) when >= 96h + 600s remain (batch capped at 2).
    d_red_2 = choose_christmas_shop_auto_spend(
        {"offers": offers, "gifts": {"green": 600, "blue": 600, "yellow": 600, "red": 700}, **healthy},
        enabled=True,
        allow_raids=True,
        speedup_factor=20.0,
        active_research_remaining_seconds=200.0 * 3600.0,
        now_ts=_NOW,
    )
    assert d_red_2 is not None
    assert (d_red_2.tier, d_red_2.tier_color, d_red_2.idx, d_red_2.amount, d_red_2.total_cost) == (4, "red", 45, 2, 600)

    # Exact 96h + 600s buffer allows 1x 96h cut.
    d_exact = choose_christmas_shop_auto_spend(
        {"offers": offers, "gifts": {"green": 0, "blue": 0, "yellow": 0, "red": 300}, **healthy},
        enabled=True,
        allow_raids=True,
        speedup_factor=20.0,
        active_research_remaining_seconds=96.0 * 3600.0 + 600.0,
        now_ts=_NOW,
    )
    assert d_exact is not None and d_exact.tier == 4 and d_exact.amount == 1 and d_exact.idx == 45

    # 96h + 599s fails the 600s safety buffer -> never over-burns Red 96h; falls back to Tier 3 48h Yellow!
    d_no_overburn = choose_christmas_shop_auto_spend(
        {"offers": offers, "gifts": {"green": 0, "blue": 0, "yellow": 300, "red": 900}, **healthy},
        enabled=True,
        allow_raids=True,
        speedup_factor=20.0,
        active_research_remaining_seconds=96.0 * 3600.0 + 599.0,
        now_ts=_NOW,
    )
    assert d_no_overburn is not None
    assert (d_no_overburn.tier, d_no_overburn.tier_color, d_no_overburn.idx, d_no_overburn.amount) == (
        3,
        "yellow",
        35,
        1,
    )

    # Under 96h with only Red available must NOT buy 96h cut.
    d_short_red_only = choose_christmas_shop_auto_spend(
        {"offers": offers, "gifts": {"green": 0, "blue": 0, "yellow": 0, "red": 900}, **healthy},
        enabled=True,
        allow_raids=True,
        speedup_factor=20.0,
        active_research_remaining_seconds=50.0 * 3600.0,
        now_ts=_NOW,
    )
    assert d_short_red_only is None

    # No reducible research -> default hold_for_research_reduction=True banks Red/Yellow/Blue/Green (0 IDT drain).
    assert (
        choose_christmas_shop_auto_spend(
            {"offers": offers, "gifts": {"green": 600, "blue": 600, "yellow": 600, "red": 600}, **healthy},
            enabled=True,
            allow_raids=True,
            speedup_factor=20.0,
            active_research_remaining_seconds=None,
            now_ts=_NOW,
        )
        is None
    )
    d_allow_idt = choose_christmas_shop_auto_spend(
        {"offers": offers, "gifts": {"green": 600, "blue": 600, "yellow": 600, "red": 600}, **healthy},
        enabled=True,
        allow_raids=True,
        speedup_factor=20.0,
        active_research_remaining_seconds=None,
        hold_for_research_reduction=False,
        now_ts=_NOW,
    )
    assert d_allow_idt is not None and d_allow_idt.category == "transmitter_free_game" and d_allow_idt.idx == 20


def test_christmas_buff_renewal_order_yellow_blue_green_then_red_fallback() -> None:
    offers = _red_enabled_offers()

    # Yellow -> Blue -> Green fund buffs first so Red (300+) stays untouched when Y/B/G can pay.
    d_y = choose_christmas_shop_auto_spend(
        {
            "offers": offers,
            "gifts": {"green": 500, "blue": 300, "yellow": 50, "red": 600},
            "faster_flights_until_ts": 0.0,
        },
        enabled=True,
        allow_raids=True,
        now_ts=_NOW,
    )
    assert d_y is not None and d_y.tier == 3 and d_y.tier_color == "yellow" and d_y.idx == 38

    d_b = choose_christmas_shop_auto_spend(
        {
            "offers": offers,
            "gifts": {"green": 500, "blue": 300, "yellow": 49, "red": 600},
            "faster_flights_until_ts": 0.0,
        },
        enabled=True,
        allow_raids=True,
        now_ts=_NOW,
    )
    assert d_b is not None and d_b.tier == 2 and d_b.tier_color == "blue" and d_b.idx == 28

    d_g = choose_christmas_shop_auto_spend(
        {
            "offers": offers,
            "gifts": {"green": 500, "blue": 299, "yellow": 0, "red": 600},
            "faster_flights_until_ts": 0.0,
        },
        enabled=True,
        allow_raids=True,
        now_ts=_NOW,
    )
    assert d_g is not None and d_g.tier == 1 and d_g.tier_color == "green" and d_g.idx == 17

    # Only when Y/B/G cannot afford the buff does Tier 4 Red act as fallback (25R faster flights / 50R Farmer).
    d_r_ff = choose_christmas_shop_auto_spend(
        {
            "offers": offers,
            "gifts": {"green": 499, "blue": 299, "yellow": 49, "red": 325},
            "faster_flights_until_ts": 0.0,
        },
        enabled=True,
        allow_raids=True,
        now_ts=_NOW,
    )
    assert d_r_ff is not None and d_r_ff.tier == 4 and d_r_ff.tier_color == "red" and d_r_ff.idx == 48

    d_r_if = choose_christmas_shop_auto_spend(
        {
            "offers": offers,
            "gifts": {"green": 999, "blue": 499, "yellow": 99, "red": 350},
            "faster_flights_until_ts": _NOW + 13 * 3600.0,
            "inactive_farmer_until_ts": 0.0,
        },
        enabled=True,
        allow_raids=True,
        now_ts=_NOW,
    )
    assert d_r_if is not None and d_r_if.tier == 4 and d_r_if.tier_color == "red" and d_r_if.idx == 46

    # Inactive Farmer remains gated by allow_raids=True even on Tier 4 Red fallback.
    d_r_no_raids = choose_christmas_shop_auto_spend(
        {
            "offers": offers,
            "gifts": {"green": 0, "blue": 0, "yellow": 0, "red": 350},
            "faster_flights_until_ts": _NOW + 13 * 3600.0,
            "inactive_farmer_until_ts": 0.0,
        },
        enabled=True,
        allow_raids=False,
        now_ts=_NOW,
    )
    assert d_r_no_raids is None


def test_resolve_treasure_chests_event_state_and_summary() -> None:
    assert DEFAULT_TREASURE_CHESTS_GOAL == 400
    assert DEFAULT_TREASURE_WEEKLY_MAX == 1400

    for name, desc in (
        ("Treasure Hunt", "Open chests"),
        ("Weekly Event", "Collect 400 Gold chests"),
        ("Schatztruhen", "Sammle 400 Goldtruhen"),
    ):
        found = find_treasure_chests_space_pass_task({"tasks": [{"name": name, "description": desc, "done": 5}]})
        assert found is not None and found["done"] == 5
    assert find_treasure_chests_space_pass_task({"tasks": [{"name": "Rubblefields", "description": "Recycle"}]}) is None

    st_incomplete = _treasure_state(sp_done=120, sp_goal=400, free_collected=False, weekly_count=320, weekly_max=1400)
    res_inc = resolve_treasure_chests_event_state(st_incomplete, StrategyConfig(full_events_mode=False), now_ts=_NOW)
    assert res_inc["event_active"] is True
    assert res_inc["space_pass_done"] == 120
    assert res_inc["goal"] == 400
    assert res_inc["remaining"] == 280
    assert res_inc["free_collected"] is False
    assert res_inc["weekly_count"] == 320
    assert res_inc["weekly_max"] == 1400
    assert res_inc["weekly_remaining"] == 1080
    assert res_inc["needs_space_pass_chests"] is True
    assert res_inc["active"] is True
    assert res_inc["priority"] == "P1"

    summary = summarize_event_rubble(st_incomplete, StrategyConfig(full_events_mode=False), now_ts=_NOW)
    assert summary["active_event"] == EVENT_TREASURE_CHESTS
    assert "400" in str(summary["rule_summary"])
    assert summary["treasure_chests"] == res_inc

    # Missing Space Pass telemetry defaults conservatively to 0/400 needed during Treasure Chests week.
    st_missing_sp = _treasure_state(sp_done=None, weekly_count=0, weekly_max=0)
    res_missing = resolve_treasure_chests_event_state(
        st_missing_sp, StrategyConfig(full_events_mode=False), now_ts=_NOW
    )
    assert res_missing["goal"] == DEFAULT_TREASURE_CHESTS_GOAL
    assert res_missing["weekly_max"] == DEFAULT_TREASURE_WEEKLY_MAX
    assert res_missing["needs_space_pass_chests"] is True
    assert res_missing["priority"] == "P1"

    # Done >= goal or free_collected de-escalates unless full_events_mode=True.
    st_done = _treasure_state(sp_done=400, sp_goal=400, free_collected=False, weekly_count=410, weekly_max=1400)
    res_done_off = resolve_treasure_chests_event_state(st_done, StrategyConfig(full_events_mode=False), now_ts=_NOW)
    assert res_done_off["remaining"] == 0
    assert res_done_off["needs_space_pass_chests"] is False
    assert res_done_off["active"] is False
    assert res_done_off["priority"] == "P2"

    res_done_on = resolve_treasure_chests_event_state(st_done, StrategyConfig(full_events_mode=True), now_ts=_NOW)
    assert res_done_on["active"] is True
    assert res_done_on["priority"] == "P1"

    st_claimed = _treasure_state(sp_done=150, sp_goal=400, free_collected=True)
    res_claimed = resolve_treasure_chests_event_state(st_claimed, StrategyConfig(full_events_mode=False), now_ts=_NOW)
    assert res_claimed["remaining"] == 0
    assert res_claimed["needs_space_pass_chests"] is False
    assert res_claimed["priority"] == "P2"

    st_other = _treasure_state(event_slug=EVENT_RUBBLEFIELDS, sp_done=10, sp_goal=400)
    res_other = resolve_treasure_chests_event_state(st_other, StrategyConfig(full_events_mode=False), now_ts=_NOW)
    assert res_other["event_active"] is False
    assert res_other["needs_space_pass_chests"] is False
    assert res_other["active"] is False
    assert res_other["priority"] == "P2"


def test_plan_event_planet_flights_treasure_chests_p1_escalation_and_deescalation() -> None:
    st_inc = _treasure_state(sp_done=120, sp_goal=400, free_collected=False)
    acts_p1 = plan_actions(
        st_inc, config=StrategyConfig(allow_galaxy_scan=True, allow_raids=True, full_events_mode=False), now_ts=_NOW
    )
    ev_p1 = [a for a in acts_p1 if a.kind == "EVENT_FLIGHT"]
    assert len(ev_p1) == 1
    assert ev_p1[0].priority == "P1"
    assert ev_p1[0].executable_now is True
    assert "[Treasure Chests 120/400]" in ev_p1[0].reason

    acts_hold = plan_actions(
        st_inc, config=StrategyConfig(allow_galaxy_scan=False, allow_raids=False, full_events_mode=False), now_ts=_NOW
    )
    ev_hold = [a for a in acts_hold if a.kind == "EVENT_FLIGHT"]
    assert len(ev_hold) == 1
    assert ev_hold[0].priority == "P1"
    assert ev_hold[0].executable_now is False
    assert "[Treasure Chests 120/400]" in ev_hold[0].reason

    st_done = _treasure_state(sp_done=400, sp_goal=400, free_collected=False)
    acts_p2 = plan_actions(
        st_done, config=StrategyConfig(allow_galaxy_scan=True, allow_raids=True, full_events_mode=False), now_ts=_NOW
    )
    ev_p2 = [a for a in acts_p2 if a.kind == "EVENT_FLIGHT"]
    assert len(ev_p2) == 1
    assert ev_p2[0].priority == "P2"
    assert "[Treasure Chests" not in ev_p2[0].reason

    acts_full = plan_actions(
        st_done, config=StrategyConfig(allow_galaxy_scan=True, allow_raids=True, full_events_mode=True), now_ts=_NOW
    )
    ev_full = [a for a in acts_full if a.kind == "EVENT_FLIGHT"]
    assert len(ev_full) == 1
    assert ev_full[0].priority == "P1"


def test_event_planet_hunt_active_during_treasure_chests_with_full_events_off(pg_dsn: str, tmp_path: Path) -> None:
    bridge = GameApiBridge(
        debug_port=19997,
        novnc_url="http://127.0.0.1:19997",
        env_file=tmp_path / "no.env",
        config_path=tmp_path / "strategy.json",
        log_dir=None,
        db_path=pg_dsn,
        db_url=pg_dsn,
        ensure_session_fn=lambda: None,
        defer_initial_snapshot=True,
    )
    try:
        ctx = bridge.ctx
        ctx.strategy_config = StrategyConfig(allow_galaxy_scan=True, full_events_mode=False)

        ctx.last_state = _treasure_state(sp_done=120, sp_goal=400, free_collected=False, include_target=False)
        assert is_event_planet_hunt_active(ctx, now_ts=_NOW) is True
        assert is_event_planet_hunt_debris_bypass(ctx, now_ts=_NOW) is True

        ctx.last_state = _treasure_state(sp_done=400, sp_goal=400, free_collected=False, include_target=False)
        assert is_event_planet_hunt_active(ctx, now_ts=_NOW) is False
        assert is_event_planet_hunt_debris_bypass(ctx, now_ts=_NOW) is False

        ctx.last_state = _treasure_state(sp_done=150, sp_goal=400, free_collected=True, include_target=False)
        assert is_event_planet_hunt_active(ctx, now_ts=_NOW) is False
    finally:
        bridge.close()
