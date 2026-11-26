"""Real-dataclass integration tests for `weights-live`: fleet weights, `rph_weighted`, and matched M-eq floors."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from backend.combat.harvest_floor import effective_colony_harvest_floor, extract_recycle_cost_gate
from backend.combat.slot_yardstick import extract_recycle_median_rph_48h, summarize_slot_yardstick
from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    Resources,
    planned_action_to_dict,
)
from backend.core.page_cost import enforcement_view_price_res, extract_attack_page_cost_params
from backend.core.raid_ships import parse_raid_fleet_note
from backend.planner.heuristics import (
    compute_raid_cargo_target,
    plan_actions,
    plan_fleet_and_attack_actions,
    summarize_raid_cargo,
)
from backend.runtime.commander.payloads import planned_action_from_dict

_BASE_TS = 1_795_640_000.0
_YEAR_S = 365.0 * 86_400.0
_NEUTRAL_WEIGHTS: dict[str, float] = {"pig_iron": 1.0, "metal": 1.0, "kryptonite": 1.0, "spice": 1.0}
_LIVE_WEIGHTS: dict[str, float] = {"pig_iron": 0.0, "metal": 1.0, "kryptonite": 0.05, "spice": 0.02}


def _hub_and_colony(
    *,
    now: float = _BASE_TS,
    r15_level: int = 2,
    s16_owned: int = 0,
    targets: tuple[dict[str, object], ...] = (),
    raid_stats: dict[str, object] | None = None,
    hub_ships: dict[str, int] | None = None,
    hub_b10: int = 10,
) -> GameState:
    """Build a real-dataclass two-planet empire with saturated Pig and Metal-binding hub stock."""
    ships = dict(hub_ships) if hub_ships is not None else {"s3": 20, "s11": 20}
    if s16_owned > 0:
        ships["s16"] = s16_owned
    hub = PlanetState(
        planet_id=101,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=120,
        fields_max=300,
        energy=EnergyBalance(50_000, 40_000),
        buildings={
            "b1": 28,
            "b2": 26,
            "b3": 28,
            "b4": 25,
            "b5": 28,
            "b8": 12,
            "b9": 14,
            "b10": hub_b10,
            "b12": 14,
            "b13": 14,
            "b14": 14,
            "b15": 14,
        },
        resources=Resources(2_000_000, 4_000_000, 40_000_000, 40_000_000),
        storage=Resources(80_000_000, 80_000_000, 80_000_000, 80_000_000),
        ships=ships,
    )
    col = PlanetState(
        planet_id=102,
        name="Colony",
        coords="02:379:06",
        planet_type="normal",
        temperature=20,
        fields_used=100,
        fields_max=300,
        energy=EnergyBalance(50_000, 35_000),
        buildings={
            "b1": 28,
            "b2": 26,
            "b3": 28,
            "b4": 25,
            "b5": 28,
            "b8": 8,
            "b9": 10,
            "b10": 8,
            "b12": 14,
            "b13": 14,
            "b14": 14,
            "b15": 14,
        },
        resources=Resources(500_000, 500_000, 500_000, 500_000),
        storage=Resources(60_000_000, 60_000_000, 60_000_000, 60_000_000),
        ships={},
    )
    researches: dict[str, int] = {
        "r1": 10,
        "r2": 10,
        "r4": 8,
        "r5": 8,
        "r6": 8,
        "r8": 4,
        "r9": 4,
        "r10": 4,
    }
    if r15_level > 0:
        researches["r15"] = r15_level
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Cmdr",
        timestamp=now,
        planets=(hub, col),
        active_planet_id=101,
        researches=researches,
        specs={"fleeter": 2},
        raid_targets=targets,
        raid_stats=dict(raid_stats) if raid_stats else {},
    )


def _raid_targets(now: float) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
    t_pig: dict[str, object] = {
        "coords": "02:381:01",
        "owner": "Spacia",
        "planet_name": "Spacia Pig",
        "is_spacia": True,
        "is_inactive": True,
        "status_color": "yellow",
        "last_spied_ts": now - 60.0,
        "resources": {"pig_iron": 2_000_000, "metal": 100_000, "kryptonite": 100_000, "spice": 100_000},
    }
    t_metal: dict[str, object] = {
        "coords": "02:381:02",
        "owner": "Spacia",
        "planet_name": "Spacia Metal",
        "is_spacia": True,
        "is_inactive": True,
        "status_color": "yellow",
        "last_spied_ts": now - 60.0,
        "resources": {"pig_iron": 100_000, "metal": 1_000_000, "kryptonite": 100_000, "spice": 100_000},
    }
    t_pig_only: dict[str, object] = {
        "coords": "02:381:03",
        "owner": "Spacia",
        "planet_name": "Spacia Pig Only",
        "is_spacia": True,
        "is_inactive": True,
        "status_color": "yellow",
        "last_spied_ts": now - 60.0,
        "resources": {"pig_iron": 5_000_000, "metal": 0, "kryptonite": 0, "spice": 0},
    }
    return t_pig, t_metal, t_pig_only


def _raid_cfg(
    *,
    starbase_value_enabled: bool = True,
    max_planets: int = 2,
    allow_shipyard: bool = False,
    raid_cargo_auto: bool = False,
    flight_page_cost_enabled: bool = False,
    recycle_hit_price_enabled: bool = False,
) -> StrategyConfig:
    return StrategyConfig(
        planner_mode="priority",
        max_planets=max_planets,
        starbase_value_enabled=starbase_value_enabled,
        allow_multi_planet=False,
        allow_raids=True,
        allow_galaxy_scan=False,
        allow_colonize=False,
        allow_transport=False,
        allow_shipyard=allow_shipyard,
        raid_cargo_auto=raid_cargo_auto,
        auto_throttle_blast_furnace=False,
        reserved_spy_slots=0,
        flight_page_cost_enabled=flight_page_cost_enabled,
        recycle_hit_price_enabled=recycle_hit_price_enabled,
    )


def test_rph_weighted_typed_flag_pinned_on_attack_and_recycle_and_omitted_when_false() -> None:
    """Weighted ATTACK & RECYCLE set `rph_weighted=True`; neutral/pre-unlock keep `False` and omit from JSON."""
    t_pig, t_metal, _ = _raid_targets(_BASE_TS)
    t_debris_metal: dict[str, object] = {
        "coords": "02:381:04",
        "owner": "Field",
        "planet_name": "Metal Field",
        "has_debris": True,
        "debris_metal": 80_000,
        "debris_kryptonite": 20_000,
        "debris_total": 100_000,
    }
    st = _hub_and_colony(
        now=_BASE_TS, r15_level=2, targets=(t_pig, t_metal, t_debris_metal), hub_ships={"s3": 20, "s11": 20}
    )
    cfg_on = _raid_cfg(starbase_value_enabled=True)
    cfg_off = _raid_cfg(starbase_value_enabled=False)

    acts_on = plan_actions(st, config=cfg_on, now_ts=_BASE_TS)
    atks_on = [a for a in acts_on if a.kind == "ATTACK" and a.executable_now]
    scouted_atks_on = [a for a in atks_on if "res/h" in a.reason]
    unscouted_atks_on = [a for a in atks_on if "res/h" not in a.reason]
    recs_on = [a for a in acts_on if a.kind == "RECYCLE" and a.executable_now]
    assert scouted_atks_on and recs_on
    assert all(a.rph_weighted is True for a in scouted_atks_on)
    assert all(a.rph_weighted is False for a in unscouted_atks_on)
    assert all(a.rph_weighted is True for a in recs_on)

    # Round-trip serialization preserves `rph_weighted=True` over the commander wire.
    atk_dict = planned_action_to_dict(scouted_atks_on[0])
    assert atk_dict["rph_weighted"] is True
    atk_rt = planned_action_from_dict(atk_dict)
    assert atk_rt is not None and atk_rt.rph_weighted is True
    rec_dict = planned_action_to_dict(recs_on[0])
    assert rec_dict["rph_weighted"] is True
    rec_rt = planned_action_from_dict(rec_dict)
    assert rec_rt is not None and rec_rt.rph_weighted is True

    # Disabled (`starbase_value_enabled=False`) sets `rph_weighted=False` and omits key from JSON dict.
    acts_off = plan_actions(st, config=cfg_off, now_ts=_BASE_TS)
    atks_off = [a for a in acts_off if a.kind == "ATTACK" and a.executable_now]
    recs_off = [a for a in acts_off if a.kind == "RECYCLE" and a.executable_now]
    assert atks_off and recs_off
    assert all(a.rph_weighted is False for a in atks_off)
    assert all(a.rph_weighted is False for a in recs_off)
    assert "rph_weighted" not in planned_action_to_dict(atks_off[0])
    assert "rph_weighted" not in planned_action_to_dict(recs_off[0])


def test_unified_harvest_matched_meq_units_prevents_k_only_recycle_beating_metal_raid() -> None:
    """In the shared harvest queue, weighted Metal ATTACK outranks higher-raw K-only RECYCLE on a 1-slot colony."""
    # Single free slot (`b10=0` -> 1 base fleet slot), 1x s3 + 10x s11.
    # K-only debris (`120k K` at `02:380:05`) has high RAW yield (~100k raw/h) but tiny M-eq (~5k M-eq/h),
    # whereas non-large Metal raid (`120k M -> 68.4k` < 100k large-raid floor) at `02:381:02` yields ~54k M-eq/h.
    t_k_debris: dict[str, object] = {
        "coords": "02:380:05",
        "owner": "ProbeField",
        "planet_name": "K Only Debris",
        "has_debris": True,
        "debris_pig_iron": 0,
        "debris_metal": 0,
        "debris_kryptonite": 120_000,
        "debris_spice": 0,
        "debris_total": 120_000,
    }
    t_metal_raid: dict[str, object] = {
        "coords": "02:381:02",
        "owner": "Spacia",
        "planet_name": "Metal Raid",
        "is_spacia": True,
        "is_inactive": True,
        "status_color": "yellow",
        "last_spied_ts": _BASE_TS - 60.0,
        "resources": {"pig_iron": 0, "metal": 120_000, "kryptonite": 0, "spice": 0},
    }
    st = _hub_and_colony(
        now=_BASE_TS,
        r15_level=2,
        targets=(t_k_debris, t_metal_raid),
        hub_ships={"s3": 1, "s11": 10},
        hub_b10=0,
    )
    cfg_on = _raid_cfg(starbase_value_enabled=True)
    cfg_off = _raid_cfg(starbase_value_enabled=False)

    exec_on = [
        a
        for a in plan_fleet_and_attack_actions(st, config=cfg_on, now_ts=_BASE_TS)
        if a.kind in ("ATTACK", "RECYCLE") and a.executable_now
    ]
    assert exec_on and exec_on[0].kind == "ATTACK"
    assert exec_on[0].target_name.startswith("02:381:02")
    assert exec_on[0].rph_weighted is True

    # At neutral weights, raw 300k K-only debris at same system outranks the distant 228k raid.
    exec_off = [
        a
        for a in plan_fleet_and_attack_actions(st, config=cfg_off, now_ts=_BASE_TS)
        if a.kind in ("ATTACK", "RECYCLE") and a.executable_now
    ]
    assert exec_off and exec_off[0].kind == "RECYCLE"
    assert exec_off[0].rph_weighted is False


def test_a2_page_cost_view_price_and_recycle_floors_scale_once_to_matched_meq() -> None:
    """Page-cost, view-price, 48h recycle median, and colony harvest floors scale consistently (never double-scaled)."""
    raid_stats: dict[str, object] = {
        "page_cost_economics": {
            "page_price_res": 10_000.0,
            "est_pages": {"ATTACK": 4.0, "RECYCLE": 4.0},
            "day_view_price_res": 20_000,
            "night_view_price_res": 40_000,
            "current_view_price_res": 20_000,
            "using_default_view_price": False,
            "is_quiet_bucket": False,
            "configured_quiet_hours_utc": "",
        },
        "recycle_median_rph_48h": 40_000.0,
        "slot_yardstick_history": {
            "empire": {"r_hi": 200_000.0, "r_hi_count": 30, "raid_r_hi": 180_000.0, "raid_r_hi_count": 30},
            "colonies": {"101": {"r_hi": 200_000.0, "r_hi_count": 30, "raid_r_hi": 180_000.0, "raid_r_hi_count": 30}},
        },
    }
    # Metal-only Spacia (`40k M -> 22.8k M` plunder at 57%): fails raw 40k page-cost threshold,
    # but clears weighted threshold (`40_000 * 0.2675 = 10_700 M-eq`) and weighted view price (`5_350 M-eq`)!
    t_small_metal: dict[str, object] = {
        "coords": "02:380:06",
        "owner": "Spacia",
        "planet_name": "Small Metal",
        "is_spacia": True,
        "is_inactive": True,
        "status_color": "yellow",
        "last_spied_ts": _BASE_TS - 60.0,
        "resources": {"pig_iron": 0, "metal": 40_000, "kryptonite": 0, "spice": 0},
    }
    # K-only debris (`10k K -> 500 M-eq`): fails weighted hit price (`5_350 M-eq`), whereas `25k M` passes.
    st = _hub_and_colony(now=_BASE_TS, r15_level=2, targets=(t_small_metal,), raid_stats=raid_stats)
    cfg = _raid_cfg(
        starbase_value_enabled=True,
        flight_page_cost_enabled=True,
        recycle_hit_price_enabled=True,
    )
    cfg = replace(cfg, harvest_floor_r_hi_share=0.25)

    # Check exact single scaling (mean weight `(0 + 1 + 0.05 + 0.02) / 4 = 0.2675`):
    _, _, _, raw_atk_thr = extract_attack_page_cost_params(st, cfg)
    _, _, _, w_atk_thr = extract_attack_page_cost_params(st, cfg, resource_weights=_LIVE_WEIGHTS)
    assert raw_atk_thr == pytest.approx(40_000.0)
    assert w_atk_thr == pytest.approx(40_000.0 * 0.2675)

    raw_vp, _ = enforcement_view_price_res(st, cfg=cfg, now_ts=_BASE_TS)
    w_vp, _ = enforcement_view_price_res(st, cfg=cfg, now_ts=_BASE_TS, resource_weights=_LIVE_WEIGHTS)
    assert raw_vp == 20_000
    assert w_vp == round(20_000 * 0.2675)

    assert extract_recycle_median_rph_48h(st) == pytest.approx(40_000.0)
    assert extract_recycle_median_rph_48h(st, resource_weights=_LIVE_WEIGHTS) == pytest.approx(40_000.0 * 0.2675)

    gate_w = extract_recycle_cost_gate(st, cfg, ref_now=_BASE_TS, resource_weights=_LIVE_WEIGHTS)
    assert gate_w.page_threshold == pytest.approx(40_000.0 * 0.2675)  # Scaled ONCE, never double-scaled!
    assert gate_w.rejects(known_debris=10_000, exp_rubble=10_000, debris_res=Resources(0, 0, 10_000, 0)) is True
    assert gate_w.rejects(known_debris=25_000, exp_rubble=25_000, debris_res=Resources(0, 25_000, 0, 0)) is False

    ys = summarize_slot_yardstick(st, cfg, fleet_slot_limits={101: 11, 102: 9})
    raw_fl = effective_colony_harvest_floor(cfg, ys, 101)
    w_fl = effective_colony_harvest_floor(cfg, ys, 101, state=st, resource_weights=_LIVE_WEIGHTS)
    assert raw_fl == pytest.approx(50_000.0)
    assert w_fl == pytest.approx(50_000.0 * 0.2675)

    # End-to-end: `t_small_metal` (22.8k M-eq > 10.7k M-eq weighted page cost) flies executable_now=True!
    atks = [a for a in plan_fleet_and_attack_actions(st, config=cfg, now_ts=_BASE_TS) if a.kind == "ATTACK"]
    assert atks and atks[0].executable_now is True and atks[0].rph_weighted is True


def test_live_starbase_weights_wire_into_raid_ranking_sizing_and_s3_payback() -> None:
    """Unlocked Starbase state wires live weights into ranking, mixed-hull trimming, zero drop, and s3 payback."""
    targets = _raid_targets(_BASE_TS)
    st = _hub_and_colony(now=_BASE_TS, r15_level=2, targets=targets, hub_ships={"s3": 20}, hub_b10=10)
    cfg_on = _raid_cfg(starbase_value_enabled=True)
    cfg_off = _raid_cfg(starbase_value_enabled=False)

    fleet_on = [
        a
        for a in plan_fleet_and_attack_actions(st, config=cfg_on, now_ts=_BASE_TS)
        if a.kind == "ATTACK" and a.executable_now
    ]
    full_on = [a for a in plan_actions(st, config=cfg_on, now_ts=_BASE_TS) if a.kind == "ATTACK" and a.executable_now]
    assert fleet_on and full_on
    assert fleet_on[0].target_name.startswith("02:381:02")
    assert full_on[0].target_name.startswith("02:381:02")
    assert all(not a.target_name.startswith("02:381:03") for a in fleet_on)
    assert all(not a.target_name.startswith("02:381:03") for a in full_on)

    fleet_off = [
        a
        for a in plan_fleet_and_attack_actions(st, config=cfg_off, now_ts=_BASE_TS)
        if a.kind == "ATTACK" and a.executable_now
    ]
    fleet_override = [
        a
        for a in plan_fleet_and_attack_actions(st, config=cfg_on, now_ts=_BASE_TS, resource_weights=_NEUTRAL_WEIGHTS)
        if a.kind == "ATTACK" and a.executable_now
    ]
    assert fleet_off[0].target_name.startswith("02:381:03")
    assert fleet_override[0].target_name.startswith("02:381:03")

    st_mixed = _hub_and_colony(
        now=_BASE_TS, r15_level=2, targets=(targets[0],), hub_ships={"s3": 1, "s2": 20}, hub_b10=10
    )
    mix_on = [
        a
        for a in plan_fleet_and_attack_actions(st_mixed, config=cfg_on, now_ts=_BASE_TS)
        if a.kind == "ATTACK" and a.executable_now
    ]
    mix_off = [
        a
        for a in plan_fleet_and_attack_actions(st_mixed, config=cfg_off, now_ts=_BASE_TS)
        if a.kind == "ATTACK" and a.executable_now
    ]
    assert parse_raid_fleet_note(mix_on[0].reason).get("s2", 0) < parse_raid_fleet_note(mix_off[0].reason).get("s2", 0)

    sf_pig_only = [
        {
            "ts": _BASE_TS - 3600.0,
            "rt_s": 4.0 * 3600.0,
            "ships": {"s3": 4},
            "remaining_stock": {"pig_iron": 10_000_000, "metal": 0, "kryptonite": 0, "spice": 0},
            "won_total": 1_000_000,
        }
    ]
    st_sf = _hub_and_colony(
        now=_BASE_TS, r15_level=2, raid_stats={"raid_shortfalls": sf_pig_only}, hub_ships={"s3": 10}
    )
    cfg_rc = StrategyConfig(
        planner_mode="priority",
        max_planets=2,
        starbase_value_enabled=True,
        raid_cargo_auto=True,
        allow_shipyard=True,
        allow_multi_planet=True,
    )
    plan_live = compute_raid_cargo_target(st_sf, cfg_rc, now_ts=_BASE_TS)
    summ_live = summarize_raid_cargo(st_sf, cfg_rc, now_ts=_BASE_TS)
    plan_off = compute_raid_cargo_target(st_sf, replace(cfg_rc, starbase_value_enabled=False), now_ts=_BASE_TS)
    assert plan_live.want == 0 and plan_live.block == 0 and not plan_live.actions
    assert summ_live["want"] == 0 and summ_live["block"] == 0
    assert plan_off.want > plan_off.cargo_have


def test_pre_unlock_account_stays_neutral_and_byte_identical() -> None:
    """Before `r15 >= 2` (and with zero `s16`), live wiring stays neutral 1:1:1:1 and byte-identical (#595c)."""
    targets = _raid_targets(_BASE_TS)
    sf_pig_only = [
        {
            "ts": _BASE_TS - 3600.0,
            "rt_s": 4.0 * 3600.0,
            "ships": {"s3": 4},
            "remaining_stock": {"pig_iron": 10_000_000, "metal": 0, "kryptonite": 0, "spice": 0},
            "won_total": 1_000_000,
        }
    ]
    st_pre = _hub_and_colony(
        now=_BASE_TS,
        r15_level=0,
        s16_owned=0,
        targets=targets,
        raid_stats={"raid_shortfalls": sf_pig_only},
        hub_ships={"s3": 10, "s11": 10},
    )
    cfg_on = _raid_cfg(starbase_value_enabled=True, max_planets=2, raid_cargo_auto=True, allow_shipyard=True)
    cfg_off = replace(cfg_on, starbase_value_enabled=False)

    assert plan_fleet_and_attack_actions(st_pre, config=cfg_on, now_ts=_BASE_TS) == plan_fleet_and_attack_actions(
        st_pre, config=cfg_off, now_ts=_BASE_TS
    )
    assert plan_actions(st_pre, config=cfg_on, now_ts=_BASE_TS) == plan_actions(st_pre, config=cfg_off, now_ts=_BASE_TS)
    assert compute_raid_cargo_target(st_pre, cfg_on, now_ts=_BASE_TS) == compute_raid_cargo_target(
        st_pre, cfg_off, now_ts=_BASE_TS
    )


def test_weights_live_clock_shift_invariance_365d() -> None:
    """Shifting wall clock and state timestamps by +-365d yields identical raid/recycle selection and flags."""
    cfg_base = _raid_cfg(starbase_value_enabled=True, max_planets=2, raid_cargo_auto=True, allow_shipyard=True)

    def _run_at(ts: float, *, with_end_utc: bool) -> tuple[list[tuple[str, str, bool]], int, int]:
        sf = [
            {
                "ts": ts - 3600.0,
                "rt_s": 4.0 * 3600.0,
                "ships": {"s3": 4},
                "remaining_stock": {"pig_iron": 10_000_000, "metal": 0, "kryptonite": 0, "spice": 0},
                "won_total": 1_000_000,
            }
        ]
        st = _hub_and_colony(now=ts, r15_level=2, targets=_raid_targets(ts), raid_stats={"raid_shortfalls": sf})
        end_utc = (
            datetime.fromtimestamp(ts + 96.0 * 3600.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
            if with_end_utc
            else ""
        )
        cfg = replace(cfg_base, account_end_utc=end_utc)
        attacks = [
            (a.target_name, str(parse_raid_fleet_note(a.reason)), a.rph_weighted)
            for a in plan_fleet_and_attack_actions(st, config=cfg, now_ts=ts)
            if a.kind == "ATTACK" and a.executable_now
        ]
        cp = compute_raid_cargo_target(st, cfg, now_ts=ts)
        return attacks, cp.block, cp.order_qty

    for with_end in (False, True):
        base = _run_at(_BASE_TS, with_end_utc=with_end)
        assert base[0][0][0].startswith("02:381:02")
        assert base[0][0][2] is True
        assert base[1] == 0 and base[2] == 0
        assert _run_at(_BASE_TS - _YEAR_S, with_end_utc=with_end) == base
        assert _run_at(_BASE_TS + _YEAR_S, with_end_utc=with_end) == base
