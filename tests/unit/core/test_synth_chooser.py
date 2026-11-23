"""Unit tests for the pure Synth network chooser (`backend.core.synth_chooser`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.core.synth import (
    SynthItem,
    SynthNode,
    SynthPoints,
    SynthProductionPerDay,
    SynthSkill,
    SynthState,
)
from backend.core.synth_chooser import (
    SYNTH_RESOURCE_WEIGHTS,
    choose_synth_nodes,
    choose_synth_nodes_for_state,
    empire_production_per_day,
)

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures"

REAL_PROD_PER_DAY = SynthProductionPerDay(
    pig_iron=129_600_000.0,
    metal=17_100_000.0,
    kryptonite=21_400_000.0,
    spice=4_700_000.0,
)


def _load_real_graph() -> tuple[tuple[SynthNode, ...], dict[str, SynthItem]]:
    raw_nodes = json.loads((FIXTURES_DIR / "synth_nodes.json").read_text(encoding="utf-8"))
    raw_items = json.loads((FIXTURES_DIR / "synth_items.json").read_text(encoding="utf-8"))
    nodes = tuple(
        SynthNode(
            id=int(n["id"]),
            name=str(n["name"]),
            parent=tuple(int(p) for p in n.get("parent", ())),
            children=tuple(int(c) for c in n.get("children", ())),
            grade=int(n.get("grade", 0)),
        )
        for n in raw_nodes
    )
    items = {
        str(k): SynthItem(
            name=str(k),
            descr=str(v.get("descr", "")),
            category=str(v.get("category", "")),
            upgrade={str(uk): float(uv) for uk, uv in (v.get("upgrade") or {}).items()},
            rule=dict(v.get("rule") or {}),
        )
        for k, v in raw_items.items()
    }
    return nodes, items


def _assert_valid_connected_order(
    nodes: tuple[SynthNode, ...],
    initial_active: set[int],
    ordered_ids: list[int],
) -> None:
    adj: dict[int, set[int]] = {n.id: set() for n in nodes}
    for n in nodes:
        for nb in (*n.parent, *n.children):
            if nb in adj and nb != n.id:
                adj[n.id].add(nb)
                adj[nb].add(n.id)
    placed = set(initial_active) | {0}
    assert len(ordered_ids) == len(set(ordered_ids))
    for nid in ordered_ids:
        assert nid not in placed
        assert any(nb in placed for nb in adj[nid]), f"Node {nid} is not adjacent to already-placed {sorted(placed)}"
        placed.add(nid)


def test_real_graph_8_points_from_empty_contains_prod_up_5_and_128() -> None:
    nodes, items = _load_real_graph()
    assert SYNTH_RESOURCE_WEIGHTS["kryptonite"] == (3.0, 1.0)
    assert SYNTH_RESOURCE_WEIGHTS["spice"] == (1.0, 1.0)
    assert SYNTH_RESOURCE_WEIGHTS["metal"] == (2.5, 0.5)
    assert SYNTH_RESOURCE_WEIGHTS["pig_iron"] == (6.0, 0.1)

    chosen = choose_synth_nodes(nodes, items, active_ids=(), free_points=8, production_per_day=REAL_PROD_PER_DAY)
    ids = [c.id for c in chosen]
    assert len(chosen) == 8
    assert 5 in ids and 128 in ids
    # Deterministic order places high-value branch (4 -> 5) before the second bridge (136 -> 127 -> 128).
    assert ids == [1, 2, 3, 4, 5, 136, 127, 128]
    _assert_valid_connected_order(nodes, set(), ids)

    by_id = {c.id: c for c in chosen}
    assert by_id[5].name == "prod_up"
    assert by_id[128].name == "prod_up"
    assert by_id[4].name == "res1_up"
    assert by_id[4].value == pytest.approx(21_600.0, rel=1e-6)
    assert by_id[5].value == pytest.approx(174_133.333333, rel=1e-6)
    assert by_id[128].value == pytest.approx(174_133.333333, rel=1e-6)
    assert sum(c.value for c in chosen) == pytest.approx(369_866.666667, rel=1e-6)
    assert by_id[5].description == "Increase total resource production by 1%."


def test_real_graph_partly_active_network() -> None:
    nodes, items = _load_real_graph()
    active = {1, 2, 3, 4, 5, 136, 127, 128}

    # With 1 free point, frontier has 100 (res1_up) and 129 (res1_up); lower id 100 wins deterministically.
    one = choose_synth_nodes(nodes, items, active_ids=active, free_points=1, production_per_day=REAL_PROD_PER_DAY)
    assert [c.id for c in one] == [100]
    assert one[0].value == pytest.approx(21_600.0, rel=1e-6)

    # With 8 more points, grabs the full high-value chain to prod_up 134 plus 100/101.
    eight_more = choose_synth_nodes(
        nodes, items, active_ids=active, free_points=8, production_per_day=REAL_PROD_PER_DAY
    )
    ids = [c.id for c in eight_more]
    assert len(ids) == 8
    assert set(ids).isdisjoint(active | {0})
    assert 134 in ids
    assert sum(c.value for c in eight_more) == pytest.approx(404_066.666667, rel=1e-6)
    _assert_valid_connected_order(nodes, active, ids)


def test_zero_free_points_and_reset_lock_return_empty() -> None:
    nodes, items = _load_real_graph()
    assert choose_synth_nodes(nodes, items, active_ids=(), free_points=0, production_per_day=REAL_PROD_PER_DAY) == []
    assert choose_synth_nodes(nodes, items, active_ids=(), free_points=-3, production_per_day=REAL_PROD_PER_DAY) == []

    reset_state = SynthState(
        nodes=nodes,
        items=items,
        skills=(),
        points=SynthPoints(points=8, used=0, free=8, deleted=True, delete_left=3600),
        energy=0,
    )
    assert choose_synth_nodes_for_state(reset_state, REAL_PROD_PER_DAY) == []

    zero_state = SynthState(
        nodes=nodes,
        items=items,
        skills=(SynthSkill(1, True, 0),),
        points=SynthPoints(points=1, used=1, free=0, deleted=False),
        energy=500,
    )
    assert choose_synth_nodes_for_state(zero_state, REAL_PROD_PER_DAY) == []


def test_ties_prefer_fewer_worthless_nodes_then_lower_ids_and_value_first_order() -> None:
    # Branch A (ids 1 -> 2 -> 3): 1 worthless, 1 res4_up (+1%), 1 worthless -> val = 1000, worthless = 1 (for k=2)
    # Branch B (ids 10 -> 11): res3_up (+1%) and res3_up (+0.5%)? Make two branches with EQUAL total value:
    # Branch A (ids 1, 2): fusion_up (0) + res4_up (2% = 2000) -> total 2000, 1 worthless
    # Branch B (ids 10, 11): res4_up_half (1% = 1000) + res4_up_half (1% = 1000) -> total 2000, 0 worthless!
    # Wait: use res3_up (1% of 300k/3 = 1000) and res4_up (1% of 100k/1 = 1000).
    nodes = (
        SynthNode(id=0, name="root", parent=(), children=(1, 10, 20)),
        SynthNode(id=1, name="fusion_up", parent=(0,), children=(2,)),
        SynthNode(id=2, name="prod_up", parent=(1,), children=()),  # worth 2000 (1% of kry+spi = 1000+1000)
        SynthNode(id=10, name="res3_up", parent=(0,), children=(11,)),  # worth 1000
        SynthNode(id=11, name="res4_up", parent=(10,), children=()),  # worth 1000 -> pair worth 2000, 0 worthless
        SynthNode(id=20, name="res3_up", parent=(0,), children=(21,)),  # worth 1000
        SynthNode(id=21, name="res4_up", parent=(20,), children=()),  # worth 1000 -> same as (10, 11), higher ids
    )
    items = {
        "fusion_up": SynthItem(name="fusion_up", descr="Fusion +%1", upgrade={"1": 1.0}),
        "prod_up": SynthItem(name="prod_up", descr="All +%1", upgrade={"1": 1.0}),
        "res3_up": SynthItem(name="res3_up", descr="Kryptonite +%1", upgrade={"1": 1.0}),
        "res4_up": SynthItem(name="res4_up", descr="Spice +%1", upgrade={"1": 1.0}),
    }
    prod = SynthProductionPerDay(pig_iron=0.0, metal=0.0, kryptonite=300_000.0, spice=100_000.0)
    chosen = choose_synth_nodes(nodes, items, active_ids=(), free_points=2, production_per_day=prod)
    # Branch B (10, 11) ties Branch A (1, 2) on value (2000), wins on fewer worthless (0 vs 1),
    # and beats Branch C (20, 21) on lower node ids.
    assert [c.id for c in chosen] == [10, 11]

    # Ordering check: when two root children are chosen with different values, higher value comes first.
    nodes_ord = (
        SynthNode(id=0, name="root", parent=(), children=(1, 2)),
        SynthNode(id=1, name="res1_up", parent=(0,), children=()),
        SynthNode(id=2, name="res4_up", parent=(0,), children=()),
    )
    items_ord = {
        "res1_up": SynthItem(name="res1_up", descr="Pig +%1", upgrade={"1": 1.0}),
        "res4_up": SynthItem(name="res4_up", descr="Spice +%1", upgrade={"1": 1.0}),
    }
    ordered = choose_synth_nodes(
        nodes_ord,
        items_ord,
        active_ids=(),
        free_points=2,
        production_per_day=SynthProductionPerDay(pig_iron=600_000.0, spice=500_000.0),
    )
    # Node 2 (Spice: 5000) is placed before Node 1 (Pig iron: 100) despite higher id.
    assert [c.id for c in ordered] == [2, 1]


def test_real_graph_greedy_above_10_points() -> None:
    nodes, items = _load_real_graph()
    chosen = choose_synth_nodes(nodes, items, active_ids=(), free_points=12, production_per_day=REAL_PROD_PER_DAY)
    ids = [c.id for c in chosen]
    assert len(ids) == 12
    assert sum(c.value for c in chosen) > 350_000.0
    _assert_valid_connected_order(nodes, set(), ids)


def test_empire_production_per_day_computes_positive_daily_rates() -> None:
    state = GameState(
        universe_id=31,
        user_id=103603,
        nickname="tester",
        timestamp=1_700_000_000.0,
        speedup_factor=20.0,
        researches={"r1": 10},
        planets=(
            PlanetState(
                planet_id=101,
                name="Home",
                coords="02:380:12",
                planet_type="normal",
                temperature=20,
                fields_used=120,
                fields_max=250,
                resources=Resources(),
                storage=Resources(pig_iron=1_000_000, metal=1_000_000, kryptonite=1_000_000, spice=1_000_000),
                buildings={"b1": 25, "b2": 20, "b3": 22, "b4": 18, "b5": 24},
                energy=EnergyBalance(produced=5000, used=4000),
            ),
        ),
    )
    prod = empire_production_per_day(state)
    assert prod.pig_iron > 0.0
    assert prod.metal > 0.0
    assert prod.kryptonite > 0.0
    assert prod.spice > 0.0


def test_empire_production_per_day_respects_blast_furnace_energy_and_rates() -> None:
    def _state(mining_tech: int, e_prod: int, rates: dict[str, int]) -> GameState:
        return GameState(
            universe_id=31,
            user_id=103603,
            nickname="tester",
            timestamp=1_700_000_000.0,
            speedup_factor=10.0,
            researches={"r1": mining_tech},
            planets=(
                PlanetState(
                    planet_id=101,
                    name="Home",
                    coords="02:380:12",
                    planet_type="normal",
                    temperature=20,
                    fields_used=120,
                    fields_max=250,
                    resources=Resources(),
                    storage=Resources(pig_iron=1_000_000, metal=1_000_000, kryptonite=1_000_000, spice=1_000_000),
                    buildings={"b1": 20, "b2": 15, "b3": 18, "b4": 14, "b5": 20},
                    energy=EnergyBalance(produced=e_prod, used=4000),
                    economy_rates=rates,
                ),
            ),
        )

    p_low = empire_production_per_day(_state(0, 5000, {}))
    p_high = empire_production_per_day(_state(10, 5000, {}))
    # Blast furnace (Metal) is NOT boosted by Mining technology; mines are.
    assert p_high.metal == p_low.metal
    assert p_high.pig_iron > p_low.pig_iron
    assert p_high.kryptonite > p_low.kryptonite
    assert p_high.spice > p_low.spice

    # 50% energy deficit halves production; 50% resource2 rate halves Metal again.
    p_half = empire_production_per_day(_state(0, 2000, {"resource2": 50}))
    assert p_half.pig_iron == pytest.approx(p_low.pig_iron * 0.5, rel=1e-3)
    assert p_half.metal == pytest.approx(p_low.metal * 0.25, rel=1e-3)
