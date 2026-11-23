"""Tests for plan provenance (`backend.planner.provenance`) and the plan evaluation sample (`plan_eval`).

Both modules are pure: they take a game state and the actions the planner produced and return plain data.
"""

from __future__ import annotations

import json

import pytest

from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.planner.plan_eval import (
    STORAGE_FULL_LOST_SHARE,
    build_plan_eval_sample,
    count_actions_by_rule,
    summarize_fleet,
)
from backend.planner.provenance import (
    PLAN_TAG_AI_THROTTLE,
    PLAN_TAG_EMPIRE_SMELT,
    PLAN_TAG_FILL,
    PLAN_TAG_INFRA_CARGO,
    PLAN_TAG_LOAN,
    PLAN_TAG_MANUAL_QUEUE,
    PLAN_TAG_OTHER,
    PLAN_TAG_PLAN_STEP,
    PLAN_TAG_PLAN_TRANSPORT,
    PLAN_TAGS,
    classify_plan_reason,
    find_planned_action,
)

LOAN_REASON = (
    "Supply Beta [02:380:02] (40,000M · 40,000 res / 1-way 10m · RT 20m, 120,000 res/h via 2x s2) for "
    "AI-Planner: Development center L9 [Plan order loan] lends 30,000 held for its own step #41 to step #12"
)
SUPPLY_REASON = "Supply Beta [02:380:02] (12,000K · 12,000 res / 1-way 15m · RT 30m) for AI-Planner: Spice mine L20"


def _planet(
    pid: int,
    coords: str,
    *,
    stock: Resources = Resources(60_000, 10_000, 50_000, 10_000),
    storage: Resources = Resources(500_000, 500_000, 500_000, 500_000),
    b2: int = 10,
    b2_pct: int = 0,
    ships: dict[str, int] | None = None,
    planet_type: str = "normal",
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Colony{pid}",
        coords=coords,
        planet_type=planet_type,
        temperature=25,
        fields_used=70,
        fields_max=300,
        resources=stock,
        storage=storage,
        energy=EnergyBalance(produced=4000, used=1500),
        buildings={"b1": 16, "b2": b2, "b3": 4, "b4": 4, "b5": 14},
        ships=dict(ships or {}),
        economy_rates={"resource1": 100, "resource2": b2_pct, "resource3": 100, "resource4": 100},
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


def _action(
    kind: str,
    pid: int,
    reason: str,
    *,
    target_id: int | None = None,
    target_level: int | None = None,
    target_name: str = "",
    ready: bool = False,
    cost: Resources = Resources(),
    missing: Resources = Resources(),
    manual_queue_id: int | None = None,
) -> PlannedAction:
    return PlannedAction(
        priority="P2",
        kind=kind,
        planet_id=pid,
        planet_coords=f"02:380:{pid % 100:02d}",
        target_name=target_name or kind,
        reason=reason,
        target_id=target_id,
        target_level=target_level,
        cost=cost,
        missing=missing,
        executable_now=ready,
        manual_queue_id=manual_queue_id,
    )


@pytest.mark.parametrize(
    ("kind", "reason", "manual_id", "tag", "seq"),
    [
        (
            "BUILD",
            "AI-Planner fill #212: build Metal warehouse L6 while Development center waits",
            None,
            PLAN_TAG_FILL,
            212,
        ),
        ("BUILD", "AI-Planner #7: build Pig iron mine L25", None, PLAN_TAG_PLAN_STEP, 7),
        (
            "WAIT_RESOURCES",
            "AI-Planner #19: build Development center L11 (build queue full)",
            None,
            PLAN_TAG_PLAN_STEP,
            19,
        ),
        ("RESEARCH", "AI-Planner #103: research Mining technology L14", None, PLAN_TAG_PLAN_STEP, 103),
        ("TRANSPORT", LOAN_REASON, None, PLAN_TAG_LOAN, 12),
        ("TRANSPORT", SUPPLY_REASON, None, PLAN_TAG_PLAN_TRANSPORT, None),
        (
            "BUILD_SHIP",
            "Fleet build target (3/10 Large transport) [Plan infra cargo target]",
            None,
            PLAN_TAG_INFRA_CARGO,
            None,
        ),
        (
            "THROTTLE_BUILDING",
            "AI-Planner empire: empire waiting steps need 400,000 more Metal than pooled stock; smelt this colony's spare",
            None,
            PLAN_TAG_EMPIRE_SMELT,
            None,
        ),
        (
            "THROTTLE_BUILDING",
            "AI-Planner: Spice mine needs 12,000 more Metal on this colony",
            None,
            PLAN_TAG_AI_THROTTLE,
            None,
        ),
        ("BUILD", "AI-Planner #7: build Pig iron mine L25", 55, PLAN_TAG_MANUAL_QUEUE, 7),
        ("BUILD_SHIP", "Fleet build target (2/4 Phoenix)", None, PLAN_TAG_OTHER, None),
        ("RECYCLE", "Harvest ~120,000 rubble at 02:344:06 with 3 Recycler(s)", None, PLAN_TAG_OTHER, None),
        ("BUILD", "", None, PLAN_TAG_OTHER, None),
    ],
)
def test_classify_plan_reason_names_the_rule_and_the_step(
    kind: str, reason: str, manual_id: int | None, tag: str, seq: int | None
) -> None:
    assert classify_plan_reason(kind, reason, manual_queue_id=manual_id) == (tag, seq)
    assert tag in PLAN_TAGS


def test_find_planned_action_links_an_api_build_to_the_plan_step_that_asked_for_it() -> None:
    waiting = _action(
        "WAIT_RESOURCES", 801, "AI-Planner #19: build Development center L11", target_id=7, target_level=11
    )
    fill = _action(
        "BUILD", 801, "AI-Planner fill #212: build Metal warehouse L6", target_id=12, target_level=6, ready=True
    )
    other_colony = _action(
        "BUILD", 802, "AI-Planner #20: build Metal warehouse L6", target_id=12, target_level=6, ready=True
    )
    plan = [waiting, fill, other_colony]

    api_fill = _action("BUILD", 801, "API build command (cross-planet check)", target_id=12, target_level=6, ready=True)
    assert find_planned_action(plan, api_fill) is fill
    # A step listed as waiting is the same step once the commander can start it.
    api_step = _action("BUILD", 801, "API build command", target_id=7, target_level=11, ready=True)
    assert find_planned_action(plan, api_step) is waiting
    # The operator builds something the plan never asked for.
    api_manual = _action("BUILD", 801, "API build command", target_id=3, target_level=5, ready=True)
    assert find_planned_action(plan, api_manual) is None
    assert find_planned_action([], api_fill) is None


def test_find_planned_action_prefers_the_ready_action_at_the_same_level() -> None:
    old_level = _action("WAIT_RESOURCES", 801, "AI-Planner #5: build Spice mine L19", target_id=4, target_level=19)
    ready = _action("BUILD", 801, "AI-Planner #9: build Spice mine L20", target_id=4, target_level=20, ready=True)
    executed = _action("BUILD", 801, "API build command", target_id=4, target_level=20, ready=True)
    assert find_planned_action([old_level, ready], executed) is ready


def test_find_planned_action_matches_fleet_actions_by_destination_and_research_across_colonies() -> None:
    loan = _action(
        "TRANSPORT", 801, LOAN_REASON, target_id=802, target_name="Transport -> 02:380:02 (Beta)", ready=True
    )
    raid = _action(
        "ATTACK", 801, "Spacia raid (ratio 2.1) [Safe >=1.4x]", target_name="02:382:07 Spacia Planet", ready=True
    )
    research = _action("RESEARCH", 801, "AI-Planner #103: research Mining technology L14", target_id=1, target_level=14)
    plan = [loan, raid, research]

    api_transport = _action("TRANSPORT", 801, "API inter-planet transport command", target_id=802, ready=True)
    assert find_planned_action(plan, api_transport) is loan
    api_attack = _action("ATTACK", 801, "API attack command", target_name="2:382:7", ready=True)
    assert find_planned_action(plan, api_attack) is raid
    api_attack_elsewhere = _action("ATTACK", 801, "API attack command", target_name="02:399:01", ready=True)
    assert find_planned_action(plan, api_attack_elsewhere) is None
    api_research = _action("RESEARCH", 802, "API research command", target_id=1, target_level=14, ready=True)
    assert find_planned_action(plan, api_research) is research


def test_sample_counts_output_lost_to_a_full_warehouse_and_furnace_capacity() -> None:
    full_kry = _planet(801, "02:380:01", stock=Resources(60_000, 10_000, 500_000, 10_000), b2=10, b2_pct=100)
    roomy = _planet(802, "02:380:02", b2=12, b2_pct=0)
    sample = build_plan_eval_sample(_state(full_kry, roomy), [], active_builders=1)

    by_pid = {row["planet_id"]: row for row in sample["colonies"]}
    assert by_pid[801]["full"] == ["kryptonite"]
    assert by_pid[802]["full"] == []
    kry_rate = by_pid[801]["rate"]["kryptonite"]
    assert kry_rate > 0
    assert by_pid[801]["lost"]["kryptonite"] == pytest.approx(kry_rate * STORAGE_FULL_LOST_SHARE, abs=1)
    assert sample["empire"]["lost"] == {
        "pig_iron": 0,
        "metal": 0,
        "kryptonite": by_pid[801]["lost"]["kryptonite"],
        "spice": 0,
    }

    totals = sample["totals"]
    assert totals["total_colonies"] == 2 and totals["active_builders"] == 1
    assert totals["furnaces_on"] == 1
    assert totals["lost_per_hour"] == pytest.approx(by_pid[801]["lost"]["kryptonite"], abs=1)
    # Capacity counts both furnaces at 100%; only the one switched on makes Metal.
    furnace = sample["empire"]["furnace"]
    assert furnace == {
        "capacity": by_pid[801]["furnace_capacity"] + by_pid[802]["furnace_capacity"],
        "on": by_pid[801]["furnace_capacity"],
        "count": 2,
        "count_on": 1,
    }
    assert totals["metal_per_hour"] == pytest.approx(by_pid[801]["furnace_capacity"], abs=1)
    assert totals["furnace_capacity_per_hour"] == pytest.approx(furnace["capacity"], abs=1)
    assert totals["stock_total"] == sum(sample["empire"]["stock"].values())


def test_sample_sets_next_step_costs_against_what_the_empire_holds() -> None:
    short_of_metal = _planet(801, "02:380:01", stock=Resources(60_000, 10_000, 50_000, 10_000))
    rich = _planet(802, "02:380:02", stock=Resources(900_000, 20_000, 400_000, 10_000), storage=Resources(*[10**7] * 4))
    moon = _planet(900, "02:380:03", planet_type="asteroid")
    actions = [
        _action(
            "WAIT_RESOURCES",
            801,
            "AI-Planner #19: build Development center L11",
            target_id=7,
            target_level=11,
            target_name="Development center",
            cost=Resources(0, 300_000, 40_000, 0),
            missing=Resources(0, 290_000, 0, 0),
        ),
        _action(
            "BUILD",
            802,
            "AI-Planner fill #30: build Pig iron warehouse L9",
            target_id=11,
            target_level=9,
            ready=True,
            cost=Resources(500_000, 0, 0, 0),
        ),
        _action("BUILD_SHIP", 802, "Fleet build target (1/2 Phoenix)", target_id=7, target_level=1),
    ]
    diagnosis = {
        "counts": {"building": 0, "waiting_metal": 1, "ready_not_started": 1},
        "colonies": [
            {
                "planet_id": 801,
                "state": "waiting_metal",
                "reason": "Waiting for 290,000 Metal",
                "idle_with_affordable_target_step": True,
            },
            {
                "planet_id": 802,
                "state": "ready_not_started",
                "reason": "Ready",
                "idle_with_affordable_target_step": False,
            },
        ],
    }
    inbound = {801: Resources(0, 50_000, 0, 0)}
    sample = build_plan_eval_sample(
        _state(short_of_metal, rich, moon), actions, diagnosis=diagnosis, inbound_cargo_by_planet=inbound
    )

    empire = sample["empire"]
    assert [row["planet_id"] for row in sample["colonies"]] == [801, 802]  # the asteroid is not a colony
    assert empire["next_cost"] == {"pig_iron": 500_000, "metal": 300_000, "kryptonite": 40_000, "spice": 0}
    assert empire["next_missing"] == {"pig_iron": 0, "metal": 290_000, "kryptonite": 0, "spice": 0}
    assert empire["inbound"]["metal"] == 50_000
    # 30,000 Metal held + 50,000 in flight against 300,000 needed: Metal is what the next steps lack.
    assert empire["spare"]["metal"] == 30_000 + 50_000 - 300_000
    assert empire["binding"] == "metal"
    assert empire["idle"] == {
        "counts": {"building": 0, "waiting_metal": 1, "ready_not_started": 1},
        "idle_with_affordable": 1,
        "ready_not_started": 1,
    }
    assert sample["totals"]["idle_with_affordable"] == 1

    first = sample["colonies"][0]
    assert first["state"] == "waiting_metal" and first["idle_affordable"] is True
    assert first["next"] == {
        "kind": "WAIT_RESOURCES",
        "target_id": 7,
        "target_level": 11,
        "label": "Development center",
        "tag": PLAN_TAG_PLAN_STEP,
        "seq": 19,
        "executable": False,
        "cost": {"pig_iron": 0, "metal": 300_000, "kryptonite": 40_000, "spice": 0},
        "missing": {"pig_iron": 0, "metal": 290_000, "kryptonite": 0, "spice": 0},
    }
    assert sample["colonies"][1]["next"]["tag"] == PLAN_TAG_FILL
    assert empire["actions"]["by_tag"] == {
        PLAN_TAG_PLAN_STEP: {"n": 1, "ready": 0},
        PLAN_TAG_FILL: {"n": 1, "ready": 1},
        PLAN_TAG_OTHER: {"n": 1, "ready": 0},
    }
    json.dumps(sample)  # the whole sample is plain JSON


def test_sample_names_no_binding_resource_when_the_empire_holds_enough() -> None:
    planet = _planet(801, "02:380:01", stock=Resources(600_000, 400_000, 500_000, 10_000))
    step = _action(
        "WAIT_RESOURCES",
        801,
        "AI-Planner #2: build Fusion plant L15",
        target_id=5,
        cost=Resources(100_000, 0, 50_000, 0),
    )
    sample = build_plan_eval_sample(_state(planet), [step])
    assert sample["empire"]["binding"] == ""
    assert sample["empire"]["idle"]["counts"] == {}


def test_fleet_summary_reads_missions_hulls_and_cargo_from_the_fleet_queue() -> None:
    home = _planet(801, "02:380:01", ships={"s1": 4, "s2": 0, "s11": 12})
    queues = (
        QueueJob(
            "fleet", "Attack → [02:382:07] Spacia Planet", detail="Outbound · 1 Large transport, 10 Small fighter"
        ),
        QueueJob(
            "fleet",
            "Attack ↩ [02:358:15] Spacia Planet",
            detail="Returning · 4 Large transport, 2 Transmitter",
            cargo=Resources(100, 200, 300, 400),
        ),
        QueueJob(
            "fleet",
            "Transport → [02:380:02] Beta",
            detail="Outbound · 2 Large transport",
            cargo=Resources(0, 5_000, 0, 0),
        ),
        QueueJob("fleet", "Large transport", detail="Shipyard: 3 queued"),
        QueueJob("building", "Pig iron mine"),
    )
    fleet = summarize_fleet(_state(home, queues=queues), [home])

    assert fleet["docked"] == {"s1": 4, "s11": 12}
    assert fleet["in_flight"] == 3  # the shipyard order and the building job are not fleets in flight
    assert fleet["missions"]["attack"] == {
        "fleets": 2,
        "returning": 1,
        "hulls": {"Large transport": 5, "Small fighter": 10, "Transmitter": 2},
        "cargo": 1_000,
    }
    assert fleet["missions"]["transport"] == {
        "fleets": 1,
        "returning": 0,
        "hulls": {"Large transport": 2},
        "cargo": 5_000,
    }


def test_count_actions_by_rule_separates_ready_actions() -> None:
    actions = [
        _action("BUILD", 801, "AI-Planner fill #3: build Metal warehouse L4", ready=True),
        _action("BUILD", 802, "AI-Planner fill #4: build Metal warehouse L4", ready=False),
        _action("TRANSPORT", 801, LOAN_REASON, ready=True),
    ]
    counts = count_actions_by_rule(actions)
    assert counts["n"] == 3 and counts["ready"] == 2
    assert counts["by_tag"] == {PLAN_TAG_FILL: {"n": 2, "ready": 1}, PLAN_TAG_LOAN: {"n": 1, "ready": 1}}
    assert counts["by_kind"] == {"BUILD": {"n": 2, "ready": 1}, "TRANSPORT": {"n": 1, "ready": 1}}


def test_plan_eval_sample_includes_compact_alien_summary() -> None:
    planet = _planet(901, "02:380:01")
    alien_st = {
        "wave_active": True,
        "fleet_assembled": True,
        "attacks_used": 2,
        "attacks_max": 100,
        "emblems_looted": 16,
        "emblems_max": 1500,
        "holes": [
            {
                "hole_id": 1,
                "galaxy": 2,
                "system": 380,
                "level_class": 1,
                "required_power": 72,
                "reward_emblems": 8,
                "reward_spice": 12_007,
                "attacked": False,
            },
            {
                "hole_id": 2,
                "galaxy": 2,
                "system": 381,
                "level_class": 1,
                "required_power": 500,
                "reward_emblems": 25,
                "reward_spice": 50_000,
                "attacked": True,
            },
        ],
    }
    sample = build_plan_eval_sample(_state(planet), [], alien_status=alien_st)
    alien = sample["empire"]["alien"]
    assert alien["wave_active"] is True
    assert alien["fleet_assembled"] is True
    assert alien["attacks"] == {"used": 2, "max": 100}
    assert alien["emblems"] == {"looted": 16, "max": 1500}
    assert alien["holes_count"] == 2
    assert alien["best_hole"]["coords"] == "02:380" and alien["best_hole"]["reward_emblems"] == 8
