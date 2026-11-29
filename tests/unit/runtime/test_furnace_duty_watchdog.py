"""Hermetic disposable-PostgreSQL tests for the `furnace_duty_low` 60m bell watchdog (`#1387`)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.core.starbase_hub_truth import HUB_TRUTH_META_KEY
from backend.runtime.bridge import BridgeContext
from backend.runtime.bridge.furnace_duty_watchdog import (
    FURNACE_DUTY_DEDUPE_SECONDS,
    FURNACE_DUTY_HOLD_SECONDS,
    check_furnace_duty_watchdog,
)

BASE_TS = 1_795_918_317.0
YEAR_S = 365.0 * 86_400.0


def _make_state(
    *,
    on_count: int,
    total_count: int = 14,
    binding: str = "metal",
    ts: float = BASE_TS,
    via_hub_truth: bool = True,
) -> GameState:
    planets = []
    for idx in range(total_count):
        b2_pct = 100 if idx < on_count else 0
        planets.append(
            PlanetState(
                planet_id=100 + idx,
                name=f"P{idx}",
                coords=f"02:380:{idx + 1:02d}",
                planet_type="normal",
                temperature=25,
                fields_used=150,
                fields_max=300,
                energy=EnergyBalance(produced=35_000, used=25_000),
                buildings={"b1": 30, "b2": 26, "b5": 28},
                resources=Resources(pig_iron=5_000_000, metal=500_000, kryptonite=1_000_000, spice=1_000_000),
                storage=Resources(51_200_000, 51_200_000, 51_200_000, 25_600_000),
                economy_rates={"resource1": 100, "resource2": b2_pct, "resource3": 100, "resource4": 100},
            )
        )
    rs: dict[str, object] = {}
    if via_hub_truth:
        rs[HUB_TRUTH_META_KEY] = {"binding": binding, "weights": {"metal": 1.0, "kryptonite": 0.12}}
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="Cmdr",
        timestamp=ts,
        speedup_factor=20.0,
        active_planet_id=100,
        planets=tuple(planets),
        raid_stats=rs,
    )


def _ctx(pg_dsn: str, tmp_path: Path) -> BridgeContext:
    return BridgeContext(db_url=pg_dsn, log_dir=tmp_path)


def _furnace_notes(ctx: BridgeContext) -> list[dict[str, object]]:
    assert ctx.db is not None
    rows = ctx.db.get_notifications(limit=50)
    return [dict(r) for r in rows if r.get("category") == "furnace_duty_low"]


def test_watchdog_fires_after_60m_below_85pct_while_metal_binds_and_dedupes_6h(
    pg_dsn: str,
    tmp_path: Path,
) -> None:
    """Alert fires once at >=60m below 85% while Metal binds, carries requires_action=False & top OFF reasons, dedupes 6h."""
    ctx = _ctx(pg_dsn, tmp_path)
    for pid in range(101, 109):
        ctx.throttle_events[pid] = {
            "ts": BASE_TS - 300.0,
            "target_pct": 0,
            "reason": "AI-Planner: Fusion plant needs 5M Pig iron (JIT save)",
        }
    for pid in range(109, 114):
        ctx.throttle_events[pid] = {
            "ts": BASE_TS - 200.0,
            "target_pct": 0,
            "reason": "AI-Planner: Pig iron smelting unprofitable (2*w0 >= w1)",
        }

    st_low = _make_state(on_count=1, total_count=14, binding="metal")
    # t=0: starts timer, no alert yet.
    assert check_furnace_duty_watchdog(ctx, st_low, now_ts=BASE_TS) is False
    assert len(_furnace_notes(ctx)) == 0

    # t=+59m: still under 60m threshold -> no alert.
    assert check_furnace_duty_watchdog(ctx, st_low, now_ts=BASE_TS + FURNACE_DUTY_HOLD_SECONDS - 60.0) is False
    assert len(_furnace_notes(ctx)) == 0

    # t=+60m: fires ONE warning bell notification with requires_action=False, count, and top OFF reasons!
    t_fire = BASE_TS + FURNACE_DUTY_HOLD_SECONDS
    assert check_furnace_duty_watchdog(ctx, st_low, now_ts=t_fire) is True
    notes = _furnace_notes(ctx)
    assert len(notes) == 1
    note = notes[0]
    assert note["severity"] == "warning"
    assert note["category"] == "furnace_duty_low"
    assert "1/14" in str(note["title"])
    assert "JIT Pig save (8)" in str(note["message"])
    assert "2*w0 >= w1 (unprofitable) (5)" in str(note["message"])
    details = note["details"]
    assert isinstance(details, dict)
    assert details["requires_action"] is False
    assert details["furnaces_on"] == 1 and details["furnaces_total"] == 14

    # t=+2h and t=+5h59m: deduped within 6h window -> no second notification!
    assert check_furnace_duty_watchdog(ctx, st_low, now_ts=t_fire + 7200.0) is False
    assert check_furnace_duty_watchdog(ctx, st_low, now_ts=t_fire + FURNACE_DUTY_DEDUPE_SECONDS - 60.0) is False
    assert len(_furnace_notes(ctx)) == 1

    # t=+6h01m: dedupe window elapsed while still low -> emits next alert cleanly.
    assert check_furnace_duty_watchdog(ctx, st_low, now_ts=t_fire + FURNACE_DUTY_DEDUPE_SECONDS + 60.0) is True
    assert len(_furnace_notes(ctx)) == 2


def test_watchdog_resets_on_recovery_ignores_non_metal_binding_and_survives_restart(
    pg_dsn: str,
    tmp_path: Path,
) -> None:
    """Timer resets at >=85% ON or non-Metal binding, persists across BridgeContext reload, and reads value_plan binding."""
    ctx1 = _ctx(pg_dsn, tmp_path)
    st_low = _make_state(on_count=11, total_count=14, binding="metal", via_hub_truth=False)
    vp_metal = {"summary": {"value_plan": {"binding": "metal"}}}
    vp_kry = {"summary": {"value_plan": {"binding": "kryptonite"}}}

    # Start low timer via value_plan binding='metal' (11/14 = 78.6% < 85%).
    assert check_furnace_duty_watchdog(ctx1, st_low, active_plan_result=vp_metal, now_ts=BASE_TS) is False
    # New BridgeContext reloads persisted low_since_ts from meta -> fires at +60m!
    ctx2 = _ctx(pg_dsn, tmp_path)
    assert (
        check_furnace_duty_watchdog(
            ctx2, st_low, active_plan_result=vp_metal, now_ts=BASE_TS + FURNACE_DUTY_HOLD_SECONDS
        )
        is True
    )
    assert len(_furnace_notes(ctx2)) == 1

    # Recovery to 12/14 (85.7% >= 85%) resets low_since_ts.
    st_ok = _make_state(on_count=12, total_count=14, binding="metal", via_hub_truth=False)
    t_rec = BASE_TS + FURNACE_DUTY_HOLD_SECONDS + FURNACE_DUTY_DEDUPE_SECONDS + 300.0
    assert check_furnace_duty_watchdog(ctx2, st_ok, active_plan_result=vp_metal, now_ts=t_rec) is False
    # Fresh dip for only 30m after recovery does NOT fire yet.
    assert check_furnace_duty_watchdog(ctx2, st_low, active_plan_result=vp_metal, now_ts=t_rec + 60.0) is False
    assert check_furnace_duty_watchdog(ctx2, st_low, active_plan_result=vp_metal, now_ts=t_rec + 1860.0) is False
    assert len(_furnace_notes(ctx2)) == 1

    # Kryptonite binding never fires even after 2 hours below 85%.
    assert check_furnace_duty_watchdog(ctx2, st_low, active_plan_result=vp_kry, now_ts=t_rec + 3600.0) is False
    assert check_furnace_duty_watchdog(ctx2, st_low, active_plan_result=vp_kry, now_ts=t_rec + 10_800.0) is False
    assert len(_furnace_notes(ctx2)) == 1


@pytest.mark.parametrize("delta_s", [-YEAR_S, YEAR_S])
def test_watchdog_clock_invariance_365d(
    delta_s: float,
    pg_dsn: str,
    tmp_path: Path,
) -> None:
    """Watchdog 60m hold and 6h dedupe behave identically across ±365d clock shifts."""
    ctx = _ctx(pg_dsn, tmp_path)
    t0 = BASE_TS + delta_s
    st = replace(_make_state(on_count=2, total_count=14, binding="metal", ts=t0))
    assert check_furnace_duty_watchdog(ctx, st, now_ts=t0) is False
    assert check_furnace_duty_watchdog(ctx, st, now_ts=t0 + FURNACE_DUTY_HOLD_SECONDS - 1.0) is False
    assert check_furnace_duty_watchdog(ctx, st, now_ts=t0 + FURNACE_DUTY_HOLD_SECONDS) is True
    assert len(_furnace_notes(ctx)) == 1
