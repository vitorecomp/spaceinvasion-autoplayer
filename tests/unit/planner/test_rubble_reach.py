"""Unit tests for own-planet debris priority, multi-flight harvesting, and plan_eval funnel telemetry."""

from __future__ import annotations

from collections.abc import Mapping

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.planner.heuristics import plan_actions
from backend.planner.plan_eval import build_plan_eval_sample


def _planet(
    pid: int,
    name: str,
    coords: str,
    *,
    s11: int = 0,
    s2: int = 0,
    s10: int = 0,
    b10: int = 10,
) -> PlanetState:
    ships: dict[str, int] = {}
    if s11 > 0:
        ships["s11"] = s11
    if s2 > 0:
        ships["s2"] = s2
    if s10 > 0:
        ships["s10"] = s10
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=60,
        fields_max=300,
        resources=Resources(50_000, 50_000, 50_000, 50_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(5000, 1000),
        buildings={"b1": 12, "b2": 8, "b3": 10, "b4": 8, "b5": 10, "b9": 4, "b10": b10},
        ships=ships,
    )


def _state(
    planets: tuple[PlanetState, ...],
    targets: tuple[Mapping[str, object], ...],
    *,
    queues: tuple[QueueJob, ...] = (),
    raid_stats: Mapping[str, object] | None = None,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_700_000_000.0,
        planets=planets,
        active_planet_id=planets[0].planet_id,
        researches={"r1": 10, "r8": 8, "r9": 6},
        raid_targets=targets,
        active_queues=queues,
        raid_stats=dict(raid_stats) if raid_stats else {},
    )


def _cfg(**overrides: object) -> StrategyConfig:
    base = {
        "planner_mode": "priority",
        "allow_raids": True,
        "allow_galaxy_scan": True,
        "allow_colonize": True,
        "allow_pvp_in_az": True,
        "allow_transport": False,
        "allow_shipyard": False,
        "allow_research": False,
        "allow_free_building_upgrades": False,
        "allow_fleetsave": False,
        "reserved_spy_slots": 0,
        "slot_yardstick_enabled": False,
        "recycle_min_res_per_hour": 0.0,
        "recycle_hit_price_enabled": False,
    }
    base.update(overrides)
    return StrategyConfig(**base)  # type: ignore[arg-type]


def test_own_planet_rubble_harvested_same_planet_first_and_never_raided_or_spied() -> None:
    """Own planet rubble flies from that planet first, draws helper waves, and NEVER emits ATTACK/SPY/COLONIZE."""
    p_hub = _planet(101, "Hub", "02:380:12", s11=60, s2=40, s10=10)
    p_tb = _planet(102, "#TB", "02:380:06", s11=10)
    targets = (
        {
            "coords": "02:380:06",
            "owner": "Cmdr",
            "planet_name": "#TB",
            "status_color": "yellow",
            "is_inactive": True,
            "is_own_planet": True,
            "has_debris": True,
            "debris_total": 22_990_000,
            "pig_iron": 9_000_000,
            "metal": 9_000_000,
            "last_spied_ts": 0.0,
        },
        {
            "coords": "02:380:12",
            "owner": "Cmdr",
            "planet_name": "Hub",
            "status_color": "light_red",
            "is_own_planet": True,
            "has_debris": False,
            "pig_iron": 8_000_000,
        },
        {
            "coords": "02:381:05",
            "owner": "Spacia",
            "planet_name": "Spacia",
            "status_color": "yellow",
            "is_spacia": True,
            "has_debris": False,
            "pig_iron": 400_000,
            "metal": 200_000,
            "last_spied_ts": 1_700_000_000.0,
        },
    )
    st = _state((p_hub, p_tb), targets)
    acts = plan_actions(st, config=_cfg(), now_ts=1_700_000_000.0)
    rec = [a for a in acts if a.kind == "RECYCLE" and a.executable_now]
    assert len(rec) == 2
    assert rec[0].planet_id == 102 and rec[0].target_level == 10
    assert rec[1].planet_id == 101 and rec[1].target_level == 60
    assert acts.index(rec[0]) < next(i for i, a in enumerate(acts) if a.kind == "ATTACK")
    for act in acts:
        if act.kind in {"ATTACK", "SPY", "COLONIZE"}:
            assert "02:380:06" not in act.target_name
            assert "02:380:12" not in act.target_name


def test_multi_flight_harvest_largest_first_and_residual_with_outbound_inflight() -> None:
    """Fields > 1 fleet launch multiple waves (largest first) and respect partial outbound in-flight capacity."""
    p_a = _planet(201, "ColA", "02:380:03", s11=10)
    p_b = _planet(202, "Hub", "02:380:04", s11=40)
    p_c = _planet(203, "ColC", "02:380:05", s11=20)
    target = (
        {
            "coords": "02:381:08",
            "owner": "",
            "planet_name": "",
            "status_color": "free",
            "has_debris": True,
            "debris_total": 1_750_000,
        },
    )
    st = _state((p_b, p_a, p_c), target)
    acts = plan_actions(st, config=_cfg(), now_ts=1_700_000_000.0)
    rec = [a for a in acts if a.kind == "RECYCLE" and a.executable_now]
    assert [(a.planet_id, a.target_level) for a in rec] == [(202, 40), (203, 20), (201, 10)]

    # With 40 Recycler already outbound (1,000,000 cap), 750,000 remains -> ColC (20) + ColA (10) launch!
    queues_partial = (
        QueueJob(
            category="fleet",
            name="Recycle → [02:381:08] Debris",
            detail="Outbound · 40 Recycler",
            origin_coords="02:380:04",
            remaining_seconds=600.0,
        ),
    )
    st_partial = _state((p_a, p_c), target, queues=queues_partial)
    rec_part = [a for a in plan_actions(st_partial, config=_cfg(), now_ts=1_700_000_000.0) if a.kind == "RECYCLE"]
    assert [(a.planet_id, a.target_level) for a in rec_part] == [(203, 20), (201, 10)]

    # Returning fleet (↩) does not double-subtract from fresh state.
    queues_ret = (
        QueueJob(
            category="fleet",
            name="Recycle ↩ [02:381:08] Debris",
            detail="Returning · 40 Recycler",
            origin_coords="02:380:04",
            remaining_seconds=300.0,
        ),
    )
    st_ret = _state((p_a, p_c), target, queues=queues_ret)
    rec_ret = [a for a in plan_actions(st_ret, config=_cfg(), now_ts=1_700_000_000.0) if a.kind == "RECYCLE"]
    assert [(a.planet_id, a.target_level) for a in rec_ret] == [(203, 20), (201, 10)]


def test_rubble_event_remains_1_wave_while_multi_wave_clears_large_fields() -> None:
    """Rubblefields event keeps strict 1-wave rule while large fields fall back to normal multi-wave Harvest."""
    p1 = _planet(301, "Hub", "02:380:12", s11=30)
    p2 = _planet(302, "Col", "02:380:08", s11=20)
    targets = (
        {
            "coords": "02:381:06",
            "owner": "",
            "planet_name": "",
            "status_color": "free",
            "has_debris": True,
            "debris_total": 1_250_000,
        },
    )
    st = _state(
        (p1, p2),
        targets,
        raid_stats={
            "event_calendar": {"active_event": "rubblefields", "entries": [{"slug": "rubblefields", "active": True}]}
        },
    )
    acts = plan_actions(st, config=_cfg(), now_ts=1_700_000_000.0)
    rec = [a for a in acts if a.kind == "RECYCLE" and a.executable_now]
    assert len(rec) == 2
    assert all("Rubblefields event:" not in a.reason for a in rec)
    assert all(a.reason.startswith("Harvest ~") for a in rec)


def test_plan_eval_rubble_harvest_funnel_records_every_drop_reason() -> None:
    """plan_eval empire['rubble_harvest'] records seen, kept, and dropped (own/distance/limit/hulls/slots/row_cap)."""
    planets = tuple(_planet(401 + idx, f"P{idx}", f"02:380:{12 - idx:02d}", s11=200, s2=20, b10=12) for idx in range(4))
    targets = tuple(
        {
            "coords": f"02:{370 + i:03d}:05",
            "owner": "",
            "planet_name": "",
            "status_color": "free",
            "has_debris": True,
            "debris_total": 500_000 - i * 1_000,
        }
        for i in range(18)
    ) + (
        {
            "coords": "14:200:05",
            "owner": "",
            "planet_name": "",
            "status_color": "free",
            "has_debris": True,
            "debris_total": 500_000,
        },
    )
    st = _state(planets, targets)
    acts = plan_actions(st, config=_cfg(), now_ts=1_700_000_000.0)
    q_stats = {"seen": 300, "kept": 19, "dropped": {"own": 2, "distance": 3, "limit": 276}}
    sample = build_plan_eval_sample(
        st,
        acts,
        config=_cfg(),
        fleet_slot_limits={401 + idx: 14 for idx in range(4)},
        debris_query_stats=q_stats,
        now_ts=1_700_000_000.0,
    )
    rh = sample["empire"]["rubble_harvest"]  # type: ignore[index]
    assert rh["kept"] == 12
    assert rh["harvest_cap"] == 12
    assert rh["dropped"]["own"] == 2
    assert rh["dropped"]["limit"] == 276
    assert rh["dropped"]["distance"] == 4  # 3 from query + 1 unreachable 14:200:05
    assert rh["dropped"]["row_cap"] == 6  # 18 reachable minus 12 kept by harvest_cap=12
    assert rh["seen"] == rh["kept"] + sum(rh["dropped"].values())

    # Slot exhaustion -> dropped['slots']
    p_hub = _planet(401, "Hub", "02:380:12", s11=400, s2=40, b10=10)
    busy_queues = tuple(
        QueueJob(category="fleet", name="Attack → [02:381:01]", origin_coords="02:380:12", remaining_seconds=500.0)
        for _ in range(10)
    )
    st_full_slots = _state((p_hub,), targets[:3], queues=busy_queues)
    acts_slots = plan_actions(st_full_slots, config=_cfg(), now_ts=1_700_000_000.0)
    rh_slots = build_plan_eval_sample(st_full_slots, acts_slots, config=_cfg(), now_ts=1_700_000_000.0)["empire"][
        "rubble_harvest"
    ]  # type: ignore[index]
    assert rh_slots["kept"] == 0 and rh_slots["dropped"]["slots"] == 3

    # Hull exhaustion -> dropped['hulls'] (either 0 s11 at home or remaining s11 exhausted after first action)
    p_tiny = _planet(402, "Tiny", "02:380:12", s11=20, b10=10)
    st_hulls = _state((p_tiny,), targets[:3])
    acts_hulls = [a for a in plan_actions(st_hulls, config=_cfg(), now_ts=1_700_000_000.0) if a.kind == "RECYCLE"][:1]
    rh_hulls = build_plan_eval_sample(st_hulls, acts_hulls, config=_cfg(), now_ts=1_700_000_000.0)["empire"][
        "rubble_harvest"
    ]  # type: ignore[index]
    assert rh_hulls["kept"] == 1 and rh_hulls["dropped"]["hulls"] == 2
    st_zero_hulls = _state((_planet(403, "Empty", "02:380:12", s11=0, b10=10),), targets[:3])
    rh_zero = build_plan_eval_sample(st_zero_hulls, (), config=_cfg(), now_ts=1_700_000_000.0)["empire"][
        "rubble_harvest"
    ]  # type: ignore[index]
    assert rh_zero["kept"] == 0 and rh_zero["dropped"]["hulls"] == 3
