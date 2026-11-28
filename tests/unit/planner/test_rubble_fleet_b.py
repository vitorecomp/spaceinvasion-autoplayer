"""Part B tests: Rubblefields event Recycler orders (B4), colony b9 unlocks (B5), derived slots/sigma (B7), and candidate telemetry."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from backend.combat.slot_yardstick import summarize_slot_yardstick
from backend.core.config import StrategyConfig
from backend.core.event_rules import resolve_rubblefields_event_state
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    QueueJob,
    Resources,
)
from backend.planner.heuristics import plan_actions, plan_fleet_and_attack_actions
from backend.planner.plan_eval import build_plan_eval_sample

_NOW: float = 1_764_300_000.0  # 2025-11-28T03:20:00Z
_BASE_RESEARCH: dict[str, int] = {"r1": 12, "r2": 4, "r4": 8, "r5": 6, "r6": 4, "r12": 6}


def _event_stats(*, active: bool = True, pace_behind: bool = False) -> dict[str, object]:
    if not active:
        return {}
    done = 1 if pace_behind else 60
    start_ts = _NOW - (96.0 * 3600.0 if pace_behind else 48.0 * 3600.0)
    end_ts = _NOW + (40.0 * 3600.0 if pace_behind else 96.0 * 3600.0)
    return {
        "event_calendar": {
            "entries": [
                {
                    "slug": "rubblefields",
                    "name": "Rubblefields Week",
                    "active": True,
                    "start_date": "2025-11-24",
                    "end_date": "2025-12-02",
                }
            ]
        },
        "space_pass_status": {
            "read_ts": _NOW,
            "start_ts": start_ts,
            "end_ts": end_ts,
            "tasks": [{"name": "Collect rubblefields", "done": done, "goal": 100, "free_collected": False}],
        },
    }


def _cfg(**kw: object) -> StrategyConfig:
    base = StrategyConfig(
        planner_mode="priority",
        allow_shipyard=True,
        allow_research=False,
        allow_raids=True,
        allow_galaxy_scan=False,
        allow_colonize=False,
        allow_transport=False,
        allow_multi_planet=True,
        event_calendar_enabled=True,
        rubble_event_enabled=True,
        rubble_event_max_concurrent_slots=0,
        reserved_spy_slots=1,
    )
    return replace(base, **kw)  # type: ignore[arg-type]


def _planet(
    pid: int,
    coords: str,
    *,
    b9: int = 0,
    b10: int = 8,
    b7: int = 4,
    fields_used: int = 100,
    fields_max: int = 200,
    res: Resources | None = None,
    ships: dict[str, int] | None = None,
    building_offers: tuple[BuildingOffer, ...] = (),
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=fields_used,
        fields_max=fields_max,
        resources=res or Resources(),
        storage=Resources(pig_iron=5_000_000, metal=5_000_000, kryptonite=5_000_000, spice=5_000_000),
        energy=EnergyBalance(produced=600, used=100),
        buildings={
            "b1": 15,
            "b2": 10,
            "b3": 15,
            "b4": 15,
            "b5": 5,
            "b7": b7,
            "b8": 5,
            "b9": b9,
            "b10": b10,
            "b11": 10,
            "b12": 10,
            "b13": 10,
            "b14": 10,
        },
        ships=ships or {},
        building_offers=building_offers,
    )


def _debris_targets(count: int, debris_each: int = 4_000_000) -> tuple[dict[str, object], ...]:
    return tuple(
        {
            "coords": f"02:380:{idx + 1:02d}",
            "target_name": f"Debris {idx}",
            "debris_total": debris_each,
            "has_debris": True,
            "activity_minutes": 999,
        }
        for idx in range(count)
    )


def test_b4_event_orders_s11_and_stops_when_covered_or_past_breakeven() -> None:
    hub = _planet(
        1,
        "02:380:15",
        b9=8,
        b10=12,
        res=Resources(pig_iron=800_000, metal=2_000_000, kryptonite=1_000_000, spice=400_000),
        ships={"s11": 5},
    )
    debris = _debris_targets(6, debris_each=25_000_000)
    ev_st = GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=_NOW,
        planets=(hub,),
        active_planet_id=1,
        researches=_BASE_RESEARCH,
        raid_targets=debris,
        speedup_factor=1.0,
        raid_stats=_event_stats(active=True),
    )

    acts = plan_actions(ev_st, config=_cfg(), now_ts=_NOW)
    ev_s11 = [a for a in acts if a.kind == "BUILD_SHIP" and a.target_id == 11 and "[Rubblefields fleet]" in a.reason]
    assert len(ev_s11) == 1
    assert ev_s11[0].priority == "P2"
    assert ev_s11[0].executable_now
    assert (ev_s11[0].target_level or 0) > 10

    # Ranked strictly ahead of P2 colony builds and static shipyard quotas.
    p2_builds = [i for i, a in enumerate(acts) if a.priority == "P2" and a.kind == "BUILD"]
    s11_idx = acts.index(ev_s11[0])
    if p2_builds:
        assert s11_idx < p2_builds[0]

    # Inactive event must emit zero event s11 orders (even with identical backlog).
    no_ev_acts = plan_actions(replace(ev_st, raid_stats={}), config=_cfg(), now_ts=_NOW)
    assert not [a for a in no_ev_acts if "[Rubblefields fleet]" in a.reason]

    # Shipyard ledger + docked + in-flight counts stop ordering once backlog is covered (even with static quota).
    covered_stats = {
        **_event_stats(active=True),
        "shipyard_orders": [{"planet_id": 1, "ship_id": 11, "qty": 60, "ts": _NOW - 60.0}],
    }
    covered_st = replace(
        ev_st,
        raid_stats=covered_stats,
        active_queues=(
            QueueJob(
                category="fleet",
                name="Recycle -> [02:380:01] Debris",
                detail="Outbound · 100 Recycler",
                origin_coords="02:380:15",
            ),
        ),
        planets=(replace(hub, ships={"s11": 800}),),
    )
    covered_acts = plan_actions(covered_st, config=_cfg(shipyard_targets={"recycler": 2000}), now_ts=_NOW)
    assert not [a for a in covered_acts if a.kind == "BUILD_SHIP" and a.target_id == 11]

    # Past break-even (15 minutes before Europe/Berlin event_end cutoff): stops ordering s11.
    ev_end_ts = datetime(2025, 12, 2, 23, 59, 59, tzinfo=ZoneInfo("Europe/Berlin")).timestamp()
    ending_acts = plan_actions(ev_st, config=_cfg(), now_ts=ev_end_ts - 900.0)
    assert not [
        a for a in ending_acts if a.kind == "BUILD_SHIP" and a.target_id == 11 and "[Rubblefields fleet]" in a.reason
    ]


def test_b4_respects_hub_p0_guard_and_slot_cap() -> None:
    hub = _planet(
        1,
        "02:380:15",
        b9=8,
        b10=12,
        res=Resources(pig_iron=800_000, metal=2_000_000, kryptonite=1_000_000, spice=400_000),
        ships={"s11": 5},
    )
    st_hostile = GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=_NOW,
        planets=(hub,),
        active_planet_id=1,
        researches=_BASE_RESEARCH,
        raid_targets=_debris_targets(6, debris_each=3_000_000),
        fleet_alerts=(
            FleetAlert(
                mission="Attack",
                hostile=True,
                summary="Hostile inbound",
                target_coords="02:380:15",
                remaining_seconds=300.0,
            ),
        ),
        speedup_factor=1.0,
        raid_stats=_event_stats(active=True),
    )
    acts_hostile = plan_actions(st_hostile, config=_cfg(), now_ts=_NOW)
    assert not [a for a in acts_hostile if a.kind == "BUILD_SHIP" and a.target_id == 11]

    # Hybrid fleet planner path respects event max_concurrent_slots when all slots are in flight.
    full_queues = tuple(
        QueueJob(
            category="fleet",
            name=f"Recycle -> [02:390:{idx + 1:02d}] Debris",
            detail="Outbound · 1 Recycler",
            origin_coords="02:380:15",
        )
        for idx in range(4)
    )
    st_full = GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=_NOW,
        planets=(hub,),
        active_planet_id=1,
        researches=_BASE_RESEARCH,
        raid_targets=_debris_targets(6, debris_each=4_000_000),
        active_queues=full_queues,
        speedup_factor=1.0,
        raid_stats=_event_stats(active=True),
    )
    # 13 physical slots on b10=12 -> derived concurrent cap is 4; all 4 are in flight -> 0 new s11 ordered.
    acts_full = plan_fleet_and_attack_actions(st_full, config=_cfg(), now_ts=_NOW)
    assert not [
        a for a in acts_full if a.kind == "BUILD_SHIP" and a.target_id == 11 and "[Rubblefields fleet]" in a.reason
    ]


def test_b5_colony_builds_weapons_factory_toward_4_when_idle_stock_and_fields() -> None:
    hub_low = _planet(
        1,
        "02:380:15",
        b9=8,
        b10=10,
        res=Resources(pig_iron=1_000, metal=1_000, kryptonite=1_000, spice=1_000),
        ships={"s11": 5},
    )
    col_idle = _planet(
        2,
        "02:380:14",
        b9=0,
        b10=8,
        b7=4,
        fields_used=120,
        fields_max=200,
        res=Resources(pig_iron=400_000, metal=400_000, kryptonite=400_000, spice=200_000),
        ships={"s11": 0},
    )
    col_full_fields = replace(col_idle, planet_id=3, coords="02:380:13", fields_used=198, fields_max=200)
    col_broke = replace(col_idle, planet_id=4, coords="02:380:12", resources=Resources(pig_iron=50, metal=50))
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=_NOW,
        planets=(hub_low, col_idle, col_full_fields, col_broke),
        active_planet_id=1,
        researches=_BASE_RESEARCH,
        raid_targets=_debris_targets(6, debris_each=5_000_000),
        speedup_factor=5.0,
        raid_stats=_event_stats(active=True),
    )

    acts = plan_actions(st, config=_cfg(), now_ts=_NOW)
    wf_acts = [a for a in acts if a.kind == "BUILD" and a.target_id == 9 and "[Rubblefields fleet]" in a.reason]
    assert [a.planet_id for a in wf_acts] == [2]
    assert wf_acts[0].priority == "P2"
    assert wf_acts[0].executable_now

    # Strictly ahead of P2 colony mines on the same plan.
    p2_mines = [
        i for i, a in enumerate(acts) if a.priority == "P2" and a.kind == "BUILD" and a.target_id in (1, 2, 3, 4)
    ]
    if p2_mines:
        assert acts.index(wf_acts[0]) < p2_mines[0]


def test_b7_derives_concurrent_slots_and_sigma_with_manual_override() -> None:
    # 12 colonies / 155 physical fleet slots (e.g. hub 15 + 11x ~12-13) with colony escape reserve=1.
    planets = [_planet(1, "02:380:15", b9=13, b10=14, ships={"s16": 2, "s10": 5})]
    for idx in range(2, 13):
        planets.append(_planet(idx, f"02:381:{idx:02d}", b9=0, b10=12 - (idx % 2), ships={"s10": 5}))
    slot_limits = {1: 15, **{idx: 13 if idx <= 9 else 12 for idx in range(2, 13)}}
    assert sum(slot_limits.values()) == 155

    ev_st = GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=_NOW,
        planets=tuple(planets),
        active_planet_id=1,
        raid_targets=_debris_targets(3, debris_each=150_000),
        raid_stats={**_event_stats(active=True, pace_behind=False), "fleet_slot_limits": slot_limits},
    )
    ev_normal = resolve_rubblefields_event_state(ev_st, _cfg(), now_ts=_NOW)
    assert ev_normal["max_concurrent_slots"] == 36
    assert summarize_slot_yardstick(ev_st, _cfg(), fleet_slot_limits=slot_limits).sigma == 1.0

    # Pace-behind expands concurrency share & tightens raid reserve sigma.
    ev_behind_st = replace(
        ev_st, raid_stats={**_event_stats(active=True, pace_behind=True), "fleet_slot_limits": slot_limits}
    )
    ev_behind = resolve_rubblefields_event_state(ev_behind_st, _cfg(), now_ts=_NOW)
    assert ev_behind["max_concurrent_slots"] == 50
    assert summarize_slot_yardstick(ev_behind_st, _cfg(), fleet_slot_limits=slot_limits).sigma == 0.75

    # Explicit manual cap overrides auto-derivation.
    ev_manual = resolve_rubblefields_event_state(ev_st, _cfg(rubble_event_max_concurrent_slots=2), now_ts=_NOW)
    assert ev_manual["max_concurrent_slots"] == 2

    # Inactive event keeps 0 concurrent slots and original slot_reserve_sigma.
    no_ev = replace(ev_st, raid_stats={"fleet_slot_limits": slot_limits})
    assert resolve_rubblefields_event_state(no_ev, _cfg(), now_ts=_NOW)["max_concurrent_slots"] == 0
    assert summarize_slot_yardstick(no_ev, _cfg(), fleet_slot_limits=slot_limits).sigma == 2.0


def test_plan_eval_sample_records_pre_cap_harvest_candidates() -> None:
    hub = _planet(1, "02:380:15", b9=8, b10=16, ships={"s11": 500, "s5": 100})
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=_NOW,
        planets=(hub,),
        active_planet_id=1,
        researches=_BASE_RESEARCH,
        raid_targets=_debris_targets(9, debris_each=300_000),
        speedup_factor=1.0,
        raid_stats=_event_stats(active=True),
    )
    acts = plan_actions(st, config=_cfg(), now_ts=_NOW)
    sample = build_plan_eval_sample(st, acts, config=_cfg(), now_ts=_NOW)
    cands = sample["empire"]["fleet_actions"].get("candidates")  # type: ignore[index]
    assert isinstance(cands, dict)
    assert cands["harvest_cap"] == 5
    assert cands["recycle_total"] >= 9
    assert cands["recycle_ready"] >= 5
