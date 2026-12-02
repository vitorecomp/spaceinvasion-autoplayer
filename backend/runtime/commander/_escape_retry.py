"""Commander mid-batch escape retry tracking and fast fuel/landing wakeup helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import re
from typing import Protocol, runtime_checkable

from backend.core.action_priority import action_value_tier
from backend.core.coercion import parse_game_int
from backend.core.config import StrategyConfig
from backend.core.hostile_alerts import is_hostile_attack_alert
from backend.core.model import GameState, PlanetState, PlannedAction, QueueJob
from backend.runtime.commander._batch_deduct import apply_compact_state_delta
from backend.runtime.commander._executor_hostile import should_reserve_raid as should_reserve_raid
from backend.runtime.commander._executor_plan import (
    ActionDedupKey,
    action_dedup_key,
    decode_matching_state,
    next_build_streak,
)
from backend.runtime.commander._types import (
    FLEET_ACTION_KINDS,
    PARALLEL_BUILD_KINDS,
    CommanderApiLike,
    GameStateCmdLike,
)
from backend.runtime.commander.errors import safe_cmd_int, safe_cmd_str, safe_finite_float

_STATUS_RECOMPUTE_KEYS: tuple[str, ...] = (
    "building_upgrades",
    "transmitter_status",
    "alien_status",
    "merchant_status",
    "space_pass_status",
    "specialization",
)

FAST_ESCAPE_MIN_SECONDS: float = 1.0
_FUEL_NEED_RE = re.compile(r"\bneed\s+([0-9][0-9.,]*)", re.IGNORECASE | re.ASCII)
_OUTCOME_MISSING_RE = re.compile(r"\bmissing\s+([0-9][0-9.,]*)", re.IGNORECASE | re.ASCII)
_QUEUE_HMS_RE = re.compile(r"\b(\d{1,3}):(\d{2}):(\d{2})\b", re.ASCII)
_QUEUE_UNIT_RE = re.compile(
    r"(?:(\d+)\s*h\s*)?(?:(\d+)\s*m(?:in)?\s*)?(\d+)\s*s\b",
    re.IGNORECASE | re.ASCII,
)


@runtime_checkable
class _FinishTsQueueJob(Protocol):
    @property
    def finish_ts(self) -> float | None: ...


def parse_queue_timer_seconds(text: str) -> float | None:
    """Parse ``HH:MM:SS`` or ``Xh Ym Zs`` countdown text into seconds."""
    if not text:
        return None
    m_hms = _QUEUE_HMS_RE.search(text)
    if m_hms:
        return float(int(m_hms.group(1)) * 3600 + int(m_hms.group(2)) * 60 + int(m_hms.group(3)))
    m_u = _QUEUE_UNIT_RE.search(text)
    if m_u:
        hours = int(m_u.group(1) or 0)
        mins = int(m_u.group(2) or 0)
        secs = int(m_u.group(3) or 0)
        total = float(hours * 3600 + mins * 60 + secs)
        return total if total > 0.0 else None
    return None


def _planet_mobile_ships_and_spice(state: GameStateCmdLike, planet_id: int) -> tuple[int, int]:
    for planet in state.planets or ():
        if safe_cmd_int(planet.planet_id, 0) == planet_id:
            mob = 0
            if isinstance(planet, PlanetState):
                for sk, cnt in (planet.ships or {}).items():
                    if str(sk).strip().lower() != "s9":
                        mob += max(0, safe_cmd_int(cnt, 0))
            return mob, max(0, safe_cmd_int(planet.resources.spice, 0))
    return 0, 0


def _extract_escape_shortfall_need(res_dict: Mapping[str, object]) -> int:
    for box_key in ("inspection", "details"):
        box = res_dict.get(box_key)
        if isinstance(box, Mapping) and isinstance(sf := box.get("fuel_shortfall"), Mapping):
            nf = safe_cmd_int(sf.get("need_fuel"), 0)
            if nf > 0:
                return nf
    msg_s = safe_cmd_str(res_dict.get("message", ""))
    if m_n := _FUEL_NEED_RE.search(msg_s):
        return max(0, parse_game_int(m_n.group(1)))
    return 0


def unlock_escape_retry_keys(
    escape_attempts: dict[int, tuple[ActionDedupKey, int, int, int, bool]],
    state: GameStateCmdLike,
    attempted_keys: set[ActionDedupKey],
) -> None:
    """Unlock previously aborted ``ESCAPE_FLIGHT`` dedup keys when new ships land or fuel arrives."""
    for pid, (dkey, prev_ships, prev_spice, need_fuel, prev_exec) in list(escape_attempts.items()):
        cur_ships, cur_spice = _planet_mobile_ships_and_spice(state, pid)
        landed_new = cur_ships > prev_ships
        fuel_ready = not prev_exec and (
            (need_fuel > 0 and cur_spice >= need_fuel) or (need_fuel == 0 and cur_spice > prev_spice)
        )
        if landed_new or fuel_ready:
            attempted_keys.discard(dkey)
            escape_attempts.pop(pid, None)


def record_escape_attempt(
    escape_attempts: dict[int, tuple[ActionDedupKey, int, int, int, bool]],
    ready: PlannedAction,
    dkey_ready: ActionDedupKey,
    res_dict: Mapping[str, object],
    pre_ships: int,
    pre_spice: int,
) -> None:
    """Record docked ships, Spice stock, and shortfall need from an ``ESCAPE_FLIGHT`` attempt."""
    esc_pid = safe_cmd_int(ready.planet_id, 0)
    if ready.kind == "ESCAPE_FLIGHT" and esc_pid > 0:
        executed = bool(res_dict.get("executed"))
        need_fuel = 0 if executed else _extract_escape_shortfall_need(res_dict)
        escape_attempts[esc_pid] = (dkey_ready, pre_ships, pre_spice, need_fuel, executed)


def update_tick_counters(
    ready: PlannedAction,
    res_dict: Mapping[str, object],
    cur_mq: Sequence[Mapping[str, object]] | None,
    *,
    only_parallel: bool,
    build_streak: int,
    on_telemetry: Callable[[Mapping[str, object]], None] | None,
) -> tuple[Sequence[Mapping[str, object]] | None, int, bool]:
    """Update manual queue, telemetry callback, build streak, and early-stop flag after a command."""
    if isinstance(raw_mq := res_dict.get("manual_queue"), list):
        cur_mq = [x for x in raw_mq if isinstance(x, Mapping)]
    if on_telemetry is not None:
        on_telemetry(res_dict)
    next_streak = build_streak if only_parallel else next_build_streak(ready, build_streak)
    should_break = bool(res_dict.get("captcha_gate") or res_dict.get("paused") or res_dict.get("rate_limited"))
    return cur_mq, next_streak, should_break


def init_tick_batch_flags(
    cfg: StrategyConfig, live: bool, max_actions: int, state: GameStateCmdLike
) -> tuple[int, int, bool, int]:
    """Compute batch retry/streak/parallel limits for ``execute_tick_batch``."""
    streak_max = (
        10
        if bool(getattr(cfg, "full_boost_enabled", False))
        else max(0, min(10, safe_cmd_int(cfg.tick_build_streak_max, 2)))
    )
    return (
        max(6, max_actions * 2),
        streak_max,
        bool(live and max_actions > 1 and cfg.allow_multi_planet),
        max_actions + max(0, len(state.planets)),
    )


def prepare_ready_attempt(
    ready: PlannedAction,
    state: GameStateCmdLike,
    attempted_keys: set[ActionDedupKey],
    *,
    raid_attempted_in_tick: bool,
    tier1_before_raid: int,
) -> tuple[ActionDedupKey, int, int, bool, int]:
    """Register dedup key, capture pre-attempt ship/Spice state, and update batch tier counters."""
    dkey_ready = action_dedup_key(ready)
    attempted_keys.add(dkey_ready)
    pre_s, pre_sp = (
        _planet_mobile_ships_and_spice(state, safe_cmd_int(ready.planet_id, 0))
        if ready.kind == "ESCAPE_FLIGHT"
        else (0, 0)
    )
    if ready.kind == "ATTACK":
        raid_attempted_in_tick = True
    elif not raid_attempted_in_tick and action_value_tier(ready) == 1:
        tier1_before_raid += 1
    return dkey_ready, pre_s, pre_sp, raid_attempted_in_tick, tier1_before_raid


def collect_escape_fuel_shortfall_waits(
    state: GameStateCmdLike | None,
    outcomes: Sequence[Mapping[str, object]],
) -> tuple[list[tuple[float, str]], bool]:
    """Return fast-retry wakeup timers (seconds) derived from live escape-fuel shortfalls."""
    fast_waits: list[tuple[float, str]] = []
    fuel_shortfall_seen = False
    for out in outcomes:
        if not isinstance(out, Mapping) or bool(out.get("executed")):
            continue
        act_m = out.get("action")
        kind_s = safe_cmd_str(act_m.get("kind") if isinstance(act_m, Mapping) else "").upper()
        cmd_s = safe_cmd_str(out.get("command")).lower()
        msg_s = safe_cmd_str(out.get("message", ""))
        msg_l = msg_s.lower()
        if kind_s != "ESCAPE_FLIGHT" and cmd_s != "escape_flight":
            continue
        sf_map: Mapping[str, object] | None = None
        for box_k in ("inspection", "details"):
            box = out.get(box_k)
            if isinstance(box, Mapping) and isinstance(raw_sf := box.get("fuel_shortfall"), Mapping):
                sf_map = raw_sf
                break
        if sf_map is None and not any(tok in msg_l for tok in ("not enough fuel", "insufficient spice", "missing ")):
            continue
        fuel_shortfall_seen = True
        pid_i = safe_cmd_int(
            sf_map.get("planet_id")
            if sf_map is not None
            else (act_m.get("planet_id") if isinstance(act_m, Mapping) else 0),
            0,
        )
        miss_v = safe_cmd_int(sf_map.get("missing_spice") if sf_map is not None else 0, 0)
        if miss_v <= 0 and (m_miss := _OUTCOME_MISSING_RE.search(msg_s)):
            miss_v = max(0, parse_game_int(m_miss.group(1)))
        need_v = safe_cmd_int(sf_map.get("need_fuel") if sf_map is not None else 0, 0)
        if state is not None and pid_i > 0:
            p_obj = next((p for p in (state.planets or ()) if safe_cmd_int(p.planet_id, 0) == pid_i), None)
            if p_obj is not None:
                cur_spice = max(0, safe_cmd_int(p_obj.resources.spice, 0))
                if need_v > 0 and cur_spice >= need_v:
                    fast_waits.append((FAST_ESCAPE_MIN_SECONDS, "escape fuel now sufficient"))
                    continue
                if miss_v > 0 and isinstance(state, GameState) and isinstance(p_obj, PlanetState):
                    from backend.planner.eta import estimate_planet_hourly_economy

                    spice_raw = estimate_planet_hourly_economy(state, p_obj).get("spice_per_hr", 0.0)
                    spice_hr = max(0.0, float(spice_raw) if isinstance(spice_raw, (int, float)) else 0.0)
                    if spice_hr > 0.0:
                        eta_s = max(FAST_ESCAPE_MIN_SECONDS, (miss_v / (spice_hr / 3600.0)) + 2.0)
                        fast_waits.append((eta_s, "awaiting escape fuel production"))
    return fast_waits, fuel_shortfall_seen


def collect_queue_waits(
    state: GameStateCmdLike,
    *,
    fuel_shortfall_seen: bool,
    cand_waits: list[tuple[float, str]],
    fast_waits: list[tuple[float, str]],
) -> None:
    """Populate normal and fast-escape queue completion wakeups from ``state.active_queues``."""
    from backend.core.standing_save_priority import (
        STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS,
        extract_standing_save_queue_eta,
    )
    from backend.runtime.commander._standing_save_wakeup import resolve_commander_now_ts, state_timestamp_or_zero

    queues = state.active_queues
    b_q_cnt = sum(1 for q in queues if q.category == "building")
    has_open_hostile = isinstance(state, GameState) and any(
        is_hostile_attack_alert(fa) for fa in (state.fleet_alerts or ())
    )
    has_outbound_escape = any(
        safe_cmd_str(q.category).lower() == "fleet"
        and "escape" in safe_cmd_str(q.name).lower()
        and "↩" not in safe_cmd_str(q.name)
        and "return" not in (safe_cmd_str(q.detail).lower() if isinstance(q, QueueJob) else "")
        for q in queues
    )
    now_wall = resolve_commander_now_ts(state)
    st_ts = state_timestamp_or_zero(state)
    for q in queues:
        q_cat = safe_cmd_str(q.category).lower()
        if q_cat not in ("fleet", "research") and not (q_cat == "building" and b_q_cnt >= 5):
            continue
        is_sv, s16_qty, sv_eta, _, sv_arr_no_fin = (
            extract_standing_save_queue_eta(q, state_ts=st_ts) if q_cat == "fleet" else (False, 0, None, False, False)
        )
        if is_sv and (sv_arr_no_fin or (sv_eta is not None and sv_eta > 0.0)):
            rem_sv = 0.0 if sv_arr_no_fin or sv_eta is None else max(0.0, sv_eta - now_wall)
            sv_wait = rem_sv + STANDING_SAVE_ARRIVAL_WAKEUP_BUFFER_SECONDS
            sv_lbl = f"standing save return arrival (ETA +4s, {s16_qty}x s16)"
            fast_waits.append((sv_wait, sv_lbl))
            cand_waits.append((sv_wait, sv_lbl))
            continue
        fin_ts = safe_finite_float(q.finish_ts) if isinstance(q, _FinishTsQueueJob) else None
        if fin_ts is not None and fin_ts > 0.0:
            q_rem: float | None = max(0.0, fin_ts - now_wall)
        else:
            q_rem = parse_queue_timer_seconds(f"{q.remaining_text or ''} {q.name or ''}")
        if q_rem is None and q_cat == "fleet" and isinstance(q, QueueJob):
            q_rem_raw = safe_finite_float(q.remaining_seconds)
            if q_rem_raw is not None and q_rem_raw > 0.0:
                q_rem = q_rem_raw
        if q_rem is not None and (q_rem > 0.0 or (q_cat == "research" and fin_ts is not None and fin_ts > 0.0)):
            wait_lbl = f"{q_cat} queue completion ({safe_cmd_str(q.name, q_cat)})"
            if q_cat == "research":
                fast_waits.append((max(2.0, q_rem + 2.0), wait_lbl))
            elif q_cat == "fleet" and (has_open_hostile or fuel_shortfall_seen or has_outbound_escape):
                fast_waits.append(
                    (
                        max(FAST_ESCAPE_MIN_SECONDS, q_rem + 2.0),
                        f"hostile/fuel fleet landing ({safe_cmd_str(q.name, q_cat)})",
                    )
                )
            cand_waits.append((max(2.0, q_rem + 2.0), wait_lbl))


def handle_failed_execution(
    ready: PlannedAction,
    res_dict: Mapping[str, object],
    state: GameStateCmdLike,
    actions: list[PlannedAction],
    cur_mq: Sequence[Mapping[str, object]] | None,
    active_fsc: dict[int, float],
    recompute: Callable[[GameStateCmdLike, Sequence[Mapping[str, object]] | None], list[PlannedAction]],
) -> tuple[GameStateCmdLike, list[PlannedAction]]:
    """Apply state updates and slot cooldowns after a non-executed command result."""
    fail_msg_l = safe_cmd_str(res_dict.get("message", "")).lower()
    raw_st = res_dict.get("state")
    if ready.kind in FLEET_ACTION_KINDS and (
        "no ship input fields found on internalfleet" in fail_msg_l or "nofleet" in fail_msg_l
    ):
        if (pid_busy := safe_cmd_int(ready.planet_id, 0)) > 0:
            active_fsc[pid_busy] = max(active_fsc.get(pid_busy, 0.0), 90.0)
        if isinstance(raw_st, Mapping):
            state = decode_matching_state(raw_st, state)
        return state, recompute(state, cur_mq)
    if isinstance(raw_st, Mapping):
        state = decode_matching_state(raw_st, state)
        return state, recompute(state, cur_mq)
    if any(isinstance(res_dict.get(k), Mapping) for k in _STATUS_RECOMPUTE_KEYS):
        return state, recompute(state, cur_mq)
    return state, actions


def _has_parallel_build_candidate(
    actions: Sequence[PlannedAction], built_pids: set[int], attempted: set[ActionDedupKey]
) -> bool:
    return any(
        a.executable_now
        and a.kind in PARALLEL_BUILD_KINDS
        and safe_cmd_int(a.planet_id, 0) > 0
        and safe_cmd_int(a.planet_id, 0) not in built_pids
        and action_dedup_key(a) not in attempted
        for a in actions
    )


def record_executed_side_effects(
    ready: PlannedAction,
    res_dict: Mapping[str, object],
    api: CommanderApiLike,
    state: GameStateCmdLike,
    actions: Sequence[PlannedAction],
    built_planets: set[int],
    ordered_shipyards: set[int],
    attempted_keys: set[ActionDedupKey],
    can_refresh_parallel: bool,
) -> GameStateCmdLike:
    """Update built-planet / shipyard tracking and decode or refresh state after live execution."""
    if ready.kind in PARALLEL_BUILD_KINDS and (pid_built := safe_cmd_int(ready.planet_id, 0)) > 0:
        built_planets.add(pid_built)
    elif ready.kind == "BUILD_SHIP" and (pid_ship := safe_cmd_int(ready.planet_id, 0)) > 0:
        ordered_shipyards.add(pid_ship)
    raw_st = res_dict.get("state")
    if isinstance(raw_st, Mapping):
        return decode_matching_state(raw_st, state)
    raw_delta = res_dict.get("state_delta")
    if isinstance(raw_delta, Mapping):
        return apply_compact_state_delta(state, raw_delta)
    need_refresh = can_refresh_parallel or _has_parallel_build_candidate(actions, built_planets, attempted_keys)
    return api.get_state(include_buildings=False) if need_refresh else state


__all__ = [
    "FAST_ESCAPE_MIN_SECONDS",
    "collect_escape_fuel_shortfall_waits",
    "collect_queue_waits",
    "handle_failed_execution",
    "init_tick_batch_flags",
    "parse_queue_timer_seconds",
    "prepare_ready_attempt",
    "record_escape_attempt",
    "record_executed_side_effects",
    "should_reserve_raid",
    "unlock_escape_retry_keys",
    "update_tick_counters",
]
