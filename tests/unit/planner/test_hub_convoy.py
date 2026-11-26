"""Unit tests for hub surplus convoy (`backend.planner.heuristics._hub_convoy`)."""

from __future__ import annotations

from backend.core.config import StrategyConfig
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    GameState,
    PlanetState,
    QueueJob,
    Resources,
)
from backend.core.transport_hulls import RECYCLER_TRANSPORT_RESERVE, hub_convoy_hulls_available
from backend.planner.heuristics import (
    plan_actions,
    plan_fleet_and_attack_actions,
    summarize_hub_convoy,
)
from backend.planner.heuristics._hub_convoy_helpers import hub_convoy_reason_ships
from backend.planner.plan_eval import build_plan_eval_sample
from backend.planner.provenance import PLAN_TAG_HUB_CONVOY, PLAN_TAGS, classify_plan_reason

HUB_ID = 101


def _planet(
    pid: int,
    coords: str,
    *,
    name: str | None = None,
    ptype: str = "normal",
    lab: int = 0,
    b4: int = 1,
    b5: int = 1,
    b9: int = 13,
    b10: int = 4,
    energy: EnergyBalance | None = None,
    resources: Resources | None = None,
    ships: dict[str, int] | None = None,
    offers: tuple[BuildingOffer, ...] = (),
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name or f"Colony-{pid}",
        coords=coords,
        temperature=20,
        fields_used=60,
        fields_max=300,
        energy=energy or EnergyBalance(5_000, 4_000),
        planet_type=ptype,
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": b4, "b5": b5, "b7": lab, "b8": 5, "b9": b9, "b10": b10},
        building_offers=offers,
        resources=resources or Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        ships=dict(ships or {}),
    )


def _state(
    *planets: PlanetState,
    researches: dict[str, int] | None = None,
    queues: tuple[QueueJob, ...] = (),
    raid_targets: tuple[dict[str, object], ...] = (),
    raid_stats: dict[str, object] | None = None,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=1_700_000_000.0,
        speedup_factor=20.0,
        active_planet_id=planets[0].planet_id,
        planets=tuple(planets),
        researches=(
            researches
            if researches is not None
            else {
                "r1": 8,
                "r2": 8,
                "r3": 8,
                "r4": 8,
                "r5": 8,
                "r6": 8,
                "r7": 8,
                "r8": 8,
                "r9": 8,
                "r12": 8,
                "r14": 8,
                "r15": 2,
            }
        ),
        active_queues=queues,
        raid_targets=raid_targets,
        raid_stats=raid_stats or {},
    )


def _cfg(**overrides: object) -> StrategyConfig:
    base = {
        "planner_mode": "priority",
        "allow_transport": True,
        "allow_multi_planet": True,
        "allow_raids": False,
        "allow_colonize": False,
        "allow_galaxy_scan": False,
        "allow_research": False,
        "allow_shipyard": False,
        "reserved_spy_slots": 0,
        "max_planets": 2,
        "starbase_program_enabled": True,
        "hub_convoy_enabled": True,
        "hub_convoy_spice_floor": 100_000,
        "hub_convoy_min_load": 400_000,
    }
    base.update(overrides)
    return StrategyConfig(**base)


def _convoys(actions: list[object]) -> list[object]:
    return [
        a
        for a in actions
        if getattr(a, "kind", None) == "TRANSPORT" and str(getattr(a, "reason", "")).startswith("Hub convoy:")
    ]


def test_hub_convoy_surplus_threshold_pig_iron_and_hub_self_exclusion() -> None:
    hub = _planet(
        HUB_ID,
        "02:380:12",
        name="Hub",
        lab=12,
        resources=Resources(10_000_000, 5_000_000, 5_000_000, 5_000_000),
        ships={"s3": 20},
    )
    below = _planet(102, "02:381:02", resources=Resources(20_000_000, 200_000, 150_000, 140_000), ships={"s3": 10})
    # Colony 102 M+K+S surplus above 100k spice floor = 200k + 150k + 40k = 390k < 400k (Pig iron ignored).
    asteroid_col = _planet(
        103, "02:381:03", ptype="asteroid", resources=Resources(0, 2_000_000, 2_000_000, 2_000_000), ships={"s3": 10}
    )
    raid_col = _planet(
        105, "02:381:05", ptype="raid", resources=Resources(0, 1_000_000, 800_000, 300_000), ships={"s3": 10}
    )
    eligible = _planet(104, "02:381:04", resources=Resources(5_000_000, 600_000, 400_000, 300_000), ships={"s3": 10})
    # Eligible surplus: 0.6M Metal, 0.4M Kryptonite, 0.2M Spice (keeps 0.1M Spice floor) = 1.2M total; Pig iron = 0.
    # Raid colony loot is ALSO collected by hub convoy (keeping 0.1M Spice floor), while asteroids stay skipped.
    st = _state(hub, below, asteroid_col, raid_col, eligible)
    acts = plan_actions(st, config=_cfg(), now_ts=1_700_000_000.0)
    convoys = _convoys(acts)
    assert len(convoys) == 2
    by_pid = {c.planet_id: c for c in convoys}
    assert 103 not in by_pid  # asteroid skipped
    assert 105 in by_pid  # raid colony loot collected
    assert by_pid[105].target_id == HUB_ID
    assert by_pid[105].executable_now is True
    assert by_pid[105].cost == Resources(pig_iron=0, metal=1_000_000, kryptonite=800_000, spice=200_000)

    hc = by_pid[104]
    assert hc.priority == "P2"
    assert hc.planet_id == 104
    assert hc.target_id == HUB_ID
    assert hc.executable_now is True
    assert hc.cost == Resources(pig_iron=0, metal=600_000, kryptonite=400_000, spice=200_000)
    assert "Hub convoy: 1.2M (0.6M Metal, 0.4M Kryptonite, 0.2M Spice) from [02:381:04]" in hc.reason
    assert "5x s3" in hc.reason
    assert classify_plan_reason(hc.kind, hc.reason) == (PLAN_TAG_HUB_CONVOY, None)
    assert PLAN_TAG_HUB_CONVOY in PLAN_TAGS


def test_hub_convoy_respects_p1_build_reserve_and_spice_floor() -> None:
    hub = _planet(HUB_ID, "02:380:12", name="Hub", lab=12, ships={"s16": 3})
    fusion_offer = BuildingOffer(5, "Fusion plant", 25, 26, Resources(0, 200_000, 100_000, 0), True, "Build")
    col = _planet(
        102,
        "02:381:04",
        b4=25,
        b5=25,
        energy=EnergyBalance(3_000, 4_000),  # negative net energy promotes Fusion plant 26 to P1
        resources=Resources(0, 800_000, 500_000, 300_000),
        ships={"s3": 10},
        offers=(fusion_offer,),
    )
    st = _state(hub, col)
    acts = plan_actions(st, config=_cfg(), now_ts=1_700_000_000.0)
    convoys = _convoys(acts)
    # Build cost = 200k M + 100k K (Fusion plant 26) + 100k Spice floor = 400k kept, surplus = 600k M + 400k K + 200k S = 1.2M.
    assert len(convoys) == 1
    hc = convoys[0]
    assert hc.cost == Resources(pig_iron=0, metal=600_000, kryptonite=400_000, spice=200_000)
    assert "keeps 0.4M for Fusion plant 26" in hc.reason

    # Tighter stock: only 350k surplus after keeping Fusion plant 26 + 100k Spice floor -> below 400k min_load.
    tight_col = _planet(
        102,
        "02:381:04",
        b4=25,
        b5=25,
        energy=EnergyBalance(3_000, 4_000),
        resources=Resources(0, 350_000, 250_000, 150_000),
        ships={"s3": 10},
        offers=(fusion_offer,),
    )
    assert _convoys(plan_actions(_state(hub, tight_col), config=_cfg(), now_ts=1_700_000_000.0)) == []


def test_hub_convoy_hull_preference_partial_fit_and_recycler_fallback() -> None:
    hub = _planet(HUB_ID, "02:380:12", name="Hub", lab=12)
    # Colony 102 has s3, s2, s1, and s11 -> prefers fewest s3, then s2, then s1; ignores s11; caps to 2x s3 usable capacity.
    col_partial = _planet(
        102,
        "02:381:02",
        resources=Resources(0, 600_000, 400_000, 300_000),
        ships={"s3": 2, "s11": 50},
    )
    acts = plan_actions(_state(hub, col_partial), config=_cfg(), now_ts=1_700_000_000.0)
    convoys = _convoys(acts)
    assert len(convoys) == 1
    assert "2x s3" in convoys[0].reason
    assert "s11" not in convoys[0].reason
    load_tot = convoys[0].cost.metal + convoys[0].cost.kryptonite + convoys[0].cost.spice
    assert 480_000 <= load_tot <= 500_000

    # Colony 103 has ONLY Recyclers docked -> Recyclers may carry the convoy.
    col_rec = _planet(
        103,
        "02:381:03",
        resources=Resources(0, 400_000, 200_000, 200_000),
        ships={"s11": 30},
    )
    rec_convoys = _convoys(plan_actions(_state(hub, col_rec), config=_cfg(), now_ts=1_700_000_000.0))
    assert len(rec_convoys) == 1
    assert "s11" in rec_convoys[0].reason

    # Colony 104 has 2x s3 + 5x s2 + 10x s1 for 550k surplus -> 2x s3 (500k) + 2x s2 (50k) = 4 hulls (fewest).
    col_mix = _planet(
        104,
        "02:381:04",
        resources=Resources(0, 300_000, 150_000, 200_000),
        ships={"s3": 2, "s2": 5, "s1": 10, "s11": 40},
    )
    mix_convoys = _convoys(plan_actions(_state(hub, col_mix), config=_cfg(), now_ts=1_700_000_000.0))
    assert len(mix_convoys) == 1
    assert "2x s3, 2x s2" in mix_convoys[0].reason


def test_hub_convoy_inactive_before_unlock_when_disabled_or_when_inflight() -> None:
    hub = _planet(HUB_ID, "02:380:12", name="Hub", lab=12)
    col = _planet(102, "02:381:04", resources=Resources(0, 800_000, 400_000, 300_000), ships={"s3": 10})

    # Not unlocked (fewer normal planets than max_planets -> program_unlock_active is False) -> inactive.
    locked_st = _state(hub, col, researches={"r4": 4, "r5": 4, "r15": 1})
    assert _convoys(plan_actions(locked_st, config=_cfg(max_planets=5), now_ts=1_700_000_000.0)) == []
    # Also inactive when starbase program is disabled.
    assert _convoys(plan_actions(locked_st, config=_cfg(starbase_program_enabled=False), now_ts=1_700_000_000.0)) == []

    # Setting disabled -> inactive.
    unlocked_st = _state(hub, col)
    assert _convoys(plan_actions(unlocked_st, config=_cfg(hub_convoy_enabled=False), now_ts=1_700_000_000.0)) == []

    # Outbound convoy already in flight to hub -> one convoy per colony at a time, and counts as waiting.
    inflight = QueueJob(
        category="fleet",
        name="Transport -> 02:380:12 (Hub)",
        detail="Outbound transport",
        remaining_seconds=600.0,
        origin_coords="02:381:04",
    )
    inflight_st = _state(hub, col, queues=(inflight,))
    acts = plan_actions(inflight_st, config=_cfg(), now_ts=1_700_000_000.0)
    assert _convoys(acts) == []
    sample = build_plan_eval_sample(inflight_st, acts, config=_cfg(), now_ts=1_700_000_000.0)
    assert sample["empire"]["hub_convoy"]["waiting_colonies"] == 1


def test_hub_convoy_never_steals_raid_hulls_or_outranks_p1_transports_colonize_or_large_raid() -> None:
    hub = _planet(HUB_ID, "02:380:12", name="Hub", lab=12, ships={"s1": 1, "s16": 3})
    # Colony has 2x s3 and a rich undefended Spacia needing both s3 -> raid takes all hulls, convoy ships nothing.
    col_raid = _planet(102, "02:381:04", b10=2, resources=Resources(0, 800_000, 400_000, 300_000), ships={"s3": 2})
    spacia = {
        "coords": "02:381:09",
        "owner": "Spacia",
        "planet_name": "Spacia",
        "is_spacia": True,
        "status_color": "purple",
        "has_spy_intel": True,
        "last_spied_ts": 1_699_999_900.0,
        "resources": {"pig_iron": 200_000, "metal": 400_000, "kryptonite": 200_000, "spice": 100_000},
        "fleet": {},
        "defense": {},
    }
    st_raid = _state(hub, col_raid, raid_targets=(spacia,))
    acts_raid = plan_actions(st_raid, config=_cfg(allow_raids=True), now_ts=1_700_000_000.0)
    assert any(a.kind == "ATTACK" and a.executable_now for a in acts_raid)
    assert _convoys(acts_raid) == []

    # Same colony with extra 3x s3 and 1 free slot total (1/2 in flight) -> ready Large raid beats Hub convoy.
    col_large = _planet(102, "02:381:04", b10=0, resources=Resources(0, 800_000, 400_000, 300_000), ships={"s3": 5})
    spacia_big = {
        **spacia,
        "resources": {"pig_iron": 300_000, "metal": 400_000, "kryptonite": 200_000, "spice": 100_000},
    }
    st_large = _state(hub, col_large, raid_targets=(spacia_big,))
    acts_large = plan_actions(
        st_large,
        config=_cfg(allow_raids=True, colony_escape_reserve_max_per_planet=0),
        now_ts=1_700_000_000.0,
    )
    raids_large = [a for a in acts_large if a.kind == "ATTACK" and a.executable_now]
    convoys_large = _convoys(acts_large)
    assert len(raids_large) == 1
    assert len(convoys_large) == 1
    assert convoys_large[0].executable_now is False
    assert "a large raid of this colony leaves first" in convoys_large[0].reason


def test_hub_convoy_works_in_ai_planner_hybrid_mode_and_plan_order_loans_keep_working() -> None:
    # Hub has extra stock above its own P0/P1 reserve; borrower colony needs Metal; third colony has surplus for hub.
    hub = _planet(
        HUB_ID, "02:380:12", name="Hub", lab=12, resources=Resources(0, 2_000_000, 200_000, 200_000), ships={"s1": 20}
    )
    borrower_offer = BuildingOffer(1, "Pig iron mine", 15, 16, Resources(0, 50_000, 0, 0), False, "Wait")
    borrower = _planet(102, "02:381:02", resources=Resources(), offers=(borrower_offer,))
    rich_col = _planet(103, "02:381:04", resources=Resources(0, 600_000, 400_000, 300_000), ships={"s3": 10})
    st = _state(hub, borrower, rich_col)

    hybrid_cfg = _cfg(planner_mode="ai_planner", ai_adaptive_execution=True)
    fleet_acts = plan_fleet_and_attack_actions(
        st,
        config=hybrid_cfg,
        existing_plan=(),
        priority_resource_need={102: Resources(0, 50_000, 0, 0)},
        now_ts=1_700_000_000.0,
    )
    loans_or_p1 = [a for a in fleet_acts if a.kind == "TRANSPORT" and a.priority == "P1" and a.target_id == 102]
    convoys = _convoys(fleet_acts)
    assert len(loans_or_p1) == 1  # hub still lends/supplies borrower colony
    assert len(convoys) == 1
    assert convoys[0].planet_id == 103
    assert convoys[0].target_id == HUB_ID
    summary = summarize_hub_convoy(st, hybrid_cfg, actions=fleet_acts)
    assert summary["waiting_colonies"] == 0


def test_hub_convoy_reserves_recyclers_during_rubblefields_week() -> None:
    hub = _planet(HUB_ID, "02:380:12", name="Hub", lab=12)
    # Colony 102 owns <= 20 Recyclers and 0 Transmitters/transports -> keeps all 20 docked for debris clears!
    small_rec_col = _planet(102, "02:381:02", resources=Resources(0, 600_000, 400_000, 300_000), ships={"s11": 20})
    # Colony 103 owns 50 Recyclers -> reserves 20, ships only surplus 30 (750k cap)!
    surplus_rec_col = _planet(103, "02:381:03", resources=Resources(0, 900_000, 600_000, 300_000), ships={"s11": 50})
    rubble_stats = {
        "event_calendar": {
            "active_event": "rubblefields",
            "entries": [
                {
                    "slug": "rubblefields",
                    "name": "Rubblefields",
                    "start_date": "2026-11-27",
                    "end_date": "2026-12-03",
                    "active": True,
                }
            ],
        },
        "space_pass_status": {
            "read_ts": 1_795_745_116.0,
            "tasks": [{"name": "Recycle 100 full rubblefields", "done": 13, "goal": 100, "free_collected": False}],
        },
    }
    st = _state(hub, small_rec_col, surplus_rec_col, raid_stats=rubble_stats)
    convoys = _convoys(plan_actions(st, config=_cfg(), now_ts=1_795_754_121.0))
    by_pid = {c.planet_id: c for c in convoys}
    assert 102 not in by_pid
    assert 103 in by_pid
    assert "30x s11" in by_pid[103].reason or "29x s11" in by_pid[103].reason or "28x s11" in by_pid[103].reason


def test_hub_convoy_few_s1_s2_do_not_hide_s11_pool_and_enforces_min_load() -> None:
    """Live 27 Nov regression: a few docked s1/s2 must not mask s11 above reserve, and load must reach min_load."""
    hub = _planet(
        HUB_ID,
        "02:380:12",
        name="Hub",
        lab=12,
        resources=Resources(12_700_000, 3_000_000, 6_110_000, 5_640_000),
    )
    hub = PlanetState(
        **{
            **hub.__dict__,
            "storage": Resources(51_200_000, 51_200_000, 102_400_000, 25_600_000),
        }
    )
    rubble_stats = {
        "event_calendar": {
            "active_event": "rubblefields",
            "entries": [
                {
                    "slug": "rubblefields",
                    "name": "Rubblefields",
                    "start_date": "2026-11-27",
                    "end_date": "2026-12-03",
                    "active": True,
                }
            ],
        },
        "space_pass_status": {
            "read_ts": 1_795_755_000.0,
            "tasks": [{"name": "Recycle 100 full rubblefields", "done": 25, "goal": 100, "free_collected": False}],
        },
    }
    save_q = QueueJob(
        category="fleet",
        name="Escape flight ↩ [02:380:08] #TA Planet",
        detail="Returning · 74 Imperial starbase",
        origin_coords="02:380:12",
        cargo=Resources(0, 0, 0, 65_939_030),
    )
    # #TC live shape: 4x s1 + 3x s2 (95k) + 90x s11 (70 above 20 reserve = 1.75M) -> must ship ~1.79M, NOT 92k.
    col_tc = _planet(
        102,
        "02:379:04",
        b9=5,
        resources=Resources(400_000, 180_000, 2_410_000, 50_000),
        ships={"s1": 4, "s2": 3, "s11": 90},
    )
    # #TB live shape: 9x s1 + 4x s2 (145k) + 31x s11 (11 above 20 = 275k) -> combined >= 420k (>= 400k usable).
    col_tb = _planet(
        103,
        "02:380:06",
        b9=5,
        resources=Resources(3_600_000, 1_490_000, 2_110_000, 1_430_000),
        ships={"s1": 9, "s2": 4, "s11": 31},
    )
    # Micro-convoy blocked: 3x s2 (75k) + 20x s11 (0 above reserve) on uncapped 50M warehouse -> < 400k -> wait.
    col_micro = _planet(
        104,
        "02:380:08",
        b9=5,
        resources=Resources(6_000_000, 1_000_000, 2_000_000, 400_000),
        ships={"s2": 3, "s11": 20},
    )
    # Capped warehouse exception: 1.5M / 1.6M Metal (93.8% >= 85%) with 24x s11 (4 spare = 97k < 400k) -> relieves cap!
    col_capped = PlanetState(
        **{
            **_planet(
                105,
                "02:378:04",
                b9=5,
                resources=Resources(300_000, 1_500_000, 200_000, 770_000),
                ships={"s11": 24},
            ).__dict__,
            "storage": Resources(3_200_000, 1_600_000, 3_200_000, 800_000),
        }
    )
    # Capped Spice ONLY (770k / 800k = 96%) while hub skip_spice=True and Metal is uncapped (34%) -> stays blocked!
    col_spice_only_cap = PlanetState(
        **{
            **_planet(
                106,
                "02:378:08",
                b9=5,
                resources=Resources(200_000, 550_000, 120_000, 770_000),
                ships={"s11": 22},
            ).__dict__,
            "storage": Resources(3_200_000, 1_600_000, 1_600_000, 800_000),
        }
    )
    st = _state(
        hub,
        col_tc,
        col_tb,
        col_micro,
        col_capped,
        col_spice_only_cap,
        queues=(save_q,),
        raid_stats=rubble_stats,
    )
    convoys = _convoys(plan_actions(st, config=_cfg(), now_ts=1_795_765_000.0))
    by_pid = {c.planet_id: c for c in convoys}

    # All convoys skip Spice because hub has 5.64M + 65.94M standing-save Spice >= 95% of 25.6M storage.
    for c in convoys:
        assert c.cost.spice == 0

    # #TC unmasked s11 above the 20 reserve (keeps >= 20 docked for rubble clears) + primary hulls -> > 1.7M load!
    assert 102 in by_pid
    tc_load = by_pid[102].cost.metal + by_pid[102].cost.kryptonite
    assert tc_load >= 1_700_000
    tc_ships = hub_convoy_reason_ships(by_pid[102].reason)
    assert 60 <= tc_ships.get("s11", 0) <= 90 - RECYCLER_TRANSPORT_RESERVE

    # #TB combines 4x s2 + 9x s1 + s11 above reserve to reach >= 400k min_load!
    assert 103 in by_pid
    tb_load = by_pid[103].cost.metal + by_pid[103].cost.kryptonite
    assert tb_load >= 400_000
    tb_ships = hub_convoy_reason_ships(by_pid[103].reason)
    assert 1 <= tb_ships.get("s11", 0) <= 31 - RECYCLER_TRANSPORT_RESERVE

    # Uncapped micro-convoy blocked; capped Metal warehouse relieved; Spice-only cap ignored when skip_spice=True.
    assert 104 not in by_pid
    assert 105 in by_pid and by_pid[105].cost.metal > 0 and by_pid[105].cost.metal < 200_000
    assert 106 not in by_pid

    # Direct leaf check: committed primary hulls (docked s2=2, uncommitted s2=0) must never hide spare s11!
    assert hub_convoy_hulls_available(
        {"s11": 90},
        {"s2": 2, "s11": 90},
        rubble_week=True,
        min_primary_capacity=412_372,
        cap_of=lambda k: {"s3": 250_000, "s2": 25_000, "s1": 5_000, "s11": 25_000}[k],
    ) == {"s11": 70}


def test_hub_convoy_reserve_20_keeps_rubble_clear_pool_while_shipping_above_reserve() -> None:
    """Colonies pinned at RECYCLER_TRANSPORT_RESERVE (20) keep their 20 s11 for up to 5 concurrent rubble clears."""
    hub = _planet(HUB_ID, "02:380:12", name="Hub", lab=12)
    rubble_stats = {
        "event_calendar": {
            "active_event": "rubblefields",
            "entries": [
                {
                    "slug": "rubblefields",
                    "name": "Rubblefields",
                    "start_date": "2026-11-27",
                    "end_date": "2026-12-03",
                    "active": True,
                }
            ],
        },
        "space_pass_status": {
            "read_ts": 1_795_755_000.0,
            "tasks": [{"name": "Recycle 100 full rubblefields", "done": 25, "goal": 100, "free_collected": False}],
        },
    }
    # 6 colonies pinned at 20 s11 keep all 20 docked for debris runs (matches live 2.5h peak 15-20 s11 on active cols).
    pinned = [
        _planet(
            200 + i,
            f"02:381:0{i + 1}",
            resources=Resources(4_000_000, 600_000, 2_000_000, 300_000),
            ships={"s11": 20},
        )
        for i in range(6)
    ]
    # Colony with 37 s11 (17 spare = 425k raw / 412k usable >= 400k) ships surplus while keeping 20 docked.
    above = _planet(
        210,
        "02:379:04",
        resources=Resources(4_000_000, 600_000, 2_000_000, 300_000),
        ships={"s11": 37},
    )
    st = _state(hub, *pinned, above, raid_stats=rubble_stats)
    convoys = _convoys(plan_actions(st, config=_cfg(), now_ts=1_795_765_000.0))
    by_pid = {c.planet_id: c for c in convoys}
    for i in range(6):
        assert (200 + i) not in by_pid
    assert 210 in by_pid
    assert "17x s11" in by_pid[210].reason
    assert (by_pid[210].cost.metal + by_pid[210].cost.kryptonite + by_pid[210].cost.spice) >= 400_000
