"""Tests for the fleet part of the plan evaluation sample (`backend.planner.plan_eval_fleet`).

The functions are pure: fleet jobs and planned actions in, plain JSON-ready data out.
"""

from __future__ import annotations

import json

from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.planner.plan_eval import build_plan_eval_sample
from backend.planner.plan_eval_fleet import (
    MAX_FLEET_ACTION_ROWS,
    colony_slot_use,
    fleets_by_origin,
    hold_labels,
    summarize_escape_reserve_stations,
    summarize_fleet_actions,
)

FULL = "[Hold: Fleet slots full (5/5 in flight)]"
SPY_RESERVED = "[Hold: Fleet slot reserved for Spy probes (6/7 in flight, 1 reserved)]"
SCAN_OFF = "[Hold: allow_galaxy_scan=false in Config]"


def _planet(pid: int, coords: str, *, fleet_base: int = 5, ships: dict[str, int] | None = None) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Colony{pid}",
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=70,
        fields_max=300,
        resources=Resources(60_000, 10_000, 50_000, 10_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(produced=4000, used=1500),
        buildings={"b1": 16, "b2": 10, "b10": fleet_base},
        ships=dict(ships or {}),
        economy_rates={"resource1": 100, "resource2": 0, "resource3": 100, "resource4": 100},
    )


def _state(*planets: PlanetState, queues: tuple[QueueJob, ...] = ()) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=5000.0,
        planets=tuple(planets),
        active_planet_id=planets[0].planet_id,
        researches={"r1": 8},
        active_queues=queues,
        speedup_factor=20.0,
    )


def _fleet(name: str, detail: str, origin: str) -> QueueJob:
    return QueueJob("fleet", name, detail=detail, origin_coords=origin)


def _action(kind: str, coords: str, target: str, reason: str, *, ready: bool = False) -> PlannedAction:
    return PlannedAction(
        priority="P2",
        kind=kind,
        planet_id=801,
        planet_coords=coords,
        target_name=target,
        reason=reason,
        executable_now=ready,
    )


QUEUES = (
    _fleet("Recycle ↩ [02:347:08] Debris", "Returning · 3 Recycler", "02:380:12"),
    _fleet("Recycle → [02:344:14] Debris", "Outbound · 3 Recycler", "[02:380:12]"),
    _fleet("Attack ↩ [02:400:05] Colony", "Returning · 6 Large transport", "02:380:12"),
    _fleet("Transport → [02:381:10] #TE Planet", "Outbound · 2 Transmitter", "02:380:12"),
    _fleet("Recycle → [02:338:07] Debris", "Outbound · 4 Recycler", "02:381:07"),
    QueueJob("fleet", "Transmitter", detail="Shipyard: 2 queued", origin_coords="02:380:12"),
    QueueJob("building", "Fleet base", origin_coords="02:381:07"),
)


def test_hold_labels_drop_the_numbers_so_equal_holds_count_together() -> None:
    assert hold_labels(f"Harvest ~55,250 rubble at 02:347:10 with 3 Recycler(s) (5h 07m RT · 10,799 res/h) {FULL}") == [
        "fleet slots full"
    ]
    assert hold_labels("[Hold: Fleet slots full (7/7 in flight)]") == ["fleet slots full"]
    assert hold_labels(f"One-way deploy 6x s2 to #TH Planet {SPY_RESERVED}") == ["fleet slot reserved for spy probes"]
    assert hold_labels(f"Send Spy probe (s10) to scout Spacia 02:382:07 {SCAN_OFF} {FULL}") == [
        "allow_galaxy_scan=false in config",
        "fleet slots full",
    ]
    assert hold_labels("Spacia raid [Hold: need stationed attack/transport ships; allow_raids=false in Config]") == [
        "need stationed attack/transport ships",
        "allow_raids=false in config",
    ]
    assert hold_labels("Spacia raid ~639,060 res (5h 21m RT · 119,404 res/h) (ratio 999.0x) [Safe >=1.4x]") == []
    assert hold_labels("") == []


def test_fleets_are_counted_per_origin_colony_and_mission() -> None:
    home = _planet(801, "02:380:12", fleet_base=7)
    colony = _planet(802, "02:381:07", fleet_base=5)
    idle = _planet(803, "02:381:04", fleet_base=5)
    by_origin = fleets_by_origin(_state(home, colony, idle, queues=QUEUES))

    # The shipyard order and the building job are not fleets in flight.
    assert by_origin == {
        "02:380:12": {"recycle": 2, "attack": 1, "transport": 1},
        "02:381:07": {"recycle": 1},
    }
    assert colony_slot_use(home, by_origin, 7) == {
        "level": 7,
        "limit": 7,
        "used": 4,
        "missions": {"attack": 1, "recycle": 2, "transport": 1},
    }
    # Without a known limit the block says only what was seen.
    assert colony_slot_use(colony, by_origin) == {"level": 5, "used": 1, "missions": {"recycle": 1}}
    assert colony_slot_use(idle, by_origin, 5) == {"level": 5, "limit": 5, "used": 0, "missions": {}}


def test_fleet_actions_are_counted_by_kind_with_what_holds_them() -> None:
    actions = [
        _action("SPY", "02:380:12", "02:382:07 (Spacia)", f"Send Spy probe (s10) to scout Spacia 02:382:07 {SCAN_OFF}"),
        _action(
            "RECYCLE",
            "02:379:04",
            "Rubble -> 02:345:10",
            f"Harvest ~83,540 rubble at 02:345:10 with 4 Recycler(s) (5h 07m RT · 16,329 res/h) {FULL}",
        ),
        _action(
            "RECYCLE",
            "02:381:04",
            "Rubble -> 02:345:07",
            f"Harvest ~60,094 rubble at 02:345:07 with 3 Recycler(s) (5h 22m RT · 11,183 res/h) {FULL}",
        ),
        _action(
            "ATTACK",
            "02:380:12",
            "02:286:15 (Spacia)",
            "Spacia raid ~1,220,000 res (5h 18m RT · 230,015 res/h) (ratio 999.0x) [Safe >=1.4x]",
            ready=True,
        ),
        _action("STATION", "02:380:12", "Station -> 02:379:05", f"One-way deploy 6x s2 to #TT Planet {SPY_RESERVED}"),
        _action("BUILD", "02:380:12", "Fleet base", "AI-Planner #3: build Fleet base L8", ready=True),
    ]
    summary = summarize_fleet_actions(actions)

    assert summary["by_kind"] == {
        "SPY": {"n": 1, "ready": 0, "holds": {"allow_galaxy_scan=false in config": 1}},
        "RECYCLE": {"n": 2, "ready": 0, "holds": {"fleet slots full": 2}},
        "ATTACK": {"n": 1, "ready": 1, "holds": {}},
        "STATION": {"n": 1, "ready": 0, "holds": {"fleet slot reserved for spy probes": 1}},
    }
    rows = summary["list"]
    assert [row["kind"] for row in rows] == ["SPY", "RECYCLE", "RECYCLE", "ATTACK", "STATION"]  # the build is no flight
    assert rows[1] == {
        "kind": "RECYCLE",
        "from": "02:379:04",
        "to": "Rubble -> 02:345:10",
        "ready": False,
        "holds": ["fleet slots full"],
        "res_per_hour": 16_329,
    }
    assert rows[3]["ready"] is True and rows[3]["res_per_hour"] == 230_015
    assert "res_per_hour" not in rows[0]  # a probe flight states no yield


def test_fleet_action_rows_are_capped_while_the_counts_cover_every_action() -> None:
    many = [
        _action("RECYCLE", "02:379:04", f"Rubble -> 02:34{i % 10}:10", f"Harvest ({i:,} res/h) {FULL}")
        for i in range(MAX_FLEET_ACTION_ROWS + 6)
    ]
    summary = summarize_fleet_actions(many)
    assert len(summary["list"]) == MAX_FLEET_ACTION_ROWS
    assert summary["by_kind"]["RECYCLE"] == {
        "n": MAX_FLEET_ACTION_ROWS + 6,
        "ready": 0,
        "holds": {"fleet slots full": MAX_FLEET_ACTION_ROWS + 6},
    }
    assert summarize_fleet_actions([]) == {"by_kind": {}, "list": []}


def test_sample_carries_slot_use_per_colony_and_the_fleet_actions() -> None:
    home = _planet(801, "02:380:12", fleet_base=7, ships={"s2": 24, "s3": 2})
    colony = _planet(802, "02:381:07", fleet_base=5)
    held_raid = _action(
        "ATTACK",
        "02:380:12",
        "02:286:15 (Spacia)",
        f"Spacia raid ~1,220,000 res (5h 18m RT · 230,015 res/h) (ratio 999.0x) [Safe >=1.4x] {SPY_RESERVED}",
    )
    sample = build_plan_eval_sample(
        _state(home, colony, queues=QUEUES), [held_raid], fleet_slot_limits={801: 7, 802: 5}
    )

    by_pid = {row["planet_id"]: row for row in sample["colonies"]}
    assert by_pid[801]["slots"] == {
        "level": 7,
        "limit": 7,
        "used": 4,
        "missions": {"attack": 1, "recycle": 2, "transport": 1},
    }
    assert by_pid[802]["slots"] == {"level": 5, "limit": 5, "used": 1, "missions": {"recycle": 1}}
    assert by_pid[801]["ships"] == {"s2": 24, "s3": 2}
    assert sample["empire"]["fleet_actions"]["by_kind"] == {
        "ATTACK": {"n": 1, "ready": 0, "holds": {"fleet slot reserved for spy probes": 1}}
    }
    assert sample["empire"]["fleet"]["in_flight"] == 5

    # Without the bridge's limits the sample still says what the game state shows.
    plain = build_plan_eval_sample(_state(home, colony, queues=QUEUES), [])
    assert "limit" not in plain["colonies"][0]["slots"]
    json.dumps(sample)  # the whole sample is plain JSON


def test_scoreboard_missions_and_yardstick_classes_agree_across_live_recycler_shapes() -> None:
    home = _planet(801, "02:380:12", fleet_base=14, ships={"s11": 50, "s3": 20})
    queues = (
        _fleet("Transport → [02:381:10] #TE Planet", "Outbound · 60 Recycler, 10 Large transport", "02:380:12"),
        _fleet("Transport → [02:381:11] Harvest Rock", "Outbound · 20 Recycler", "02:380:12"),
        _fleet("Station → [02:381:04] Colony", "Outbound · 15 Recycler", "02:380:12"),
        _fleet("Recycle → [02:385:09] Debris", "Outbound · 3 Recycler", "02:380:12"),
        _fleet("Attack → [02:357:08] Spacia Planet", "Outbound · 40 Large transport, 10 Transmitter", "02:380:12"),
    )
    rs = {
        "slot_yardstick_history": {
            "empire": {"hi_count_24h": 10, "hi_rt_count": 10, "hi_mean_rt_h": 2.0, "r_hi": 200_000.0, "r_hi_count": 10},
            "by_planet": {
                "801": {"hi_count_24h": 10, "hi_rt_count": 10, "hi_mean_rt_h": 2.0, "r_hi": 200_000.0, "r_hi_count": 10}
            },
            "recent_classes": [],
        }
    }
    st = GameState(
        universe_id=31,
        user_id=1,
        nickname="cmdr",
        timestamp=5000.0,
        planets=(home,),
        active_planet_id=801,
        researches={"r1": 8},
        active_queues=queues,
        speedup_factor=20.0,
        raid_stats=rs,
    )
    sample = build_plan_eval_sample(st, [], fleet_slot_limits={801: 15})
    missions = sample["empire"]["fleet"]["missions"]
    assert {k: v["fleets"] for k, v in missions.items()} == {
        "transport": 2,
        "station": 1,
        "recycle": 1,
        "attack": 1,
    }
    sy = sample["empire"]["slot_yardstick"]
    assert (sy["in_flight_high"], sy["in_flight_low"], sy["in_flight_event"]) == (4, 1, 0)


def test_escape_reserve_station_telemetry_and_non_truncation() -> None:
    starbase_hold = "[Hold: Fleet slot reserved for starbase escape (11/12 in flight, 1 reserved)]"
    tr_raid_hold = (
        "[Hold: Fleet slot reserved for Transport (10/12 in flight, 1 reserved)] "
        "[Hold: Large raid waiting for Fleet slots (10/12 in flight)]"
    )
    resv_ready = _action(
        "STATION", "02:380:12", "02:379:04", "Station 25x s3 to 02:379:04 [Colony escape reserve]", ready=True
    )
    resv_spy = _action(
        "STATION",
        "02:380:12",
        "02:381:04",
        f"Station 25x s3 to 02:381:04 [Colony escape reserve] {SPY_RESERVED}",
        ready=False,
    )
    resv_sb = _action(
        "STATION",
        "02:380:12",
        "02:381:10",
        f"Station 11x s3 to 02:381:10 [Colony escape reserve] {starbase_hold}",
        ready=False,
    )
    resv_tr_raid = _action(
        "STATION",
        "02:380:12",
        "02:378:04",
        f"Station 19x s3 to 02:378:04 [Colony escape reserve] {tr_raid_hold}",
        ready=False,
    )
    regular_st = _action("STATION", "02:380:12", "02:381:04", f"Redeploy fleet {FULL}", ready=False)

    fa_direct = summarize_fleet_actions([resv_ready, resv_spy, regular_st])
    assert fa_direct["escape_reserve_station"] == {
        "n": 2,
        "ready": 1,
        "holds": {"fleet slot reserved for spy probes": 1},
    }
    assert fa_direct["list"][0]["tag"] == "escape_reserve"
    assert fa_direct["list"][1]["tag"] == "escape_reserve"
    assert "tag" not in fa_direct["list"][2]

    # Even when > MAX_FLEET_ACTION_ROWS non-reserve rows push reserve rows off `list[:24]`, both metrics stay exact.
    filler = [
        _action("RECYCLE", "02:380:12", f"02:350:{i + 1:02d}", f"Harvest rubble #{i}", ready=True)
        for i in range(MAX_FLEET_ACTION_ROWS + 1)
    ]
    home = _planet(801, "02:380:12", fleet_base=12, ships={"s3": 100})
    all_actions = [*filler, resv_ready, resv_spy, resv_sb, resv_tr_raid]
    sample = build_plan_eval_sample(_state(home), all_actions, fleet_slot_limits={801: 12})
    assert len(sample["empire"]["fleet_actions"]["list"]) == MAX_FLEET_ACTION_ROWS
    expected_holds = {
        "fleet slot reserved for spy probes": 1,
        "fleet slot reserved for starbase escape": 1,
        "fleet slot reserved for transport": 1,
        "large raid waiting for fleet slots": 1,
    }
    assert sample["empire"]["fleet_actions"]["escape_reserve_station"] == {
        "n": 4,
        "ready": 1,
        "holds": expected_holds,
    }
    resv_summary = sample["empire"]["escape_reserve"]["station"]
    assert resv_summary == summarize_escape_reserve_stations(all_actions)
    assert resv_summary["n"] == 4 and resv_summary["ready"] == 1
    assert resv_summary["holds"] == expected_holds
    assert len(resv_summary["items"]) == 4
    serialized_items = json.dumps(resv_summary["items"])
    for coords in ("02:379:04", "02:381:04", "02:381:10", "02:378:04"):
        assert coords in serialized_items

    empty_sample = build_plan_eval_sample(_state(home), [])
    assert empty_sample["empire"]["escape_reserve"] == {"station": {"n": 0, "ready": 0, "holds": {}, "items": []}}
    assert "escape_reserve_station" not in empty_sample["empire"]["fleet_actions"]
    json.dumps(sample)
