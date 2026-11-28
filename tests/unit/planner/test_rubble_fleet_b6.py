"""B6 tests: high-yield harvest RECYCLE (>= R_hi, non-prefix) takes slot precedence over lower-RPH large raids."""

from __future__ import annotations

from datetime import datetime, timezone

from backend.core.config import StrategyConfig
from backend.core.event_rules import RUBBLE_EVENT_PREFIX
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.core.raid_slots import EVENT_RUBBLE_HOLD_MARKER, LARGE_RAID_HOLD_MARKER, keep_slots_for_large_raids
from backend.planner.heuristics import plan_actions, plan_fleet_and_attack_actions
from backend.runtime.commander.payloads import hold_busy_fleet_slots


def _rubble_stats(*, active: bool = True, r_hi: float = 171_549.0) -> dict[str, object]:
    slug = "rubblefields" if active else "spacia_raid"
    return {
        "event_calendar": {
            "active_event": slug,
            "entries": [
                {
                    "slug": slug,
                    "name": "Rubblefields" if active else "Spacia-Raid",
                    "start_date": "2026-11-27",
                    "end_date": "2026-12-03",
                    "active": True,
                }
            ],
        },
        "space_pass_status": {
            "read_ts": 1_795_760_000.0,
            "tasks": [{"name": "Recycle 100 full rubblefields", "done": 50, "goal": 100, "free_collected": False}],
        },
        "slot_yardstick_history": {"empire": {"r_hi": r_hi}},
    }


def _hub(ships: dict[str, int], *, b10: int = 2) -> PlanetState:
    return PlanetState(
        planet_id=1,
        name="Hub",
        coords="02:380:12",
        temperature=20,
        fields_used=120,
        fields_max=300,
        energy=EnergyBalance(5_000, 4_000),
        planet_type="normal",
        buildings={
            "b1": 18,
            "b2": 18,
            "b3": 18,
            "b4": 12,
            "b7": 14,
            "b8": 5,
            "b9": 12,
            "b10": b10,
            "b11": 10,
            "b12": 10,
            "b13": 10,
            "b14": 10,
            "b16": 1,
        },
        resources=Resources(2_000_000, 2_000_000, 2_000_000, 500_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships=dict(ships),
    )


def test_keep_slots_for_large_raids_rekeys_on_value_floor_not_event_prefix() -> None:
    fast_harvest = PlannedAction(
        priority="P2",
        kind="RECYCLE",
        planet_id=1,
        planet_coords="02:380:12",
        target_id=11,
        target_level=80,
        target_name="Rubble -> 02:380:05",
        reason="Harvest ~2,000,000 rubble at 02:380:05 with 80 Recycler(s) (1h 52m RT · 1,071,429 res/h)",
        executable_now=True,
    )
    ev_prefix_even_high = PlannedAction(
        priority="P2",
        kind="RECYCLE",
        planet_id=1,
        planet_coords="02:380:12",
        target_id=11,
        target_level=30,
        target_name="Rubble -> 02:380:06",
        reason=f"{RUBBLE_EVENT_PREFIX} Harvest ~773,000 rubble at 02:380:06 (1x clear · 1h 00m RT · 773,000 res/h)",
        executable_now=True,
    )
    slow_large_raid = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=1,
        planet_coords="02:380:12",
        target_name="Raid -> 02:390:01",
        reason="Raid Spacia [02:390:01] (~600,000 res, 3h 0m RT · 200,000 res/h) [Large raid]",
        executable_now=True,
    )
    out = keep_slots_for_large_raids(
        [fast_harvest, ev_prefix_even_high, slow_large_raid], {1: 1}, {1: 2}, recycle_floor_rph=171_549.0
    )
    assert out[0].executable_now is True
    assert out[1].executable_now is False  # Event-bypass prefix never displaces large raids.
    assert out[2].executable_now is False
    assert EVENT_RUBBLE_HOLD_MARKER in out[2].reason.lower()

    # When the large raid yields MORE res/h than the high-value RECYCLE, the large raid still wins the slot.
    faster_large_raid = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=1,
        planet_coords="02:380:12",
        target_name="Raid -> 02:380:09",
        reason="Raid Target [02:380:09] (~2.5M res, 1h 0m RT · 2,500,000 res/h) [Large raid]",
        executable_now=True,
    )
    out2 = keep_slots_for_large_raids([fast_harvest, faster_large_raid], {1: 1}, {1: 2}, recycle_floor_rph=171_549.0)
    assert out2[0].executable_now is False
    assert LARGE_RAID_HOLD_MARKER in out2[0].reason.lower()
    assert out2[1].executable_now is True

    # Below-floor harvest RECYCLE (50k < 171.5k) stays behind large raid even if raid is slower in edge fixtures.
    low_harvest = PlannedAction(
        priority="P2",
        kind="RECYCLE",
        planet_id=1,
        planet_coords="02:380:12",
        target_id=11,
        target_level=2,
        target_name="Rubble -> 02:380:08",
        reason="Harvest ~50,000 rubble at 02:380:08 with 2 Recycler(s) (1h 0m RT · 50,000 res/h)",
        executable_now=True,
    )
    out3 = keep_slots_for_large_raids([low_harvest, slow_large_raid], {1: 1}, {1: 2}, recycle_floor_rph=171_549.0)
    assert out3[0].executable_now is False
    assert out3[1].executable_now is True


def test_hub_flies_high_yield_harvest_recycle_ahead_of_lower_rph_raid_end_to_end() -> None:
    now_ts = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc).timestamp()
    # Hub has b10=2 (3 physical slots, 1 reserved for starbase/escape = 2 non-escape, 1 in flight -> 1 free slot!).
    # Hub holds 100 s11 while debris is 5.3M (so NOT 1-wave event bypass; emits "Harvest ~...").
    hub = _hub({"s11": 100, "s3": 4, "s7": 50}, b10=2)
    in_flight = (
        QueueJob(
            category="fleet",
            name="Save → [02:380:12]",
            remaining_text="2h",
            remaining_seconds=7200.0,
            queue_slot=1,
            detail="1x s16",
            origin_coords="02:380:12",
        ),
    )
    targets = (
        {
            "coords": "02:380:05",
            "owner": "",
            "planet_name": "",
            "has_debris": True,
            "debris_pig_iron": 5_300_000,
            "debris_metal": 0,
            "debris_kryptonite": 0,
            "debris_spice": 0,
        },
        {
            "coords": "02:370:05",
            "owner": "SpaciaTarget",
            "planet_name": "Spacia-1",
            "status_color": "yellow",
            "is_spacia": True,
            "last_spied_ts": now_ts - 60.0,
            "metal": 400_000,
            "kryptonite": 400_000,
            "pig_iron": 200_000,
            "spice": 200_000,
            "defenses": {},
            "ships": {},
        },
    )
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now_ts,
        active_planet_id=1,
        planets=(hub,),
        researches={"r4": 8, "r5": 8, "r6": 8, "r15": 1},
        active_queues=in_flight,
        raid_targets=targets,
        raid_stats=_rubble_stats(active=True, r_hi=171_549.0),
    )
    cfg = StrategyConfig(
        planner_mode="priority",
        allow_raids=True,
        allow_galaxy_scan=False,
        allow_colonize=False,
        allow_research=False,
        allow_shipyard=False,
        allow_transport=False,
        reserved_spy_slots=0,
        colony_escape_reserved_slots=1,
        slot_yardstick_enabled=False,
    )
    acts = plan_actions(st, config=cfg, now_ts=now_ts)
    rec = [a for a in acts if a.kind == "RECYCLE" and a.planet_id == 1]
    assert len(rec) == 1
    assert rec[0].executable_now is True
    assert rec[0].reason.startswith("Harvest ~")

    fleet_acts = plan_fleet_and_attack_actions(st, config=cfg, now_ts=now_ts)
    p2_exec = [a for a in fleet_acts if a.priority == "P2" and a.executable_now and a.kind in ("RECYCLE", "ATTACK")]
    assert p2_exec and p2_exec[0].kind == "RECYCLE"

    re_sorted = hold_busy_fleet_slots(fleet_acts, fleet_slot_cooldowns={999: 10.0}, re_sort_priority=True, state=st)
    p2_cmd = [a for a in re_sorted if a.priority == "P2" and a.executable_now and a.kind in ("RECYCLE", "ATTACK")]
    assert p2_cmd and p2_cmd[0].kind == "RECYCLE"

    slower_rub = PlannedAction(
        priority="P2",
        kind="RECYCLE",
        planet_id=1,
        planet_coords="02:380:12",
        target_id=11,
        target_level=20,
        target_name="Rubble -> 02:385:05",
        reason="Harvest ~500,000 rubble at 02:385:05 with 20 Recycler(s) (2h RT · 250,000 res/h)",
        executable_now=True,
    )
    faster_raid = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=1,
        planet_coords="02:380:12",
        target_name="Raid -> 02:380:09",
        reason="Raid Target [02:380:09] (~2.0M res, 1h RT · 2,000,000 res/h) [Large raid]",
        executable_now=True,
    )
    busy_other = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=2,
        planet_coords="02:380:13",
        target_name="Raid -> 02:380:10",
        reason="Raid Target [02:380:10] (~1.0M res, 2h RT · 500,000 res/h)",
        executable_now=True,
    )
    cmd_ordered = hold_busy_fleet_slots(
        [slower_rub, faster_raid, busy_other],
        fleet_slot_cooldowns={2: 10.0},
        re_sort_priority=True,
        recycle_floor_rph=171_549.0,
    )
    assert [a for a in cmd_ordered if a.planet_id == 1][0].kind == "ATTACK"
