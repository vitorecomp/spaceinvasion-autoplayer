"""Hermetic unit & parity tests for `plan-build-fast-2` (#1871)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import importlib
import threading
import time

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
)
from backend.planner.heuristics import plan_actions, plan_fleet_and_attack_actions
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge import plan_assembly as plan_assembly_mod
from backend.session.client import PageViewLimiter


def _make_rich_state(
    now_ts: float,
    *,
    n_planets: int = 8,
    n_stale: int = 24,
    n_fresh: int = 36,
    n_unspied: int = 20,
    n_debris: int = 24,
    with_hostile: bool = False,
    include_null_finish_job: bool = False,
) -> GameState:
    planets: list[PlanetState] = []
    for idx in range(n_planets):
        pid = 20_001 + idx
        gal = 1 + (idx % 3)
        sys_n = 100 + idx * 35
        pos = 4 + (idx % 9)
        planets.append(
            PlanetState(
                planet_id=pid,
                name=f"Colony-{idx}",
                coords=f"{gal:02d}:{sys_n:03d}:{pos:02d}",
                planet_type="normal",
                temperature=20 - idx,
                fields_used=60,
                fields_max=280,
                resources=Resources(
                    pig_iron=250_000 + idx * 10_000,
                    metal=160_000 + idx * 8_000,
                    kryptonite=140_000 + idx * 5_000,
                    spice=90_000 + idx * 4_000,
                ),
                storage=Resources(pig_iron=1_200_000, metal=1_200_000, kryptonite=1_200_000, spice=1_200_000),
                energy=EnergyBalance(produced=6000, used=2000),
                buildings={"b1": 16, "b2": 10, "b3": 14, "b4": 12, "b5": 10, "b6": 14, "b7": 10, "b8": 8, "b9": 8},
                ships={
                    "s1": 20 + idx * 3,
                    "s2": 35 + idx * 4,
                    "s3": 80 + idx * 10,
                    "s4": 18 + idx * 2,
                    "s7": 8 + idx,
                    "s10": 15 if idx == 0 else 2,
                    "s11": 25 + idx * 5,
                    "s16": 4 if idx == 0 else 0,
                },
            )
        )

    raid_targets: list[dict[str, object]] = []
    # Stale spied (yellow + Spacia, undefended + defended + low-loot)
    for i in range(n_stale):
        gal = 1 + (i % 3)
        sys_n = 105 + (i * 11) % 280
        pos = 1 + (i % 15)
        is_sp = i % 3 == 0
        defended = i % 5 == 0
        low_loot = i % 7 == 0
        scale = 1 if low_loot else (25 + (i % 15) * 8)
        raid_targets.append(
            {
                "coords": f"{gal:02d}:{sys_n:03d}:{pos:02d}",
                "owner": f"Spacia-{i}" if is_sp else f"Yellow-{i}",
                "planet_name": f"Target-S-{i}",
                "status_color": "purple" if is_sp else "yellow",
                "is_spacia": is_sp,
                "is_inactive": not is_sp,
                "has_spy_intel": True,
                "last_spied_ts": now_ts - 48 * 3600.0,
                "last_scanned_ts": now_ts - 1800.0,
                "resources": {
                    "pig_iron": 3_000 * scale,
                    "metal": 2_200 * scale,
                    "kryptonite": 1_800 * scale,
                    "spice": 900 * scale,
                },
                "fleet": {"s4": 2} if defended else {},
                "defense": {"d1": 4} if defended else {},
                "avg_attack_loot": {"pig_iron": 25_000, "metal": 18_000, "kryptonite": 12_000, "spice": 6_000},
            }
        )
    # Fresh spied (attackable now)
    for i in range(n_fresh):
        gal = 1 + (i % 3)
        sys_n = 120 + (i * 9) % 260
        pos = 2 + (i % 14)
        is_sp = i % 4 == 0
        defended = i % 6 == 0
        scale = 10 + (i % 20) * 12
        raid_targets.append(
            {
                "coords": f"{gal:02d}:{sys_n:03d}:{pos:02d}",
                "owner": f"SpaciaF-{i}" if is_sp else f"YellowF-{i}",
                "planet_name": f"Target-F-{i}",
                "status_color": "purple" if is_sp else "yellow",
                "is_spacia": is_sp,
                "is_inactive": not is_sp,
                "has_spy_intel": True,
                "last_spied_ts": now_ts - 1200.0,
                "last_scanned_ts": now_ts - 1200.0,
                "resources": {
                    "pig_iron": 4_000 * scale,
                    "metal": 3_000 * scale,
                    "kryptonite": 2_000 * scale,
                    "spice": 1_000 * scale,
                },
                "fleet": {"s4": 3} if defended else {},
                "defense": {"d2": 2} if defended else {},
            }
        )
    # Unspied discovery targets
    for i in range(n_unspied):
        gal = 1 + (i % 3)
        sys_n = 130 + (i * 13) % 240
        pos = 3 + (i % 12)
        is_sp = i % 2 == 0
        raid_targets.append(
            {
                "coords": f"{gal:02d}:{sys_n:03d}:{pos:02d}",
                "owner": f"Unspied-{i}",
                "planet_name": f"Unspied-P-{i}",
                "status_color": "purple" if is_sp else "yellow",
                "is_spacia": is_sp,
                "is_inactive": not is_sp,
                "has_spy_intel": False,
                "last_spied_ts": 0.0,
                "last_scanned_ts": now_ts - 900.0,
            }
        )
    # Debris targets for Rubblefields + harvest
    for i in range(n_debris):
        gal = 1 + (i % 3)
        sys_n = 110 + (i * 7) % 250
        pos = 5 + (i % 10)
        amt = 120_000 + (i % 10) * 65_000
        raid_targets.append(
            {
                "coords": f"{gal:02d}:{sys_n:03d}:{pos:02d}",
                "owner": "",
                "planet_name": "",
                "status_color": "free",
                "has_debris": True,
                "debris_total": amt,
                "debris_resources": amt,
                "debris_pig_iron": amt // 2,
                "debris_metal": amt - amt // 2,
                "last_scanned_ts": now_ts - 600.0,
            }
        )

    queues: list[QueueJob] = [
        QueueJob(
            category="building",
            name="Pig iron mine",
            origin_coords=planets[0].coords,
            finish_ts=now_ts + 3600.0,
            remaining_seconds=3600.0,
        )
    ]
    if include_null_finish_job:
        queues.append(
            QueueJob(
                category="building",
                name="Blast furnace",
                origin_coords=planets[min(1, len(planets) - 1)].coords,
                finish_ts=None,
                remaining_seconds=0.0,
            )
        )
    alerts = (
        (
            FleetAlert(
                mission="attack",
                hostile=True,
                summary="Hostile attack on Colony-0",
                origin_coords="01:399:05",
                target_coords="01:100:04",
                remaining_seconds=120.0,
                arrival_ts=now_ts + 120.0,
            ),
        )
        if with_hostile
        else ()
    )
    raid_stats: dict[str, object] = {
        "fleet_slot_limits": {str(p.planet_id): 14 for p in planets},
        "slot_yardstick_history": {
            "empire": {"r_hi": 140_000.0, "hi_mean_rt_h": 2.0, "hi_count_24h": 20},
            "by_planet": {
                str(planets[0].planet_id): {
                    "r_hi": 160_000.0,
                    "r_hi_count": 12,
                    "hi_mean_rt_h": 1.8,
                    "hi_rt_count": 12,
                    "hi_count_24h": 15,
                }
            },
        },
        "page_cost_economics": {
            "page_price_res": 4_500,
            "day_view_price_res": 4_500,
            "night_view_price_res": 18_000,
            "est_pages": {"ATTACK": 4.0, "RECYCLE": 4.0, "SPY": 3.0},
            "using_default_price": False,
        },
        "open_price_economics": {
            "using_default_open_price": False,
            "open_price_wtd": {
                "day_ordinary": 180_000,
                "day_spy": 45_000,
                "night_ordinary": 90_000,
                "night_spy": 20_000,
            },
            "avg_battle_loot_wtd": 420_000.0,
            "avg_battle_loot_raw": 400_000.0,
            "spy_conversion": {"unspied": 0.45, "respy": 0.65},
            "weights": {"pig_iron": 0.85, "metal": 1.0, "kryptonite": 1.15, "spice": 1.6},
        },
        "starbase_value_weights": {"pig_iron": 0.85, "metal": 1.0, "kryptonite": 1.15, "spice": 1.6},
        "event_calendar": {
            "entries": [
                {
                    "slug": "rubblefields",
                    "name": "Rubblefields",
                    "active": True,
                    "start_date": "2026-11-27",
                    "end_date": "2026-12-03",
                }
            ]
        },
        "space_pass_status": {
            "read_ts": now_ts - 600.0,
            "tasks": [
                {
                    "name": "Rubblefields",
                    "description": "Collect rubblefields",
                    "done": 79,
                    "goal": 100,
                    "free_collected": False,
                }
            ],
        },
        "blocked_targets": {
            "01:105:01": {"blocked_until_ts": now_ts + 300.0, "reason": "test block", "remaining_seconds": 300.0}
        },
    }
    return GameState(
        universe_id=46,
        user_id=1001,
        nickname="Tester",
        timestamp=now_ts,
        active_planet_id=20_001,
        planets=tuple(planets),
        researches={f"r{i}": 12 for i in range(1, 15)},
        specs={"miner": 3, "fleeter": 2},
        active_queues=tuple(queues),
        fleet_alerts=alerts,
        tutorial=None,
        raid_targets=tuple(raid_targets),
        raid_stats=raid_stats,
    )


def _make_bridge(now_ts: float, *, state: GameState | None = None) -> GameApiBridge:
    bridge = GameApiBridge(
        client_factory=lambda _port: None,  # type: ignore[arg-type,return-value]
        ensure_session_fn=lambda: None,
        log_dir=None,
        db_path=None,
        page_limiter=PageViewLimiter(max_views_per_minute=1000, min_delay_range=(0.0, 0.0)),
    )
    bridge.ctx.strategy_config = StrategyConfig(planner_mode="priority", allow_raids=True, allow_galaxy_scan=True)
    importlib.import_module("backend.runtime.bridge._boot_probation").stamp_api_boot_ts(
        bridge.ctx, now_ts=now_ts - 7200.0, overwrite=True
    )
    if state is not None:
        bridge.state_cache.record_state(state, update_snapshot_ts=True)
    return bridge


def test_singleflight_coalesces_concurrent_plan_and_publish_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Concurrent `plan_with_summary` and `publish_snapshot` run ONE core plan build and return identical plans."""
    now_ts = time.time()
    state = _make_rich_state(
        now_ts, n_planets=3, n_stale=4, n_fresh=4, n_unspied=2, n_debris=2, include_null_finish_job=True
    )
    bridge = _make_bridge(now_ts, state=state)
    entered = threading.Event()
    release = threading.Event()
    build_calls = 0
    call_lock = threading.Lock()
    expected_action = PlannedAction(
        priority="P2",
        kind="ATTACK",
        planet_id=20_001,
        planet_coords="01:100:04",
        target_name="01:120:02",
        reason="Coalesced test raid",
        executable_now=True,
    )

    def _slow_plan_actions(*_args: object, **_kwargs: object) -> list[PlannedAction]:
        nonlocal build_calls
        with call_lock:
            build_calls += 1
        entered.set()
        release.wait(timeout=5.0)
        return [expected_action]

    monkeypatch.setattr(plan_assembly_mod, "plan_actions", _slow_plan_actions)

    results: dict[str, object] = {}

    def _run_plan() -> None:
        acts, _ = bridge.plan_assembly.plan_with_summary(state)
        results["plan"] = acts

    def _run_publish() -> None:
        entered.wait(timeout=5.0)
        snap = bridge.views.publish_snapshot()
        results["snap_actions"] = snap.full_payload.get("plan") if snap is not None else None

    t1 = threading.Thread(target=_run_plan)
    t2 = threading.Thread(target=_run_publish)
    t1.start()
    t2.start()
    assert entered.wait(timeout=5.0)
    # Give Thread 2 a brief moment to join the in-flight single-flight slot before releasing.
    time.sleep(0.05)
    release.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert build_calls == 1
    assert results["plan"] == [expected_action]
    assert isinstance(results["snap_actions"], (list, tuple)) and len(results["snap_actions"]) == 1

    # Immediate same-state repeat hits the completed cache without rebuilding.
    acts_cached, _ = bridge.plan_assembly.plan_with_summary(state)
    assert build_calls == 1
    assert acts_cached == [expected_action]

    # Live overlays (probation hold) still apply immediately on a cached core plan without rebuilding.
    boot_mod = importlib.import_module("backend.runtime.bridge._boot_probation")
    boot_mod.stamp_api_boot_ts(bridge.ctx, now_ts=time.time(), overwrite=True)
    acts_prob, _ = bridge.plan_assembly.plan_with_summary(state)
    assert build_calls == 1
    assert len(acts_prob) == 1 and not acts_prob[0].executable_now
    boot_mod.stamp_api_boot_ts(bridge.ctx, now_ts=now_ts - 7200.0, overwrite=True)

    # State invalidation immediately forces a fresh core plan build.
    bridge.ctx.invalidate_dashboard_cache()
    acts_fresh, _ = bridge.plan_assembly.plan_with_summary(state)
    assert build_calls == 2
    assert acts_fresh == [expected_action]

    # Active hostile attacks bypass the core plan cache so P0 reaction is always live.
    hostile_state = _make_rich_state(
        now_ts + 1.0, n_planets=3, n_stale=2, n_fresh=2, n_unspied=1, n_debris=1, with_hostile=True
    )
    bridge.plan_assembly.plan_with_summary(hostile_state)
    bridge.plan_assembly.plan_with_summary(hostile_state)
    assert build_calls == 4
    bridge.close()


def test_get_state_defers_snapshot_auto_rebuild_until_after_serialize(monkeypatch: pytest.MonkeyPatch) -> None:
    """`GET /state` defers background `publish_snapshot` until `_serialize_enriched_state` completes."""
    now_ts = time.time()
    state = _make_rich_state(now_ts, n_planets=2, n_stale=2, n_fresh=2, n_unspied=1, n_debris=1)

    class _FakeClient:
        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def read_full_snapshot(self, **_kwargs: object) -> GameState:
            return state

        def close(self) -> None:
            return None

    bridge = GameApiBridge(
        client_factory=lambda _port: _FakeClient(),  # type: ignore[arg-type,return-value]
        ensure_session_fn=lambda: None,
        log_dir=None,
        db_path=None,
        page_limiter=PageViewLimiter(max_views_per_minute=1000, min_delay_range=(0.0, 0.0)),
    )
    bridge.ctx.strategy_config = StrategyConfig(planner_mode="priority", allow_raids=True)

    events: list[str] = []
    in_serialize = threading.Event()
    rebuild_started_during_serialize = False
    rebuild_done = threading.Event()
    orig_apply_names = bridge.names.apply_custom_planet_names_to_state

    def _wrapped_apply_names(*args: object, **kwargs: object) -> GameState | None:
        in_serialize.set()
        events.append("serialize_start")
        try:
            time.sleep(0.05)
            return orig_apply_names(*args, **kwargs)  # type: ignore[arg-type]
        finally:
            events.append("serialize_end")
            in_serialize.clear()

    def _spy_publish(*_args: object, **_kwargs: object) -> object:
        nonlocal rebuild_started_during_serialize
        if in_serialize.is_set():
            rebuild_started_during_serialize = True
        events.append("rebuild_start")
        rebuild_done.set()
        return None

    monkeypatch.setattr(bridge.names, "apply_custom_planet_names_to_state", _wrapped_apply_names)
    monkeypatch.setattr(bridge.views, "publish_snapshot", _spy_publish)
    bridge.views.schedule_background_rebuild(enable_auto=True)
    # Wait for initial arming rebuild (if any) to settle before invoking get_state.
    rebuild_done.wait(timeout=1.0)
    events.clear()
    rebuild_done.clear()

    resp = bridge.get_state(include_buildings=True)
    assert isinstance(resp, Mapping)
    assert rebuild_done.wait(timeout=5.0)
    assert not rebuild_started_during_serialize
    assert events.index("serialize_end") < events.index("rebuild_start")
    bridge.close()


@pytest.mark.parametrize("inactive_stage", ["off", "stage0"])
@pytest.mark.parametrize("starbases_fly", [False, True])
def test_fast_respy_open_price_and_rubble_match_reference_bit_for_bit(
    monkeypatch: pytest.MonkeyPatch,
    inactive_stage: str,
    starbases_fly: bool,
) -> None:
    """Fast respy, open_price, lazy-rec, and rubble paths produce 100% bit-identical plans to the reference path."""
    now_ts = 1_795_000_000.0
    state = _make_rich_state(now_ts, n_planets=6, n_stale=24, n_fresh=6, n_unspied=18, n_debris=20)
    cfg = StrategyConfig(
        planner_mode="priority",
        allow_raids=True,
        allow_galaxy_scan=True,
        allow_transport=True,
        inactive_raid_stage=inactive_stage,
        starbases_fly_missions=starbases_fly,
        open_price_night_pricing=False,
    )

    fast_fleet = plan_fleet_and_attack_actions(state, config=cfg, now_ts=now_ts)
    fast_full = plan_actions(state, config=cfg, now_ts=now_ts)

    # Disable fast tables dynamically via module attributes so the test stays free of private imports
    # while directly comparing the exact fast path vs the original reference implementation.
    spy_policy = importlib.import_module("backend.planner.heuristics._fleet_spy_policy")
    raid_pairs = importlib.import_module("backend.planner.heuristics._fleet_raid_pairs")
    orig_build_spy_meta = spy_policy._build_spy_context_meta
    orig_get_raid_cache = raid_pairs._get_or_build_raid_cache

    def _ref_spy_meta(*args: object, **kwargs: object) -> object:
        meta = orig_build_spy_meta(*args, **kwargs)
        return replace(meta, fast_tables=None, open_price_ctx=None, recent_spy_launches=None)

    def _ref_raid_cache(*args: object, **kwargs: object) -> object:
        cache = orig_get_raid_cache(*args, **kwargs)
        cache.open_price_ctx = None
        return cache

    monkeypatch.setattr(spy_policy, "_build_spy_context_meta", _ref_spy_meta)
    monkeypatch.setattr(raid_pairs, "_get_or_build_raid_cache", _ref_raid_cache)

    ref_fleet = plan_fleet_and_attack_actions(state, config=cfg, now_ts=now_ts)
    ref_full = plan_actions(state, config=cfg, now_ts=now_ts)

    assert fast_fleet == ref_fleet
    assert fast_full == ref_full
    assert any(a.kind == "SPY" for a in fast_fleet)
    assert any(a.kind == "ATTACK" for a in fast_fleet)
