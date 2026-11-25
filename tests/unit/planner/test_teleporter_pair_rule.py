"""Unit tests for the `teleporter_pair_auto` planner rule, config optimizer isolation, and provenance."""

from __future__ import annotations

from backend.core.config import StrategyConfig
from backend.parsing.models import BuildingOffer, EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.planner.ai.runner import run_ai_planner
from backend.planner.config_optimizer import run_config_optimizer
from backend.planner.config_optimizer.constants import DEFAULT_CONFIG_OPTIMIZER_PARAMS
from backend.planner.heuristics import plan_actions
from backend.planner.provenance import PLAN_TAG_TELEPORTER_PROGRAM, PLAN_TAGS, classify_plan_reason
from backend.planner.teleporter_program import TELEPORTER_EXPERIMENT_PREFIX, plan_teleporter_pair_actions


def _state(
    planets: tuple[PlanetState, ...],
    *,
    active_planet_id: int = 1,
    researches: dict[str, int] | None = None,
    active_queues: tuple[QueueJob, ...] = (),
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=100,
        nickname="test",
        timestamp=1_760_000_000.0,
        planets=planets,
        active_planet_id=active_planet_id,
        researches=researches or {},
        active_queues=active_queues,
    )


def _planet(
    pid: int,
    coords: str,
    *,
    ptype: str = "normal",
    b17: int = 2,
    b18: int = 0,
    b8: int = 0,
    b9: int = 0,
    fields_used: int = 120,
    fields_max: int = 300,
    res: Resources = Resources(500_000, 500_000, 500_000, 200_000),
    offers: tuple[BuildingOffer, ...] = (),
) -> PlanetState:
    bldgs = {"b1": 20, "b2": 18, "b3": 19, "b4": 15, "b5": 16, "b17": b17, "b18": b18}
    if b8 > 0:
        bldgs["b8"] = b8
    if b9 > 0:
        bldgs["b9"] = b9
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type=ptype,
        temperature=20,
        fields_used=fields_used,
        fields_max=fields_max,
        resources=res,
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(produced=2000, used=1000),
        buildings=bldgs,
        building_offers=offers,
    )


def test_teleporter_pair_gates_and_p2_surplus_and_pair_cap() -> None:
    hub = _planet(1, "03:120:07", b8=12, b9=13)
    col1 = _planet(2, "03:120:08")
    col2 = _planet(3, "03:120:09")
    cfg = StrategyConfig(teleporter_pair_auto=True)

    # 1. Requires Teleportation (r14) >= 6.
    st_low_r14 = _state((hub, col1, col2), researches={"r14": 5})
    assert plan_teleporter_pair_actions(st_low_r14, cfg) == []

    # 2. Switch off -> builds nothing.
    st_ready = _state((hub, col1, col2), researches={"r14": 6})
    assert plan_teleporter_pair_actions(st_ready, StrategyConfig(teleporter_pair_auto=False)) == []

    # 3. Asteroid and full-field colony do NOT satisfy the 2-normal-planet gate.
    col1_full = _planet(2, "03:120:08", b17=3, fields_used=300, fields_max=300)
    col2_low_b17 = _planet(3, "03:120:09", b17=1)
    ast = _planet(4, "03:120:10", ptype="asteroid", b17=4)
    st_not_two = _state((hub, col1_full, col2_low_b17, ast), researches={"r14": 6})
    assert plan_teleporter_pair_actions(st_not_two, cfg) == []

    # 4. Two normal planets (hub + col1, skipping full/low or preferring hub + 1st eligible col2):
    st_pick_col2 = _state((hub, col1_full, col2, ast), researches={"r14": 6})
    acts = plan_teleporter_pair_actions(st_pick_col2, cfg)
    assert [(a.priority, a.kind, a.planet_id, a.target_id, a.target_level) for a in acts] == [
        ("P2", "BUILD", 1, 18, 1),
        ("P2", "BUILD", 3, 18, 1),
    ]
    assert all(a.reason.startswith(TELEPORTER_EXPERIMENT_PREFIX) for a in acts)
    assert classify_plan_reason(acts[0].kind, acts[0].reason) == (PLAN_TAG_TELEPORTER_PROGRAM, None)
    assert PLAN_TAG_TELEPORTER_PROGRAM in PLAN_TAGS

    # 5. Respects local P0/P1 reserve (does not spend P1 reserved resources on P2 teleporter):
    from backend.core.model import PlannedAction

    p1_blocker = PlannedAction(
        priority="P1",
        kind="RESEARCH",
        planet_id=1,
        planet_coords="03:120:07",
        target_id=15,
        target_name="Black hole research",
        reason="Reserve test",
        cost=Resources(0, 400_000, 400_000, 180_000),  # leaves only 100k M (< 140k needed for b18)
        executable_now=False,
    )
    acts_reserved = plan_teleporter_pair_actions(st_ready, cfg, existing_plan=[p1_blocker])
    assert [a.planet_id for a in acts_reserved] == [2]  # Hub waits; col1 still has surplus!

    # 6. Never more than 2 total (count built + queued), and never > level 1:
    hub_built = _planet(1, "03:120:07", b8=12, b9=13, b18=1)
    col1_building = _planet(2, "03:120:08", b18=0)
    queue_col1 = QueueJob(
        category="building",
        name="Teleporter",
        detail="Level 1",
        origin_coords="03:120:08",
        building_id=18,
        target_level=1,
    )
    st_pair_done = _state(
        (hub_built, col1_building, col2),
        researches={"r14": 6},
        active_queues=(queue_col1,),
    )
    assert plan_teleporter_pair_actions(st_pair_done, cfg) == []

    # 7. With hub built=1 and col1=0, col2=0 -> emits ONLY col1 L1 (completes pair to 2), never upgrades hub to L2.
    st_one_left = _state((hub_built, col1, col2), researches={"r14": 6})
    acts_one = plan_teleporter_pair_actions(st_one_left, cfg)
    assert [(a.planet_id, a.target_id, a.target_level) for a in acts_one] == [(2, 18, 1)]


def test_teleporter_integrated_in_plan_actions_config_opt_zero_and_never_emits_jump_inspect() -> None:
    assert dict(DEFAULT_CONFIG_OPTIMIZER_PARAMS["misc_building_levels"])["b18"] == 0  # type: ignore[index]

    hub = _planet(1, "03:120:07", b8=12, b9=13, b17=2, res=Resources(800_000, 800_000, 800_000, 300_000))
    col1 = _planet(2, "03:120:08", b17=2, res=Resources(800_000, 800_000, 800_000, 300_000))
    col2 = _planet(3, "03:120:09", b17=2, res=Resources(800_000, 800_000, 800_000, 300_000))
    st = _state(
        (hub, col1, col2),
        researches={"r1": 10, "r2": 10, "r14": 6, "r15": 2},
    )
    cfg = StrategyConfig(teleporter_pair_auto=True, auto_throttle_blast_furnace=False, allow_shipyard=False)
    acts = plan_actions(st, config=cfg)
    b18_acts = [a for a in acts if a.kind == "BUILD" and a.target_id == 18]
    assert {(a.planet_id, a.target_level, a.priority) for a in b18_acts} == {(1, 1, "P2"), (2, 1, "P2")}
    assert not any(a.kind in ("TELEPORTER_INSPECT", "TELEPORTER_JUMP") for a in acts)

    target_cfg = run_config_optimizer(st, params={"ga_generations": 0, "catalogue_grid_size": 500})
    for p_entry in target_cfg.get("planets", ()):
        if isinstance(p_entry, dict):
            bldgs = p_entry.get("buildings")
            if isinstance(bldgs, dict):
                assert int(bldgs.get("b18", 0) or 0) == 0

    ai_res = run_ai_planner(st, target_cfg, params={"ga_generations": 0})
    assert not any(
        str(step.get("kind") or "").upper() in ("TELEPORTER_INSPECT", "TELEPORTER_JUMP")
        or str(step.get("key") or "") == "b18"
        for step in ai_res.get("steps", ())
        if isinstance(step, dict)
    )
