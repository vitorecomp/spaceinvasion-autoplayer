"""Tests for smelting ahead (2026-11-21).

A furnace used to stop whenever the waiting steps had their Metal. Steps ask for Metal in lumps, so the
next Metal step then waited for hours (on 2026-11-21 two Fleet bases waited about nine hours each)
while Pig iron piled up: 7 of 11 furnaces were off with 37 million of Pig iron in stock. With
`ai_adaptive_execution` a furnace now keeps running on Pig iron the colony's own steps do not need.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from backend.core import catalog as game_data
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, PlanetState, PlannedAction
from backend.planner.eta import estimate_planet_hourly_economy
from backend.planner.heuristics import (
    EMPIRE_SMELT_MIN_SPARE_PIG,
    SURPLUS_SMELT_METAL_FILL_MAX,
    SURPLUS_SMELT_START_HOURS,
    SURPLUS_SMELT_STOP_HOURS,
    plan_ai_blast_furnace_throttles,
)
from backend.planner.provenance import PLAN_TAG_SURPLUS_SMELT, PLAN_TAGS, classify_plan_reason
from tests.unit.planner.test_strategy import _adaptive_cfg, _ai_step, _colony, _state

FURNACE_KWARGS = dict(
    planner_mode="ai_planner",
    allow_multi_planet=True,
    allow_transport=True,
    auto_throttle_blast_furnace=True,
    merchant_mode=False,
)
CFG = _adaptive_cfg(True, **FURNACE_KWARGS)
HOME, OTHER = "02:380:04", "02:380:08"
# Pig iron a level 10 furnace uses in an hour (the test state runs at universe speed 1).
FURNACE_USE = game_data.blast_furnace_pig_iron_used(10)
# The reserve that starts a furnace whose mine makes more than it uses.
RESERVE = max(EMPIRE_SMELT_MIN_SPARE_PIG, int(FURNACE_USE))


def _plan(planets, ai, cfg: StrategyConfig = CFG, **kwargs) -> list[PlannedAction]:
    kwargs.setdefault("enable_surplus_smelting", True)
    return plan_ai_blast_furnace_throttles(_state(tuple(planets)), ai, [], cfg, now_ts=5000.0, **kwargs)


def _levels(actions: list[PlannedAction]) -> list[tuple[int, int | None]]:
    return [(a.planet_id, a.target_level) for a in actions]


def _small_mine(pig: int, b2_pct: int) -> PlanetState:
    """A colony whose level 4 mine makes less Pig iron than its level 10 furnace uses."""
    return _colony(901, HOME, metal=5_000, pig=pig, b2_pct=b2_pct, buildings={"b1": 4})


def _shortfall_per_hour() -> float:
    colony = _small_mine(0, 0)
    mined = float(estimate_planet_hourly_economy(_state((colony,)), colony)["pig_iron_gross_per_hr"])
    assert 0.0 < mined < FURNACE_USE
    return FURNACE_USE - mined


def test_a_running_furnace_is_no_longer_stopped_when_no_step_needs_metal() -> None:
    idle = _colony(901, HOME, metal=5_000, pig=60_000, b2_pct=100)
    # Before: no waiting step asks for Metal, so the furnace is switched off "to save Pig iron".
    off = _plan([idle], [], enable_surplus_smelting=False)
    assert _levels(off) == [(901, 0)]
    assert "no waiting step requires Metal (idle)" in off[0].reason
    # Now it keeps running: the colony's mine makes more Pig iron than the furnace uses.
    assert _plan([idle], []) == []


def test_where_the_mine_makes_more_than_the_furnace_uses_a_reserve_starts_it() -> None:
    assert _plan([_colony(901, HOME, metal=5_000, pig=RESERVE - 1, b2_pct=0)], []) == []
    acts = _plan([_colony(901, HOME, metal=5_000, pig=RESERVE, b2_pct=0)], [])
    assert _levels(acts) == [(901, 100)]
    assert acts[0].reason.startswith("AI-Planner surplus:")
    assert "its mine makes more than the furnace uses" in acts[0].reason
    assert classify_plan_reason("THROTTLE_BUILDING", acts[0].reason) == (PLAN_TAG_SURPLUS_SMELT, None)
    assert PLAN_TAG_SURPLUS_SMELT in PLAN_TAGS
    # Once running it runs on whatever spare is left, and stops only with none.
    assert _plan([_colony(901, HOME, metal=5_000, pig=1, b2_pct=100)], []) == []
    assert _levels(_plan([_colony(901, HOME, metal=5_000, pig=0, b2_pct=100)], [])) == [(901, 0)]


def test_where_the_furnace_uses_more_than_the_mine_makes_it_needs_hours_of_spare() -> None:
    shortfall = _shortfall_per_hour()
    start = int(shortfall * SURPLUS_SMELT_START_HOURS)
    stop = int(shortfall * SURPLUS_SMELT_STOP_HOURS)
    # Six hours of the shortfall in spare start it.
    assert _plan([_small_mine(start - 10, 0)], []) == []
    acts = _plan([_small_mine(start + 10, 0)], [])
    assert _levels(acts) == [(901, 100)]
    assert "h of what the furnace uses beyond the mine" in acts[0].reason
    # Between the two marks a running furnace keeps running and a stopped one stays off.
    between = (start + stop) // 2
    assert _plan([_small_mine(between, 100)], []) == []
    assert _plan([_small_mine(between, 0)], []) == []
    # Under two hours it stops.
    assert _levels(_plan([_small_mine(stop - 10, 100)], [])) == [(901, 0)]


def test_pig_iron_of_the_colonys_own_waiting_step_is_not_smelted() -> None:
    own_mine = _ai_step(901, HOME, 0, pig=55_000, name="Pig iron mine")
    own_mine = replace(own_mine, missing=replace(own_mine.missing, metal=0, kryptonite=1))
    # The waiting Pig iron mine owns 55,000 of the stock: only what lies above it counts as spare.
    saving = _colony(901, HOME, metal=5_000, pig=55_000 + RESERVE - 1, b2_pct=0)
    assert _plan([saving], [own_mine]) == []
    roomy = _colony(901, HOME, metal=5_000, pig=55_000 + RESERVE, b2_pct=0)
    assert _levels(_plan([roomy], [own_mine])) == [(901, 100)]
    # A step that still lacks Pig iron stops a running furnace, as before.
    short = _colony(901, HOME, metal=5_000, pig=40_000, b2_pct=100)
    stop = _plan([short], [own_mine])
    assert _levels(stop) == [(901, 0)]
    assert "more Pig iron" in stop[0].reason


def test_no_smelting_ahead_while_the_empires_waiting_steps_are_short_of_pig_iron() -> None:
    # The other colony waits for 500,000 of Pig iron; the two colonies hold 100,000 together.
    hungry_step = _ai_step(902, OTHER, 0, pig=500_000, name="Pig iron mine")
    hungry_step = replace(hungry_step, missing=replace(hungry_step.missing, metal=0, pig_iron=460_000))
    hungry = _colony(902, OTHER, metal=5_000, pig=40_000, b2=0)
    donor_off = _colony(901, HOME, metal=5_000, pig=60_000, b2_pct=0)
    assert _plan([donor_off, hungry], [hungry_step]) == []
    donor_on = _colony(901, HOME, metal=5_000, pig=60_000, b2_pct=100)
    assert _levels(_plan([donor_on, hungry], [hungry_step])) == [(901, 0)]


def test_no_smelting_ahead_into_a_metal_warehouse_that_is_nearly_full() -> None:
    cap = 500_000
    mark = int(cap * SURPLUS_SMELT_METAL_FILL_MAX)
    under = _colony(901, HOME, metal=mark - 1, pig=60_000, b2_pct=0, metal_storage=cap)
    assert _levels(_plan([under], [])) == [(901, 100)]
    at_mark = _colony(901, HOME, metal=mark, pig=60_000, b2_pct=0, metal_storage=cap)
    assert _plan([at_mark], []) == []
    running = replace(at_mark, economy_rates={**at_mark.economy_rates, "resource2": 100})
    assert _levels(_plan([running], [])) == [(901, 0)]


def test_no_smelting_ahead_without_the_energy_to_run_the_furnace() -> None:
    furnace_energy = game_data.mine_energy_needed(2, 10)
    colony = _colony(901, HOME, metal=5_000, pig=60_000, b2_pct=0)
    no_room = replace(colony, energy=EnergyBalance(produced=1500, used=1500 - furnace_energy + 1))
    assert _plan([no_room], []) == []
    just_enough = replace(colony, energy=EnergyBalance(produced=1500, used=1500 - furnace_energy))
    assert _levels(_plan([just_enough], [])) == [(901, 100)]


def test_a_colony_that_needs_metal_itself_keeps_its_own_reason() -> None:
    needy = _colony(901, HOME, metal=10_000, pig=60_000, b2_pct=0)
    acts = _plan([needy], [_ai_step(901, HOME, 50_000)])
    assert _levels(acts) == [(901, 100)]
    assert "on this colony" in acts[0].reason
    # The empire arm still names its own reason when another colony's step lacks Metal.
    helper = _colony(902, OTHER, metal=5_000, pig=60_000, b2_pct=0)
    waiting = _colony(901, HOME, metal=0, b2=0)
    acts = _plan([waiting, helper], [_ai_step(901, HOME, 80_000)], enable_donor_smelting=True)
    assert _levels(acts) == [(902, 100)]
    assert acts[0].reason.startswith("AI-Planner empire:")


@pytest.mark.parametrize("b2_pct", [0, 100])
def test_switch_off_leaves_the_furnaces_as_they_were(b2_pct: int) -> None:
    colony = _colony(901, HOME, metal=5_000, pig=60_000, b2_pct=b2_pct)
    cfg_off = _adaptive_cfg(False, **FURNACE_KWARGS)
    baseline = plan_ai_blast_furnace_throttles(
        _state((colony,)), [], [], StrategyConfig(**FURNACE_KWARGS), now_ts=5000.0
    )
    assert _plan([colony], [], cfg=cfg_off) == baseline
    # Without the bridge's switch for it, adaptive execution alone does not smelt ahead either.
    assert _plan([colony], [], enable_surplus_smelting=False) == baseline
