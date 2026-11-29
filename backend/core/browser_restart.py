"""Pure browser-restart scheduling, 4-condition safety checks, quiet-hours alignment, and standing-save timing."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import math
from pathlib import Path
import re

from backend.core._model_types import GameState
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import alert_remaining_seconds, empire_has_starbases, is_attack_alert_active
from backend.core.merchant_status import is_merchant_final_sweep
from backend.core.quiet_hours import (
    is_quiet_hours_utc,
    parse_quiet_window_minutes,
    seconds_until_quiet_window_ends,
)
from backend.core.standing_save import is_standing_save_action

BROWSER_RESTART_DEFAULT_INTERVAL_HOURS: int = 8
BROWSER_RESTART_MIN_COOLDOWN_SECONDS: float = 600.0
BROWSER_RESTART_P0_HORIZON_SECONDS: float = 180.0
BROWSER_RESTART_SAVE_RETURN_GUARD_SECONDS: float = 1200.0
BROWSER_RESTART_SAVE_POST_LAUNCH_WINDOW_SECONDS: float = 900.0
BROWSER_RESTART_SAVE_MAX_WAIT_SECONDS: float = 3600.0
BROWSER_RESTART_QUIET_MAX_DRIFT_SECONDS: float = 5400.0
BROWSER_RESTART_QUIET_PRE_BUFFER_SECONDS: float = 180.0
BROWSER_RESTART_PORT_WAIT_TIMEOUT_SECONDS: float = 90.0
SESSION_RELOGIN_STABLE_DIFF_SECONDS: float = 600.0
SESSION_RELOGIN_PROACTIVE_LEAD_SECONDS: float = 900.0
SESSION_RELOGIN_MIN_LIFETIME_SECONDS: float = 1500.0
SESSION_RELOGIN_NOTIFY_THRESHOLD: int = 3
SESSION_RELOGIN_NOTIFY_WINDOW_SECONDS: float = 12.0 * 3600.0
EVENT_SESSION_RELOGIN: str = "session_relogin"

RESULT_RESTARTED: str = "restarted"
RESULT_RELAUNCHED_OLD_ENTRYPOINT: str = "browser relaunched, container not restarted"
RESULT_FAILED: str = "failed"
RESULT_BLOCKED: str = "blocked"

_ACCOUNT_SANITIZE_RE = re.compile(r"[^A-Za-z0-9._-]+", re.ASCII)
_SHIP_COUNT_TOKEN_RE = re.compile(r"\b(\d{1,9})\s*x?\s*(s\d{1,3})\b|\b(s\d{1,3})\s*[:=]\s*(\d{1,9})\b", re.I | re.A)


@dataclass
class BrowserRestartRuntimeState:
    """In-memory and DB-hydrated scheduling/execution bookkeeping for browser container restarts."""

    in_progress: bool = False
    boot_ts: float = 0.0
    timer_anchor_ts: float = 0.0
    last_restart_ts: float = 0.0
    last_attempt_ts: float = 0.0
    last_result: str = ""
    last_reason: str = ""
    last_elapsed_seconds: float | None = None
    last_pages_loaded: int = 0
    last_error: str = ""
    last_standing_save_launch_ts: float = 0.0
    last_known_boot_id: str = ""
    failed_fresh_login_boot_id: str = ""
    last_login_ts: float = 0.0
    recent_session_loss_ages_s: tuple[float, ...] = ()


def sanitize_account_filename(account: object) -> str:
    """Sanitize account identifier matching `docker/browser-entrypoint.sh` sentinel filenames."""
    raw = str(account or "default").strip()
    cleaned = _ACCOUNT_SANITIZE_RE.sub("_", raw)
    return "default" if cleaned in ("", ".", "..") else cleaned


def fresh_login_flag_path(sessions_dir: Path | str, account: object) -> Path:
    """Return sessions flag file path arming fresh Chromium profile wipe + login on restart."""
    return Path(sessions_dir) / f".browser_fresh_login_{sanitize_account_filename(account)}"


def _has_standing_save_s16_detail(detail: object) -> bool:
    txt = str(detail or "")
    for m_tok in _SHIP_COUNT_TOKEN_RE.finditer(txt):
        if m_tok.group(1) and m_tok.group(2):
            qty = coerce_int(m_tok.group(1), 0)
            skey = m_tok.group(2).lower()
        else:
            skey = str(m_tok.group(3) or "").lower()
            qty = coerce_int(m_tok.group(4), 0)
        if skey == "s16" and qty > 0:
            return True
    return "imperial starbase" in txt.lower()


def _returning_save_seconds(q: object, *, now_ts: float) -> float | None:
    name_raw = str(getattr(q, "name", "") or "")
    det_l = str(getattr(q, "detail", "") or "").strip().lower()
    if "↩" not in name_raw and not det_l.startswith("returning"):
        return None
    fin = coerce_finite_float(getattr(q, "finish_ts", None), 0.0)
    if fin > 0.0:
        return max(0.0, fin - now_ts)
    raw_rem = getattr(q, "remaining_seconds", None)
    return max(0.0, coerce_finite_float(raw_rem, 0.0)) if raw_rem is not None else None


def inspect_standing_starbase_save_window(
    state: GameState | None,
    actions: Sequence[object] = (),
    *,
    allow_fleetsave: bool,
    starbase_standing_save_enabled: bool = True,
    starbase_save_min_docked: int = 1,
    last_save_launch_ts: float = 0.0,
    now_ts: float,
) -> dict[str, object]:
    """Summarize standing starbase save flights, 20m return guard, relaunch pending, and post-launch preference."""
    save_enabled = bool(allow_fleetsave and starbase_standing_save_enabled)
    in_flight_count = 0
    soonest_returning_s: float | None = None
    if state is not None:
        own_coords = {normalize_coords(str(p.coords or "")) for p in (state.planets or ()) if p.coords}
        for q in state.active_queues or ():
            if str(getattr(q, "category", "") or "").strip().lower() != "fleet" or bool(getattr(q, "hostile", False)):
                continue
            orig_c = normalize_coords(str(getattr(q, "origin_coords", "") or ""))
            if own_coords and orig_c and orig_c not in own_coords:
                continue
            name_l = str(getattr(q, "name", "") or "").strip().lower()
            det_raw = str(getattr(q, "detail", "") or "")
            if det_raw.strip().lower().startswith(("shipyard", "weapons factory")):
                continue
            if ("save" not in name_l and "escape" not in name_l) or not _has_standing_save_s16_detail(det_raw):
                continue
            in_flight_count += 1
            if (rem_s := _returning_save_seconds(q, now_ts=now_ts)) is not None and (
                soonest_returning_s is None or rem_s < soonest_returning_s
            ):
                soonest_returning_s = rem_s

    waiting_to_relaunch = any(
        is_standing_save_action(act) and bool(getattr(act, "executable_now", False)) for act in (actions or ())
    )
    min_docked = max(1, coerce_int(starbase_save_min_docked, 1))
    has_docked_above_min = bool(
        state is not None
        and any(max(0, coerce_int((p.ships or {}).get("s16", 0), 0)) >= min_docked for p in (state.planets or ()))
    )
    if not actions and save_enabled and has_docked_above_min and in_flight_count == 0 and state is not None:
        waiting_to_relaunch = True

    returning_soon = bool(
        soonest_returning_s is not None and soonest_returning_s <= BROWSER_RESTART_SAVE_RETURN_GUARD_SECONDS
    )
    launch_ts = coerce_finite_float(last_save_launch_ts, 0.0)
    in_post_launch_window = bool(
        launch_ts > 0.0
        and 0.0 <= (now_ts - launch_ts) <= BROWSER_RESTART_SAVE_POST_LAUNCH_WINDOW_SECONDS
        and not returning_soon
    )
    recent_launch_24h = launch_ts > 0.0 and 0.0 <= (now_ts - launch_ts) <= 86400.0
    standing_save_active = bool(
        save_enabled and (empire_has_starbases(state) or in_flight_count > 0 or recent_launch_24h)
    )
    return {
        "active": standing_save_active,
        "in_flight_count": in_flight_count,
        "soonest_returning_seconds": round(soonest_returning_s, 1) if soonest_returning_s is not None else None,
        "returning_within_20m": returning_soon,
        "waiting_to_relaunch": waiting_to_relaunch,
        "last_launch_ts": round(launch_ts, 3) if launch_ts > 0.0 else None,
        "in_post_launch_window": in_post_launch_window,
    }


def detect_stable_session_lifetime_seconds(loss_ages_s: Sequence[float]) -> float | None:
    """Return conservative stable session lifetime (seconds) if last two losses match within 10 minutes."""
    valid: list[float] = []
    for raw in loss_ages_s or ():
        val = coerce_finite_float(raw, 0.0)
        if val > 0.0:
            valid.append(val)
    if len(valid) < 2:
        return None
    prev_age, latest_age = valid[-2], valid[-1]
    earliest = min(prev_age, latest_age)
    if (
        abs(latest_age - prev_age) <= SESSION_RELOGIN_STABLE_DIFF_SECONDS
        and earliest >= SESSION_RELOGIN_MIN_LIFETIME_SECONDS
    ):
        return round(earliest, 1)
    return None


def compute_effective_restart_interval_seconds(
    *,
    interval_hours: int,
    measured_lifetime_s: float | None,
    fresh_login_on_restart: bool,
) -> float:
    """Return effective scheduled interval seconds: `min(setting, measured_lifetime - 15m)` when stable."""
    if interval_hours <= 0:
        return 0.0
    setting_s = float(interval_hours) * 3600.0
    if (
        fresh_login_on_restart
        and measured_lifetime_s is not None
        and measured_lifetime_s >= SESSION_RELOGIN_MIN_LIFETIME_SECONDS
    ):
        proactive_s = max(
            BROWSER_RESTART_MIN_COOLDOWN_SECONDS,
            float(measured_lifetime_s) - SESSION_RELOGIN_PROACTIVE_LEAD_SECONDS,
        )
        return min(setting_s, proactive_s)
    return setting_s


def compute_quiet_adjusted_due_ts(
    *,
    nominal_due_ts: float,
    anchor_ts: float,
    quiet_hours_utc: str,
    interval_hours: int,
    restart_in_quiet_hours: bool = True,
) -> tuple[float, bool, str]:
    """Align a nominal restart against `operator_quiet_hours_utc` (pull `-90m`, and defer after if forbidden)."""
    if interval_hours <= 0 or nominal_due_ts <= 0.0:
        return nominal_due_ts, False, ""
    window = parse_quiet_window_minutes(quiet_hours_utc)
    if window is None or window[0] == window[1]:
        return nominal_due_ts, False, ""
    start_min, end_min = window
    base_day = int(nominal_due_ts // 86400) * 86400
    min_safe_ts = anchor_ts + BROWSER_RESTART_MIN_COOLDOWN_SECONDS
    windows: list[tuple[float, float]] = []
    for day_offset in (-1, 0, 1):
        d0 = base_day + day_offset * 86400
        q_start = float(d0 + start_min * 60)
        q_end = float(d0 + (end_min if end_min > start_min else end_min + 1440) * 60)
        windows.append((q_start, q_end))
        target_ts = q_start - BROWSER_RESTART_QUIET_PRE_BUFFER_SECONDS
        if target_ts <= nominal_due_ts < q_end:
            drift = nominal_due_ts - target_ts
            if 0.0 <= drift <= BROWSER_RESTART_QUIET_MAX_DRIFT_SECONDS and target_ts >= min_safe_ts:
                drift_min = int(round(drift / 60.0))
                return target_ts, True, f"pulled -{drift_min}m ahead of UTC quiet hours"
    if not restart_in_quiet_hours:
        for q_start, q_end in windows:
            if q_start <= nominal_due_ts < q_end:
                defer_min = max(1, int(round((q_end - nominal_due_ts) / 60.0)))
                return q_end, True, f"deferred +{defer_min}m after UTC quiet hours"
    return nominal_due_ts, False, ""


def project_daily_restarts(
    *,
    anchor_ts: float,
    interval_hours: int,
    quiet_hours_utc: str,
    count: int = 3,
    restart_in_quiet_hours: bool = True,
    interval_seconds_override: float | None = None,
) -> list[dict[str, object]]:
    """Project upcoming restart slots showing alignment against `operator_quiet_hours_utc`."""
    if interval_hours <= 0 or anchor_ts <= 0.0 or count <= 0:
        return []
    iv_s = (
        float(interval_seconds_override)
        if (interval_seconds_override is not None and interval_seconds_override > 0.0)
        else float(interval_hours) * 3600.0
    )
    cur_anchor = float(anchor_ts)
    slots: list[dict[str, object]] = []
    for _ in range(min(12, count)):
        nominal_ts = cur_anchor + iv_s
        eff_ts, shifted, note = compute_quiet_adjusted_due_ts(
            nominal_due_ts=nominal_ts,
            anchor_ts=cur_anchor,
            quiet_hours_utc=quiet_hours_utc,
            interval_hours=interval_hours,
            restart_in_quiet_hours=restart_in_quiet_hours,
        )
        utc_str = datetime.fromtimestamp(eff_ts, tz=timezone.utc).strftime("%H:%M UTC")
        slots.append(
            {
                "nominal_ts": round(nominal_ts, 3),
                "effective_ts": round(eff_ts, 3),
                "utc_time": utc_str,
                "quiet_shifted": shifted,
                "in_quiet_window": is_quiet_hours_utc(quiet_hours_utc, now_ts=eff_ts),
                "note": note,
            }
        )
        cur_anchor = eff_ts
    return slots


def _has_open_hostile_alert_or_p0(
    state: GameState | None,
    actions: Sequence[object],
    *,
    now_ts: float,
) -> tuple[bool, bool, str]:
    open_hostile = False
    p0_due = False
    detail = ""
    if state is not None:
        for alert in state.fleet_alerts or ():
            if is_attack_alert_active(alert, now_ts=now_ts):
                open_hostile = True
                detail = f"active hostile attack ({getattr(alert, 'target_coords', '') or 'fleet'})"
                break
            if bool(getattr(alert, "hostile", False)):
                arr = coerce_finite_float(getattr(alert, "arrival_ts", 0.0), 0.0)
                rem = alert_remaining_seconds(alert, now_ts=now_ts)
                if (arr > 0.0 and now_ts < arr) or (arr <= 0.0 and (rem is None or rem > 0.0)):
                    open_hostile = True
                    detail = f"open hostile fleet alert ({getattr(alert, 'mission', 'HOSTILE')})"
                    break
    for act in actions or ():
        if str(getattr(act, "priority", "") or "").strip().upper() != "P0":
            continue
        exec_now = bool(getattr(act, "executable_now", False))
        raw_wait = getattr(act, "wait_seconds", None)
        wait_s = coerce_finite_float(raw_wait, math.inf) if raw_wait is not None else None
        if exec_now or (wait_s is not None and wait_s <= BROWSER_RESTART_P0_HORIZON_SECONDS):
            p0_due = True
            detail = detail or f"P0 action planned/due ({getattr(act, 'kind', 'P0')})"
            break
    return open_hostile, p0_due, detail


def _collect_restart_blockers(
    *,
    now_ts: float,
    gate_probation_remaining_seconds: float = 0.0,
    boot_probation_active: bool = False,
    boot_probation_remaining_seconds: float = 0.0,
    conds: Mapping[str, object],
    sched: Mapping[str, object],
) -> list[str]:
    save_win: Mapping[str, object] = conds["save_win"]  # type: ignore[assignment]
    blockers: list[str] = []
    if bool(conds["in_progress"]):
        blockers.append("browser restart already in progress")
    if bool(conds["captcha_blocked"]):
        blockers.append("anti-bot verification gate open")
    if bool(conds["login_blocked"]):
        blockers.append("login block open")
    if bool(conds["universe_mismatch_blocked"]):
        blockers.append("database universe mismatch block open")
    if bool(conds["gate_probation_active"]):
        if gate_probation_remaining_seconds > 0.0:
            rem_s = int(math.ceil(gate_probation_remaining_seconds))
            blockers.append(f"post-check gate probation active ({rem_s}s remaining)")
        else:
            blockers.append("post-check gate probation active")
    if boot_probation_active:
        if boot_probation_remaining_seconds > 0.0:
            rem_s = int(math.ceil(boot_probation_remaining_seconds))
            blockers.append(f"boot probation active ({rem_s}s remaining)")
        else:
            blockers.append("boot probation active")
    if bool(conds["open_hostile"]) or bool(conds["p0_due"]):
        blockers.append(str(conds["hostile_detail"] or "") or "hostile fleet or P0 action due")
    if save_win["returning_within_20m"]:
        blockers.append(f"standing starbase save returning in {save_win['soonest_returning_seconds']}s (<= 1200s)")
    if save_win["waiting_to_relaunch"]:
        blockers.append("standing starbase save waiting to relaunch")
    other_waiters = coerce_int(conds["other_waiters"], 0)
    if other_waiters > 0:
        blockers.append(f"browser command running or queued ({other_waiters})")
    if bool(conds["galaxy_sweep_running"]):
        blockers.append("galaxy sweep in progress")
    if bool(conds["merchant_final"]):
        blockers.append("Merchant final sweep window active")
    mq_cnt = coerce_int(conds["mq_cnt"], 0)
    if mq_cnt > 0:
        blockers.append(f"manual queue has {mq_cnt} executable/running item(s)")
    boot_rem = coerce_finite_float(sched["boot_rem"], 0.0)
    if boot_rem > 0.0:
        blockers.append(f"API boot cooldown ({int(math.ceil(boot_rem))}s remaining)")
    attempt_rem = coerce_finite_float(sched["attempt_rem"], 0.0)
    if attempt_rem > 0.0:
        blockers.append(f"previous restart cooldown ({int(math.ceil(attempt_rem))}s remaining)")
    if bool(sched["standing_save_deferring"]):
        raw_dl = sched["save_deadline_ts"]
        save_dl = float(raw_dl) if isinstance(raw_dl, (int, float)) else now_ts
        rem_wait = int(math.ceil(max(0.0, save_dl - now_ts)))
        blockers.append(f"waiting for standing starbase save launch (fallback in {rem_wait}s)")
    if bool(sched["quiet_blocked_now"]):
        raw_q_until = sched["quiet_blocked_until_ts"]
        if isinstance(raw_q_until, (int, float)):
            until_utc = datetime.fromtimestamp(float(raw_q_until), tz=timezone.utc).strftime("%H:%M UTC")
            blockers.append(f"inside operator quiet hours UTC (deferred until {until_utc})")
        else:
            blockers.append("inside operator quiet hours UTC")
    return blockers


def _evaluate_schedule_fields(
    *,
    now_ts: float,
    eff_boot_ts: float,
    eff_anchor_ts: float,
    last_attempt_ts: float,
    eff_interval_h: int,
    eff_interval_s: float,
    quiet_hours_utc: str,
    restart_in_quiet_hours: bool,
    boot_probation_active: bool,
    conds: Mapping[str, object],
    paused: bool,
    ignore_boot_cooldown: bool,
) -> dict[str, object]:
    save_win: Mapping[str, object] = conds["save_win"]  # type: ignore[assignment]
    c_clear = bool(conds["c1_gates_clear"]) and bool(conds["c2_combat_clear"]) and bool(conds["c3_browser_idle"])
    boot_rem = max(0.0, BROWSER_RESTART_MIN_COOLDOWN_SECONDS - max(0.0, now_ts - eff_boot_ts))
    attempt_ts = coerce_finite_float(last_attempt_ts, 0.0)
    attempt_rem = (
        max(0.0, BROWSER_RESTART_MIN_COOLDOWN_SECONDS - max(0.0, now_ts - attempt_ts)) if attempt_ts > 0.0 else 0.0
    )
    c4_cooldown_clear = boot_rem <= 0.0 and attempt_rem <= 0.0
    c4_manual = (attempt_rem <= 0.0) if ignore_boot_cooldown else c4_cooldown_clear
    all_conds = c_clear and c4_cooldown_clear
    manual_ok = c_clear and c4_manual

    nominal_due_ts = eff_anchor_ts + eff_interval_s if (eff_interval_h > 0 and eff_interval_s > 0.0) else None
    effective_due_ts: float | None = None
    quiet_shifted = False
    quiet_note = ""
    if nominal_due_ts is not None:
        effective_due_ts, quiet_shifted, quiet_note = compute_quiet_adjusted_due_ts(
            nominal_due_ts=nominal_due_ts,
            anchor_ts=eff_anchor_ts,
            quiet_hours_utc=quiet_hours_utc,
            interval_hours=eff_interval_h,
            restart_in_quiet_hours=restart_in_quiet_hours,
        )
    scheduled_due = bool(eff_interval_h > 0 and effective_due_ts is not None and now_ts >= effective_due_ts)
    quiet_blocked_now = bool((not restart_in_quiet_hours) and is_quiet_hours_utc(quiet_hours_utc, now_ts=now_ts))
    quiet_blocked_until_ts: float | None = None
    if quiet_blocked_now:
        rem_q = seconds_until_quiet_window_ends(quiet_hours_utc, now_ts=now_ts)
        if rem_q is not None:
            quiet_blocked_until_ts = now_ts + rem_q
            if effective_due_ts is not None and effective_due_ts < quiet_blocked_until_ts:
                effective_due_ts = quiet_blocked_until_ts
                quiet_shifted = True
                until_utc = datetime.fromtimestamp(quiet_blocked_until_ts, tz=timezone.utc).strftime("%H:%M UTC")
                quiet_note = f"deferred until {until_utc} (after quiet hours)"
    save_deadline_ts = (
        round(effective_due_ts + BROWSER_RESTART_SAVE_MAX_WAIT_SECONDS, 3) if effective_due_ts is not None else None
    )
    standing_save_deferring = bool(
        scheduled_due
        and bool(save_win["active"])
        and not bool(save_win["in_post_launch_window"])
        and save_deadline_ts is not None
        and now_ts < save_deadline_ts
    )
    return {
        "boot_rem": boot_rem,
        "attempt_rem": attempt_rem,
        "c4_cooldown_clear": c4_cooldown_clear,
        "all_conditions": all_conds,
        "manual_eligible": manual_ok,
        "nominal_due_ts": nominal_due_ts,
        "effective_due_ts": effective_due_ts,
        "quiet_shifted": quiet_shifted,
        "quiet_note": quiet_note,
        "quiet_blocked_now": quiet_blocked_now,
        "quiet_blocked_until_ts": quiet_blocked_until_ts,
        "scheduled_due": scheduled_due,
        "save_deadline_ts": save_deadline_ts,
        "standing_save_deferring": standing_save_deferring,
        "scheduled_ready": bool(
            scheduled_due
            and all_conds
            and (not paused)
            and (not standing_save_deferring)
            and (not quiet_blocked_now)
            and (not boot_probation_active)
        ),
    }


def _assemble_readiness_dict(
    *,
    eff_interval_h: int,
    eff_interval_s: float,
    eff_boot_ts: float,
    eff_anchor_ts: float,
    last_login_ts: float,
    measured_lifetime_s: float | None,
    quiet_hours_utc: str,
    restart_in_quiet_hours: bool,
    fresh_login_on_restart: bool,
    now_ts: float,
    paused: bool,
    gate_probation_remaining_seconds: float,
    boot_probation_active: bool,
    boot_probation_remaining_seconds: float,
    conds: Mapping[str, object],
    sched: Mapping[str, object],
) -> dict[str, object]:
    nom_ts = sched["nominal_due_ts"]
    eff_due = sched["effective_due_ts"]
    raw_save_dl = sched["save_deadline_ts"]
    save_dl = float(raw_save_dl) if isinstance(raw_save_dl, (int, float)) else None
    blockers = _collect_restart_blockers(
        now_ts=now_ts,
        gate_probation_remaining_seconds=gate_probation_remaining_seconds,
        boot_probation_active=boot_probation_active,
        boot_probation_remaining_seconds=boot_probation_remaining_seconds,
        conds=conds,
        sched=sched,
    )
    return {
        "enabled": eff_interval_h > 0,
        "interval_hours": eff_interval_h,
        "effective_interval_seconds": round(eff_interval_s, 1) if eff_interval_h > 0 else 0.0,
        "measured_session_lifetime_seconds": measured_lifetime_s,
        "fresh_login_on_restart": bool(fresh_login_on_restart),
        "restart_in_quiet_hours": bool(restart_in_quiet_hours),
        "gate_probation_active": bool(conds["gate_probation_active"]),
        "boot_probation_active": bool(boot_probation_active),
        "in_progress": bool(conds["in_progress"]),
        "conditions": {
            "no_open_gates": bool(conds["c1_gates_clear"]),
            "no_hostile_or_p0_due": bool(conds["c2_combat_clear"]),
            "no_browser_work_or_sweep": bool(conds["c3_browser_idle"]),
            "cooldown_and_interval_safe": bool(sched["c4_cooldown_clear"]),
        },
        "all_conditions_hold": bool(sched["all_conditions"]),
        "manual_eligible": bool(sched["manual_eligible"]),
        "scheduled_due": bool(sched["scheduled_due"]),
        "scheduled_ready": bool(sched["scheduled_ready"]),
        "standing_save_deferring": bool(sched["standing_save_deferring"]),
        "standing_save": conds["save_win"],
        "standing_save_deadline_ts": save_dl,
        "paused": paused,
        "boot_ts": round(eff_boot_ts, 3),
        "timer_anchor_ts": round(eff_anchor_ts, 3),
        "last_login_ts": round(last_login_ts, 3) if last_login_ts > 0.0 else None,
        "session_age_seconds": round(max(0.0, now_ts - last_login_ts), 1) if last_login_ts > 0.0 else None,
        "nominal_due_ts": round(float(nom_ts), 3) if isinstance(nom_ts, (int, float)) else None,
        "next_restart_ts": round(float(eff_due), 3) if isinstance(eff_due, (int, float)) else None,
        "quiet_shifted": bool(sched["quiet_shifted"]),
        "quiet_note": str(sched["quiet_note"] or ""),
        "quiet_hours_active_now": is_quiet_hours_utc(quiet_hours_utc, now_ts=now_ts),
        "daily_schedule_preview": project_daily_restarts(
            anchor_ts=eff_anchor_ts,
            interval_hours=eff_interval_h,
            quiet_hours_utc=quiet_hours_utc,
            count=3,
            restart_in_quiet_hours=restart_in_quiet_hours,
            interval_seconds_override=eff_interval_s,
        ),
        "blockers": blockers,
    }


def _evaluate_core_conditions(
    *,
    now_ts: float,
    captcha_blocked: bool,
    login_blocked: bool,
    universe_mismatch_blocked: bool,
    in_progress: bool,
    gate_probation_active: bool,
    inflight_browser_other_waiters: int,
    galaxy_sweep_running: bool,
    pending_manual_queue_count: int,
    merchant_status: Mapping[str, object] | None,
    state: GameState | None,
    actions: Sequence[object],
    allow_fleetsave: bool,
    starbase_standing_save_enabled: bool,
    starbase_save_min_docked: int,
    last_standing_save_launch_ts: float,
) -> dict[str, object]:
    c1_gates_clear = not (
        captcha_blocked or login_blocked or universe_mismatch_blocked or in_progress or gate_probation_active
    )
    open_hostile, p0_due, hostile_detail = _has_open_hostile_alert_or_p0(state, actions, now_ts=now_ts)
    save_win = inspect_standing_starbase_save_window(
        state,
        actions,
        allow_fleetsave=allow_fleetsave,
        starbase_standing_save_enabled=starbase_standing_save_enabled,
        starbase_save_min_docked=starbase_save_min_docked,
        last_save_launch_ts=last_standing_save_launch_ts,
        now_ts=now_ts,
    )
    c2_combat_clear = not (
        open_hostile or p0_due or bool(save_win["returning_within_20m"]) or bool(save_win["waiting_to_relaunch"])
    )
    merchant_final = bool(merchant_status is not None and is_merchant_final_sweep(merchant_status, now_ts=now_ts))
    other_waiters = max(0, int(inflight_browser_other_waiters))
    mq_cnt = max(0, int(pending_manual_queue_count))
    c3_browser_idle = (other_waiters == 0) and (not galaxy_sweep_running) and (not merchant_final) and (mq_cnt == 0)
    return {
        "c1_gates_clear": c1_gates_clear,
        "c2_combat_clear": c2_combat_clear,
        "c3_browser_idle": c3_browser_idle,
        "in_progress": in_progress,
        "captcha_blocked": captcha_blocked,
        "login_blocked": login_blocked,
        "universe_mismatch_blocked": universe_mismatch_blocked,
        "gate_probation_active": gate_probation_active,
        "galaxy_sweep_running": galaxy_sweep_running,
        "open_hostile": open_hostile,
        "p0_due": p0_due,
        "hostile_detail": hostile_detail,
        "save_win": save_win,
        "other_waiters": other_waiters,
        "merchant_final": merchant_final,
        "mq_cnt": mq_cnt,
    }


def _resolve_readiness_timing(
    *,
    now_ts: float,
    boot_ts: float,
    timer_anchor_ts: float,
    last_restart_ts: float,
    last_login_ts: float,
    interval_hours: int,
    fresh_login_on_restart: bool,
    recent_session_loss_ages_s: Sequence[float],
) -> tuple[int, float, float, float, float | None, float]:
    eff_interval_h = max(0, min(168, coerce_int(interval_hours, BROWSER_RESTART_DEFAULT_INTERVAL_HOURS)))
    eff_boot_ts = coerce_finite_float(boot_ts, now_ts) or now_ts
    eff_anchor_ts = coerce_finite_float(timer_anchor_ts, 0.0) or (
        last_restart_ts if last_restart_ts > 0.0 else eff_boot_ts
    )
    eff_login_ts = coerce_finite_float(last_login_ts, 0.0)
    measured_lifetime_s = (
        detect_stable_session_lifetime_seconds(recent_session_loss_ages_s) if fresh_login_on_restart else None
    )
    eff_interval_s = compute_effective_restart_interval_seconds(
        interval_hours=eff_interval_h,
        measured_lifetime_s=measured_lifetime_s,
        fresh_login_on_restart=fresh_login_on_restart,
    )
    return eff_interval_h, eff_boot_ts, eff_anchor_ts, eff_login_ts, measured_lifetime_s, eff_interval_s


def evaluate_browser_restart_readiness(
    *,
    now_ts: float,
    boot_ts: float,
    timer_anchor_ts: float,
    last_restart_ts: float,
    last_attempt_ts: float,
    last_result: str,
    interval_hours: int,
    quiet_hours_utc: str,
    captcha_blocked: bool,
    login_blocked: bool,
    universe_mismatch_blocked: bool,
    paused: bool,
    in_progress: bool,
    inflight_browser_other_waiters: int,
    galaxy_sweep_running: bool,
    pending_manual_queue_count: int,
    merchant_status: Mapping[str, object] | None,
    state: GameState | None,
    actions: Sequence[object] = (),
    allow_fleetsave: bool = False,
    starbase_standing_save_enabled: bool = True,
    starbase_save_min_docked: int = 1,
    last_standing_save_launch_ts: float = 0.0,
    ignore_boot_cooldown: bool = False,
    gate_probation_active: bool = False,
    gate_probation_remaining_seconds: float = 0.0,
    boot_probation_active: bool = False,
    boot_probation_remaining_seconds: float = 0.0,
    restart_in_quiet_hours: bool = True,
    fresh_login_on_restart: bool = False,
    last_login_ts: float = 0.0,
    recent_session_loss_ages_s: Sequence[float] = (),
) -> dict[str, object]:
    """Evaluate the 4 mandatory safety conditions plus probation, quiet-hours, and standing-save rules."""
    _ = last_result
    eff_interval_h, eff_boot_ts, eff_anchor_ts, eff_login_ts, measured_lifetime_s, eff_interval_s = (
        _resolve_readiness_timing(
            now_ts=now_ts,
            boot_ts=boot_ts,
            timer_anchor_ts=timer_anchor_ts,
            last_restart_ts=last_restart_ts,
            last_login_ts=last_login_ts,
            interval_hours=interval_hours,
            fresh_login_on_restart=fresh_login_on_restart,
            recent_session_loss_ages_s=recent_session_loss_ages_s,
        )
    )
    conds = _evaluate_core_conditions(
        now_ts=now_ts,
        captcha_blocked=captcha_blocked,
        login_blocked=login_blocked,
        universe_mismatch_blocked=universe_mismatch_blocked,
        in_progress=in_progress,
        gate_probation_active=gate_probation_active,
        inflight_browser_other_waiters=inflight_browser_other_waiters,
        galaxy_sweep_running=galaxy_sweep_running,
        pending_manual_queue_count=pending_manual_queue_count,
        merchant_status=merchant_status,
        state=state,
        actions=actions,
        allow_fleetsave=allow_fleetsave,
        starbase_standing_save_enabled=starbase_standing_save_enabled,
        starbase_save_min_docked=starbase_save_min_docked,
        last_standing_save_launch_ts=last_standing_save_launch_ts,
    )
    sched = _evaluate_schedule_fields(
        now_ts=now_ts,
        eff_boot_ts=eff_boot_ts,
        eff_anchor_ts=eff_anchor_ts,
        last_attempt_ts=last_attempt_ts,
        eff_interval_h=eff_interval_h,
        eff_interval_s=eff_interval_s,
        quiet_hours_utc=quiet_hours_utc,
        restart_in_quiet_hours=restart_in_quiet_hours,
        boot_probation_active=boot_probation_active,
        conds=conds,
        paused=paused,
        ignore_boot_cooldown=ignore_boot_cooldown,
    )
    return _assemble_readiness_dict(
        eff_interval_h=eff_interval_h,
        eff_interval_s=eff_interval_s,
        eff_boot_ts=eff_boot_ts,
        eff_anchor_ts=eff_anchor_ts,
        last_login_ts=eff_login_ts,
        measured_lifetime_s=measured_lifetime_s,
        quiet_hours_utc=quiet_hours_utc,
        restart_in_quiet_hours=restart_in_quiet_hours,
        fresh_login_on_restart=fresh_login_on_restart,
        now_ts=now_ts,
        paused=paused,
        gate_probation_remaining_seconds=gate_probation_remaining_seconds,
        boot_probation_active=boot_probation_active,
        boot_probation_remaining_seconds=boot_probation_remaining_seconds,
        conds=conds,
        sched=sched,
    )


__all__ = [
    "BROWSER_RESTART_DEFAULT_INTERVAL_HOURS",
    "BROWSER_RESTART_MIN_COOLDOWN_SECONDS",
    "BROWSER_RESTART_P0_HORIZON_SECONDS",
    "BROWSER_RESTART_PORT_WAIT_TIMEOUT_SECONDS",
    "BROWSER_RESTART_QUIET_MAX_DRIFT_SECONDS",
    "BROWSER_RESTART_QUIET_PRE_BUFFER_SECONDS",
    "BROWSER_RESTART_SAVE_MAX_WAIT_SECONDS",
    "BROWSER_RESTART_SAVE_POST_LAUNCH_WINDOW_SECONDS",
    "BROWSER_RESTART_SAVE_RETURN_GUARD_SECONDS",
    "EVENT_SESSION_RELOGIN",
    "RESULT_BLOCKED",
    "RESULT_FAILED",
    "RESULT_RELAUNCHED_OLD_ENTRYPOINT",
    "RESULT_RESTARTED",
    "SESSION_RELOGIN_MIN_LIFETIME_SECONDS",
    "SESSION_RELOGIN_NOTIFY_THRESHOLD",
    "SESSION_RELOGIN_NOTIFY_WINDOW_SECONDS",
    "SESSION_RELOGIN_PROACTIVE_LEAD_SECONDS",
    "SESSION_RELOGIN_STABLE_DIFF_SECONDS",
    "BrowserRestartRuntimeState",
    "compute_effective_restart_interval_seconds",
    "compute_quiet_adjusted_due_ts",
    "detect_stable_session_lifetime_seconds",
    "evaluate_browser_restart_readiness",
    "fresh_login_flag_path",
    "inspect_standing_starbase_save_window",
    "project_daily_restarts",
    "sanitize_account_filename",
]
