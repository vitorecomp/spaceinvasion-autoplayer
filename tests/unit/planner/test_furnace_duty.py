"""Unit tests for priced per-colony Blast furnace saves and removal of blanket `2*w0 >= w1` stops (`furnace-duty`)."""

from __future__ import annotations

from dataclasses import replace
import re

import pytest

from backend.core import catalog
from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.starbase_hub_truth import HUB_TRUTH_META_KEY
from backend.planner.eta import estimate_planet_hourly_economy
from backend.planner.heuristics import plan_ai_blast_furnace_throttles, plan_interplanet_transports

BASE_TS = 1_795_918_317.0
YEAR_S = 365.0 * 86_400.0
_HELD_RE = re.compile(r"\[Furnace stays on: save costs (\d+\.\d{2})M, earns (\d+\.\d{2})M\]")


def _planet(
    pid: int,
    coords: str,
    *,
    b1: int = 30,
    b2: int = 26,
    b8: int = 0,
    b2_pct: int = 100,
    pig: int = 5_000_000,
    metal: int = 500_000,
    e_prod: int = 35_000,
    e_used: int = 25_000,
    sto_m: int = 51_200_000,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"Col{pid}",
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=160,
        fields_max=300,
        energy=EnergyBalance(produced=e_prod, used=e_used),
        buildings={"b1": b1, "b2": b2, "b3": 26, "b4": 22, "b5": 28, "b7": 10, "b8": b8, "b9": 12, "b10": 10},
        resources=Resources(pig_iron=pig, metal=metal, kryptonite=1_000_000, spice=1_000_000),
        storage=Resources(pig_iron=51_200_000, metal=sto_m, kryptonite=51_200_000, spice=25_600_000),
        economy_rates={"resource1": 100, "resource2": b2_pct, "resource3": 100, "resource4": 100},
    )


def _state(
    *planets: PlanetState,
    ts: float = BASE_TS,
    hub_weights: dict[str, float] | None = None,
) -> GameState:
    rs: dict[str, object] = {}
    if hub_weights is not None:
        rs[HUB_TRUTH_META_KEY] = {
            "weights": hub_weights,
            "binding": "metal",
            "raw_binding": "metal",
            "hold": {"binding": "metal", "challenger": "", "challenger_since_ts": 0.0, "last_flip_ts": 0.0},
            "pig_build_value": hub_weights["pig_iron"] / max(1e-9, hub_weights["metal"]),
            "pig_headroom": 0.0,
            "evaluated_ts": ts,
        }
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="Cmdr",
        timestamp=ts,
        speedup_factor=20.0,
        active_planet_id=planets[0].planet_id,
        planets=tuple(planets),
        researches={"r1": 14, "r2": 10, "r15": 2},
        raid_stats=rs,
    )


def _cfg(**overrides: object) -> StrategyConfig:
    base: dict[str, object] = {
        "planner_mode": "ai_planner",
        "planner_valuation": "starbase",
        "ai_adaptive_execution": True,
        "allow_multi_planet": True,
        "allow_transport": True,
        "auto_throttle_blast_furnace": True,
        "max_planets": 2,
        "starbase_program_enabled": True,
        "starbase_value_enabled": True,
        "ai_pig_build_value_enabled": True,
    }
    base.update(overrides)
    return StrategyConfig(**base)  # type: ignore[arg-type]


def _step(
    pid: int,
    coords: str,
    *,
    tid: int = 5,
    name: str = "Fusion plant",
    lvl: int = 30,
    cost_pig: int = 10_000_000,
    cost_met: int = 0,
    cost_kry: int = 0,
    miss_pig: int = 5_000_000,
    priority: str = "P1",
    reason: str = "AI-Planner #1: Fusion plant L30",
    manual_queue_id: int | None = None,
) -> PlannedAction:
    return PlannedAction(
        priority=priority,
        kind="WAIT_RESOURCES",
        planet_id=pid,
        planet_coords=coords,
        target_id=tid,
        target_name=name,
        target_level=lvl,
        cost=Resources(pig_iron=cost_pig, metal=cost_met, kryptonite=cost_kry),
        missing=Resources(pig_iron=miss_pig),
        reason=reason,
        manual_queue_id=manual_queue_id,
        executable_now=False,
    )


def test_1p5x_boundary_holds_below_and_allows_above_with_explicit_reason() -> None:
    """Save fails at <1.5x (furnace stays on with `[Furnace stays on: save costs X.XXM, earns Y.YYM]`) and passes >=1.5x."""
    hub = _planet(101, "02:380:12", b8=12, b2_pct=100, pig=10_000_000, metal=20_000_000)
    col_on = _planet(102, "02:379:06", b1=30, b2=26, b2_pct=100, pig=5_000_000, metal=500_000)
    vp = {"pig_iron": 0.572865, "metal": 0.87369, "kryptonite": 1.0, "spice": 0.029654}
    st = _state(hub, col_on, hub_weights={"pig_iron": 0.49, "metal": 1.0, "kryptonite": 0.12, "spice": 0.001})

    # Compute exact threshold payback_days for this colony so we bracket 1.5x tightly (1.45x vs 1.55x).
    bf_pig_hr = catalog.blast_furnace_pig_iron_used(26) * 20.0
    b2_m_hr = bf_pig_hr / 2.0
    gap = 5_000_000.0
    gross_pig_hr = float(estimate_planet_hourly_economy(st, col_on)["pig_iron_gross_per_hr"])
    net_pig_on = gross_pig_hr - bf_pig_hr
    t_off = gap / gross_pig_hr
    hrs_fwd = (gap / net_pig_on) - t_off
    cost_w = (b2_m_hr * t_off) * vp["metal"]
    step_cost_w = 10_000_000 * vp["pig_iron"] + 10_000_000 * vp["kryptonite"]
    # earn_w = hrs_fwd * (step_cost_w / (pb_days * 24)) == ratio * cost_w
    pb_at_1p5 = (hrs_fwd * step_cost_w) / (1.5 * cost_w * 24.0)

    def _plan_with_pb(pb_days: float) -> dict[str, object]:
        return {
            "created_ts": BASE_TS,
            "summary": {"valuation": "starbase", "prices": vp, "value_plan": {"prices": vp, "binding": "metal"}},
            "steps": [
                {
                    "seq": 1,
                    "kind": "BUILD",
                    "planet_id": 102,
                    "planet_coords": "02:379:06",
                    "entity_key": "b5",
                    "entity_name": "Fusion plant",
                    "target_level": 30,
                    "payback_days": pb_days,
                    "cost": {"pig_iron": 10_000_000, "metal": 0, "kryptonite": 10_000_000, "spice": 0},
                }
            ],
        }

    # Slightly slower payback (~1.45x < 1.5x) -> HELD: stays ON and annotates waiting step with exact format!
    wait_hold = [_step(102, "02:379:06", cost_pig=10_000_000, cost_kry=10_000_000, miss_pig=5_000_000)]
    acts_hold = plan_ai_blast_furnace_throttles(
        st,
        wait_hold,
        [],
        _cfg(),
        enable_surplus_smelting=True,
        ai_plan_result=_plan_with_pb(pb_at_1p5 * 1.05),
        now_ts=BASE_TS,
    )
    assert acts_hold == []
    m = _HELD_RE.search(wait_hold[0].reason)
    assert m is not None, f"expected held-save reason tag, got: {wait_hold[0].reason}"
    assert float(m.group(1)) > 0.0 and float(m.group(2)) < float(m.group(1)) * 1.5

    # Same held step when furnace starts OFF (0%) -> immediately RESUMES to 100% with `[Furnace stays on: ...]`!
    col_off = replace(col_on, economy_rates={**col_on.economy_rates, "resource2": 0})
    wait_resume = [_step(102, "02:379:06", cost_pig=10_000_000, cost_kry=10_000_000, miss_pig=5_000_000)]
    acts_resume = plan_ai_blast_furnace_throttles(
        _state(hub, col_off, hub_weights={"pig_iron": 0.49, "metal": 1.0, "kryptonite": 0.12, "spice": 0.001}),
        wait_resume,
        [],
        _cfg(),
        enable_surplus_smelting=True,
        ai_plan_result=_plan_with_pb(pb_at_1p5 * 1.05),
        now_ts=BASE_TS,
    )
    assert len(acts_resume) == 1 and acts_resume[0].planet_id == 102 and acts_resume[0].target_level == 100
    assert _HELD_RE.search(acts_resume[0].reason) is not None
    assert _HELD_RE.search(wait_resume[0].reason) is not None

    # Slightly faster payback (~1.58x >= 1.5x) -> ALLOWED: pauses OFF cleanly!
    wait_pass = [_step(102, "02:379:06", cost_pig=10_000_000, cost_kry=10_000_000, miss_pig=5_000_000)]
    acts_pass = plan_ai_blast_furnace_throttles(
        st,
        wait_pass,
        [],
        _cfg(),
        enable_surplus_smelting=True,
        ai_plan_result=_plan_with_pb(pb_at_1p5 * 0.95),
        now_ts=BASE_TS,
    )
    assert len(acts_pass) == 1 and acts_pass[0].planet_id == 102 and acts_pass[0].target_level == 0


def test_step_with_no_payback_counts_as_zero_when_externally_funded_or_fast() -> None:
    """No-payback P1 steps earn 0 and stay ON when externally Pig-funded or fundable on net Pig within 24h."""
    hub = _planet(101, "02:380:12", b8=12, b2_pct=100, pig=10_000_000)
    # Deficit mine: b1=18 produces less Pig than b2=24 consumes (net_pig_on < 0).
    col_def = _planet(102, "02:378:08", b1=18, b2=24, b2_pct=100, pig=500_000)
    wait_no_pb = [_step(102, "02:378:08", tid=8, name="Research lab", lvl=14, cost_pig=4_000_000, miss_pig=3_500_000)]
    pig_loan = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=102,
        target_level=None,
        target_name="Transport -> 02:378:08 (Col102)",
        cost=Resources(pig_iron=3_605_000),
        missing=Resources(),
        reason="Hub loan: 3.6M Pig iron to [02:378:08] for Research lab 14",
        executable_now=True,
    )
    acts = plan_ai_blast_furnace_throttles(
        _state(hub, col_def), wait_no_pb, [pig_loan], _cfg(), enable_surplus_smelting=True, now_ts=BASE_TS
    )
    assert acts == []
    assert "earns 0.00M]" in wait_no_pb[0].reason

    # Fast surplus mine (net Pig covers gap within 24h) -> stays ON even with no transport.
    col_fast = _planet(103, "02:379:06", b1=30, b2=26, b2_pct=100, pig=500_000)
    wait_fast = [_step(103, "02:379:06", tid=8, name="Research lab", lvl=14, cost_pig=4_000_000, miss_pig=3_500_000)]
    acts_fast = plan_ai_blast_furnace_throttles(
        _state(hub, col_fast), wait_fast, [], _cfg(), enable_surplus_smelting=True, now_ts=BASE_TS
    )
    assert acts_fast == []
    assert "earns 0.00M]" in wait_fast[0].reason

    # With a real payback figure (and non-zero weighted cost) on that deficit mine, running ON never closes gap -> OFF!
    wait_with_pb = [
        _step(
            102,
            "02:378:08",
            tid=5,
            name="Fusion plant",
            lvl=20,
            cost_pig=4_000_000,
            cost_met=1_500_000,
            cost_kry=2_000_000,
            miss_pig=3_500_000,
            reason="AI-Planner #1: Fusion plant L20 (payback 0.7d)",
        )
    ]
    acts_pb = plan_ai_blast_furnace_throttles(
        _state(hub, col_def), wait_with_pb, [], _cfg(), enable_surplus_smelting=True, now_ts=BASE_TS
    )
    assert len(acts_pb) == 1 and acts_pb[0].planet_id == 102 and acts_pb[0].target_level == 0


def test_urgent_energy_step_exempt_only_while_mines_are_energy_throttled() -> None:
    """Fusion/Thermosolar step bypasses 1.5x gate while planet is energy-throttled, not when energy is positive."""
    hub = _planet(101, "02:380:12", b8=12, b2_pct=100, pig=10_000_000)
    col_ok = _planet(102, "02:379:06", b2_pct=100, pig=5_000_000, e_prod=35_000, e_used=25_000)
    col_throttled = replace(col_ok, energy=EnergyBalance(produced=24_000, used=25_000))
    step_b5 = _step(102, "02:379:06", tid=5, name="Fusion plant", lvl=30, cost_pig=10_000_000, miss_pig=5_000_000)

    # Energy comfortable -> Fusion plant with no payback stays ON!
    w_ok = [step_b5]
    assert (
        plan_ai_blast_furnace_throttles(
            _state(hub, col_ok), w_ok, [], _cfg(), enable_surplus_smelting=True, now_ts=BASE_TS
        )
        == []
    )
    assert "[Furnace stays on:" in w_ok[0].reason

    # Mines energy-throttled -> urgent Fusion plant is EXEMPT -> pauses OFF cleanly!
    acts_th = plan_ai_blast_furnace_throttles(
        _state(hub, col_throttled), [step_b5], [], _cfg(), enable_surplus_smelting=True, now_ts=BASE_TS
    )
    assert len(acts_th) == 1 and acts_th[0].planet_id == 102 and acts_th[0].target_level == 0


def test_2w0_ge_w1_only_blocks_early_restart_for_passing_step() -> None:
    """`2*w0 >= w1` never turns ON furnaces off, and only suppresses early runway restart for a passing save."""
    hub = _planet(101, "02:380:12", b8=12, b2_pct=100, pig=10_000_000)
    col_off = _planet(102, "02:379:06", b1=30, b2=26, b2_pct=0, pig=5_000_000)
    st_prof = _state(hub, col_off, hub_weights={"pig_iron": 0.30, "metal": 1.0, "kryptonite": 0.12, "spice": 0.001})
    gross_hr = float(estimate_planet_hourly_economy(st_prof, col_off)["pig_iron_gross_per_hr"])
    bf_pig_hr = catalog.blast_furnace_pig_iron_used(26) * 20.0
    net_on = gross_hr - bf_pig_hr
    gap = 4_000_000.0
    t_off = gap / gross_hr
    # Pick rem_h strictly between (t_off + 0.75h) and (gap / net_on) so pig_at_start < need while runway >= t_off + 0.75h.
    rem_h = t_off + 0.90
    assert 5_000_000.0 + net_on * rem_h < 9_000_000.0
    p0_step = [_step(102, "02:379:06", cost_pig=9_000_000, miss_pig=4_000_000, priority="P0")]

    # When 2*w0 < w1: queue runway (>= t_off + 0.75h) resumes the OFF furnace early.
    acts_prof = plan_ai_blast_furnace_throttles(
        st_prof,
        p0_step,
        [],
        _cfg(),
        in_progress_rem_by_planet={102: rem_h * 3600.0},
        enable_surplus_smelting=True,
        now_ts=BASE_TS,
    )
    assert len(acts_prof) == 1 and acts_prof[0].planet_id == 102 and acts_prof[0].target_level == 100

    # When 2*w0 >= w1: for that PASSING step, early runway restart is suppressed (keeps furnace OFF until covered).
    st_unprof = _state(hub, col_off, hub_weights={"pig_iron": 0.66, "metal": 1.0, "kryptonite": 0.12, "spice": 0.001})
    acts_unprof = plan_ai_blast_furnace_throttles(
        st_unprof,
        p0_step,
        [],
        _cfg(),
        in_progress_rem_by_planet={102: rem_h * 3600.0},
        enable_surplus_smelting=True,
        now_ts=BASE_TS,
    )
    assert acts_unprof == []


@pytest.mark.parametrize("delta_s", [-YEAR_S, YEAR_S])
def test_furnace_duty_clock_invariance_365d(delta_s: float) -> None:
    """Priced-save decisions and held reasons are identical across ±365d clock shifts."""
    hub = _planet(101, "02:380:12", b8=12, b2_pct=0, pig=10_000_000)
    col = _planet(102, "02:379:06", b2_pct=0, pig=5_000_000)
    hw = {"pig_iron": 0.655685, "metal": 1.0, "kryptonite": 0.121162, "spice": 0.000606}
    step = _step(
        102, "02:379:06", cost_pig=10_000_000, miss_pig=5_000_000, reason="AI-Planner #1: Fusion L30 (payback 6.8d)"
    )

    w0 = [step]
    base = plan_ai_blast_furnace_throttles(
        _state(hub, col, ts=BASE_TS, hub_weights=hw), w0, [], _cfg(), enable_surplus_smelting=True, now_ts=BASE_TS
    )
    w1 = [step]
    shifted = plan_ai_blast_furnace_throttles(
        _state(hub, col, ts=BASE_TS + delta_s, hub_weights=hw),
        w1,
        [],
        _cfg(),
        enable_surplus_smelting=True,
        now_ts=BASE_TS + delta_s,
    )
    assert [(a.planet_id, a.target_level, a.reason) for a in shifted] == [
        (a.planet_id, a.target_level, a.reason) for a in base
    ]
    assert w1[0].reason == w0[0].reason


def test_starvation_bound_one_planet_account() -> None:
    """One-planet new account: no-payback P1 step pauses under 24h starvation bound, respects JIT & cap, resumes when filled."""
    # Deficit single-planet colony (b1=15 < b2=17 burn at 20x -> net_pig_on < 0).
    solo = _planet(201, "02:381:05", b1=15, b2=17, b8=8, b2_pct=100, pig=50_000)
    solo = replace(solo, buildings={**solo.buildings, "b9": 6})
    st = _state(solo)
    cfg = _cfg(allow_multi_planet=False, allow_transport=False, max_planets=1)
    ai_res = {
        "summary": {
            "valuation": "starbase",
            "prices": {"pig_iron": 0.0, "metal": 1.0, "kryptonite": 1.0, "spice": 0.2},
        },
        "steps": [],
    }
    step = _step(201, "02:381:05", tid=8, name="Research lab", lvl=10, cost_pig=250_000, miss_pig=200_000)

    # 1) Queue idle on deficit planet -> pauses OFF with explicit 24h starvation-bound reason.
    acts_off = plan_ai_blast_furnace_throttles(
        st, [step], [], cfg, enable_surplus_smelting=True, ai_plan_result=ai_res, now_ts=BASE_TS
    )
    assert len(acts_off) == 1 and acts_off[0].planet_id == 201 and acts_off[0].target_level == 0
    assert "24h starvation bound" in acts_off[0].reason
    assert "net Pig <= 0" in acts_off[0].reason
    assert "no hub/transport funding" in acts_off[0].reason
    assert "pause <=" in acts_off[0].reason

    # 2) Build queue busy much longer than save needs (rem_h=12h vs ~2.7h save) -> stays ON until save window!
    acts_jit = plan_ai_blast_furnace_throttles(
        st,
        [step],
        [],
        cfg,
        in_progress_rem_by_planet={201: 12.0 * 3600.0},
        enable_surplus_smelting=True,
        ai_plan_result=ai_res,
        now_ts=BASE_TS,
    )
    assert acts_jit == []

    # 3) Elapsed pause cap exceeded while still OFF -> forces furnace back ON so it cannot stick OFF indefinitely.
    solo_off = replace(solo, economy_rates={**solo.economy_rates, "resource2": 0})
    gross_hr = float(estimate_planet_hourly_economy(st, solo)["pig_iron_gross_per_hr"])
    long_off_s = ((250_000.0 / gross_hr) * 1.25 + 0.5) * 3600.0
    acts_cap = plan_ai_blast_furnace_throttles(
        _state(solo_off),
        [step],
        [],
        cfg,
        throttle_events={201: {"ts": BASE_TS - long_off_s, "target_pct": 0, "reason": acts_off[0].reason}},
        enable_surplus_smelting=True,
        ai_plan_result=ai_res,
        now_ts=BASE_TS,
    )
    assert len(acts_cap) == 1 and acts_cap[0].planet_id == 201 and acts_cap[0].target_level == 100

    # 4) Once Pig is collected (step ready / gap cleared), OFF furnace immediately resumes 100% ON.
    solo_filled = replace(solo_off, resources=replace(solo_off.resources, pig_iron=400_000))
    ready_step = replace(step, missing=Resources(), executable_now=True, kind="BUILD")
    acts_res = plan_ai_blast_furnace_throttles(
        _state(solo_filled), [ready_step], [], cfg, enable_surplus_smelting=True, ai_plan_result=ai_res, now_ts=BASE_TS
    )
    assert len(acts_res) == 1 and acts_res[0].planet_id == 201 and acts_res[0].target_level == 100

    # 5) Slow-surplus one-planet case (net_pig_on > 0 but gap / net_pig_on > 24h) -> also triggers starvation bound!
    slow_solo = replace(
        _planet(202, "02:381:06", b1=24, b2=22, b8=8, b2_pct=100, pig=100_000),
        buildings={**_planet(202, "02:381:06", b1=24, b2=22).buildings, "b9": 6},
    )
    slow_st = replace(_state(slow_solo), speedup_factor=1.0)
    slow_step = _step(202, "02:381:06", tid=10, name="Pig iron warehouse", lvl=12, cost_pig=1_000_000, miss_pig=900_000)
    acts_slow = plan_ai_blast_furnace_throttles(
        slow_st, [slow_step], [], cfg, enable_surplus_smelting=True, ai_plan_result=ai_res, now_ts=BASE_TS
    )
    assert len(acts_slow) == 1 and acts_slow[0].target_level == 0 and "net Pig wait > 24h" in acts_slow[0].reason

    # 6) Storage cap guard (need_pig > Pig warehouse storage) -> pausing cannot fund it, stays ON.
    tiny_sto = replace(solo, storage=replace(solo.storage, pig_iron=100_000))
    acts_sto = plan_ai_blast_furnace_throttles(
        _state(tiny_sto), [step], [], cfg, enable_surplus_smelting=True, ai_plan_result=ai_res, now_ts=BASE_TS
    )
    assert acts_sto == []


def test_starvation_bound_dry_hub_vs_funded_hub() -> None:
    """Dry Hub allows 24h starvation pause; funded Hub loan or inbound Pig transport keeps colony furnace ON."""
    col_def = _planet(102, "02:378:08", b1=18, b2=24, b2_pct=100, pig=100_000)
    step = _step(
        102,
        "02:378:08",
        tid=9,
        name="Weapons factory",
        lvl=12,
        cost_pig=2_000_000,
        miss_pig=1_900_000,
        reason="AI-Planner #3: build Weapons factory L12",
    )
    cfg = _cfg(hub_lender_enabled=True, starbase_min_weapons_factory_level=13)

    # 1) Dry Hub (b9=13, ships available, but 0 Pig stock -> plan_interplanet_transports emits no Pig loan) -> OFF!
    dry_hub = replace(
        _planet(101, "02:380:12", b8=12, b2_pct=100, pig=0, metal=0),
        buildings={**_planet(101, "02:380:12", b8=12).buildings, "b9": 13},
        ships={"s3": 400},
    )
    st_dry = _state(dry_hub, col_def)
    dry_transports = plan_interplanet_transports(st_dry, cfg, [step], now_ts=BASE_TS)
    assert [a for a in dry_transports if a.kind == "TRANSPORT" and a.cost.pig_iron > 0] == []
    acts_dry = plan_ai_blast_furnace_throttles(
        st_dry, [step], dry_transports, cfg, enable_surplus_smelting=True, now_ts=BASE_TS
    )
    assert len(acts_dry) == 1 and acts_dry[0].planet_id == 102 and acts_dry[0].target_level == 0
    assert "24h starvation bound" in acts_dry[0].reason
    assert "no hub/transport funding" in acts_dry[0].reason

    # 2) Funded Hub (b9=13, 25M lendable Pig + ships -> real Hub loan TRANSPORT in fleet_actions) -> stays ON!
    rich_hub = replace(dry_hub, resources=replace(dry_hub.resources, pig_iron=25_000_000, metal=10_000_000))
    st_rich = _state(rich_hub, col_def)
    rich_transports = plan_interplanet_transports(st_rich, cfg, [step], now_ts=BASE_TS)
    assert any(a.kind == "TRANSPORT" and a.target_id == 102 and a.cost.pig_iron > 0 for a in rich_transports)
    wait_funded = [step]
    acts_funded = plan_ai_blast_furnace_throttles(
        st_rich, wait_funded, rich_transports, cfg, enable_surplus_smelting=True, now_ts=BASE_TS
    )
    assert acts_funded == []
    assert "[Furnace stays on:" in wait_funded[0].reason

    # 3) Metal-only transport (cost.pig_iron == 0) does NOT fund Pig -> still pauses under starvation bound.
    metal_only_tr = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=101,
        planet_coords="02:380:12",
        target_id=102,
        target_level=None,
        target_name="Transport -> 02:378:08 (Col102)",
        cost=Resources(metal=1_500_000),
        missing=Resources(),
        reason="Hub loan: 1.5M Metal to [02:378:08] for Weapons factory 12",
        executable_now=True,
    )
    acts_met_only = plan_ai_blast_furnace_throttles(
        st_dry, [step], [metal_only_tr], cfg, enable_surplus_smelting=True, now_ts=BASE_TS
    )
    assert (
        len(acts_met_only) == 1
        and acts_met_only[0].target_level == 0
        and "24h starvation bound" in acts_met_only[0].reason
    )

    # 4) In-flight inbound Pig transport counts as external funding -> colony furnace stays ON.
    wait_inb = [step]
    acts_inb = plan_ai_blast_furnace_throttles(
        st_dry,
        wait_inb,
        [],
        cfg,
        inbound_cargo_by_planet={102: Resources(pig_iron=500_000)},
        enable_surplus_smelting=True,
        now_ts=BASE_TS,
    )
    assert acts_inb == []
    assert "[Furnace stays on:" in wait_inb[0].reason
