"""Real PostgreSQL 16 end-to-end bridge tests for `value-truth` (fast hub-truth Starbase weights)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
import time
from typing import cast

import pytest

from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.hostile_alerts import STARBASE_VALUE_WEIGHTS_META_KEY
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources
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
    active_queues: tuple[QueueJob, ...] = (),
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
        active_queues=active_queues,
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
        save_reason = (
            "Standing starbase save: 72x Imperial starbase -> [02:380:08] at 100% "
            "(~3h 24m RT, hub surplus above reserve) [Standing save] [Ships: 72x s16] "
            "[Speed: 100%] [RT: 12247s] [Reserve: M=30094000 K=20060000 S=5506800]"
        )
        db.record_action(
            source="commander",
            command="escape_flight",
            action=PlannedAction(
                priority="P1",
                kind="ESCAPE_FLIGHT",
                planet_id=12476,
                planet_coords="02:380:12",
                target_name="Save -> 02:380:08",
                reason=save_reason,
            ),
            executed=True,
            dry_run=False,
            message="Launched standing save",
            details={
                "plan": {"reason": save_reason},
                "inspection": {
                    "ships": {"s16": 72},
                    "speed_pct": 100,
                    "origin_coords": "02:380:12",
                    "dest_coords": "02:380:08",
                    "escape_cargo": {
                        "fuel": 80_000,
                        "mode": "surplus",
                        "cargo": dict(save_cargo),
                        "reserve": {"pig_iron": 0, "metal": 30_094_000, "kryptonite": 20_060_000, "spice": 5_506_800},
                        "capacity": 252_000_000,
                        "stock_before": {
                            "pig_iron": 100_000,
                            "metal": 30_000_000,
                            "kryptonite": 12_000_000,
                            "spice": 65_000_000,
                        },
                    },
                },
                "plan_run_id": 81,
            },
            ts=save_launch,
        )
        # An unrelated colony recall shortly after launch must never clip the hub's standing save.
        db.record_action(
            source="commander",
            command="recall_fleet",
            action=PlannedAction(
                priority="P0",
                kind="RECALL_FLEET",
                planet_id=12470,
                planet_coords="02:380:06",
                target_name="Recall Escape flight -> 02:380:12",
                reason="API recall_fleet command [Recall P0 escape] [Origin: 02:380:06] [Dest: 02:380:12]",
            ),
            executed=True,
            dry_run=False,
            message="Recalled colony escape",
            details={
                "plan": {"reason": "Recall colony escape"},
                "inspection": {"origin_coords": "02:380:06", "dest_coords": "02:380:12"},
                "plan_run_id": 81,
            },
            ts=save_launch + 900.0,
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
        mono_base = time.monotonic() + HUB_TRUTH_SERIES_REFRESH_SECONDS + 1_000.0
        first = refresh_hub_truth_for_ctx(bridge.ctx, live_state, now_mono=mono_base)
        second = refresh_hub_truth_for_ctx(bridge.ctx, live_state, now_mono=mono_base + 120.0)
        third = refresh_hub_truth_for_ctx(
            bridge.ctx, live_state, now_mono=mono_base + HUB_TRUTH_SERIES_REFRESH_SECONDS + 1.0
        )
        assert first is not None and second is not None and third is not None
        assert query_calls == 2
        assert first["binding"] == "kryptonite"
        w_first = cast(Mapping[str, float], first["weights"])
        assert w_first["pig_iron"] == pytest.approx(w_first["metal"] * 0.489, abs=1e-5)
        assert 2.0 * w_first["pig_iron"] < w_first["metal"]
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
        bridge.publish_snapshot()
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
        mono_base2 = mono_base + 10_000.0
        still_held_state = replace(metal_short, timestamp=t_chal + 3540.0)
        still_held = refresh_hub_truth_for_ctx(bridge2.ctx, still_held_state, now_mono=mono_base2)
        assert still_held is not None and still_held["binding"] == "kryptonite" and still_held["flipped"] is False
        # 60 min after challenger started: flips to Metal and persists the new binding.
        flipped_state = replace(metal_short, timestamp=t_chal + 3600.0)
        flipped = refresh_hub_truth_for_ctx(bridge2.ctx, flipped_state, now_mono=mono_base2 + 10.0)
        assert flipped is not None and flipped["binding"] == "metal" and flipped["flipped"] is True
        assert bridge2.ctx.db is not None
        persisted = bridge2.ctx.db.load_meta_json(HUB_TRUTH_HOLD_META_KEY)
        assert isinstance(persisted, Mapping) and persisted["binding"] == "metal"
    finally:
        bridge2.close()


@pytest.mark.parametrize("offset_s", [0.0, -YEAR_S, YEAR_S])
def test_live_nested_escape_rows_and_active_queue_guard_keep_stock_and_binding_neutral(
    tmp_path: Path, offset_s: float
) -> None:
    """#880/#895: live `details_json.inspection.escape_cargo` rows and `active_queues` guard keep hub stock & binding neutral."""
    t0 = BASE_TS + offset_s
    bridge = _make_bridge(tmp_path)
    try:
        db = bridge.ctx.db
        assert db is not None
        db.record_ai_planner_run(
            {
                "summary": {
                    "valuation": "starbase",
                    "prices": {"pig_iron": 0.49, "metal": 1.0, "kryptonite": 0.25, "spice": 0.20},
                },
                "actions": [],
            },
            set_active=True,
            ts=t0,
        )
        sb_cost = {"pig_iron": 0, "metal": 3_000_000, "kryptonite": 2_000_000, "spice": 500_000}
        order_hours = [1, 3, 5, 7, 9, 11]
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

        # 1. Exact live 27 Nov 02:41:23 UTC standing-save row (`mode: surplus`, 60.47M Spice).
        save_launch = t0 + 9.5 * HOUR_S
        save_cargo = {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 60_469_812}
        save_reason = (
            "Standing starbase save: 72x Imperial starbase -> [02:380:08] at 100% "
            "(~3h 24m RT, hub surplus above reserve) [Standing save] [Ships: 72x s16] "
            "[Speed: 100%] [RT: 12247s] [Reserve: M=30094000 K=20060000 S=5506800]"
        )
        db.record_action(
            source="commander",
            command="escape_flight",
            action=PlannedAction(
                priority="P1",
                kind="ESCAPE_FLIGHT",
                planet_id=12476,
                planet_coords="02:380:12",
                target_name="Save -> 02:380:08",
                reason=save_reason,
            ),
            executed=True,
            dry_run=False,
            message="Launched standing save",
            details={
                "plan": {"reason": save_reason},
                "inspection": {
                    "ships": {"s16": 72},
                    "speed_pct": 100,
                    "origin_coords": "02:380:12",
                    "dest_coords": "02:380:08",
                    "escape_cargo": {
                        "fuel": 12_240,
                        "mode": "surplus",
                        "cargo": dict(save_cargo),
                        "reserve": {"metal": 30_094_000, "spice": 5_506_800, "pig_iron": 0, "kryptonite": 20_060_000},
                        "capacity": 252_000_000,
                        "stock_before": {
                            "metal": 45_000_000,
                            "spice": 65_988_852,
                            "pig_iron": 325_474,
                            "kryptonite": 26_000_000,
                        },
                    },
                },
                "plan_run_id": 81,
            },
            ts=save_launch,
        )

        # 2. Exact live 27 Nov 04:57:46 UTC P0 escape (`mode: full`, bracketless target, no [RT:] tag) + 05:05:40 recall.
        p0_launch = t0 + 11.75 * HOUR_S
        p0_recall = t0 + 11.90 * HOUR_S
        p0_return = 2.0 * p0_recall - p0_launch  # t0 + 12.05h (still flying home at t0 + 12.0h)
        p0_cargo = {"pig_iron": 3_792_603, "metal": 12_384_029, "kryptonite": 7_146_945, "spice": 7_943_761}
        db.record_action(
            source="commander",
            command="escape_flight",
            action=PlannedAction(
                priority="P0",
                kind="ESCAPE_FLIGHT",
                planet_id=12476,
                planet_coords="02:380:12",
                target_name="Save -> 02:379:05",
                reason="Packed PigIron=3,772,946, Metal=12,384,029, Krypt=7,138,357, Spice=7,943,512 into 401 ships",
            ),
            executed=True,
            dry_run=False,
            message="Launched P0 escape",
            details={
                "plan": {"reason": "P0 emergency escape"},
                "inspection": {
                    "ships": {"s3": 329, "s11": 33},
                    "origin_coords": "02:380:12",
                    "dest_coords": "02:379:05",
                    "escape_cargo": {
                        "fuel": 1_358,
                        "mode": "full",
                        "cargo": dict(p0_cargo),
                        "capacity": 83_126_580,
                        "stock_before": dict(p0_cargo),
                    },
                },
                "plan_run_id": 81,
            },
            ts=p0_launch,
        )
        db.record_action(
            source="commander",
            command="recall_fleet",
            action=PlannedAction(
                priority="P0",
                kind="RECALL_FLEET",
                planet_id=12476,
                planet_coords="02:380:12",
                target_name="Recall Escape flight -> 02:379:05",
                reason="API recall_fleet command [Recall P0 escape] [Origin: 02:380:12] [Dest: 02:379:05]",
            ),
            executed=True,
            dry_run=False,
            message="Recalled P0 escape",
            details={
                "plan": {"reason": "Recall P0 escape"},
                "inspection": {"origin_coords": "02:380:12", "dest_coords": "02:379:05"},
                "plan_run_id": 81,
            },
            ts=p0_recall,
        )

        # High K supply (>13u K) with pad Spice drawn down to ~5.5M by the two flights:
        # any missed airborne Spice immediately flips binding from kryptonite -> spice.
        eval_ts = t0 + 12.0 * HOUR_S
        snap_times = [t0 + idx * 1800.0 for idx in range(25)]
        snap_times.append(p0_return + 60.0)
        states_by_ts: dict[float, GameState] = {}
        for ts in snap_times:
            eh = (ts - t0) / HOUR_S
            orders_done = sum(1 for h in order_hours if t0 + h * HOUR_S + 600.0 <= ts)
            p = int(round(4_000_000 + 200_000 * eh))
            m = int(round(45_000_000 + 4_800_000 * eh - orders_done * 3_000_000))
            k = int(round(20_000_000 + 2_200_000 * eh - orders_done * 2_000_000))
            s = int(round(58_000_000 + 1_600_000 * eh - orders_done * 500_000))
            if ts >= save_launch:
                s -= save_cargo["spice"] + 12_240
            if p0_launch <= ts < p0_return:
                p -= p0_cargo["pig_iron"]
                m -= p0_cargo["metal"]
                k -= p0_cargo["kryptonite"]
                s -= p0_cargo["spice"] + 1_358
            elif ts >= p0_return:
                s -= 1_358
            st = _make_state(ts, hub_res=Resources(max(0, p), max(0, m), max(0, k), max(0, s)))
            db.record_state_snapshot(st, planet_min_interval_seconds=0.0, rank_min_interval_seconds=0.0)
            states_by_ts[ts] = st

        # (a) Pure PG ledger path (empty active_queues): both nested live flights counted, Spice never binds.
        eval_st = states_by_ts[eval_ts]
        mono_base = time.monotonic() + HUB_TRUTH_SERIES_REFRESH_SECONDS + 1_000.0
        res_pg = refresh_hub_truth_for_ctx(bridge.ctx, eval_st, now_mono=mono_base)
        assert res_pg is not None
        assert res_pg["binding"] == "kryptonite"
        assert res_pg["raw_binding"] == "kryptonite"
        assert res_pg["in_flight"] == {
            "pig_iron": float(p0_cargo["pig_iron"]),
            "metal": float(p0_cargo["metal"]),
            "kryptonite": float(p0_cargo["kryptonite"]),
            "spice": float(save_cargo["spice"] + p0_cargo["spice"]),
        }
        assert cast(Mapping[str, float], res_pg["inflow_per_hour"])["spice"] > 1_000_000.0
        assert cast(Mapping[str, float], res_pg["stock_units"])["spice"] > 130.0
        base_stock_u = dict(cast(Mapping[str, float], res_pg["stock_units"]))

        # (b) Live active_queues stock-term guard inside the 5-min PG cache window:
        # a sudden un-cached hub escape drains 10M M + 8M K + 2M S off the pad while colony escapes and
        # returning Attack raid loot are also in active_queues. Hub stock_units stay flat and non-hub/raid queues are ignored.
        extra_m, extra_k, extra_s = 10_000_000, 8_000_000, 2_000_000
        hub0 = eval_st.planets[0]
        sudden_escape_st = replace(
            eval_st,
            planets=(
                replace(
                    hub0,
                    resources=Resources(
                        hub0.resources.pig_iron,
                        hub0.resources.metal - extra_m,
                        hub0.resources.kryptonite - extra_k,
                        hub0.resources.spice - extra_s,
                    ),
                ),
                eval_st.planets[1],
            ),
            active_queues=(
                QueueJob(
                    category="fleet",
                    name="Escape flight ↩ [02:380:08] #TA Planet",
                    detail="Returning · 72 Imperial starbase",
                    origin_coords="02:380:12",
                    cargo=Resources(0, 0, 0, save_cargo["spice"]),
                ),
                QueueJob(
                    category="fleet",
                    name="Escape flight ↩ [02:379:05] #TT Planet",
                    detail="Returning · 401 ships",
                    origin_coords="02:380:12",
                    cargo=Resources(p0_cargo["pig_iron"], p0_cargo["metal"], p0_cargo["kryptonite"], p0_cargo["spice"]),
                ),
                QueueJob(
                    category="fleet",
                    name="Escape flight → [02:379:06] #TB Planet",
                    detail="Outbound · 200 Transmitter",
                    origin_coords="02:380:12",
                    cargo=Resources(0, extra_m, extra_k, extra_s),
                ),
                # Must be IGNORED: colony escape (wrong origin) and returning hub Attack loot (not hub stock).
                QueueJob(
                    category="fleet",
                    name="Escape flight → [02:380:12] Hub",
                    detail="Outbound · 50 Recycler",
                    origin_coords="02:380:06",
                    cargo=Resources(0, 50_000_000, 50_000_000, 50_000_000),
                ),
                QueueJob(
                    category="fleet",
                    name="Attack ↩ [02:247:14] Spacia Planet",
                    detail="Returning · 45 Transmitter",
                    origin_coords="02:380:12",
                    cargo=Resources(500_000, 5_000_000, 5_000_000, 5_000_000),
                ),
            ),
        )
        res_q = refresh_hub_truth_for_ctx(bridge.ctx, sudden_escape_st, now_mono=mono_base + 30.0)
        assert res_q is not None
        assert res_q["binding"] == "kryptonite"
        assert res_q["in_flight"] == {
            "pig_iron": float(p0_cargo["pig_iron"]),
            "metal": float(p0_cargo["metal"] + extra_m),
            "kryptonite": float(p0_cargo["kryptonite"] + extra_k),
            "spice": float(save_cargo["spice"] + p0_cargo["spice"] + extra_s),
        }
        q_stock_u = cast(Mapping[str, float], res_q["stock_units"])
        assert q_stock_u["metal"] == pytest.approx(base_stock_u["metal"], abs=1e-3)
        assert q_stock_u["kryptonite"] == pytest.approx(base_stock_u["kryptonite"], abs=1e-3)
        assert q_stock_u["spice"] == pytest.approx(base_stock_u["spice"], abs=1e-3)

        # (c) After the recalled P0 escape lands back on the hub, active_queues drops it and cache refreshes immediately:
        # zero double-count, only the still-airborne standing save remains in `in_flight`.
        landed_st = replace(
            states_by_ts[p0_return + 60.0],
            active_queues=(
                QueueJob(
                    category="fleet",
                    name="Escape flight ↩ [02:380:08] #TA Planet",
                    detail="Returning · 72 Imperial starbase",
                    origin_coords="02:380:12",
                    cargo=Resources(0, 0, 0, save_cargo["spice"]),
                ),
            ),
        )
        res_landed = refresh_hub_truth_for_ctx(bridge.ctx, landed_st, now_mono=mono_base + 60.0)
        assert res_landed is not None
        assert res_landed["binding"] == "kryptonite"
        assert res_landed["in_flight"] == {
            "pig_iron": 0.0,
            "metal": 0.0,
            "kryptonite": 0.0,
            "spice": float(save_cargo["spice"]),
        }
        landed_stock_u = cast(Mapping[str, float], res_landed["stock_units"])
        assert landed_stock_u["metal"] == pytest.approx(base_stock_u["metal"], abs=0.2)
        assert landed_stock_u["kryptonite"] == pytest.approx(base_stock_u["kryptonite"], abs=0.2)
    finally:
        bridge.close()


def test_hub_truth_persists_rolling_24h_trailing_weights(tmp_path: Path) -> None:
    """`refresh_hub_truth_for_ctx` keeps rolling 24h max `trailing_weights` and expires samples > 24h old."""
    bridge = _make_bridge(tmp_path, _cfg())
    try:
        t0 = BASE_TS
        mono_base = time.monotonic() + HUB_TRUTH_SERIES_REFRESH_SECONDS + 1_000.0
        live_k_bind = _seed_hub_history(bridge, t0, hours=12, with_airborne_save=False)
        res_k = refresh_hub_truth_for_ctx(bridge.ctx, live_k_bind, now_mono=mono_base)
        assert res_k is not None
        assert res_k["binding"] == "kryptonite"
        tw_k = cast(Mapping[str, float], res_k["trailing_weights"])
        w_k_at_k_bind = float(cast(Mapping[str, float], res_k["weights"])["kryptonite"])
        assert tw_k["kryptonite"] == pytest.approx(w_k_at_k_bind, abs=1e-6)
        assert w_k_at_k_bind > 0.5

        # Flip hub stock so Metal binds sharply -> after 60m hold clears, live w_K drops,
        # while 24h trailing_weights still preserves the earlier high w_K!
        m_bind_1 = replace(
            live_k_bind,
            timestamp=live_k_bind.timestamp + 60.0,
            planets=(
                replace(live_k_bind.planets[0], resources=Resources(100_000, 100_000, 45_000_000, 45_000_000)),
                live_k_bind.planets[1],
            ),
        )
        refresh_hub_truth_for_ctx(bridge.ctx, m_bind_1, now_mono=mono_base + 20.0)
        m_bind_2 = replace(m_bind_1, timestamp=m_bind_1.timestamp + 3_600.0)
        res_m = refresh_hub_truth_for_ctx(bridge.ctx, m_bind_2, now_mono=mono_base + 40.0)
        assert res_m is not None
        assert res_m["binding"] == "metal"
        w_m = cast(Mapping[str, float], res_m["weights"])
        tw_m = cast(Mapping[str, float], res_m["trailing_weights"])
        assert w_m["kryptonite"] < 0.25
        assert tw_m["kryptonite"] == pytest.approx((w_k_at_k_bind + float(w_m["kryptonite"])) / 2.0, abs=1e-4)
        assert tw_m["kryptonite"] > 0.5

        # Advance > 24h past the K-binding sample -> expired from rolling window, trailing w_K decays!
        m_bind_old = replace(m_bind_2, timestamp=live_k_bind.timestamp + 25.0 * HOUR_S)
        res_old = refresh_hub_truth_for_ctx(bridge.ctx, m_bind_old, now_mono=mono_base + 60.0)
        assert res_old is not None
        tw_old = cast(Mapping[str, float], res_old["trailing_weights"])
        assert tw_old["kryptonite"] < 0.25
    finally:
        bridge.close()
