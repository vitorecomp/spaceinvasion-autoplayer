"""`value-truth`: fast hub-truth Starbase weights (leaf) and the `GameState` adapter for operational consumers."""

from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path

import pytest

from backend.core.config import StrategyConfig
from backend.core.hostile_alerts import (
    STARBASE_VALUE_WEIGHTS_META_KEY,
    extract_escape_resource_weights,
    pack_escape_cargo,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, QueueJob, Resources
from backend.core.starbase_hub_truth import (
    HUB_TRUTH_META_KEY,
    HubTruthHold,
    compute_hub_truth_weights,
    hub_truth_hold_from_mapping,
    scale_to_metal_equivalent,
)
from backend.db.queries.hub_ledger import (
    HubCargoFlightEvent,
    HubShipOrderEvent,
    HubStockPoint,
    build_hub_ship_inflow_hours,
)
from backend.planner._starbase_pig_value import pig_smelting_unprofitable
from backend.planner._starbase_value_state import compute_state_starbase_value, hub_convoy_starbase_policy
from backend.planner.heuristics.blast_furnace import plan_ai_blast_furnace_throttles
from backend.runtime.bridge._hub_truth import trailing_inflow_per_hour

BASE_TS = 1_795_600_800.0  # 2026-11-25 00:00 UTC
YEAR_S = 365.0 * 86_400.0
M = 1_000_000.0

# Live hub (12476) replay, 25 Nov 00:00 -> 26 Nov 10:00 UTC, read-only PostgreSQL:
# (hour, stock Metal, Kryptonite, Spice in M; trailing-12h realized net-for-ships inflow Metal, Kryptonite, Spice in M/h).
_REPLAY_HOURS: tuple[tuple[str, float, float, float, float, float, float], ...] = (
    ("25 00:00", 76.18, 46.74, 16.06, 0.00, 0.00, 0.00),
    ("25 01:00", 77.15, 45.65, 16.38, 0.97, -1.09, 0.32),
    ("25 02:00", 77.15, 45.65, 16.38, 0.49, -0.54, 0.16),
    ("25 03:00", 77.15, 45.65, 16.38, 0.32, -0.36, 0.11),
    ("25 04:00", 81.15, 50.53, 22.81, 3.49, 2.45, 2.06),
    ("25 05:00", 12.50, 5.31, 13.70, 3.46, 2.51, 2.23),
    ("25 06:00", 5.37, 4.13, 12.62, 1.70, 1.90, 1.68),
    ("25 07:00", 12.75, 12.24, 17.08, 2.53, 2.81, 2.07),
    ("25 08:00", 17.74, 15.68, 20.31, 2.84, 2.89, 2.22),
    ("25 09:00", 19.01, 16.44, 22.50, 2.67, 2.65, 2.22),
    ("25 10:00", 19.54, 18.21, 26.11, 3.05, 2.96, 2.46),
    ("25 11:00", 0.32, 12.63, 19.73, 1.57, 2.55, 1.74),
    ("25 12:00", 1.08, 12.94, 20.09, 1.51, 2.36, 1.63),
    ("25 13:00", 1.56, 14.27, 21.58, 1.72, 2.73, 1.77),
    ("25 14:00", 1.35, 17.11, 25.34, 2.20, 3.30, 2.16),
    ("25 15:00", 0.99, 17.31, 26.75, 2.42, 3.49, 2.32),
    ("25 16:00", 1.23, 16.80, 28.78, 1.60, 2.70, 1.87),
    ("25 17:00", 7.57, 23.73, 32.08, 1.85, 3.05, 1.91),
    ("25 18:00", 13.27, 25.58, 35.27, 2.92, 3.30, 2.26),
    ("25 19:00", 0.48, 17.65, 34.71, 2.73, 2.95, 2.09),
    ("25 20:00", 1.22, 15.97, 35.06, 2.37, 2.52, 1.85),
    ("25 21:00", 1.62, 14.49, 37.78, 2.55, 2.50, 1.94),
    ("25 22:00", 1.98, 14.08, 41.39, 2.54, 2.32, 1.94),
    ("25 23:00", 2.73, 14.78, 41.88, 3.70, 2.51, 2.43),
    ("26 00:00", 1.99, 11.08, 43.09, 4.08, 2.51, 2.58),
    ("26 01:00", 1.02, 9.14, 44.84, 4.21, 2.41, 2.65),
    ("26 02:00", 0.95, 8.73, 45.21, 3.97, 1.97, 2.32),
    ("26 03:00", 1.21, 10.50, 46.60, 4.27, 2.27, 2.36),
    ("26 04:00", 1.05, 6.92, 51.74, 4.73, 2.34, 2.70),
    ("26 05:00", 2.35, 7.20, 53.11, 4.57, 1.96, 2.59),
    ("26 06:00", 4.11, 3.79, 53.62, 4.29, 1.57, 2.36),
    ("26 07:00", 7.86, 4.93, 57.75, 4.69, 1.68, 2.59),
    ("26 08:00", 8.31, 4.05, 57.60, 4.71, 1.79, 2.54),
    ("26 09:00", 10.66, 6.24, 60.91, 4.93, 2.16, 2.59),
    ("26 10:00", 10.82, 4.60, 62.89, 4.77, 1.99, 2.42),
)


def _replay(offset_s: float = 0.0) -> list[tuple[str, float, float, str, bool]]:
    hold: HubTruthHold | None = None
    out: list[tuple[str, float, float, str, bool]] = []
    for idx, (hour, sm, sk, ss, fm, fk, fs) in enumerate(_REPLAY_HOURS):
        res = compute_hub_truth_weights(
            hub_stock={"pig_iron": 0.0, "metal": sm * M, "kryptonite": sk * M, "spice": ss * M},
            inflow_per_hour={"pig_iron": 0.0, "metal": fm * M, "kryptonite": fk * M, "spice": fs * M},
            now_ts=BASE_TS + offset_s + 3600.0 * idx,
            prev_hold=hold,
        )
        hold = res.hold
        out.append((hour, res.weights.metal, res.weights.kryptonite, res.binding, res.flipped))
    return out


def test_hub_truth_leaf_imports_only_the_stdlib_starbase_value_leaf() -> None:
    src = Path(__file__).resolve().parents[3] / "backend" / "core" / "starbase_hub_truth.py"
    for node in ast.walk(ast.parse(src.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("backend"):
            assert node.module == "backend.core.starbase_value"
        elif isinstance(node, ast.Import):
            assert not any(a.name.startswith("backend") for a in node.names)


def test_live_replay_acceptance_ranks_the_idle_resource_last_and_flips_twice() -> None:
    rows = {hour: (w_m, w_k, bind, flipped) for hour, w_m, w_k, bind, flipped in _replay()}
    for hour in ("25 20:00", "25 21:00", "25 22:00", "25 23:00"):
        w_m, w_k, _, _ = rows[hour]
        assert w_m > w_k, f"{hour}: Kryptonite idle on the hub, Metal must rank above it ({w_m} vs {w_k})"
    for hour in ("26 05:00", "26 06:00", "26 07:00", "26 08:00", "26 09:00", "26 10:00"):
        w_m, w_k, _, _ = rows[hour]
        assert w_k > w_m, f"{hour}: Metal idle on the hub, Kryptonite must rank above it ({w_m} vs {w_k})"
    order = [w_m >= w_k for _, w_m, w_k, _, _ in _replay()]
    assert sum(1 for a, b in zip(order, order[1:], strict=False) if a != b) == 2
    assert rows["26 10:00"][2] == "kryptonite"
    assert rows["25 22:00"][2] == "metal"


@pytest.mark.parametrize("offset_s", [0.0, -YEAR_S, YEAR_S])
def test_hysteresis_holds_one_hour_beyond_band_and_is_clock_invariant(offset_s: float) -> None:
    assert _replay(offset_s) == _replay(0.0)
    stock = {"metal": 9.6 * M, "kryptonite": 6.6 * M, "spice": 50.0 * M}
    held = HubTruthHold(binding="kryptonite", last_flip_ts=BASE_TS + offset_s)
    # A 0.5M Kryptonite convoy lands: Metal units 3.2 vs Kryptonite 3.55 -> no challenger beyond the 1.15 band.
    small = compute_hub_truth_weights(
        hub_stock={**stock, "kryptonite": 7.1 * M},
        inflow_per_hour={},
        now_ts=BASE_TS + offset_s + 600.0,
        prev_hold=held,
    )
    assert small.binding == "kryptonite" and not small.flipped and small.hold.challenger == ""
    # Metal falls far below the band: pending for 59 min, flips at 60 min.
    low = {**stock, "metal": 3.0 * M}
    first = compute_hub_truth_weights(hub_stock=low, inflow_per_hour={}, now_ts=BASE_TS + offset_s, prev_hold=held)
    assert first.binding == "kryptonite" and first.hold.challenger == "metal" and not first.flipped
    assert first.weights.metal == pytest.approx(1.0) and first.weights.kryptonite == pytest.approx(1.5)
    early = compute_hub_truth_weights(
        hub_stock=low, inflow_per_hour={}, now_ts=BASE_TS + offset_s + 3540.0, prev_hold=first.hold
    )
    assert early.binding == "kryptonite" and not early.flipped
    late = compute_hub_truth_weights(
        hub_stock=low, inflow_per_hour={}, now_ts=BASE_TS + offset_s + 3600.0, prev_hold=early.hold
    )
    assert late.binding == "metal" and late.flipped and late.weights.metal == pytest.approx(1.0)
    assert hub_truth_hold_from_mapping(late.hold.as_mapping()) == late.hold
    assert hub_truth_hold_from_mapping({"binding": "unobtainium"}) is None


def test_pig_rule_scales_with_metal_weight_so_k_binding_never_stops_furnaces() -> None:
    # AI-Planner reserve-guard ratio (0.49 < 0.5) scales with w_metal -> K-binding never triggers 2*w0 >= w1.
    k_bind = compute_hub_truth_weights(
        hub_stock={"metal": 10.8 * M, "kryptonite": 4.6 * M, "spice": 62.9 * M},
        inflow_per_hour={"metal": 4.77 * M, "kryptonite": 1.99 * M, "spice": 2.42 * M},
        now_ts=BASE_TS,
        pig_build_value=0.49,
        pig_headroom=0.0,
    )
    assert k_bind.binding == "kryptonite" and k_bind.weights.metal < 0.4
    assert k_bind.weights.pig_iron == pytest.approx(k_bind.weights.metal * 0.49, abs=1e-5)
    assert 2.0 * k_bind.weights.pig_iron < k_bind.weights.metal
    assert not pig_smelting_unprofitable(k_bind.weights.as_tuple())

    # Even under extreme Metal surplus (tiny w_metal where 6-decimal rounding would tie 2*w0 == w1), stay < 0.5*w_metal.
    extreme_k = compute_hub_truth_weights(
        hub_stock={"metal": 500.0 * M, "kryptonite": 2.0 * M, "spice": 62.9 * M},
        inflow_per_hour={"metal": 10.0 * M, "kryptonite": 0.5 * M, "spice": 2.0 * M},
        now_ts=BASE_TS,
        pig_build_value=0.489992,
        pig_headroom=0.0,
    )
    assert extreme_k.binding == "kryptonite" and extreme_k.weights.metal > 0.0
    assert 2.0 * extreme_k.weights.pig_iron < extreme_k.weights.metal
    assert not pig_smelting_unprofitable(extreme_k.weights.as_tuple())

    # Genuinely Pig-scarce AI ratio (>= 0.5) still flags smelting unprofitable under K-binding.
    k_scarce = compute_hub_truth_weights(
        hub_stock={"metal": 10.8 * M, "kryptonite": 4.6 * M, "spice": 62.9 * M},
        inflow_per_hour={"metal": 4.77 * M, "kryptonite": 1.99 * M, "spice": 2.42 * M},
        now_ts=BASE_TS,
        pig_build_value=0.73,
        pig_headroom=0.0,
    )
    assert pig_smelting_unprofitable(k_scarce.weights.as_tuple())

    m_bind = compute_hub_truth_weights(
        hub_stock={"metal": 1.2 * M, "kryptonite": 16.0 * M, "spice": 35.0 * M},
        inflow_per_hour={"metal": 2.37 * M, "kryptonite": 2.52 * M, "spice": 1.85 * M},
        now_ts=BASE_TS,
        pig_build_value=0.49,
        pig_headroom=0.0,
    )
    assert m_bind.binding == "metal" and m_bind.weights.metal == pytest.approx(1.0)
    assert not pig_smelting_unprofitable(m_bind.weights.as_tuple())
    no_build = compute_hub_truth_weights(
        hub_stock={"metal": 1.2 * M, "kryptonite": 16.0 * M, "spice": 35.0 * M},
        inflow_per_hour={},
        now_ts=BASE_TS,
        pig_headroom=0.6,
    )
    assert no_build.weights.pig_iron == pytest.approx(0.3)


def test_reserved_hub_stock_is_not_supply_and_price_vector_scale_round_trips() -> None:
    # 11:42 UTC: hub next step Fusion plant 30 reserves 12.40M Pig + 5.42M Kryptonite of the 7.08M on hand.
    stock = {"pig_iron": 0.06 * M, "metal": 11.35 * M, "kryptonite": 7.08 * M, "spice": 65.1 * M}
    reserve = {"pig_iron": 12.40 * M, "metal": 0.0, "kryptonite": 5.42 * M, "spice": 0.0}
    flows = {"metal": 4.98 * M, "kryptonite": 2.31 * M, "spice": 2.49 * M}
    gross = compute_hub_truth_weights(hub_stock=stock, inflow_per_hour=flows, now_ts=BASE_TS)
    net = compute_hub_truth_weights(hub_stock=stock, inflow_per_hour=flows, now_ts=BASE_TS, hub_reserved=reserve)
    assert net.stock_units["kryptonite"] == pytest.approx(0.83)
    assert net.stock_units["kryptonite"] < gross.stock_units["kryptonite"]
    assert net.supply_units["kryptonite"] < gross.supply_units["kryptonite"]
    assert net.binding == "kryptonite" and net.weights.metal < gross.weights.metal
    assert net.as_mapping()["reserved"] == {
        "pig_iron": 12_400_000.0,
        "metal": 0.0,
        "kryptonite": 5_420_000.0,
        "spice": 0.0,
    }
    vec = net.price_vector()
    assert vec[2] == pytest.approx(1.0) and vec[1] < 0.35
    assert scale_to_metal_equivalent(vec) == pytest.approx(1.5)


def _planet(pid: int, coords: str, *, resources: Resources) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name="Hub" if pid == 12476 else "Col",
        coords=coords,
        planet_type="normal",
        temperature=25,
        fields_used=160,
        fields_max=300,
        energy=EnergyBalance(produced=20_000, used=15_000),
        buildings={"b1": 28, "b2": 26, "b3": 24, "b4": 22, "b5": 27, "b7": 10, "b8": 12, "b9": 13, "b10": 10},
        resources=resources,
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 70_000_000),
    )


@pytest.mark.parametrize("offset_s", [0.0, -YEAR_S, YEAR_S])
def test_e2_adapter_and_hub_convoy_read_hub_truth_and_cold_start_stays_on_old_engine(offset_s: float) -> None:
    hub = _planet(12476, "02:380:12", resources=Resources(60_000, 11_350_000, 7_080_000, 65_100_000))
    col = _planet(12470, "02:380:06", resources=Resources(6_000_000, 500_000, 4_100_000, 1_400_000))
    k_bind = compute_hub_truth_weights(
        hub_stock=hub.resources,
        inflow_per_hour={"metal": 4.98 * M, "kryptonite": 2.31 * M, "spice": 2.49 * M},
        now_ts=BASE_TS + offset_s,
        pig_build_value=0.73,
    )
    payload = {**k_bind.as_mapping(), "hub_planet_id": 12476}
    cfg = StrategyConfig(max_planets=2, starbase_program_enabled=True, starbase_value_enabled=True)
    base = GameState(
        universe_id=31,
        user_id=103603,
        nickname="Cmdr",
        timestamp=BASE_TS + offset_s,
        speedup_factor=20.0,
        active_planet_id=12476,
        planets=(hub, col),
        researches={"r1": 14, "r2": 10, "r15": 2, "r8": 12},
    )
    cold = compute_state_starbase_value(base, cfg, now_ts=BASE_TS + offset_s)
    assert cold.active and cold.meta.get("source") != "hub_truth"
    live = replace(base, raid_stats={HUB_TRUTH_META_KEY: payload})
    res = compute_state_starbase_value(live, cfg, now_ts=BASE_TS + offset_s)
    assert res.active and res.meta["source"] == "hub_truth" and res.meta["binding_resource"] == "kryptonite"
    assert res.weights == k_bind.weights
    assert 2.0 * res.weights.pig_iron >= res.weights.metal
    _, conv_w = hub_convoy_starbase_policy(live, cfg, hub, now_ts=BASE_TS + offset_s)
    assert conv_w is not None and conv_w["kryptonite"] > conv_w["metal"] > conv_w["spice"]
    merchant = compute_state_starbase_value(live, replace(cfg, merchant_mode=True), now_ts=BASE_TS + offset_s)
    assert merchant.active is False


@pytest.mark.parametrize("offset_s", [0.0, -YEAR_S, YEAR_S])
def test_save_flight_neutrality_replay_keeps_inflow_stock_and_weights_identical(offset_s: float) -> None:
    """#796(1): standing saves (~20M Spice+K), recalled saves, and airborne P0 escapes are neutral to inflow & stock."""
    t0 = BASE_TS + offset_s
    hour_s = 3600.0
    inflow_hr = {"pig_iron": 0, "metal": 4_800_000, "kryptonite": 2_000_000, "spice": 2_400_000}
    sb_cost = {"pig_iron": 0, "metal": 3_000_000, "kryptonite": 2_000_000, "spice": 500_000}
    orders = [
        HubShipOrderEvent(ts=t0 + h * hour_s + 1200.0, spend=dict(sb_cost), starbase_count=1)
        for h in (1, 3, 5, 7, 9, 11)
    ]
    # Standing save (returns after 4h), recalled save (returns after 1.5h), and P0 escape still airborne at t0 + 12h.
    flights_with_fuel: tuple[tuple[HubCargoFlightEvent, int], ...] = (
        (
            HubCargoFlightEvent(
                launch_ts=t0 + 2.5 * hour_s,
                return_ts=t0 + 6.5 * hour_s,
                cargo={"pig_iron": 0, "metal": 0, "kryptonite": 4_000_000, "spice": 20_000_000},
            ),
            120_000,
        ),
        (
            HubCargoFlightEvent(
                launch_ts=t0 + 7.25 * hour_s,
                return_ts=t0 + 8.75 * hour_s,
                cargo={"pig_iron": 0, "metal": 2_500_000, "kryptonite": 1_500_000, "spice": 8_000_000},
            ),
            40_000,
        ),
        (
            HubCargoFlightEvent(
                launch_ts=t0 + 9.5 * hour_s,
                return_ts=t0 + 13.5 * hour_s,
                cargo={"pig_iron": 0, "metal": 10_000_000, "kryptonite": 3_000_000, "spice": 15_000_000},
            ),
            80_000,
        ),
    )
    flights = [fl for fl, _ in flights_with_fuel]
    base_start = {"pig_iron": 200_000, "metal": 6_000_000, "kryptonite": 5_000_000, "spice": 45_000_000}

    def _stock_at(ts: float, *, with_saves: bool) -> dict[str, int]:
        elapsed_h = (ts - t0) / hour_s
        st = {rk: int(round(base_start[rk] + inflow_hr[rk] * elapsed_h)) for rk in base_start}
        for o in orders:
            if o.ts <= ts:
                for rk in st:
                    st[rk] -= o.spend[rk]
        if with_saves:
            for fl, fuel in flights_with_fuel:
                if fl.launch_ts <= ts:
                    st["spice"] -= fuel
                if fl.launch_ts <= ts < fl.return_ts:
                    for rk in st:
                        st[rk] -= fl.cargo[rk]
        return st

    sample_ts = [t0 + step * 900.0 for step in range(49)]  # every 15 min for 12h
    pts_no_save = [HubStockPoint(ts=ts, stocks=_stock_at(ts, with_saves=False)) for ts in sample_ts]
    pts_with_save = [HubStockPoint(ts=ts, stocks=_stock_at(ts, with_saves=True)) for ts in sample_ts]

    hrs_plain = build_hub_ship_inflow_hours(pts_no_save, orders, (), since_ts=t0, until_ts=t0 + 12.0 * hour_s)
    hrs_saves = build_hub_ship_inflow_hours(pts_with_save, orders, flights, since_ts=t0, until_ts=t0 + 12.0 * hour_s)
    assert len(hrs_plain) == 12 and len(hrs_saves) == 12
    for hp, hs in zip(hrs_plain, hrs_saves, strict=True):
        assert hp.complete and hs.complete
        for rk in ("pig_iron", "metal", "kryptonite"):
            assert hs.realized_net_for_ships_per_hour[rk] == pytest.approx(
                hp.realized_net_for_ships_per_hour[rk], abs=1.0
            )
    inflow_plain, n_plain = trailing_inflow_per_hour(hrs_plain)
    inflow_saves, n_saves = trailing_inflow_per_hour(hrs_saves)
    assert n_plain == 12 and n_saves == 12
    for rk in ("pig_iron", "metal", "kryptonite"):
        assert inflow_saves[rk] == pytest.approx(inflow_plain[rk], abs=1.0)
    total_fuel = sum(fuel for _, fuel in flights_with_fuel)
    assert inflow_plain["spice"] - inflow_saves["spice"] == pytest.approx(total_fuel / 12.0, abs=1.0)
    # At t0 + 12h the P0 escape is still airborne: effective stock = on-planet + in_flight_cargo_end.
    assert hrs_saves[-1].in_flight_cargo_end == {
        "pig_iron": 0,
        "metal": 10_000_000,
        "kryptonite": 3_000_000,
        "spice": 15_000_000,
    }
    w_plain = compute_hub_truth_weights(
        hub_stock=pts_no_save[-1].stocks,
        inflow_per_hour=inflow_plain,
        now_ts=t0 + 12.0 * hour_s,
        pig_build_value=0.49,
    )
    w_saves = compute_hub_truth_weights(
        hub_stock=pts_with_save[-1].stocks,
        inflow_per_hour=inflow_saves,
        hub_in_flight=hrs_saves[-1].in_flight_cargo_end,
        now_ts=t0 + 12.0 * hour_s,
        pig_build_value=0.49,
    )
    assert w_saves.binding == w_plain.binding == "kryptonite"
    assert w_saves.stock_units["metal"] == pytest.approx(w_plain.stock_units["metal"])
    assert w_saves.stock_units["kryptonite"] == pytest.approx(w_plain.stock_units["kryptonite"])
    assert w_saves.weights.metal == pytest.approx(w_plain.weights.metal)
    assert w_saves.weights.kryptonite == pytest.approx(w_plain.weights.kryptonite)
    assert w_saves.weights.pig_iron == pytest.approx(w_plain.weights.pig_iron)


def test_all_three_operational_consumers_follow_hub_truth_weights() -> None:
    """Convoy loading order, escape packing, and Blast furnaces all follow hub-truth when K vs Metal binds."""
    hub_k = _planet(12476, "02:380:12", resources=Resources(60_000, 11_350_000, 4_600_000, 62_900_000))
    col_idle = replace(
        _planet(12470, "02:380:06", resources=Resources(8_000_000, 500_000, 4_100_000, 1_400_000)),
        economy_rates={"resource1": 100, "resource2": 0, "resource3": 100, "resource4": 100},
    )
    k_res = compute_hub_truth_weights(
        hub_stock=hub_k.resources,
        inflow_per_hour={"metal": 4.77 * M, "kryptonite": 1.99 * M, "spice": 2.42 * M},
        now_ts=BASE_TS,
        pig_build_value=0.49,
        pig_headroom=0.0,
    )
    m_res = compute_hub_truth_weights(
        hub_stock={"metal": 1.2 * M, "kryptonite": 16.0 * M, "spice": 35.0 * M},
        inflow_per_hour={"metal": 2.37 * M, "kryptonite": 2.52 * M, "spice": 1.85 * M},
        now_ts=BASE_TS,
        pig_build_value=0.49,
        pig_headroom=0.0,
    )
    cfg = StrategyConfig(
        max_planets=2,
        starbase_program_enabled=True,
        starbase_value_enabled=True,
        auto_throttle_blast_furnace=True,
        allow_multi_planet=True,
    )
    base_state = GameState(
        universe_id=31,
        user_id=103603,
        nickname="Cmdr",
        timestamp=BASE_TS,
        speedup_factor=20.0,
        active_planet_id=12476,
        planets=(hub_k, col_idle),
        researches={"r1": 14, "r2": 10, "r15": 2, "r8": 12},
    )
    state_k = replace(
        base_state,
        raid_stats={
            HUB_TRUTH_META_KEY: {**k_res.as_mapping(), "hub_planet_id": 12476},
            STARBASE_VALUE_WEIGHTS_META_KEY: k_res.weights.as_mapping(),
        },
    )
    state_m = replace(
        base_state,
        raid_stats={
            HUB_TRUTH_META_KEY: {**m_res.as_mapping(), "hub_planet_id": 12476},
            STARBASE_VALUE_WEIGHTS_META_KEY: m_res.weights.as_mapping(),
        },
    )
    # 1. Convoy packing weights: K-first when K binds, M-first when M binds.
    _, conv_k = hub_convoy_starbase_policy(state_k, cfg, hub_k, now_ts=BASE_TS)
    _, conv_m = hub_convoy_starbase_policy(state_m, cfg, hub_k, now_ts=BASE_TS)
    assert conv_k is not None and conv_k["kryptonite"] > conv_k["metal"]
    assert conv_m is not None and conv_m["metal"] > conv_m["kryptonite"]
    # 2. Escape cargo packing reads raid_stats.starbase_value_weights: K packed first when K binds.
    packed_k = pack_escape_cargo(
        Resources(2_000_000, 5_000_000, 5_000_000, 5_000_000),
        capacity=5_000_500,
        fuel_reserve_spice=500,
        resource_weights=extract_escape_resource_weights(state_k),
    )
    packed_m = pack_escape_cargo(
        Resources(2_000_000, 5_000_000, 5_000_000, 5_000_000),
        capacity=5_000_500,
        fuel_reserve_spice=500,
        resource_weights=extract_escape_resource_weights(state_m),
    )
    assert packed_k.kryptonite == 5_000_000 and packed_k.metal == 0
    assert packed_m.metal == 5_000_000 and packed_m.kryptonite == 0
    # 3. Blast furnace: under K-binding with scaled pig_build_value=0.49 (< 0.5), colony keeps smelting (no false
    #    2*w0 >= w1 shutdown); only a genuinely Pig-scarce AI ratio (>= 0.5) holds the furnace off.
    k_scarce = compute_hub_truth_weights(
        hub_stock=hub_k.resources,
        inflow_per_hour={"metal": 4.77 * M, "kryptonite": 1.99 * M, "spice": 2.42 * M},
        now_ts=BASE_TS,
        pig_build_value=0.73,
        pig_headroom=0.0,
    )
    state_k_scarce = replace(
        base_state,
        raid_stats={
            HUB_TRUTH_META_KEY: {**k_scarce.as_mapping(), "hub_planet_id": 12476},
            STARBASE_VALUE_WEIGHTS_META_KEY: k_scarce.weights.as_mapping(),
        },
    )
    furn_k = plan_ai_blast_furnace_throttles(
        state_k, (), (), cfg, now_ts=BASE_TS, enable_surplus_smelting=True, idle_complete_pids=(12470,)
    )
    furn_k_scarce = plan_ai_blast_furnace_throttles(
        state_k_scarce, (), (), cfg, now_ts=BASE_TS, enable_surplus_smelting=True, idle_complete_pids=(12470,)
    )
    furn_m = plan_ai_blast_furnace_throttles(
        state_m, (), (), cfg, now_ts=BASE_TS, enable_surplus_smelting=True, idle_complete_pids=(12470,)
    )
    assert any(a.planet_id == 12470 and a.target_level == 100 for a in furn_k)
    # Under furnace-duty, an empire-wide 2*w0 >= w1 ratio never keeps an idle colony's furnace off.
    assert any(a.planet_id == 12470 and a.target_level == 100 for a in furn_k_scarce)
    assert any(a.planet_id == 12470 and a.target_level == 100 for a in furn_m)


@pytest.mark.parametrize("offset_s", [0.0, -YEAR_S, YEAR_S])
def test_skip_spice_counts_standing_save_holds_via_active_queues_and_hub_truth(offset_s: float) -> None:
    """`hub_convoy_starbase_policy` skips Spice when hub pad + standing-save holds >= 95% of hub Spice storage."""
    hub_pad_low = replace(
        _planet(12476, "02:380:12", resources=Resources(60_000, 1_310_000, 6_110_000, 5_640_000)),
        storage=Resources(51_200_000, 51_200_000, 102_400_000, 25_600_000),
    )
    col = _planet(12470, "02:380:06", resources=Resources(4_000_000, 500_000, 2_000_000, 1_500_000))
    cfg = StrategyConfig(max_planets=2, starbase_program_enabled=True, starbase_value_enabled=True)
    ts = BASE_TS + offset_s
    base = GameState(
        universe_id=31,
        user_id=103603,
        nickname="Cmdr",
        timestamp=ts,
        speedup_factor=20.0,
        active_planet_id=12476,
        planets=(hub_pad_low, col),
        researches={"r1": 14, "r2": 10, "r15": 2, "r8": 12},
    )
    # Pad alone (5.64M / 25.6M = 22%) does not skip Spice.
    skip_plain, _ = hub_convoy_starbase_policy(base, cfg, hub_pad_low, now_ts=ts)
    assert skip_plain is False

    # Active standing-save queue carrying 97.2M Spice from hub -> effective 102.8M >= 95% of 25.6M -> skips Spice.
    st_queue = replace(
        base,
        active_queues=(
            QueueJob(
                category="fleet",
                name="Escape flight ↩ [02:380:08] #TA Planet",
                detail="Returning · 74 Imperial starbase",
                origin_coords="02:380:12",
                cargo=Resources(0, 0, 0, 65_939_030),
            ),
            QueueJob(
                category="fleet",
                name="Escape flight → [02:380:08] #TA Planet",
                detail="Outbound · 12 Imperial starbase",
                origin_coords="02:380:12",
                cargo=Resources(0, 0, 0, 31_248_956),
            ),
        ),
    )
    skip_q, _ = hub_convoy_starbase_policy(st_queue, cfg, hub_pad_low, now_ts=ts)
    assert skip_q is True

    # Fallback to hub_truth.in_flight.spice when active_queues has no hub escape rows.
    ht = compute_hub_truth_weights(
        hub_stock=hub_pad_low.resources,
        inflow_per_hour={"metal": 1.8 * M, "kryptonite": 1.5 * M, "spice": 2.0 * M},
        hub_in_flight={"spice": 97_187_986.0},
        now_ts=ts,
        pig_build_value=0.49,
    )
    st_ht = replace(base, raid_stats={HUB_TRUTH_META_KEY: {**ht.as_mapping(), "hub_planet_id": 12476}})
    skip_ht, _ = hub_convoy_starbase_policy(st_ht, cfg, hub_pad_low, now_ts=ts)
    assert skip_ht is True

    # Non-hub colony escapes and returning Attack raid loot are NOT hub standing-save Spice.
    st_other = replace(
        base,
        active_queues=(
            QueueJob(
                category="fleet",
                name="Escape flight → [02:380:12] Hub",
                detail="Outbound · 50 Recycler",
                origin_coords="02:380:06",
                cargo=Resources(0, 0, 0, 50_000_000),
            ),
            QueueJob(
                category="fleet",
                name="Attack ↩ [02:303:03] Spacia",
                detail="Returning · 45 Transmitter",
                origin_coords="02:380:12",
                cargo=Resources(0, 0, 0, 50_000_000),
            ),
        ),
    )
    skip_other, _ = hub_convoy_starbase_policy(st_other, cfg, hub_pad_low, now_ts=ts)
    assert skip_other is False
