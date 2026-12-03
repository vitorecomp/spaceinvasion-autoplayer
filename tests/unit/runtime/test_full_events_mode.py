"""Hermetic unit and PostgreSQL tests for Full Events mode (`full_events_mode`)."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from backend.core.action_priority import ai_tick_rank_key
from backend.core.config import StrategyConfig, load_strategy_config, save_strategy_config
from backend.core.event_rules import (
    EVENT_RUBBLEFIELDS,
    EVENT_SPACIA_RAID,
    EVENT_TREASURE_CHESTS,
    resolve_rubblefields_event_state,
)
from backend.core.full_events import (
    FULL_EVENTS_HOLD_MARKER,
    full_events_heuristic_pick_group,
    full_events_sort_override,
    has_active_fleet_special_event,
    is_full_events_priority_action,
    is_protected_from_full_events_hold,
    is_recycle_event_active,
    is_special_event_fleet_action,
)
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlanetState,
    PlannedAction,
    Resources,
)
from backend.core.raid_slots import keep_slots_for_large_raids
from backend.core.settings import (
    AUTONOMOUS_PROFILE_VALUES,
    SAFE_PROFILE_VALUES,
    SETTING_SPEC_BY_KEY,
    apply_profile_to_dict,
)
from backend.core.standing_save_slots import apply_spy_slot_hold, resolve_non_save_hold_reason
from backend.planner.heuristics import plan_actions
from backend.planner.heuristics.assembly import fleet_action_sort_key, plan_band_sort_key
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._christmas_state import save_christmas_event_meta
from backend.runtime.bridge._event_calendar import attach_event_rubble_stats
from backend.runtime.bridge._fleet_launch_telemetry import apply_yardstick_low_cap_hold, build_fleet_launch_telemetry
from backend.runtime.bridge._plan_helpers import dedupe_and_sort_hybrid_actions
from backend.runtime.bridge._sweep_worker import pick_due_worker_sweep_mode_locked
from backend.runtime.commander._executor_plan import pick_next_ready_action
from backend.runtime.commander.payloads import hold_busy_fleet_slots
from backend.runtime.commander.summary import finalize_tick_next_action
from backend.session.executor import ExecutionResult


def _make_planet(
    pid: int = 101,
    coords: str = "02:100:05",
    *,
    ships: dict[str, int] | None = None,
    resources: Resources | None = None,
) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name="Home",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=40,
        fields_max=250,
        resources=resources or Resources(400_000, 300_000, 200_000, 150_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(800, 200),
        buildings={"b1": 10, "b2": 8, "b3": 10, "b4": 10, "b5": 8, "b8": 8, "b9": 8, "b10": 4},
        ships=dict(ships) if ships is not None else {"s1": 15, "s2": 30, "s3": 20, "s10": 10, "s11": 25},
        defense={},
    )


def _make_state(
    now_ts: float,
    *,
    planets: tuple[PlanetState, ...] | None = None,
    raid_targets: tuple[dict[str, object], ...] = (),
    raid_stats: dict[str, object] | None = None,
    fleet_alerts: tuple[FleetAlert, ...] = (),
    fleet_slots_max: int = 4,
    researches: dict[str, int] | None = None,
) -> GameState:
    eff_planets = planets or (_make_planet(),)
    rs = dict(raid_stats or {})
    if "fleet_slot_limits" not in rs:
        rs["fleet_slot_limits"] = {str(p.planet_id): fleet_slots_max for p in eff_planets}
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        active_planet_id=eff_planets[0].planet_id,
        planets=eff_planets,
        researches=researches or {"r4": 8, "r5": 8, "r6": 10, "r7": 8, "r12": 6},
        fleet_alerts=fleet_alerts,
        raid_targets=raid_targets,
        raid_stats=rs,
        timestamp=now_ts,
    )


def _new_bridge(dsn: str, td: Path, *, cfg: StrategyConfig | None = None) -> GameApiBridge:
    cfg_path = td / "strategy.json"
    save_strategy_config(cfg or StrategyConfig(), cfg_path)
    return GameApiBridge(
        debug_port=19998,
        novnc_url="http://127.0.0.1:19998",
        env_file=td / "no.env",
        log_dir=None,
        db_path=dsn,
        db_url=dsn,
        config_path=cfg_path,
        ensure_session_fn=lambda: None,
    )


def _act(
    kind: str,
    *,
    priority: str = "P1",
    planet_id: int = 101,
    coords: str = "02:100:05",
    target_name: str = "Target 02:100:09",
    reason: str = "routine action",
    executable_now: bool = True,
    target_id: int | None = None,
    target_level: int | None = None,
) -> PlannedAction:
    return PlannedAction(
        priority=priority,
        kind=kind,
        planet_id=planet_id,
        planet_coords=coords,
        target_id=target_id,
        target_level=target_level,
        target_name=target_name,
        reason=reason,
        executable_now=executable_now,
    )


def test_setting_spec_profiles_and_bridge_roundtrip(pg_dsn: str, tmp_path: Path) -> None:
    """`full_events_mode` defaults False, is never flipped by profiles, and round-trips via `update_config`."""
    spec = SETTING_SPEC_BY_KEY["full_events_mode"]
    assert spec.group == "runtime"
    assert spec.kind == "bool"
    assert spec.default is False
    assert "full_events_mode" not in SAFE_PROFILE_VALUES
    assert "full_events_mode" not in AUTONOMOUS_PROFILE_VALUES

    assert apply_profile_to_dict(asdict(StrategyConfig(full_events_mode=True)), "safe")["full_events_mode"] is True
    assert (
        apply_profile_to_dict(asdict(StrategyConfig(full_events_mode=True)), "autonomous")["full_events_mode"] is True
    )
    assert apply_profile_to_dict(asdict(StrategyConfig(full_events_mode=False)), "safe")["full_events_mode"] is False
    assert (
        apply_profile_to_dict(asdict(StrategyConfig(full_events_mode=False)), "autonomous")["full_events_mode"] is False
    )

    bridge = _new_bridge(pg_dsn, tmp_path, cfg=StrategyConfig(full_events_mode=False))
    try:
        assert bridge.ctx.strategy_config.full_events_mode is False
        res_on = bridge.handle_command({"command": "update_config", "config": {"full_events_mode": True}})
        assert res_on["ok"] is True
        assert bridge.ctx.strategy_config.full_events_mode is True
        reloaded = load_strategy_config(tmp_path / "strategy.json")
        assert reloaded.full_events_mode is True
        status_on = bridge.get_bot_control()
        assert status_on["strategy_config"]["full_events_mode"] is True
        dash_on = bridge.dashboard(refresh=False)
        assert dash_on["config"]["full_events_mode"] is True

        res_off = bridge.handle_command({"command": "update_config", "config": {"full_events_mode": False}})
        assert res_off["ok"] is True
        assert bridge.ctx.strategy_config.full_events_mode is False
        assert load_strategy_config(tmp_path / "strategy.json").full_events_mode is False
    finally:
        bridge.close()


def test_full_events_classifiers_weekly_and_seasonal_events() -> None:
    """Weekly rotation AND seasonal/special events (Christmas with `active_event=None`) are classified accurately."""
    now_ts = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc).timestamp()

    # Plain state with no weekly or special event
    plain_state = _make_state(
        now_ts,
        raid_targets=(
            {"coords": "02:100:08", "is_spacia": True, "owner": "Spacia"},
            {"coords": "02:100:09", "is_spacia": False, "owner": "InactiveBob", "is_inactive": True},
        ),
        raid_stats={"event_calendar": {"active_event": None}},
    )
    cfg_on = StrategyConfig(full_events_mode=True)

    assert has_active_fleet_special_event(plain_state, now_ts=now_ts) is False
    assert is_recycle_event_active(plain_state, cfg_on, now_ts=now_ts) is False

    spacia_atk = _act("ATTACK", target_name="Spacia 02:100:08", reason="Attack Spacia 02:100:08 (800k/h)")
    spacia_by_coord = _act("ATTACK", target_name="02:100:08", reason="Attack 02:100:08 (800k/h)")
    spacia_spy = _act("SPY", target_name="Spacia 02:100:08", reason="Send Spy probe (s10) to scout Spacia 02:100:08")
    alien_atk = _act("ALIEN_ATTACK", target_name="Alien wave", reason="Alien attack wave")
    alien_probe = _act("ALIEN_PROBE", target_name="Alien probe", reason="Alien wave probe")
    treasure_act = _act("RECYCLE", target_name="Treasure chest 02:100:07", reason="Collect Schatztruhe chest")
    normal_atk = _act("ATTACK", target_name="InactiveBob 02:100:09", reason="Attack InactiveBob 02:100:09 (900k/h)")
    normal_spy = _act("SPY", target_name="InactiveBob 02:100:09", reason="Send Spy probe (s10) to scout InactiveBob")
    normal_rec = _act("RECYCLE", target_name="02:100:11", reason="Recycle debris 02:100:11 (400k/h)")
    rubble_ev_rec = _act(
        "RECYCLE", target_name="02:100:11", reason="Rubblefields event: Recycle debris 02:100:11 (100k/h)"
    )

    assert is_full_events_priority_action(spacia_atk, state=plain_state, config=cfg_on, now_ts=now_ts) is True
    assert is_full_events_priority_action(spacia_by_coord, state=plain_state, config=cfg_on, now_ts=now_ts) is True
    assert is_full_events_priority_action(spacia_spy, state=plain_state, config=cfg_on, now_ts=now_ts) is True
    assert is_full_events_priority_action(alien_atk, state=plain_state, config=cfg_on, now_ts=now_ts) is True
    assert is_full_events_priority_action(alien_probe, state=plain_state, config=cfg_on, now_ts=now_ts) is True
    assert is_full_events_priority_action(treasure_act, state=plain_state, config=cfg_on, now_ts=now_ts) is True
    assert is_full_events_priority_action(rubble_ev_rec, state=plain_state, config=cfg_on, now_ts=now_ts) is True
    assert is_full_events_priority_action(normal_atk, state=plain_state, config=cfg_on, now_ts=now_ts) is False
    assert is_full_events_priority_action(normal_spy, state=plain_state, config=cfg_on, now_ts=now_ts) is False
    assert is_full_events_priority_action(normal_rec, state=plain_state, config=cfg_on, now_ts=now_ts) is False

    # Christmas Event active with event_calendar.active_event = None (signals: gifts_seen_ts / gift_o_mat / treasure_hunt)
    xmas_gifts_state = _make_state(
        now_ts,
        raid_stats={
            "event_calendar": {"active_event": None},
            "christmas_event": {"gifts_seen_ts": now_ts - 3600.0},
        },
    )
    assert has_active_fleet_special_event(xmas_gifts_state, now_ts=now_ts) is True
    assert is_recycle_event_active(xmas_gifts_state, cfg_on, now_ts=now_ts) is True
    assert is_full_events_priority_action(normal_rec, state=xmas_gifts_state, config=cfg_on, now_ts=now_ts) is True

    xmas_gom_state = _make_state(
        now_ts,
        raid_stats={
            "event_calendar": {"active_event": None},
            "christmas_event": {"gift_o_mat": {"state": "ready"}},
        },
    )
    assert has_active_fleet_special_event(xmas_gom_state, now_ts=now_ts) is True

    xmas_th_state = _make_state(
        now_ts,
        raid_stats={
            "event_calendar": {"active_event": None},
            "christmas_event": {"treasure_hunt": {"weekly_max": 300}},
        },
    )
    assert has_active_fleet_special_event(xmas_th_state, now_ts=now_ts) is True

    # Stale Christmas signal (>14d old) does NOT stay active
    stale_xmas_state = _make_state(
        now_ts,
        raid_stats={"christmas_event": {"gifts_seen_ts": now_ts - 20.0 * 86400.0}},
    )
    assert has_active_fleet_special_event(stale_xmas_state, now_ts=now_ts) is False

    # Non-fleet external promos (pioneer_path / mebula) are excluded; fleet seasonal special events are included
    promo_only = _make_state(
        now_ts,
        raid_stats={
            "special_events": [
                {"id": "pioneer_path", "active": True},
                {"id": "mebula_legends_launch_event", "active": True},
            ]
        },
    )
    assert has_active_fleet_special_event(promo_only, now_ts=now_ts) is False
    seasonal_ev = _make_state(
        now_ts,
        raid_stats={"special_events": [{"id": "christmas_event", "active": True}]},
    )
    assert has_active_fleet_special_event(seasonal_ev, now_ts=now_ts) is True

    # Word-boundary protection: player planets SANTAMARIA/Santana/GiftedPlayer do NOT false-positive
    assert is_special_event_fleet_action(_act("ATTACK", target_name="Santa flight 02:10:05")) is True
    assert is_special_event_fleet_action(_act("RECYCLE", target_name="Gift planet 02:10:05")) is True
    assert is_special_event_fleet_action(_act("ATTACK", target_name="Grumpel boss 02:10:05")) is True
    assert is_special_event_fleet_action(_act("ATTACK", target_name="SANTAMARIA 02:10:05")) is False
    assert is_special_event_fleet_action(_act("ATTACK", target_name="Santana 02:10:05")) is False
    assert is_special_event_fleet_action(_act("ATTACK", target_name="GiftedPlayer 02:10:05")) is False

    # Protected safety actions are NEVER held by Full Events
    assert is_protected_from_full_events_hold(_act("ESCAPE_FLIGHT", priority="P0", reason="Hostile escape")) is True
    assert is_protected_from_full_events_hold(_act("RECALL_FLEET", priority="P0", reason="Recall")) is True
    assert (
        is_protected_from_full_events_hold(_act("ESCAPE_FLIGHT", priority="P1", reason="[flush, standing save]"))
        is True
    )
    assert (
        is_protected_from_full_events_hold(
            _act("STATION", priority="P1", reason="[Colony escape reserve] station 5 s3")
        )
        is True
    )
    assert is_protected_from_full_events_hold(_act("TRANSPORT", priority="P1", reason="Hub convoy")) is False


def test_rubblefields_week_continues_past_100_clears_under_full_events() -> None:
    """On `EVENT_RUBBLEFIELDS` week, `full_events_mode=True` keeps recycling past 100 clears while preserving telemetry."""
    now_ts = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    rs: dict[str, object] = {
        "event_calendar": {
            "entries": [
                {
                    "slug": EVENT_RUBBLEFIELDS,
                    "name": "Rubblefields",
                    "start_date": "2026-12-01",
                    "end_date": "2026-12-08",
                    "active": True,
                }
            ]
        },
        "space_pass_status": {
            "read_ts": now_ts - 600.0,
            "tasks": [
                {
                    "name": "Recycle rubblefields",
                    "description": "Recycle 100 rubblefields",
                    "done": 100,
                    "goal": 100,
                    "free_collected": True,
                }
            ],
        },
        "rubble_event_progress": {"clears_since_space_pass_read": 20, "clears_in_window": 120},
    }

    st_off = resolve_rubblefields_event_state(rs, StrategyConfig(full_events_mode=False), now_ts=now_ts)
    assert st_off["event_active"] is True
    assert st_off["active"] is False
    assert st_off["full_events_override"] is False
    assert st_off["effective_done"] == 100
    assert st_off["remaining"] == 0

    st_on = resolve_rubblefields_event_state(rs, StrategyConfig(full_events_mode=True), now_ts=now_ts)
    assert st_on["event_active"] is True
    assert st_on["active"] is True
    assert st_on["full_events_override"] is True
    assert st_on["bypass_low_cap"] is True
    assert st_on["max_concurrent_slots"] == 0
    assert st_on["effective_done"] == 100
    assert st_on["remaining"] == 0
    assert st_on["goal"] == 100

    # End-to-end planner emits executable [Rubblefields event] RECYCLE past 100 clears and lifts slot cap > 2
    planet = _make_planet(101, "02:100:05", ships={"s11": 30, "s3": 10})
    rubble_targets = tuple(
        {
            "coords": f"02:100:{pos:02d}",
            "has_debris": True,
            "debris_pig_iron": 3000,
            "debris_metal": 2000,
            "debris_kryptonite": 1000,
            "debris_spice": 0,
            "debris_updated_ts": now_ts - 60.0,
            "last_seen": now_ts - 60.0,
        }
        for pos in (1, 2, 3, 4)
    )
    # Cross-galaxy distant rubblefield (>12h outbound) must still be guarded
    far_rubble = {
        "coords": "14:350:09",
        "has_debris": True,
        "debris_pig_iron": 5000,
        "debris_metal": 5000,
        "debris_kryptonite": 5000,
        "debris_spice": 0,
        "debris_updated_ts": now_ts - 60.0,
        "last_seen": now_ts - 60.0,
    }
    state = _make_state(
        now_ts,
        planets=(planet,),
        raid_targets=(*rubble_targets, far_rubble),
        raid_stats=dict(rs),
        fleet_slots_max=6,
    )
    cfg_ev = StrategyConfig(
        full_events_mode=True,
        allow_raids=True,
        allow_galaxy_scan=True,
        rubble_event_max_concurrent_slots=2,
        colony_escape_reserved_slots=1,
    )
    actions = plan_actions(state, config=cfg_ev, now_ts=now_ts)
    ev_recycles = [a for a in actions if a.kind == "RECYCLE" and a.reason.startswith("Rubblefields event:")]
    assert len(ev_recycles) >= 3
    assert all(a.executable_now for a in ev_recycles)
    assert all("14:350:09" not in a.target_name for a in ev_recycles)


def test_spacia_priority_and_sacred_invariants_under_full_events() -> None:
    """Spacia raids & re-spies win priority under Full Events while Bash 3/24h, >=1.4x, raid_risk, and no-s11 hold."""
    now_ts = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    # One hull pool with limited cargo ships (s3=20) and 2 usable non-escape slots (fleet_slots_max=3, 1 escape reserve)
    planet = _make_planet(
        101,
        "02:100:05",
        ships={"s1": 0, "s2": 0, "s3": 15, "s6": 20, "s10": 10, "s11": 20},
    )
    spacia_ok = {
        "coords": "02:100:08",
        "owner": "Spacia",
        "name": "Spacia",
        "is_spacia": True,
        "status_color": "white",
        "last_spied_ts": now_ts - 300.0,
        "resources": {"pig_iron": 250_000, "metal": 150_000, "kryptonite": 100_000, "spice": 50_000},
        "fleet": {},
        "defense": {},
    }
    rich_inactive = {
        "coords": "02:100:09",
        "owner": "RichInactive",
        "name": "Vault",
        "is_spacia": False,
        "is_inactive": True,
        "status_color": "yellow",
        "last_spied_ts": now_ts - 300.0,
        "resources": {"pig_iron": 900_000, "metal": 600_000, "kryptonite": 400_000, "spice": 200_000},
        "fleet": {},
        "defense": {},
    }
    # Shot-down probe Spacia: MUST stay blocked by raid_risk!
    spacia_shotdown = {
        "coords": "02:100:10",
        "owner": "Spacia",
        "name": "SpaciaHidden",
        "is_spacia": True,
        "status_color": "white",
        "last_spied_ts": now_ts - 300.0,
        "ships": False,
        "resources": {"pig_iron": 500_000, "metal": 500_000, "kryptonite": 500_000, "spice": 500_000},
        "fleet": {},
        "defense": {},
    }
    # Heavily defended Spacia: MUST stay blocked by safe combat >= 1.4x!
    spacia_defended = {
        "coords": "02:100:11",
        "owner": "Spacia",
        "name": "SpaciaFort",
        "is_spacia": True,
        "status_color": "white",
        "last_spied_ts": now_ts - 300.0,
        "resources": {"pig_iron": 500_000, "metal": 500_000, "kryptonite": 500_000, "spice": 500_000},
        "fleet": {"s12": 500},
        "defense": {"d6": 500},
    }
    # Bash-capped Spacia (already attacked 3 times in last 24h at tier 0): MUST stay blocked!
    spacia_bashed = {
        "coords": "02:100:12",
        "owner": "Spacia",
        "name": "SpaciaBashed",
        "is_spacia": True,
        "status_color": "white",
        "last_spied_ts": now_ts - 300.0,
        "resources": {"pig_iron": 500_000, "metal": 500_000, "kryptonite": 500_000, "spice": 500_000},
        "fleet": {},
        "defense": {},
    }
    # 1 previous attack on spacia_ok (bypasses 1/24h throttle while Bash 3/24h on spacia_bashed is still enforced!)
    raid_stats = {
        "history": [
            {"target_coords": "02:100:08", "attacked_ts": now_ts - 3600.0},
            {"target_coords": "02:100:12", "attacked_ts": now_ts - 7200.0},
            {"target_coords": "02:100:12", "attacked_ts": now_ts - 3600.0},
            {"target_coords": "02:100:12", "attacked_ts": now_ts - 1800.0},
        ],
        "spacia_multi_attack_supported": False,
    }
    state = _make_state(
        now_ts,
        planets=(planet,),
        raid_targets=(spacia_ok, rich_inactive, spacia_shotdown, spacia_defended, spacia_bashed),
        raid_stats=raid_stats,
        fleet_slots_max=2,  # 1 escape reserve + 1 usable slot!
    )
    cfg = StrategyConfig(
        full_events_mode=True,
        allow_raids=True,
        allow_galaxy_scan=True,
        colony_escape_reserved_slots=1,
    )
    actions = plan_actions(state, config=cfg, now_ts=now_ts)
    exec_attacks = [a for a in actions if a.kind == "ATTACK" and a.executable_now]
    assert exec_attacks, f"Expected executable Spacia attack, got: {actions}"
    # Spacia 02:100:08 wins the single usable slot ahead of richer inactive 02:100:09!
    assert "02:100:08" in exec_attacks[0].target_name
    # No Recyclers (s11) ever sent on ATTACK
    assert "s11" not in exec_attacks[0].reason.lower()
    # Sacred safety invariants block shotdown, defended, and 3/24h bash-capped Spacias
    all_atk_targets = " ".join(a.target_name for a in actions if a.kind == "ATTACK" and a.executable_now)
    assert "02:100:10" not in all_atk_targets
    assert "02:100:11" not in all_atk_targets
    assert "02:100:12" not in all_atk_targets

    # `allow_galaxy_scan=False` STILL holds Spacia SPY under Full Events
    spacia_stale = {**spacia_ok, "last_spied_ts": now_ts - 40_000.0}
    state_no_scan = _make_state(now_ts, planets=(planet,), raid_targets=(spacia_stale,), fleet_slots_max=4)
    actions_no_scan = plan_actions(
        state_no_scan,
        config=StrategyConfig(full_events_mode=True, allow_raids=True, allow_galaxy_scan=False),
        now_ts=now_ts,
    )
    spies_no_scan = [a for a in actions_no_scan if a.kind == "SPY"]
    assert all(not a.executable_now for a in spies_no_scan)


def test_complete_fleet_slot_priority_holds_non_events_and_protects_safety() -> None:
    """Full Events holds non-event fleets (including during Christmas Event), never holds safety, and sets slot_class=event."""
    now_ts = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    # Christmas Event active with event_calendar.active_event = None
    xmas_state = _make_state(
        now_ts,
        raid_stats={
            "event_calendar": {"active_event": None},
            "christmas_event": {"gifts_seen_ts": now_ts - 1800.0},
        },
        fleet_slots_max=4,
    )
    cfg_on = StrategyConfig(full_events_mode=True, slot_yardstick_enabled=True)
    cfg_off = StrategyConfig(full_events_mode=False, slot_yardstick_enabled=True)

    p0_esc = _act("ESCAPE_FLIGHT", priority="P0", reason="Hostile escape")
    standing_save = _act("ESCAPE_FLIGHT", priority="P1", reason="Standing save [flush, standing save]")
    p1_col_esc = _act("STATION", priority="P1", reason="[Colony escape reserve] station 5 s3")
    ev_rec = _act("RECYCLE", priority="P2", target_name="02:100:07", reason="Recycle debris (80k/h)")
    spacia_atk = _act("ATTACK", priority="P2", target_name="Spacia 02:100:08", reason="Attack Spacia (120k/h)")
    norm_tr = _act("TRANSPORT", priority="P1", target_name="Hub 02:100:01", reason="Hub convoy")
    norm_col = _act("COLONIZE", priority="P1", target_name="02:100:14", reason="Colonize slot")
    norm_st = _act("STATION", priority="P1", target_name="Colony 02:100:02", reason="Station cargo")
    norm_spy = _act("SPY", priority="P1", target_name="Inactive 02:100:09", reason="Scout inactive")
    norm_atk = _act("ATTACK", priority="P2", target_name="Inactive 02:100:09", reason="Attack Inactive (900k/h)")

    batch = [p0_esc, standing_save, p1_col_esc, ev_rec, spacia_atk, norm_tr, norm_col, norm_st, norm_spy, norm_atk]
    # 2 used, 4 max -> 2 free slots, 2 ready event actions (ev_rec + spacia_atk) => non-events MUST hold!
    held_on = keep_slots_for_large_raids(
        batch,
        used_by_pid={101: 2},
        max_by_pid={101: 4},
        state=xmas_state,
        full_events_mode=True,
        config=cfg_on,
        now_ts=now_ts,
    )
    by_label = {(a.kind, a.target_name, a.priority): a for a in held_on}
    assert by_label[("ESCAPE_FLIGHT", "Target 02:100:09", "P0")].executable_now is True
    assert by_label[("ESCAPE_FLIGHT", "Target 02:100:09", "P1")].executable_now is True
    assert by_label[("STATION", "Target 02:100:09", "P1")].executable_now is True
    assert by_label[("RECYCLE", "02:100:07", "P2")].executable_now is True
    assert by_label[("ATTACK", "Spacia 02:100:08", "P2")].executable_now is True
    for key in (
        ("TRANSPORT", "Hub 02:100:01", "P1"),
        ("COLONIZE", "02:100:14", "P1"),
        ("STATION", "Colony 02:100:02", "P1"),
        ("SPY", "Inactive 02:100:09", "P1"),
        ("ATTACK", "Inactive 02:100:09", "P2"),
    ):
        assert by_label[key].executable_now is False
        assert FULL_EVENTS_HOLD_MARKER in by_label[key].reason.lower()

    # With full_events_mode=False, NONE of them get FULL_EVENTS_HOLD_MARKER
    held_off = keep_slots_for_large_raids(
        batch, used_by_pid={101: 2}, max_by_pid={101: 4}, state=xmas_state, full_events_mode=False, config=cfg_off
    )
    assert all(FULL_EVENTS_HOLD_MARKER not in a.reason.lower() for a in held_off)

    # Standing-save slot helpers: Spacia SPY bypasses spy_cap, STILL enforces escape reserve & save_res!
    spacia_spy = _act("SPY", target_name="Spacia 02:100:08", reason="Scout Spacia 02:100:08")
    upd_spy, did_hold, inc_spy = apply_spy_slot_hold(
        spacia_spy,
        used_slots=2,
        max_slots=4,
        phys_max_slots=5,
        hold_target_label="escape",
        save_res=1,
        spy_only_res=True,
        res_spy_cfg=1,
        spy_used_here=1,  # spy_cap=1 already used!
        full_events_mode=True,
        state=xmas_state,
        config=cfg_on,
    )
    assert upd_spy.executable_now is True and did_hold is False and inc_spy is True

    # Standing-save reserve STILL blocks Spacia SPY when used_slots >= max_slots - save_res
    upd_save_blk, did_save_blk, _ = apply_spy_slot_hold(
        spacia_spy,
        used_slots=3,
        max_slots=4,
        phys_max_slots=5,
        hold_target_label="escape",
        save_res=1,
        spy_only_res=True,
        res_spy_cfg=1,
        spy_used_here=0,
        full_events_mode=True,
        state=xmas_state,
        config=cfg_on,
    )
    assert upd_save_blk.executable_now is False and did_save_blk is True

    # Non-save hold reason: Spacia ATTACK bypasses eff_res/tr_res/col_res/st_res, STILL enforces save_res
    assert (
        resolve_non_save_hold_reason(
            spacia_atk,
            used_slots=2,
            max_slots=4,
            phys_max_slots=5,
            hold_target_label="escape",
            eff_res=1,
            save_res=1,
            tr_res=1,
            col_res=1,
            st_res=1,
            state=xmas_state,
            full_events_mode=True,
            config=cfg_on,
        )
        is None
    )
    assert (
        resolve_non_save_hold_reason(
            spacia_atk,
            used_slots=3,
            max_slots=4,
            phys_max_slots=5,
            hold_target_label="escape",
            eff_res=0,
            save_res=1,
            tr_res=0,
            col_res=0,
            st_res=0,
            state=xmas_state,
            full_events_mode=True,
            config=cfg_on,
        )
        is not None
    )

    # Yardstick low_cap hold: event actions bypass low_cap when full_events_mode=True
    yard_state = _make_state(
        now_ts,
        raid_stats={
            "event_calendar": {"active_event": None},
            "christmas_event": {"gifts_seen_ts": now_ts - 1800.0},
            "slot_yardstick": {"colonies": {"101": {"R_hi": 500_000.0, "cap_active": True, "low_cap": 0}}},
        },
        fleet_slots_max=4,
    )
    out_yard, _ = apply_yardstick_low_cap_hold(
        yard_state, cfg_on, [ev_rec, spacia_atk], fleet_slot_limits={101: 4}, reserved_spy_by_pid={101: 0}
    )
    assert all(a.executable_now for a in out_yard)


def test_bridge_christmas_stats_telemetry_and_sweep_worker(pg_dsn: str, tmp_path: Path) -> None:
    """Bridge attaches `christmas_event` summary, tags event launches `slot_class='event'`, and steers sweeps."""
    now_ts = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    bridge = _new_bridge(
        pg_dsn,
        tmp_path,
        cfg=StrategyConfig(
            full_events_mode=True,
            allow_galaxy_scan=True,
            inactive_raid_stage="stage0",
            home_galaxy_sweeps_per_day=2,
        ),
    )
    try:
        # 1. Christmas event meta attached into base_rs only when signal is present
        empty_rs: dict[str, object] = {}
        attach_event_rubble_stats(bridge.ctx, empty_rs, now_ts=now_ts)
        assert "christmas_event" not in empty_rs

        save_christmas_event_meta(
            bridge.ctx,
            {
                "gifts_seen_ts": now_ts - 600.0,
                "gift_o_mat": {"state": "running", "ready_ts": now_ts + 3600.0},
                "treasure_hunt": {"weekly_max": 300, "weekly_collected": 45},
            },
            ts=now_ts,
        )
        sig_rs: dict[str, object] = {}
        attach_event_rubble_stats(bridge.ctx, sig_rs, now_ts=now_ts)
        assert "christmas_event" in sig_rs
        assert has_active_fleet_special_event({"raid_stats": sig_rs}, now_ts=now_ts) is True

        # 2. Fleet launch telemetry records slot_class="event" under full_events_mode=True
        state = _make_state(now_ts, raid_stats=sig_rs)
        spacia_atk = _act("ATTACK", priority="P2", target_name="Spacia 02:100:08", reason="Attack Spacia (100k/h)")
        exec_res = ExecutionResult(
            executed=True,
            dry_run=False,
            action=spacia_atk,
            message="Dispatched ATTACK s3=10 to 02:100:08",
        )
        tel_on = build_fleet_launch_telemetry(bridge.ctx, state, exec_res)
        assert tel_on is not None and tel_on["slot_class"] == "event"

        bridge.ctx.strategy_config = StrategyConfig(full_events_mode=False)
        tel_off = build_fleet_launch_telemetry(bridge.ctx, state, exec_res)
        assert tel_off is not None and tel_off["slot_class"] != "event"

        # 3. Background sweep worker: skips inactive_stage0; home before strategic on Rubblefields, else strategic first
        from unittest.mock import patch

        sw_state = {
            "next_inactive_refresh_due_ts": 0.0,
            "next_home_sweep_due_ts": 0.0,
            "last_sweep_completed_ts": 0.0,
        }
        bridge.ctx.strategy_config = StrategyConfig(
            full_events_mode=True,
            full_boost_enabled=True,
            allow_galaxy_scan=True,
            inactive_raid_stage="stage0",
            home_galaxy_sweeps_per_day=2,
        )
        bridge.ctx.last_state = _make_state(
            now_ts,
            raid_stats={
                "event_calendar": {
                    "entries": [
                        {
                            "slug": EVENT_SPACIA_RAID,
                            "name": "Spacia-Raid",
                            "start_date": "2026-12-01",
                            "end_date": "2026-12-08",
                            "active": True,
                        }
                    ]
                }
            },
        )
        with (
            patch(
                "backend.runtime.bridge._sweep_worker.query_stage0_inactive_refresh_plan_for_ctx",
                return_value={"refresh_count": 5},
            ),
            patch(
                "backend.runtime.bridge._sweep_worker.has_stale_home_systems_locked",
                return_value=True,
            ),
            patch(
                "backend.runtime.bridge._sweep_worker.sweep_debris_backlog_status_for_ctx",
                return_value={"paused": False},
            ),
            patch(
                "backend.runtime.bridge._sweep_worker.query_strategic_plan_for_ctx",
                return_value={"due_count": 3},
            ),
            patch(
                "backend.runtime.bridge._sweep_worker.has_overdue_strategic_sweep_locked",
                return_value=True,
            ),
            patch(
                "backend.runtime.bridge._sweep_worker.sweep_value_decision_for_ctx",
                return_value={"allow": True},
            ),
        ):
            # Non-rubble week: skips inactive_stage0 and chooses strategic ahead of home
            assert pick_due_worker_sweep_mode_locked(bridge.ctx, sw_state, now_ts=now_ts) == "strategic"

            # Rubblefields week: skips inactive_stage0 and chooses home ahead of strategic
            bridge.ctx.last_state = _make_state(
                now_ts,
                raid_stats={
                    "event_calendar": {
                        "entries": [
                            {
                                "slug": EVENT_RUBBLEFIELDS,
                                "name": "Rubblefields",
                                "start_date": "2026-12-01",
                                "end_date": "2026-12-08",
                                "active": True,
                            }
                        ]
                    }
                },
            )
            assert pick_due_worker_sweep_mode_locked(bridge.ctx, sw_state, now_ts=now_ts) == "home"

            # Full Events OFF: inactive_stage0 runs normally when due
            bridge.ctx.strategy_config = StrategyConfig(
                full_events_mode=False,
                full_boost_enabled=True,
                allow_galaxy_scan=True,
                inactive_raid_stage="stage0",
            )
            assert pick_due_worker_sweep_mode_locked(bridge.ctx, sw_state, now_ts=now_ts) == "inactive_stage0"
    finally:
        bridge.close()


def test_sorting_ai_rank_and_commander_pick_order() -> None:
    """Sort keys, hybrid dedupe, AI rank, and commander picks put ready events strictly after safety and ahead of normal ops."""
    now_ts = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    state = _make_state(
        now_ts,
        raid_stats={"christmas_event": {"gifts_seen_ts": now_ts - 300.0}},
    )

    p0_esc = _act("ESCAPE_FLIGHT", priority="P0", reason="Hostile escape")
    p1_save = _act("ESCAPE_FLIGHT", priority="P1", reason="Standing save [flush, standing save]")
    p1_col_esc = _act("STATION", priority="P1", reason="[Colony escape reserve] station 5 s3")
    p1_bf = _act("THROTTLE_BUILDING", priority="P1", reason="Negative energy — throttle Blast furnace")
    ev_spacia = _act("ATTACK", priority="P2", target_name="Spacia 02:100:08", reason="Attack Spacia (150,000 res/h)")
    ev_rec = _act("RECYCLE", priority="P2", target_name="02:100:07", reason="Recycle debris (100,000 res/h)")
    norm_tr = _act("TRANSPORT", priority="P1", target_name="Hub 02:100:01", reason="Hub convoy")
    norm_atk = _act("ATTACK", priority="P2", target_name="Inactive 02:100:09", reason="Attack Inactive (950,000 res/h)")
    norm_bld = _act("BUILD", priority="P1", target_name="Pig iron mine Lv 20", reason="Routine build")
    norm_ship = _act("BUILD_SHIP", priority="P2", target_name="Small transporter x5", reason="Shipyard order")

    # 1. full_events_sort_override + fleet_action_sort_key + plan_band_sort_key
    assert full_events_sort_override(p1_col_esc, state=state) is not None
    assert full_events_sort_override(ev_spacia, state=state) is not None
    assert full_events_sort_override(norm_tr, state=state) is None

    mixed = [norm_ship, norm_bld, norm_atk, norm_tr, ev_rec, ev_spacia, p1_col_esc, p1_save, p0_esc]
    by_fleet = sorted(mixed, key=lambda a: fleet_action_sort_key(a, state=state, full_events_mode=True))
    assert by_fleet[0] is p0_esc
    assert by_fleet.index(p1_save) < by_fleet.index(ev_spacia)
    assert by_fleet.index(p1_col_esc) < by_fleet.index(ev_spacia)
    assert by_fleet.index(ev_spacia) < by_fleet.index(ev_rec)
    assert by_fleet.index(ev_rec) < by_fleet.index(norm_tr)
    assert by_fleet.index(ev_rec) < by_fleet.index(norm_bld)
    assert by_fleet.index(ev_rec) < by_fleet.index(norm_atk)

    by_band = sorted(mixed, key=lambda a: plan_band_sort_key(a, state=state, full_events_mode=True))
    assert by_band[0] is p0_esc
    assert by_band.index(ev_spacia) < by_band.index(norm_tr)
    assert by_band.index(ev_rec) < by_band.index(norm_bld)

    # 2. dedupe_and_sort_hybrid_actions
    hybrid = dedupe_and_sort_hybrid_actions(
        state,
        [norm_bld, norm_tr, norm_atk, ev_rec, ev_spacia, p1_col_esc, p0_esc],
        full_events_mode=True,
    )
    hybrid_tags = [(a.kind, a.target_name, a.priority) for a in hybrid]
    assert hybrid_tags[0] == ("ESCAPE_FLIGHT", "Target 02:100:09", "P0")
    assert hybrid_tags.index(("STATION", "Target 02:100:09", "P1")) < hybrid_tags.index(
        ("ATTACK", "Spacia 02:100:08", "P2")
    )
    assert hybrid_tags.index(("ATTACK", "Spacia 02:100:08", "P2")) < hybrid_tags.index(
        ("TRANSPORT", "Hub 02:100:01", "P1")
    )
    assert hybrid_tags.index(("RECYCLE", "02:100:07", "P2")) < hybrid_tags.index(("BUILD", "Pig iron mine Lv 20", "P1"))

    # 3. ai_tick_rank_key: safety < event < normal ops
    k_p0 = ai_tick_rank_key(p0_esc, set(), state=state, full_events_mode=True)
    k_bf = ai_tick_rank_key(p1_bf, set(), state=state, full_events_mode=True)
    k_col_esc = ai_tick_rank_key(p1_col_esc, set(), state=state, full_events_mode=True)
    k_ev_sp = ai_tick_rank_key(ev_spacia, set(), state=state, full_events_mode=True)
    k_ev_rec = ai_tick_rank_key(ev_rec, set(), state=state, full_events_mode=True)
    k_tr = ai_tick_rank_key(norm_tr, set(), state=state, full_events_mode=True)
    k_atk = ai_tick_rank_key(norm_atk, set(), state=state, full_events_mode=True)
    k_bld = ai_tick_rank_key(norm_bld, set(), state=state, full_events_mode=True)
    assert k_p0 < k_bf < k_col_esc < k_ev_sp < k_ev_rec < k_tr
    assert k_ev_rec < k_atk and k_ev_rec < k_bld

    # 4. Commander pick_next_ready_action (both heuristic & AI modes) + finalize_tick_next_action
    assert full_events_heuristic_pick_group(p1_col_esc, state=state) < full_events_heuristic_pick_group(
        ev_spacia, state=state
    )
    assert full_events_heuristic_pick_group(ev_spacia, state=state) < full_events_heuristic_pick_group(
        norm_tr, state=state
    )

    non_p0 = [norm_bld, norm_tr, norm_atk, ev_spacia]
    assert (
        pick_next_ready_action(non_p0, set(), set(), is_ai_planner=False, state=state, full_events_mode=True)
        is ev_spacia
    )
    assert (
        pick_next_ready_action(non_p0, set(), set(), is_ai_planner=True, state=state, full_events_mode=True)
        is ev_spacia
    )
    # P0 escape still wins over event fleet in both modes
    assert (
        pick_next_ready_action(
            [ev_spacia, p0_esc], set(), set(), is_ai_planner=False, state=state, full_events_mode=True
        )
        is p0_esc
    )
    # Standing save still wins over event fleet
    assert (
        pick_next_ready_action(
            [ev_spacia, p1_save], set(), set(), is_ai_planner=True, state=state, full_events_mode=True
        )
        is p1_save
    )
    # Full Events OFF preserves original order (norm_bld first in heuristic mode)
    assert (
        pick_next_ready_action(non_p0, set(), set(), is_ai_planner=False, state=state, full_events_mode=False)
        is norm_bld
    )

    # hold_busy_fleet_slots re-sort respects Full Events priority on non-busy planet
    other_ev = _act("ATTACK", priority="P2", planet_id=102, target_name="Spacia 02:100:08", reason="Attack Spacia")
    held_busy = hold_busy_fleet_slots(
        [norm_tr, other_ev],
        {101: 60.0},
        re_sort_priority=True,
        state=state,
        full_events_mode=True,
    )
    assert held_busy[0] is other_ev and held_busy[1].executable_now is False

    # finalize_tick_next_action respects full_events_mode
    nxt = finalize_tick_next_action(state, non_p0, None, after_live=False, is_ai_planner=False, full_events_mode=True)
    assert nxt is ev_spacia
