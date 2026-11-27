"""Real PostgreSQL 16 end-to-end bridge tests for `value-truth` (fast hub-truth Starbase weights)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.hostile_alerts import STARBASE_VALUE_WEIGHTS_META_KEY
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.starbase_hub_truth import HUB_TRUTH_META_KEY
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._hub_truth import (
    HUB_TRUTH_HOLD_META_KEY,
    HUB_TRUTH_SERIES_REFRESH_SECONDS,
    note_hub_truth_plan,
    refresh_hub_truth_for_ctx,
)

BASE_TS = 1_795_600_800.0  # 2026-11-25 00:00 UTC
YEAR_S = 365.0 * 86_400.0
HOUR_S = 3600.0


def _cfg(*, starbase_value_enabled: bool = True, merchant_mode: bool = False) -> StrategyConfig:
    return StrategyConfig(
        max_planets=2,
        starbase_program_enabled=True,
        starbase_value_enabled=starbase_value_enabled,
        merchant_mode=merchant_mode,
        planner_valuation="starbase",
        auto_throttle_blast_furnace=True,
        allow_multi_planet=True,
    )


def _make_bridge(tmp_path: Path, cfg: StrategyConfig | None = None) -> GameApiBridge:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(cfg or _cfg(), cfg_path)
    return GameApiBridge(
        debug_port=0,
        config_path=cfg_path,
        env_file=tmp_path / ".env",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "hub_truth.db",
    )


def _make_state(
    ts: float,
    *,
    hub_res: Resources,
    unlocked: bool = True,
) -> GameState:
    hub = PlanetState(
        planet_id=12476,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=25,
        fields_used=160,
        fields_max=300,
        energy=EnergyBalance(produced=25_000, used=15_000),
        buildings={"b1": 28, "b2": 26, "b3": 24, "b4": 22, "b5": 27, "b7": 10, "b8": 12, "b9": 13, "b10": 10},
        resources=hub_res,
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 80_000_000),
    )
    col = PlanetState(
        planet_id=12470,
        name="Colony",
        coords="02:380:06",
        planet_type="normal",
        temperature=25,
        fields_used=120,
        fields_max=300,
        energy=EnergyBalance(produced=20_000, used=15_000),
        buildings={"b1": 24, "b2": 22, "b3": 20, "b4": 18, "b5": 22, "b7": 6, "b8": 5, "b9": 8, "b10": 8},
        resources=Resources(4_000_000, 500_000, 3_000_000, 1_500_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
    )
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="Cmdr",
        timestamp=ts,
        speedup_factor=20.0,
        active_planet_id=12476,
        planets=(hub, col),
        researches={"r1": 14, "r2": 10, "r15": 2 if unlocked else 0, "r8": 12},
    )


def _seed_hub_history(
    bridge: GameApiBridge, t0: float, *, hours: int = 12, with_airborne_save: bool = True
) -> GameState:
    """Seed hourly hub snapshots, Starbase orders, an active AI plan, and an optional airborne save flight."""
    db = bridge.ctx.db
    assert db is not None
    # Active AI plan supplies pig_build_value (~0.489 M-eq), keeping AI payback untouched.
    db.record_ai_planner_run(
        {
            "summary": {
                "valuation": "starbase",
                "prices": {"pig_iron": 0.489, "metal": 1.0, "kryptonite": 0.251, "spice": 0.214},
            },
            "actions": [],
        },
        set_active=True,
        ts=t0,
    )
    # 12h of steady K-short hub inflow: Metal +4.8M/h, Kryptonite +2.0M/h, Spice +2.4M/h; 1 s16 ordered every 2h.
    save_launch = t0 + (hours - 1.5) * HOUR_S
    save_cargo = {"pig_iron": 0, "metal": 1_000_000, "kryptonite": 2_000_000, "spice": 18_000_000}
    sb_cost = {"pig_iron": 0, "metal": 3_000_000, "kryptonite": 2_000_000, "spice": 500_000}
    order_hours = [h for h in range(1, hours, 2)]
    for h in order_hours:
        db.record_action(
            source="commander",
            command="build_ship",
            action=PlannedAction(
                priority="P2",
                kind="BUILD_SHIP",
                planet_id=12476,
                planet_coords="02:380:12",
                target_id=16,
                target_name="Imperial starbase",
                target_level=1,
                reason="[Starbase Sink] Ordered 1x Imperial starbase",
            ),
            executed=True,
            dry_run=False,
            message="Ordered 1x Imperial starbase",
            details={"quantity": 1, "cost": dict(sb_cost)},
            ts=t0 + h * HOUR_S + 600.0,
        )
    if with_airborne_save and hours >= 2:
        db.record_action(
            source="commander",
            command="escape_flight",
            action=PlannedAction(
                priority="P0",
                kind="ESCAPE_FLIGHT",
                planet_id=12476,
                planet_coords="02:380:12",
                target_name="Standing save [02:380:14]",
                reason="Standing save ~4h RT",
            ),
            executed=True,
            dry_run=False,
            message="Launched standing save",
            details={
                "flight_seconds_round_trip": 14_400.0,
                "target_coords": "02:380:14",
                "escape_cargo": {"cargo": dict(save_cargo), "fuel": 80_000},
            },
            ts=save_launch,
        )

    last_state: GameState | None = None
    for idx in range(hours * 2 + 1):
        ts = t0 + idx * (HOUR_S / 2.0)
        elapsed_h = (ts - t0) / HOUR_S
        orders_done = sum(1 for h in order_hours if t0 + h * HOUR_S + 600.0 <= ts)
        m = int(round(6_000_000 + 4_800_000 * elapsed_h - orders_done * 3_000_000))
        k = int(round(4_000_000 + 2_000_000 * elapsed_h - orders_done * 2_000_000))
        s = int(round(40_000_000 + 2_400_000 * elapsed_h - orders_done * 500_000))
        if with_airborne_save and hours >= 2 and ts >= save_launch:
            m -= save_cargo["metal"]
            k -= save_cargo["kryptonite"]
            s -= save_cargo["spice"] + 80_000
        st = _make_state(ts, hub_res=Resources(100_000, max(0, m), max(0, k), max(0, s)))
        db.record_state_snapshot(st, planet_min_interval_seconds=0.0, rank_min_interval_seconds=0.0)
        last_state = st
    assert last_state is not None
    db.record_full_state_snapshot(last_state, min_interval_seconds=0.0)
    return last_state


@pytest.mark.parametrize("offset_s", [0.0, -YEAR_S, YEAR_S])
def test_bridge_pg_end_to_end_cache_reserve_restart_cold_start_and_dashboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offset_s: float
) -> None:
    """Real PG 16 test: cold start, 5-min cache, in-flight stock, reserve exclusion, restart hold, dashboard payload."""
    t0 = BASE_TS + offset_s
    bridge = _make_bridge(tmp_path)
    try:
        # 1. Cold start (< 6 complete hours): hub_truth omitted, fallback stays intact.
        cold_state = _make_state(t0, hub_res=Resources(100_000, 10_000_000, 4_000_000, 50_000_000))
        cold_enriched = bridge.ledgers.attach_raid_stats(cold_state)
        assert HUB_TRUTH_META_KEY not in cold_enriched.raid_stats

        # Seed 12h of PG snapshots + Starbase orders + airborne standing save.
        live_state = _seed_hub_history(bridge, t0, hours=12, with_airborne_save=True)
        # Pre-unlock state stays neutral even with 12h of history.
        pre_unlock = replace(live_state, researches={"r1": 14, "r2": 10, "r15": 0, "r8": 12})
        assert HUB_TRUTH_META_KEY not in bridge.ledgers.attach_raid_stats(pre_unlock).raid_stats

        # 2. 5-minute series cache: two calls within 300s hit PG once; advancing >= 300s queries PG again.
        db = bridge.ctx.db
        assert db is not None
        orig_query = db.get_hub_ship_inflow
        query_calls = 0

        def _counting_query(*, hub_planet_id: int, since_ts: float, until_ts: float) -> object:
            nonlocal query_calls
            query_calls += 1
            return orig_query(hub_planet_id=hub_planet_id, since_ts=since_ts, until_ts=until_ts)

        monkeypatch.setattr(db, "get_hub_ship_inflow", _counting_query)
        mono_base = 10_000.0
        first = refresh_hub_truth_for_ctx(bridge.ctx, live_state, now_mono=mono_base)
        second = refresh_hub_truth_for_ctx(bridge.ctx, live_state, now_mono=mono_base + 120.0)
        third = refresh_hub_truth_for_ctx(
            bridge.ctx, live_state, now_mono=mono_base + HUB_TRUTH_SERIES_REFRESH_SECONDS + 1.0
        )
        assert first is not None and second is not None and third is not None
        assert query_calls == 2
        assert first["binding"] == "kryptonite"
        assert first["complete_hours"] == 12
        assert first["in_flight"] == {
            "pig_iron": 0.0,
            "metal": 1_000_000.0,
            "kryptonite": 2_000_000.0,
            "spice": 18_000_000.0,
        }
        assert isinstance(first["series"], list) and len(first["series"]) == 12

        # 3. Dashboard payload exposes hub_truth next to starbase_value_weights (matching weights).
        bridge.ctx.last_state = live_state
        dash = bridge.get_dashboard(refresh=False)
        dash_state = cast(Mapping[str, object], dash["state"])
        dash_rs = cast(Mapping[str, object], dash_state["raid_stats"])
        assert HUB_TRUTH_META_KEY in dash_rs and STARBASE_VALUE_WEIGHTS_META_KEY in dash_rs
        ht_dash = cast(Mapping[str, object], dash_rs[HUB_TRUTH_META_KEY])
        assert ht_dash["binding"] == "kryptonite"
        assert dash_rs[STARBASE_VALUE_WEIGHTS_META_KEY] == ht_dash["weights"]

        # 4. note_hub_truth_plan reserve exclusion: hub Fusion plant 30 reserves 5.42M K.
        before_k_units = float(cast(Mapping[str, float], ht_dash["stock_units"])["kryptonite"])
        note_hub_truth_plan(
            bridge.ctx,
            live_state,
            [
                PlannedAction(
                    priority="P1",
                    kind="WAIT_RESOURCES",
                    planet_id=12476,
                    planet_coords="02:380:12",
                    target_id=5,
                    target_name="Fusion plant",
                    target_level=30,
                    cost=Resources(12_400_000, 0, 5_420_000, 0),
                    reason="Wait for Fusion plant L30",
                )
            ],
        )
        after_res = refresh_hub_truth_for_ctx(bridge.ctx, live_state, now_mono=mono_base + 10.0)
        assert after_res is not None and after_res["reserve_known"] is True
        assert cast(Mapping[str, float], after_res["reserved"])["kryptonite"] == pytest.approx(5_420_000.0)
        after_k_units = float(cast(Mapping[str, float], after_res["stock_units"])["kryptonite"])
        assert after_k_units < before_k_units

        # 5. Restart-safe hysteresis hold persisted in PG meta["hub_truth_hold"].
        # Flip hub stock so Metal is sharply shorter than Kryptonite (beyond 1.15 band).
        t_chal = live_state.timestamp + 60.0
        metal_short = replace(
            live_state,
            timestamp=t_chal,
            planets=(
                replace(live_state.planets[0], resources=Resources(100_000, 200_000, 35_000_000, 50_000_000)),
                live_state.planets[1],
            ),
        )
        # Clear reserve so Kryptonite has huge supply while Metal is scarce.
        note_hub_truth_plan(bridge.ctx, metal_short, ())
        pending = refresh_hub_truth_for_ctx(bridge.ctx, metal_short, now_mono=mono_base + 20.0)
        assert pending is not None and pending["binding"] == "kryptonite" and pending["flipped"] is False
        hold_row = db.load_meta_json(HUB_TRUTH_HOLD_META_KEY)
        assert (
            isinstance(hold_row, Mapping) and hold_row["binding"] == "kryptonite" and hold_row["challenger"] == "metal"
        )
    finally:
        bridge.close()

    # Re-open a brand-new bridge against the same PostgreSQL DB: persisted hold survives restart.
    bridge2 = _make_bridge(tmp_path)
    try:
        # 59 min after challenger started: still holds Kryptonite.
        still_held_state = replace(metal_short, timestamp=t_chal + 3540.0)
        still_held = refresh_hub_truth_for_ctx(bridge2.ctx, still_held_state, now_mono=20_000.0)
        assert still_held is not None and still_held["binding"] == "kryptonite" and still_held["flipped"] is False
        # 60 min after challenger started: flips to Metal and persists the new binding.
        flipped_state = replace(metal_short, timestamp=t_chal + 3600.0)
        flipped = refresh_hub_truth_for_ctx(bridge2.ctx, flipped_state, now_mono=20_010.0)
        assert flipped is not None and flipped["binding"] == "metal" and flipped["flipped"] is True
        assert bridge2.ctx.db is not None
        persisted = bridge2.ctx.db.load_meta_json(HUB_TRUTH_HOLD_META_KEY)
        assert isinstance(persisted, Mapping) and persisted["binding"] == "metal"
    finally:
        bridge2.close()
