"""Wakeup timer computation and `/bot_status` control snapshot parsing."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
import time

from backend.core.action_priority import is_high_value_action
from backend.core.escape_recall import (
    ESCAPE_RECALL_CONFIRM_MIN_GAP_SECONDS,
    ESCAPE_RECALL_CONFIRM_PENDING_META_KEY,
)
from backend.core.gate_probation import (
    has_probation_hold_marker,
    is_coords_hostile_probation_overridden,
    parse_bot_ctrl_boot_fields,
    parse_bot_ctrl_probation_fields,
    resolve_snapshot_boot_ts,
    resolve_snapshot_cleared_ts,
)
from backend.core.hostile_alerts import ENEMY_SPY_WATCH_UNTIL_META_KEY, is_enemy_spy_alert
from backend.core.model import FleetAlert, GameState
from backend.core.planet_switch_hold import parse_planet_switch_hold_active
from backend.runtime.commander._escape_retry import (
    FAST_ESCAPE_MIN_SECONDS,
    collect_escape_fuel_shortfall_waits,
    collect_queue_waits,
)
from backend.runtime.commander._escape_retry import (
    parse_queue_timer_seconds as parse_queue_timer_seconds,
)
from backend.runtime.commander._types import (
    BotControlSnapshot,
    CommanderConfigLike,
    GameStateCmdLike,
    PlannedActionCmdLike,
)
from backend.runtime.commander.errors import (
    is_captcha_error,
    safe_cmd_int,
    safe_cmd_str,
    safe_finite_float,
)

_INT_KEY_RE = re.compile(r"-?\d{1,18}", re.ASCII)


def _parse_int_float_map(
    raw: object,
    *,
    positive_only: bool = False,
) -> dict[int, float] | None:
    if not isinstance(raw, Mapping):
        return None
    parsed: dict[int, float] = {}
    for key, val in raw.items():
        fv = safe_finite_float(val)
        if fv is None or (positive_only and fv <= 0.0):
            continue
        if isinstance(key, int) and not isinstance(key, bool):
            if abs(key).bit_length() <= 64:
                parsed[key] = fv
        else:
            ks = safe_cmd_str(key).strip()
            if _INT_KEY_RE.fullmatch(ks):
                parsed[int(ks)] = fv
    return parsed


def _parse_str_float_map(raw: object) -> dict[str, float] | None:
    if not isinstance(raw, Mapping):
        return None
    parsed: dict[str, float] = {}
    for key, val in raw.items():
        fv = safe_finite_float(val)
        if fv is not None:
            parsed[safe_cmd_str(key)] = fv
    return parsed


def _resolve_galaxy_scan_blocking(
    bot_ctrl: Mapping[str, object],
    strategy_cfg: CommanderConfigLike,
    *,
    run_loop: bool,
    effective_live: bool,
) -> bool:
    if "galaxy_scan_blocking" in bot_ctrl:
        raw_blocking = bool(bot_ctrl.get("galaxy_scan_blocking"))
    else:
        raw_sweep = bot_ctrl.get("galaxy_sweep")
        sweep_active = bool(bot_ctrl.get("galaxy_sweep_in_progress")) or (
            isinstance(raw_sweep, Mapping) and bool(raw_sweep.get("in_progress"))
        )
        raw_blocking = sweep_active and bool(strategy_cfg.galaxy_scan_block_other_actions)
    return raw_blocking and not bool(bot_ctrl.get("p0_escape_flight_ready", False)) and (run_loop or effective_live)


def parse_bot_control_snapshot(
    bot_ctrl: Mapping[str, object],
    strategy_cfg: CommanderConfigLike,
    *,
    run_loop: bool,
    effective_live: bool,
) -> BotControlSnapshot:
    """Decode `/bot_status` payload into a typed ``BotControlSnapshot``."""
    captcha_blocked = is_captcha_error(bot_ctrl.get("captcha_message"), bot_ctrl=bot_ctrl)
    captcha_message = safe_cmd_str(
        bot_ctrl.get("captcha_message"),
        "CAPTCHA / anti-bot challenge active",
    )
    login_blocked = bool(bot_ctrl.get("login_blocked"))
    login_message = safe_cmd_str(
        bot_ctrl.get("login_message"),
        "Log in / join universe in the browser, then Resume.",
    )
    paused = bool(bot_ctrl.get("paused"))
    resuming_from_gate = bool(bot_ctrl.get("resuming_from_gate"))
    galaxy_blocking = _resolve_galaxy_scan_blocking(
        bot_ctrl,
        strategy_cfg,
        run_loop=run_loop,
        effective_live=effective_live,
    )
    override_raw = bot_ctrl.get("mode_override")
    mode_override = override_raw if isinstance(override_raw, str) and override_raw in ("live", "dry-run") else None

    raw_mq = bot_ctrl.get("manual_queue")
    manual_queue = [x for x in raw_mq if isinstance(x, Mapping)] if isinstance(raw_mq, list) else None
    raw_tm = bot_ctrl.get("transmitter_status")
    transmitter_status = {str(k): v for k, v in raw_tm.items()} if isinstance(raw_tm, Mapping) else None
    raw_bu = bot_ctrl.get("building_upgrades")
    building_upgrades = {str(k): v for k, v in raw_bu.items()} if isinstance(raw_bu, Mapping) else None
    raw_synth = bot_ctrl.get("synth_status")
    synth_status = {str(k): v for k, v in raw_synth.items()} if isinstance(raw_synth, Mapping) else None
    raw_alien = bot_ctrl.get("alien_status")
    alien_status = {str(k): v for k, v in raw_alien.items()} if isinstance(raw_alien, Mapping) else None
    raw_merchant = bot_ctrl.get("merchant_status")
    merchant_status = {str(k): v for k, v in raw_merchant.items()} if isinstance(raw_merchant, Mapping) else None
    raw_sp = bot_ctrl.get("space_pass_status")
    space_pass_status = {str(k): v for k, v in raw_sp.items()} if isinstance(raw_sp, Mapping) else None
    raw_spec = bot_ctrl.get("specialization")
    specialization_status = {str(k): v for k, v in raw_spec.items()} if isinstance(raw_spec, Mapping) else None
    raw_scfg = bot_ctrl.get("strategy_config")
    strategy_config_raw = raw_scfg if isinstance(raw_scfg, Mapping) else None
    raw_br = bot_ctrl.get("browser_restart")
    browser_restart = {str(k): v for k, v in raw_br.items()} if isinstance(raw_br, Mapping) else None
    br_in_progress = bool(bot_ctrl.get("browser_restart_in_progress", False)) or bool(
        browser_restart is not None and browser_restart.get("in_progress")
    )
    cleared_ts, sec_since_clear, gate_probation = parse_bot_ctrl_probation_fields(bot_ctrl)
    api_boot_ts, sec_since_boot = parse_bot_ctrl_boot_fields(bot_ctrl)
    hold_active, hold_kind, hold_rem = parse_planet_switch_hold_active(bot_ctrl)

    raw_home_age = safe_finite_float(bot_ctrl.get("seconds_since_last_valid_home_observation"))
    home_obs_age_s = raw_home_age if raw_home_age is not None and raw_home_age >= 0.0 else None

    return BotControlSnapshot(
        captcha_blocked=captcha_blocked,
        captcha_message=captcha_message,
        login_blocked=login_blocked,
        login_message=login_message,
        paused=paused,
        resuming_from_gate=resuming_from_gate,
        galaxy_scan_blocking=galaxy_blocking,
        mode_override=mode_override,
        scanned_systems=_parse_str_float_map(bot_ctrl.get("scanned_systems")),
        throttle_cooldowns=_parse_int_float_map(bot_ctrl.get("throttle_cooldowns"), positive_only=False),
        economy_sync_timestamps=_parse_int_float_map(bot_ctrl.get("economy_sync_timestamps"), positive_only=False),
        fleet_slot_cooldowns=_parse_int_float_map(bot_ctrl.get("fleet_slot_cooldowns"), positive_only=True),
        manual_queue=manual_queue,
        transmitter_status=transmitter_status,
        building_upgrades=building_upgrades,
        synth_status=synth_status,
        alien_status=alien_status,
        merchant_status=merchant_status,
        space_pass_status=space_pass_status,
        specialization_status=specialization_status,
        strategy_config_raw=strategy_config_raw,
        enemy_spy_watch_active=bool(bot_ctrl.get("enemy_spy_watch_active", False)),
        seconds_since_last_valid_home_observation=home_obs_age_s,
        home_observation_known="seconds_since_last_valid_home_observation" in bot_ctrl,
        browser_restart_in_progress=br_in_progress,
        browser_restart=browser_restart,
        last_gate_cleared_ts=cleared_ts,
        seconds_since_gate_cleared=sec_since_clear,
        api_boot_ts=api_boot_ts,
        seconds_since_api_boot=sec_since_boot,
        gate_probation=gate_probation,
        stale_resume_observe_only=bool(bot_ctrl.get("stale_resume_observe_only", False)),
        stale_resume_awaiting_fresh_plan=bool(bot_ctrl.get("stale_resume_awaiting_fresh_plan", False)),
        planet_switch_hold_active=hold_active,
        planet_switch_hold_kind=hold_kind,
        planet_switch_hold_remaining_seconds=hold_rem,
        p0_escape_flight_ready=bool(bot_ctrl.get("p0_escape_flight_ready", False)),
    )


def resolve_snapshot_last_gate_cleared_ts(snapshot: BotControlSnapshot, *, now_ts: float | None = None) -> float | None:
    """Resolve `last_gate_cleared_ts` from snapshot fields or `seconds_since_gate_cleared`."""
    return resolve_snapshot_cleared_ts(
        snapshot.last_gate_cleared_ts, snapshot.seconds_since_gate_cleared, snapshot.gate_probation, now_ts=now_ts
    )


def resolve_snapshot_api_boot_ts(snapshot: BotControlSnapshot, *, now_ts: float | None = None) -> float | None:
    """Resolve `api_boot_ts` from snapshot fields or `seconds_since_api_boot`."""
    return resolve_snapshot_boot_ts(
        snapshot.api_boot_ts, snapshot.seconds_since_api_boot, snapshot.gate_probation, now_ts=now_ts
    )


HIGH_VALUE_WAKE_SECONDS: float = 30.0
FILLER_WAKE_SECONDS: float = 60.0
QUIET_FILLER_WAKE_SECONDS: float = 300.0
IDLE_WAKE_MIN_SECONDS: float = 300.0
ENEMY_SPY_WATCH_WAKE_MAX_SECONDS: float = 57.0


def _is_enemy_spy_watch_active(state: GameStateCmdLike | None, *, flag: bool = False) -> bool:
    if flag:
        return True
    if state is None:
        return False
    if any(isinstance(fa, FleetAlert) and is_enemy_spy_alert(fa) for fa in (state.fleet_alerts or ())):
        return True
    if isinstance(state, GameState) and isinstance(rs := state.raid_stats, Mapping):
        until = safe_finite_float(rs.get(ENEMY_SPY_WATCH_UNTIL_META_KEY))
        if until is not None and until > 0.0:
            st_ts = safe_finite_float(state.timestamp)
            wall = time.time()
            eff_now = st_ts if (st_ts is not None and st_ts > 0.0 and abs(st_ts - wall) > 300.0) else wall
            return until > eff_now
    return False


def _is_escape_recall_confirm_pending(state: GameStateCmdLike | None) -> bool:
    if isinstance(state, GameState) and isinstance(rs := state.raid_stats, Mapping):
        return bool(rs.get(ESCAPE_RECALL_CONFIRM_PENDING_META_KEY))
    return False


def _apply_spy_watch_cap(wake_s: float, reason: str, *, active: bool) -> tuple[float, str]:
    if not active or wake_s <= ENEMY_SPY_WATCH_WAKE_MAX_SECONDS:
        return wake_s, reason
    return ENEMY_SPY_WATCH_WAKE_MAX_SECONDS, f"{reason} [enemy SPY 2h watch <=60s]"


def _executed_spy_tier(outcomes: Sequence[Mapping[str, object]]) -> str:
    found_any = False
    for out in outcomes:
        if not isinstance(out, Mapping) or not bool(out.get("executed")):
            continue
        cmd_s = safe_cmd_str(out.get("command")).lower()
        act_m = out.get("action")
        kind_s = safe_cmd_str(act_m.get("kind") if isinstance(act_m, Mapping) else "").upper()
        if cmd_s != "spy" and kind_s != "SPY":
            continue
        found_any = True
        rsn_l = safe_cmd_str(act_m.get("reason") if isinstance(act_m, Mapping) else "").lower()
        if "pre-raid" in rsn_l or "safety spy" in rsn_l or "tutorial spy" in rsn_l:
            return "high"
    return "filler" if found_any else ""


def compute_next_wakeup_seconds(
    state: GameStateCmdLike | None,
    next_action: PlannedActionCmdLike | None,
    outcomes: Sequence[Mapping[str, object]] = (),
    *,
    min_interval_s: float = 120.0,
    max_idle_s: float = 900.0,
    fleet_slot_cooldowns: Mapping[int, float] | None = None,
    quiet_hours_active: bool = False,
    enemy_spy_watch_active: bool = False,
    gate_probation_active: bool = False,
) -> tuple[float, str]:
    """Compute dynamic wake seconds: 30s high-value, 60s filler (300s quiet/probation), 300-900s idle (<=60s SPY watch)."""
    spy_watch = _is_enemy_spy_watch_active(state, flag=enemy_spy_watch_active)
    wake_s, wake_reason = _compute_base_wakeup_seconds(
        state,
        next_action,
        outcomes,
        min_interval_s=min_interval_s,
        max_idle_s=max_idle_s,
        fleet_slot_cooldowns=fleet_slot_cooldowns,
        quiet_hours_active=quiet_hours_active,
        gate_probation_active=gate_probation_active,
    )
    wake_s, wake_reason = _apply_spy_watch_cap(wake_s, wake_reason, active=spy_watch)
    if _is_escape_recall_confirm_pending(state) and wake_s > ESCAPE_RECALL_CONFIRM_MIN_GAP_SECONDS:
        return ESCAPE_RECALL_CONFIRM_MIN_GAP_SECONDS, f"{wake_reason} [P0 escape recall confirm <=30s]"
    return wake_s, wake_reason


def _compute_base_wakeup_seconds(
    state: GameStateCmdLike | None,
    next_action: PlannedActionCmdLike | None,
    outcomes: Sequence[Mapping[str, object]] = (),
    *,
    min_interval_s: float = 120.0,
    max_idle_s: float = 900.0,
    fleet_slot_cooldowns: Mapping[int, float] | None = None,
    quiet_hours_active: bool = False,
    gate_probation_active: bool = False,
) -> tuple[float, str]:
    floor_s = max(0.01, float(min_interval_s))
    cap_s = max(floor_s, float(max_idle_s))

    slot_busy_seen = False
    for out in outcomes:
        if not isinstance(out, Mapping) or bool(out.get("executed")):
            continue
        out_msg_l = safe_cmd_str(out.get("message", "")).lower()
        if (
            "no ship input fields found on internalfleet" in out_msg_l
            or "nofleet" in out_msg_l
            or "fleet slots busy" in out_msg_l
        ):
            slot_busy_seen = True

    if next_action is not None and next_action.executable_now:
        t_lbl = safe_cmd_str(next_action.target_name, next_action.kind)
        if is_high_value_action(next_action):
            return min(floor_s, HIGH_VALUE_WAKE_SECONDS), f"high-value batch ({next_action.kind}: {t_lbl})"
        slow_prob = gate_probation_active and not is_coords_hostile_probation_overridden(
            state, next_action.planet_id, next_action.planet_coords
        )
        if quiet_hours_active or slow_prob:
            prefix = "quiet-hours filler" if quiet_hours_active else "post-gate probation filler"
            return min(cap_s, max(floor_s, QUIET_FILLER_WAKE_SECONDS)), f"{prefix} ({next_action.kind}: {t_lbl})"
        return min(floor_s, FILLER_WAKE_SECONDS), f"filler batch ({next_action.kind}: {t_lbl})"

    spy_tier = _executed_spy_tier(outcomes)
    if spy_tier == "high":
        return min(floor_s, HIGH_VALUE_WAKE_SECONDS), "awaiting pre-raid spy report"
    if spy_tier == "filler":
        if quiet_hours_active or gate_probation_active:
            lbl = "quiet-hours spy report wake" if quiet_hours_active else "post-gate probation spy report wake"
            return min(cap_s, max(floor_s, QUIET_FILLER_WAKE_SECONDS)), lbl
        return min(floor_s, FILLER_WAKE_SECONDS), "awaiting spy report & next batch"

    cand_waits: list[tuple[float, str]] = []
    fast_waits, fuel_shortfall_seen = collect_escape_fuel_shortfall_waits(state, outcomes)
    fsc_vals = [
        fv for v in (fleet_slot_cooldowns or {}).values() if (fv := safe_finite_float(v)) is not None and fv > 0.0
    ]
    if slot_busy_seen or fsc_vals:
        slot_s = min(fsc_vals) + 2.0 if fsc_vals else max(floor_s, 90.0)
        cand_waits.append((slot_s, "fleet slot cooldown / returning ships"))

    if next_action is not None:
        t_lbl = safe_cmd_str(next_action.target_name, next_action.kind)
        if "[Hold: fleet slots busy / returning]" in safe_cmd_str(next_action.reason):
            if next_action.kind == "ESCAPE_FLIGHT" and fsc_vals:
                fast_waits.append((max(FAST_ESCAPE_MIN_SECONDS, min(fsc_vals) + 2.0), f"escape slot freeing ({t_lbl})"))
            else:
                cand_waits.append((max(floor_s, 90.0), f"fleet slots returning ({t_lbl})"))
        else:
            w_sec = safe_finite_float(next_action.wait_seconds)
            if w_sec is not None and w_sec > 0.0:
                if next_action.kind == "ESCAPE_FLIGHT":
                    fast_waits.append(
                        (max(FAST_ESCAPE_MIN_SECONDS, w_sec + 2.0), f"escape fuel/retry timer for {t_lbl}")
                    )
                else:
                    cand_waits.append((w_sec + 2.0, f"build/resource timer for {t_lbl}"))

    if state is not None:
        collect_queue_waits(
            state, fuel_shortfall_seen=fuel_shortfall_seen, cand_waits=cand_waits, fast_waits=fast_waits
        )

    best_cand_eff: float | None = None
    best_cand_reason = ""
    if cand_waits:
        best_s, best_cand_reason = min(cand_waits, key=lambda item: item[0])
        best_cand_eff = min(max(floor_s, best_s), cap_s)
    if fast_waits:
        best_fast_s, best_fast_reason = min(fast_waits, key=lambda item: item[0])
        fast_eff = min(max(FAST_ESCAPE_MIN_SECONDS, best_fast_s), cap_s)
        if best_cand_eff is None or fast_eff <= best_cand_eff:
            return fast_eff, best_fast_reason
    if best_cand_eff is not None:
        return best_cand_eff, best_cand_reason
    if gate_probation_active or (next_action is not None and has_probation_hold_marker(next_action.reason)):
        return min(cap_s, max(floor_s, IDLE_WAKE_MIN_SECONDS)), "idle (post-gate probation)"
    return min(cap_s, max(floor_s, IDLE_WAKE_MIN_SECONDS)), "idle (nothing ready)"


def resolve_wake_bounds(
    strategy_cfg: CommanderConfigLike, *, has_cli_interval: bool, cli_interval_s: float
) -> tuple[float, float]:
    """Compute effective `(min_interval_s, max_idle_s)` from CLI override or resolved `strategy_cfg`."""
    cfg_batch_s = max(5.0, min(86400.0, float(safe_cmd_int(strategy_cfg.action_batch_interval_seconds, 120))))
    eff_min_s = cli_interval_s if has_cli_interval else cfg_batch_s
    return eff_min_s, (eff_min_s if (has_cli_interval and cli_interval_s < 5.0) else max(eff_min_s, 900.0))
