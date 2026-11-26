"""Unit tests for pure stdlib Starbase resource valuation (`backend.core.starbase_value`) and `GameState` adapter."""

from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.starbase_value import (
    DEFAULT_STARBASE_WINDOW_HOURS,
    NEUTRAL_RESOURCE_WEIGHTS,
    NEUTRAL_WEIGHTS,
    STARBASE_RECIPE_COST,
    StarbaseValueWeights,
    starbase_value_weights,
    weighted_resource_value,
)
from backend.planner._starbase_value_state import compute_state_starbase_value

BASE_TS = 1_795_640_000.0
YEAR_S = 365.0 * 86_400.0


def _planet(
    pid: int,
    coords: str,
    *,
    name: str = "Col",
    b1: int = 28,
    b2: int = 26,
    b3: int = 24,
    b4: int = 22,
    b5: int = 27,
    b7: int = 10,
    b8: int = 0,
    b9: int = 13,
    b2_pct: int = 100,
    resources: Resources | None = None,
    storage: Resources | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=160,
        fields_max=300,
        energy=EnergyBalance(produced=20_000, used=15_000),
        buildings={
            "b1": b1,
            "b2": b2,
            "b3": b3,
            "b4": b4,
            "b5": b5,
            "b7": b7,
            "b8": b8,
            "b9": b9,
            "b10": 10,
        },
        resources=resources or Resources(5_000_000, 1_000_000, 2_000_000, 1_000_000),
        storage=storage or Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        economy_rates={"resource1": 100, "resource2": b2_pct, "resource3": 100, "resource4": 100},
    )


def _unlocked_state(
    *planets: PlanetState,
    ts: float = BASE_TS,
    raid_stats: dict[str, object] | None = None,
) -> GameState:
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="Cmdr",
        timestamp=ts,
        speedup_factor=20.0,
        active_planet_id=planets[0].planet_id,
        planets=tuple(planets),
        researches={"r1": 14, "r2": 10, "r15": 2},
        raid_stats=raid_stats or {},
    )


def test_starbase_value_leaf_is_pure_stdlib() -> None:
    """`backend/core/starbase_value.py` must remain a pure stdlib leaf with zero `backend.*` imports."""
    src = Path(__file__).resolve().parents[3] / "backend" / "core" / "starbase_value.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("backend")
        elif isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("backend")


def test_weights_mapping_contract_and_weighted_resource_value() -> None:
    """Verify exact 4-key contract shared with combat/raid consumers (`as_mapping`, `weighted_resource_value`)."""
    w = StarbaseValueWeights(pig_iron=0.0, metal=1.0, kryptonite=0.12, spice=0.02)
    mapping = w.as_mapping()
    assert list(mapping.keys()) == ["pig_iron", "metal", "kryptonite", "spice"]
    assert mapping == {"pig_iron": 0.0, "metal": 1.0, "kryptonite": 0.12, "spice": 0.02}
    assert w.as_tuple() == (0.0, 1.0, 0.12, 0.02)
    assert NEUTRAL_RESOURCE_WEIGHTS == {"pig_iron": 1.0, "metal": 1.0, "kryptonite": 1.0, "spice": 1.0}
    assert STARBASE_RECIPE_COST == {"pig_iron": 0, "metal": 3_000_000, "kryptonite": 2_000_000, "spice": 500_000}

    res = Resources(pig_iron=500_000, metal=300_000, kryptonite=200_000, spice=100_000)
    # None weights -> exact unweighted 1:1:1:1 sum across mapping, dataclass, and 4-tuple.
    assert weighted_resource_value(res, None) == pytest.approx(1_100_000.0)
    assert weighted_resource_value(
        {"pig_iron": 500_000, "metal": 300_000, "kryptonite": 200_000, "spice": 100_000}, None
    ) == pytest.approx(1_100_000.0)
    assert weighted_resource_value((500_000, 300_000, 200_000, 100_000), None) == pytest.approx(1_100_000.0)

    expected = 0.0 * 500_000 + 1.0 * 300_000 + 0.12 * 200_000 + 0.02 * 100_000
    assert w.value_of(res) == pytest.approx(expected)
    assert weighted_resource_value(res, mapping) == pytest.approx(expected)
    assert weighted_resource_value(res, w.as_tuple()) == pytest.approx(expected)


def test_starbase_value_weights_inactive_fallbacks() -> None:
    """Disabled, pre-unlock, or missing-hub inputs return exact neutral 1:1:1:1 weights with `active=False`."""
    for kwargs, reason in (
        ({"enabled": False, "starbase_unlocked": True, "has_hub": True}, "disabled"),
        ({"enabled": True, "starbase_unlocked": False, "has_hub": True}, "pre_unlock"),
        ({"enabled": True, "starbase_unlocked": True, "has_hub": False}, "no_hub"),
    ):
        res = starbase_value_weights(
            **kwargs,
            hub_stock={"metal": 1_000_000, "kryptonite": 50_000_000, "spice": 50_000_000},
            empire_gross_pig_per_hour=9_000_000.0,
            empire_furnace_pig_cap_per_hour=4_600_000.0,
        )
        assert res.active is False
        assert res.weights == NEUTRAL_WEIGHTS
        assert res.window_hours == DEFAULT_STARBASE_WINDOW_HOURS
        assert res.meta["reason"] == reason


def test_starbase_value_weights_metal_binding_kryptonite_binding_and_pig_saturation() -> None:
    """Verify CES scarcity ordering, bounds, and `w_pig = 0.5 * w_metal * smeltable_share`."""
    # Live-like Metal-binding state with mines saturating furnaces (8.7M/h > 4.63M/h).
    res_m = starbase_value_weights(
        hub_stock={"metal": 28_000_000, "kryptonite": 45_000_000, "spice": 38_000_000},
        hub_inflow_per_hour={"metal": 2_200_000, "kryptonite": 2_000_000, "spice": 1_400_000},
        window_hours=132.0,
        empire_gross_pig_per_hour=8_700_000.0,
        empire_furnace_pig_cap_per_hour=4_630_000.0,
    )
    assert res_m.active is True
    assert res_m.weights.metal == 1.0
    assert res_m.weights.pig_iron == 0.0
    assert res_m.smeltable_share == 0.0
    assert 0.05 <= res_m.weights.kryptonite < 0.25
    assert res_m.weights.spice == 0.02
    assert res_m.meta["binding_resource"] == "metal"

    # Partial furnace headroom: 60% of furnace Pig cap used -> smeltable_share = 0.4 -> w_pig = 0.2.
    res_headroom = starbase_value_weights(
        hub_stock={"metal": 30_000_000, "kryptonite": 20_000_000, "spice": 5_000_000},
        hub_inflow_per_hour={"metal": 1_000_000, "kryptonite": 1_000_000, "spice": 500_000},
        window_hours=100.0,
        empire_gross_pig_per_hour=600_000.0,
        empire_furnace_pig_cap_per_hour=1_000_000.0,
        empire_spare_pig_stock=0.0,
    )
    assert res_headroom.smeltable_share == pytest.approx(0.4)
    assert res_headroom.weights.pig_iron == pytest.approx(0.2)

    # Kryptonite-binding regime -> w_k > w_m, clamped to <= 3.0.
    res_k = starbase_value_weights(
        hub_stock={"metal": 90_000_000, "kryptonite": 10_000_000, "spice": 40_000_000},
        hub_inflow_per_hour={"metal": 3_000_000, "kryptonite": 500_000, "spice": 1_000_000},
        window_hours=100.0,
        empire_gross_pig_per_hour=8_000_000.0,
        empire_furnace_pig_cap_per_hour=4_000_000.0,
    )
    assert res_k.weights.metal == 1.0
    assert res_k.weights.kryptonite == 3.0
    assert res_k.meta["binding_resource"] == "kryptonite"


def test_starbase_value_weights_distribution_vs_scarcity_and_hysteresis() -> None:
    """Hub-lendable colony needs do not distort weights; unmet needs do; deadband + EMA smooth transitions."""
    base_kw = dict(
        hub_stock={"metal": 30_000_000, "kryptonite": 26_000_000, "spice": 20_000_000},
        hub_inflow_per_hour={"metal": 1_000_000, "kryptonite": 800_000, "spice": 500_000},
        window_hours=24.0,
        empire_gross_pig_per_hour=5_000_000.0,
        empire_furnace_pig_cap_per_hour=2_000_000.0,
    )
    r_none = starbase_value_weights(**base_kw)
    # Colony needs 10M Kryptonite, hub can lend 12M -> unmet == 0 -> identical weights!
    r_lendable = starbase_value_weights(
        **base_kw,
        colony_p01_need={"kryptonite": 10_000_000},
        hub_lendable={"kryptonite": 12_000_000},
    )
    assert r_lendable.weights == r_none.weights
    assert r_lendable.meta["unmet_colony_p01"]["kryptonite"] == 0.0  # type: ignore[index]

    # Colony needs 25M Kryptonite while hub can only lend 5M -> 20M unmet scarcity lifts w_k!
    r_unmet = starbase_value_weights(
        **base_kw,
        colony_p01_need={"kryptonite": 25_000_000},
        hub_lendable={"kryptonite": 5_000_000},
    )
    assert r_unmet.weights.kryptonite > r_none.weights.kryptonite

    # Deadband (0.05) holds prev_weights on tiny shift; larger shift EMA-blends with alpha = 0.35.
    prev = StarbaseValueWeights(pig_iron=0.0, metal=1.0, kryptonite=r_none.weights.kryptonite + 0.01, spice=0.02)
    r_held = starbase_value_weights(**base_kw, prev_weights=prev)
    assert r_held.weights == prev
    assert r_held.meta["deadband_held"] is True

    prev_far = StarbaseValueWeights(pig_iron=0.0, metal=1.0, kryptonite=2.0, spice=0.02)
    r_blend = starbase_value_weights(**base_kw, prev_weights=prev_far)
    assert r_blend.meta["blended_with_previous"] is True
    assert r_none.weights.kryptonite < r_blend.weights.kryptonite < 2.0


def test_compute_state_starbase_value_real_dataclasses_throttle_and_clock_invariance() -> None:
    """Adapter feeds real `GameState`/`PlanetState`/`Resources`/`StrategyConfig` and is throttle & ±365d invariant."""
    hub = _planet(
        101,
        "02:380:12",
        name="Hub",
        b8=12,
        resources=Resources(2_000_000, 28_000_000, 45_000_000, 38_000_000),
    )
    col = _planet(102, "02:379:06", name="Col", b1=28, b2=27, b2_pct=100)
    cfg = StrategyConfig(max_planets=2, starbase_program_enabled=True, starbase_value_enabled=True)

    raid_stats: dict[str, object] = {
        "battle_reports": [
            {
                "ts": BASE_TS - 3600.0,
                "won": True,
                "loot": {"pig_iron": 2_400_000, "metal": 4_800_000, "kryptonite": 4_800_000, "spice": 2_400_000},
            }
        ],
        "recycle_reports": [
            {
                "ts": BASE_TS - 1800.0,
                "resources": {"pig_iron": 0, "metal": 2_400_000, "kryptonite": 1_200_000, "spice": 0},
            }
        ],
    }
    st_on = _unlocked_state(hub, col, ts=BASE_TS, raid_stats=raid_stats)
    res_on = compute_state_starbase_value(st_on, cfg, now_ts=BASE_TS)
    assert res_on.active is True
    assert res_on.weights.metal == 1.0
    assert res_on.weights.pig_iron == 0.0
    assert res_on.weights.kryptonite < 1.0
    assert res_on.weights.spice == 0.02

    # Toggling colony furnace OFF must NOT change weights (no feedback loop).
    st_off = replace(st_on, planets=(hub, replace(col, economy_rates={**col.economy_rates, "resource2": 0})))
    res_off = compute_state_starbase_value(st_off, cfg, now_ts=BASE_TS)
    assert res_off.weights == res_on.weights

    # Switch off -> neutral weights.
    res_dis = compute_state_starbase_value(st_on, replace(cfg, starbase_value_enabled=False), now_ts=BASE_TS)
    assert res_dis.active is False
    assert res_dis.weights == NEUTRAL_WEIGHTS

    # Pre-unlock (max_planets > planet count) -> neutral weights.
    res_pre = compute_state_starbase_value(st_on, replace(cfg, max_planets=11), now_ts=BASE_TS)
    assert res_pre.active is False
    assert res_pre.weights == NEUTRAL_WEIGHTS

    # ±365d clock invariance with shifted reports and timestamps.
    for delta in (-YEAR_S, YEAR_S):
        shifted_rs: dict[str, object] = {
            "battle_reports": [{**raid_stats["battle_reports"][0], "ts": BASE_TS + delta - 3600.0}],  # type: ignore[index]
            "recycle_reports": [{**raid_stats["recycle_reports"][0], "ts": BASE_TS + delta - 1800.0}],  # type: ignore[index]
        }
        st_shifted = replace(st_on, timestamp=BASE_TS + delta, raid_stats=shifted_rs)
        res_shifted = compute_state_starbase_value(st_shifted, cfg, now_ts=BASE_TS + delta)
        assert res_shifted.weights == res_on.weights
        assert res_shifted.smeltable_share == res_on.smeltable_share

    # Passing real PlannedAction waiting step exercises colony_p01_need extraction cleanly.
    wait_act = PlannedAction(
        priority="P1",
        kind="WAIT_RESOURCES",
        planet_id=102,
        planet_coords="02:379:06",
        target_id=5,
        target_name="Fusion plant",
        target_level=29,
        cost=Resources(8_000_000, 0, 2_000_000, 0),
        missing=Resources(2_000_000, 0, 1_000_000, 0),
        reason="AI-Planner #1: Fusion plant",
        executable_now=False,
    )
    res_with_plan = compute_state_starbase_value(st_on, cfg, existing_plan=(wait_act,), now_ts=BASE_TS)
    assert res_with_plan.active is True
    assert res_with_plan.weights == res_on.weights  # Hub easily lends 1M K -> unmet == 0


def test_compute_state_starbase_value_uses_account_end_utc_horizon() -> None:
    """`account_end_utc` caps `window_hours` to remaining hours before end (and 0h stock-only past end)."""
    from datetime import datetime, timezone

    hub = _planet(
        101,
        "02:380:12",
        name="Hub",
        b8=12,
        resources=Resources(2_000_000, 30_000_000, 10_000_000, 20_000_000),
    )
    col = _planet(102, "02:379:06", name="Col", b1=28, b2=27, b2_pct=100)
    st = _unlocked_state(hub, col, ts=BASE_TS)

    # 48h remaining -> window_hours == 48.0 (< 168h default).
    end_48h = datetime.fromtimestamp(BASE_TS + 48.0 * 3600.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    res_48 = compute_state_starbase_value(st, StrategyConfig(max_planets=2, account_end_utc=end_48h), now_ts=BASE_TS)
    assert res_48.active is True
    assert res_48.window_hours == pytest.approx(48.0, abs=0.05)

    # >168h remaining -> capped at DEFAULT_STARBASE_WINDOW_HOURS (168.0).
    end_30d = datetime.fromtimestamp(BASE_TS + 30.0 * 86_400.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    res_30d = compute_state_starbase_value(st, StrategyConfig(max_planets=2, account_end_utc=end_30d), now_ts=BASE_TS)
    assert res_30d.window_hours == pytest.approx(DEFAULT_STARBASE_WINDOW_HOURS)

    # Past account_end_utc -> 0.0h stock-only evaluation; remaining_starbase_cap == 0 saturates K & S (#633).
    end_past = datetime.fromtimestamp(BASE_TS - 3600.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    res_past = compute_state_starbase_value(st, StrategyConfig(max_planets=2, account_end_utc=end_past), now_ts=BASE_TS)
    assert res_past.active is True
    assert res_past.window_hours == 0.0
    assert res_past.meta["remaining_starbase_cap"] == 0
    assert res_past.meta["kryptonite_cap_saturated"] is True
    assert res_past.meta["spice_cap_saturated"] is True
    assert res_past.weights.kryptonite == 0.0
    assert res_past.weights.spice == 0.0
    assert res_past.weights.pig_iron == 0.0
    assert res_past.weights.metal == 1.0

    # With remaining_starbase_cap > stock capacity, 0.0h stock-only still lets K bind (30M M / 10M K -> K binds!).
    res_past_uncapped = compute_state_starbase_value(
        st,
        StrategyConfig(max_planets=2, account_end_utc=end_past),
        now_ts=BASE_TS,
        remaining_starbase_cap=20,
    )
    assert res_past_uncapped.weights.kryptonite > res_past_uncapped.weights.metal
    assert res_past_uncapped.weights.pig_iron == 0.0
