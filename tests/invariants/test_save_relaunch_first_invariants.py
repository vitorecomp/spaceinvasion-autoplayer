"""Invariants for standing-save relaunch priority (`save-relaunch-first`).

Tagged ``@pytest.mark.invariants``. Protects:
  1. With `N` docked starbases and a due standing save, the first executable non-P0
     action is the immediately runnable `BUILD_SHIP(s16)` flush (followed by the save)
     or the standing save itself when no runnable flush exists — never delayed behind
     other P1 transports, builds, researches, manual queue P1 items, or P2 missions.
  2. P0 emergency escape / alerts still strictly preempt both flush and standing save.
  3. Unrunnable `BUILD_SHIP(s16)` flushes skip cleanly and unlock the standing save at once.
  4. Standing-save arrival wakeup / maturation / pair ranking are strictly clock-invariant.
Never delete.
"""

from __future__ import annotations

from dataclasses import replace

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
    UnitOffer,
)
from backend.core.night_save_flush import format_night_flush_hold_tag, reconcile_night_standing_save_flush_holds
from backend.core.standing_save import is_standing_save_action
from backend.core.standing_save_priority import (
    STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS,
    collect_standing_save_return_etas,
    has_matured_standing_save_return,
    sort_actions_with_standing_save_first,
)
from backend.planner.heuristics import merge_manual_queue_actions, plan_actions
from backend.runtime.commander import pick_next_ready_action

pytestmark = pytest.mark.invariants

BASE_TS: float = 1_796_018_713.0  # 2026-11-30 ~06:05 UTC
YEAR_SECONDS: float = 365.0 * 86400.0


def _planet(
    pid: int,
    coords: str,
    *,
    ships: dict[str, int] | None = None,
    resources: Resources | None = None,
    buildings: dict[str, int] | None = None,
    ship_offers: tuple[UnitOffer, ...] = (),
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=180,
        fields_max=320,
        energy=EnergyBalance(produced=45_000, used=28_000),
        buildings=buildings
        or {
            "b1": 31,
            "b2": 26,
            "b3": 28,
            "b4": 24,
            "b5": 30,
            "b7": 10,
            "b8": 14 if pid == 12476 else 0,
            "b9": 13 if pid == 12476 else 10,
            "b10": 13 if pid == 12476 else 8,
            "b17": 2 if pid == 12476 else 0,
        },
        resources=resources or Resources(pig_iron=8_000_000, metal=10_000_000, kryptonite=10_000_000, spice=15_000_000),
        storage=Resources(pig_iron=250_000_000, metal=250_000_000, kryptonite=250_000_000, spice=250_000_000),
        ships=ships or {},
        ship_offers=ship_offers,
        economy_rates={"resource1": 100, "resource2": 100, "resource3": 100, "resource4": 100},
    )


def _cfg(*, night_window: str = "") -> StrategyConfig:
    return StrategyConfig(
        planner_mode="heuristic",
        max_planets=3,
        allow_multi_planet=True,
        allow_research=True,
        allow_shipyard=True,
        allow_transport=True,
        allow_fleetsave=True,
        starbase_program_enabled=True,
        starbase_sink_enabled=True,
        starbase_standing_save_enabled=True,
        starbase_save_min_docked=1,
        operator_quiet_hours_utc=night_window,
    )


def _empire_with_docked_s16(*, n_docked: int, now_ts: float = BASE_TS, hub_res: Resources | None = None) -> GameState:
    eff_hub_res = hub_res or Resources(pig_iron=2_000_000, metal=25_000_000, kryptonite=18_000_000, spice=25_000_000)
    can_s16 = eff_hub_res.metal >= 3_000_000 and eff_hub_res.kryptonite >= 2_000_000 and eff_hub_res.spice >= 500_000
    hub = _planet(
        12476,
        "02:380:12",
        ships={"s16": n_docked, "s3": 40, "s10": 10, "s11": 25},
        resources=eff_hub_res,
        ship_offers=(
            UnitOffer(
                unit_type="ship",
                unit_id=16,
                name="Imperial starbase",
                owned=n_docked,
                cost=Resources(pig_iron=0, metal=3_000_000, kryptonite=2_000_000, spice=500_000),
                can_build=can_s16,
                input_name="ship[16]",
            ),
        ),
    )
    col_rich = _planet(
        12472,
        "02:378:08",
        ships={"s3": 40, "s11": 20},
        resources=Resources(pig_iron=40_000_000, metal=5_000_000, kryptonite=40_000_000, spice=5_000_000),
    )
    col_near = _planet(
        12475,
        "02:380:08",
        ships={"s3": 10},
        resources=Resources(pig_iron=500_000, metal=500_000, kryptonite=500_000, spice=500_000),
    )
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="cmdr",
        timestamp=now_ts,
        speedup_factor=20.0,
        active_planet_id=12476,
        planets=[hub, col_rich, col_near],
        researches={
            "r1": 15,
            "r2": 12,
            "r3": 10,
            "r4": 12,
            "r5": 12,
            "r6": 10,
            "r7": 12,
            "r8": 12,
            "r9": 12,
            "r10": 12,
            "r11": 12,
            "r12": 12,
            "r13": 10,
            "r14": 10,
            "r15": 10,
        },
    )


@pytest.mark.parametrize("n_docked", [1, 6, 109])
@pytest.mark.parametrize("with_flush_runnable", [True, False])
def test_invariant_first_executable_non_p0_is_flush_or_standing_save(n_docked: int, with_flush_runnable: bool) -> None:
    """With `N` docked starbases and a due standing save, first non-P0 is runnable flush or standing save."""
    low_stock = Resources(pig_iron=100_000, metal=100_000, kryptonite=100_000, spice=2_000_000)
    rich_stock = Resources(pig_iron=2_000_000, metal=25_000_000, kryptonite=18_000_000, spice=25_000_000)
    st = _empire_with_docked_s16(n_docked=n_docked, hub_res=rich_stock if with_flush_runnable else low_stock)
    cfg = _cfg(night_window="06:15-08:00" if with_flush_runnable else "")
    actions = plan_actions(st, config=cfg, now_ts=BASE_TS)

    non_p0_exec = [a for a in actions if a.executable_now and a.priority != "P0"]
    assert non_p0_exec, f"Expected executable non-P0 actions, got {actions}"
    first = non_p0_exec[0]
    if with_flush_runnable:
        assert first.kind == "BUILD_SHIP" and first.target_id == 16 and first.planet_id == 12476
    else:
        assert is_standing_save_action(first) and first.planet_id == 12476

    # Competing P1 transports/builds and P2 actions NEVER precede standing save pair in Commander pick or manual merge.
    p1_tr = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=12472,
        planet_coords="02:378:08",
        target_id=12476,
        target_name="Convoy -> [02:380:12]",
        reason="Colony transport",
        executable_now=True,
    )
    p1_build = PlannedAction(
        priority="P1",
        kind="BUILD",
        planet_id=12475,
        planet_coords="02:380:08",
        target_id=1,
        target_name="Pig iron mine",
        target_level=32,
        reason="Colony mine",
        executable_now=True,
    )
    mixed = [p1_tr, p1_build, *actions]
    for ai_flag in (False, True):
        picked = pick_next_ready_action(mixed, set(), set(), is_ai_planner=ai_flag, state=st)
        assert picked is not None
        if with_flush_runnable:
            assert picked.kind == "BUILD_SHIP" and picked.target_id == 16 and picked.planet_id == 12476
        else:
            assert is_standing_save_action(picked) and picked.planet_id == 12476

    merged, _ = merge_manual_queue_actions(
        st,
        mixed,
        [{"id": 91, "kind": "BUILD", "priority": "P1", "sort_rank": 1, "planet_id": 12475, "target_id": 1}],
        config=cfg,
    )
    merged_exec = [a for a in merged if a.executable_now and a.priority != "P0"]
    assert merged_exec
    if with_flush_runnable:
        assert merged_exec[0].kind == "BUILD_SHIP" and merged_exec[0].target_id == 16
    else:
        assert is_standing_save_action(merged_exec[0])


def test_invariant_p0_always_preempts_standing_save_pair() -> None:
    """Hostile P0 escape ALWAYS preempts both `BUILD_SHIP(s16)` flush and standing save."""
    st = _empire_with_docked_s16(n_docked=25)
    p0_escape = PlannedAction(
        priority="P0",
        kind="ESCAPE_FLIGHT",
        planet_id=12472,
        planet_coords="02:378:08",
        target_id=12475,
        target_name="Escape -> [02:380:08]",
        reason="Hostile attack in 00:01:30",
        executable_now=True,
    )
    flush_s16 = PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=12476,
        planet_coords="02:380:12",
        target_id=16,
        target_level=2,
        target_name="Imperial starbase",
        reason="Starbase sink: 2 x Imperial starbase at hub",
        executable_now=True,
    )
    save_act = PlannedAction(
        priority="P1",
        kind="ESCAPE_FLIGHT",
        planet_id=12476,
        planet_coords="02:380:12",
        target_id=12475,
        target_name="Save -> [02:380:08]",
        reason=f"Standing starbase save: 25x Imperial starbase [Standing save] [Ships: 25x s16] {format_night_flush_hold_tag(2)}",
        executable_now=False,
    )
    p1_tr = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=12475,
        planet_coords="02:380:08",
        target_id=12476,
        target_name="Convoy",
        reason="Supply",
        executable_now=True,
    )
    ordered = sort_actions_with_standing_save_first(
        [p1_tr, save_act, flush_s16, p0_escape],
        key=lambda a: (0 if a.priority == "P0" else 1, a.kind),
    )
    assert ordered[0] == p0_escape
    assert ordered[1] == flush_s16
    assert ordered[2] == save_act
    for ai_flag in (False, True):
        assert (
            pick_next_ready_action([p1_tr, save_act, flush_s16, p0_escape], set(), set(), is_ai_planner=ai_flag)
            == p0_escape
        )

    # Daytime/unheld standing save (`executable_now=True`, no `[Hold: Flush]`): standing save #1,
    # while leftover `P2 Starbase sink` stays ranked behind `P1` work (`growth` loan safety).
    unheld_save = replace(
        save_act,
        reason="Standing starbase save: 25x Imperial starbase [Standing save] [Ships: 25x s16]",
        executable_now=True,
    )
    day_ordered = sort_actions_with_standing_save_first(
        [flush_s16, p1_tr, unheld_save],
        key=lambda a: (1 if a.priority == "P1" else 2, a.kind),
    )
    assert day_ordered == [unheld_save, p1_tr, flush_s16]


def test_invariant_unrunnable_flush_never_stalls_standing_save() -> None:
    """When `BUILD_SHIP(s16)` flush cannot run immediately, skip it and launch standing save at once."""
    st = _empire_with_docked_s16(n_docked=109)
    cfg = _cfg(night_window="05:00-07:00")
    flush_s16 = PlannedAction(
        priority="P2",
        kind="BUILD_SHIP",
        planet_id=12476,
        planet_coords="02:380:12",
        target_id=16,
        target_level=1,
        target_name="Imperial starbase",
        reason="Starbase sink: 1 x Imperial starbase at hub",
        executable_now=True,
    )
    held_save = PlannedAction(
        priority="P1",
        kind="ESCAPE_FLIGHT",
        planet_id=12476,
        planet_coords="02:380:12",
        target_id=12475,
        target_name="Save -> [02:380:08]",
        reason=f"Standing starbase save: 109x s16 [Standing save] {format_night_flush_hold_tag(1)}",
        executable_now=False,
    )
    p1_tr = PlannedAction(
        priority="P1",
        kind="TRANSPORT",
        planet_id=12472,
        planet_coords="02:378:08",
        target_id=12476,
        target_name="Convoy",
        reason="Transport",
        executable_now=True,
    )

    # 1) Build streak / only_parallel_builds blocks BUILD_SHIP(16) -> Commander immediately returns released standing save.
    picked_streak = pick_next_ready_action(
        [p1_tr, flush_s16, held_save],
        set(),
        set(),
        is_ai_planner=True,
        build_streak=3,
        build_streak_max=3,
        state=st,
    )
    assert picked_streak is not None and is_standing_save_action(picked_streak) and picked_streak.executable_now

    picked_par = pick_next_ready_action(
        [p1_tr, flush_s16, held_save],
        set(),
        set(),
        is_ai_planner=False,
        only_parallel_builds=True,
        state=st,
    )
    assert picked_par is not None and is_standing_save_action(picked_par) and picked_par.executable_now

    # 2) Attempted flush or missing resources releases flush hold immediately.
    unrunnable = replace(flush_s16, executable_now=False, missing=Resources(metal=50_000), reason="Missing metal")
    released = reconcile_night_standing_save_flush_holds(st, [p1_tr, unrunnable, held_save], cfg, now_ts=BASE_TS)
    rel_save = next(a for a in released if is_standing_save_action(a))
    assert rel_save.executable_now is True and "[Hold: Flush" not in rel_save.reason

    rel_attempted = reconcile_night_standing_save_flush_holds(
        st, [p1_tr, flush_s16, held_save], cfg, now_ts=BASE_TS, attempted_pids={12476}
    )
    rel_att_save = next(a for a in rel_attempted if is_standing_save_action(a))
    assert rel_att_save.executable_now is True and "[Hold: Flush" not in rel_att_save.reason


@pytest.mark.parametrize("epoch_base", [100_000.0, BASE_TS - YEAR_SECONDS, BASE_TS + YEAR_SECONDS])
def test_invariant_save_relaunch_clock_invariance(epoch_base: float) -> None:
    """ETA maturation, return detection, and pair sorting behave identically across +/-365d and small clocks."""
    eta = epoch_base + 40.0
    q = QueueJob(
        category="fleet",
        name="Escape flight ↩ [02:378:04] Colony",
        detail="Returning · 105 Imperial starbase",
        finish_ts=eta,
        origin_coords="02:380:12",
    )
    st = replace(_empire_with_docked_s16(n_docked=4, now_ts=epoch_base), active_queues=(q,))
    cfg = _cfg()

    assert collect_standing_save_return_etas(st, cfg) == ((eta, 12476, 105),)
    assert has_matured_standing_save_return(st, cfg, now_wall=eta) is False
    assert has_matured_standing_save_return(st, cfg, now_wall=eta + STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS) is True
    # No active hostile alerts on epoch shifts either.
    assert not any(isinstance(a, FleetAlert) for a in (st.fleet_alerts or ()))

    acts = plan_actions(_empire_with_docked_s16(n_docked=109, now_ts=epoch_base), config=cfg, now_ts=epoch_base)
    non_p0 = [a for a in acts if a.executable_now and a.priority != "P0"]
    assert non_p0 and (non_p0[0].kind == "BUILD_SHIP" or is_standing_save_action(non_p0[0]))
