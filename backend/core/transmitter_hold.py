"""Pure helpers for Interdimensional Transmitter gift-spin hold, multiplier detection, and flush timing."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone, tzinfo
import re
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend.core.coercion import cap_json_int, coerce_int, coerce_optional_finite_float
from backend.core.settings.end_date import parse_account_end_utc_ts

MAX_TRANSMITTER_SPINS_PER_DAY: int = 10
MAX_TRANSMITTER_SPINS_MULTIPLIER_DAY: int = 40
MAX_TRANSMITTER_SPINS_PER_HOUR: int = 15
TRANSMITTER_SPIN_RATE_WINDOW_SECONDS: float = 3600.0
TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC: str = "2026-12-06T22:59Z"
TRANSMITTER_HOLD_FLUSH_HOURS: float = 24.0
TRANSMITTER_MULTIPLIER_LOOKBACK_DAYS: int = 14
TRANSMITTER_JUMP_DETECT_THRESHOLD: int = 3
TRANSMITTER_STREAK_HISTORY_MAX_DAYS: int = 60
TRANSMITTER_SEPARATE_GIFT_POOL_ENABLED: bool = True

_FOLD_MULT_RE = re.compile(
    r"\b(\d{1,2})\s*[- ]?(?:fold(?:\s+yield)?|fach(?:e[rnms]?)?(?:\s+(?:ertrag|ausbeute|gewinn))?)\b",
    re.IGNORECASE,
)
_X_MULT_RE = re.compile(
    r"(?:\(\s*x\s*(\d{1,2})\s*\)|\b(?:x\s*(\d{1,2})|(\d{1,2})\s*x)\b)",
    re.IGNORECASE,
)
_WORD_MULT_MAP: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"\b(?:quadruple|vierfach(?:e[rnms]?)?)\b", re.IGNORECASE), 4),
    (re.compile(r"\b(?:triple|dreifach(?:e[rnms]?)?)\b", re.IGNORECASE), 3),
    (re.compile(r"\b(?:double|zweifach(?:e[rnms]?)?|doppelt(?:e[rnms]?)?)\b", re.IGNORECASE), 2),
)


def parse_transmitter_multiplier(text: object) -> int | None:
    """Parse an Interdimensional Transmitter yield multiplier (`>= 2`) from banner/popup/reward text."""
    raw = str(text or "").strip()
    if not raw:
        return None
    for pat in (_FOLD_MULT_RE, _X_MULT_RE):
        for match in pat.finditer(raw):
            for grp in match.groups():
                if grp is None:
                    continue
                val = coerce_int(grp, 0)
                if 2 <= val <= 20:
                    return val
    for word_pat, val in _WORD_MULT_MAP:
        if word_pat.search(raw):
            return val
    return None


def detect_untracked_gift_jump(
    prev_free: int | None,
    observed_free: int,
    *,
    daily_bonus_collected: bool,
) -> int:
    """Return added reserve spins when `observed_free` jumped `> 3` without collecting a daily bonus."""
    if daily_bonus_collected or prev_free is None:
        return 0
    prev_i = max(0, coerce_int(prev_free, 0))
    obs_i = max(0, coerce_int(observed_free, 0))
    delta = obs_i - prev_i
    return delta if delta > TRANSMITTER_JUMP_DETECT_THRESHOLD else 0


def resolve_effective_hold_deadline_ts(
    *,
    deadline_utc: str = TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC,
    page_expiry_ts: float | None = None,
) -> float | None:
    """Return earliest active hold deadline Unix timestamp from page expiry and config deadline."""
    page_ts = coerce_optional_finite_float(page_expiry_ts)
    if page_ts is not None and page_ts <= 0.0:
        page_ts = None
    try:
        cfg_ts = parse_account_end_utc_ts(deadline_utc, field_name="transmitter_hold_deadline_utc")
    except ValueError:
        cfg_ts = parse_account_end_utc_ts(
            TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC, field_name="transmitter_hold_deadline_utc"
        )
    if page_ts is not None and cfg_ts is not None:
        return min(page_ts, cfg_ts)
    return page_ts if page_ts is not None else cfg_ts


def compute_transmitter_hold_decision(
    *,
    raw_reserve_spins: int,
    free_spins_available: int | None,
    yield_multiplier: int = 1,
    best_14d_multiplier: int = 1,
    page_expiry_ts: float | None = None,
    deadline_utc: str = TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Compute held spins, spendable spins, release reason, and daily spin cap under transmitter hold."""
    eff_now = coerce_optional_finite_float(now_ts)
    if eff_now is None or eff_now <= 0.0:
        eff_now = time.time()
    raw_res = max(0, coerce_int(raw_reserve_spins, 0))
    eff_mult = max(1, coerce_int(yield_multiplier, 1))
    best_14d = max(1, coerce_int(best_14d_multiplier, 1))
    required_mult = max(2, best_14d)
    is_mult_day = eff_mult >= required_mult
    deadline_ts = resolve_effective_hold_deadline_ts(deadline_utc=deadline_utc, page_expiry_ts=page_expiry_ts)
    flush_start_ts = (deadline_ts - TRANSMITTER_HOLD_FLUSH_HOURS * 3600.0) if deadline_ts is not None else None
    in_flush = bool(deadline_ts is not None and flush_start_ts is not None and eff_now >= flush_start_ts)
    past_deadline = bool(deadline_ts is not None and eff_now >= deadline_ts)

    release_reason = ""
    if raw_res > 0:
        if is_mult_day:
            release_reason = "multiplier_day"
        elif past_deadline:
            release_reason = "deadline_passed"
        elif in_flush:
            release_reason = "deadline_flush"

    hold_released = raw_res <= 0 or bool(release_reason)
    free_opt = max(0, coerce_int(free_spins_available, 0)) if free_spins_available is not None else None
    if hold_released:
        eff_reserve = 0
    elif free_opt is not None:
        eff_reserve = min(raw_res, free_opt)
    else:
        eff_reserve = raw_res

    spendable = max(0, free_opt - eff_reserve) if free_opt is not None else None
    lift_cap = is_mult_day or (in_flush and not past_deadline and raw_res > 0)
    daily_cap = MAX_TRANSMITTER_SPINS_MULTIPLIER_DAY if lift_cap else MAX_TRANSMITTER_SPINS_PER_DAY
    return {
        "raw_reserve_spins": raw_res,
        "effective_reserve_spins": eff_reserve,
        "held_spins": eff_reserve,
        "spendable_spins": spendable,
        "hold_active": eff_reserve > 0,
        "hold_release_reason": release_reason,
        "yield_multiplier": eff_mult,
        "best_14d_multiplier": best_14d,
        "is_multiplier_day": is_mult_day,
        "in_flush_window": in_flush and not past_deadline,
        "past_deadline": past_deadline,
        "effective_deadline_ts": deadline_ts,
        "daily_spin_cap": daily_cap,
    }


def extract_prior_hold_inputs(
    tm_status: Mapping[str, object] | None,
    *,
    today_day_key: str,
) -> tuple[int, int | None, int, float | None]:
    """Read `(reserve_spins, prev_free_spins, prior_today_multiplier, page_expiry_ts)` from status map."""
    if not isinstance(tm_status, Mapping):
        return 0, None, 1, None
    reserve = max(0, coerce_int(tm_status.get("transmitter_hold_reserve_spins"), 0))
    raw_prev = tm_status.get("free_spins_remaining")
    prev_free = max(0, coerce_int(raw_prev, 0)) if raw_prev is not None and not isinstance(raw_prev, bool) else None
    mult_day = str(tm_status.get("yield_multiplier_day") or "").strip()
    prior_mult = max(1, coerce_int(tm_status.get("yield_multiplier"), 1)) if mult_day == today_day_key else 1
    raw_exp = coerce_optional_finite_float(tm_status.get("transmitter_hold_expiry_ts"))
    exp_ts = raw_exp if (raw_exp is not None and raw_exp > 0.0) else None
    return reserve, prev_free, prior_mult, exp_ts


def server_day_key(ts: float | None = None) -> str:
    """Return the SpaceInvasion server calendar date (`YYYY-MM-DD`, Europe/Berlin with UTC fallback)."""
    eff_ts = coerce_optional_finite_float(ts) if ts is not None else time.time()
    if eff_ts is None or eff_ts <= 0.0:
        eff_ts = time.time()
    tz: tzinfo
    try:
        tz = ZoneInfo("Europe/Berlin")
    except ZoneInfoNotFoundError:
        tz = timezone.utc
    try:
        return datetime.fromtimestamp(eff_ts, tz=tz).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")


def normalize_streak_history(raw: object) -> list[dict[str, object]]:
    """Normalize persisted daily streak-multiplier history entries."""
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return []
    out: list[dict[str, object]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        day = str(item.get("day") or "")[:16].strip()
        if not day:
            continue
        raw_sd = item.get("streak_day")
        sd = cap_json_int(max(1, coerce_int(raw_sd, 0))) if (raw_sd is not None and coerce_int(raw_sd, 0) > 0) else None
        mult = cap_json_int(max(1, coerce_int(item.get("multiplier"), 1)))
        out.append({"day": day, "streak_day": sd, "multiplier": mult})
    return out[-TRANSMITTER_STREAK_HISTORY_MAX_DAYS:]


def upsert_streak_history(
    raw: object,
    *,
    day: str,
    streak_day: int | None,
    multiplier: int,
) -> list[dict[str, object]]:
    """Insert or update a day's streak-day and yield-multiplier record in bounded history."""
    hist = normalize_streak_history(raw)
    by_day: dict[str, dict[str, object]] = {str(row["day"]): dict(row) for row in hist}
    prev = by_day.get(day, {})
    prev_sd = prev.get("streak_day")
    eff_sd = streak_day if (streak_day is not None and streak_day > 0) else prev_sd
    eff_mult = max(1, coerce_int(prev.get("multiplier"), 1), multiplier)
    by_day[day] = {"day": day, "streak_day": eff_sd, "multiplier": cap_json_int(eff_mult)}
    return [by_day[k] for k in sorted(by_day)][-TRANSMITTER_STREAK_HISTORY_MAX_DAYS:]


def _parse_iso_day(raw_day: str) -> date | None:
    try:
        return date.fromisoformat(raw_day.strip()[:10])
    except ValueError:
        return None


def best_multiplier_in_lookback(
    raw: object,
    *,
    today_day_key: str,
    lookback_days: int = TRANSMITTER_MULTIPLIER_LOOKBACK_DAYS,
) -> int:
    """Return the highest yield multiplier (`>= 1`) recorded within the last `lookback_days` days."""
    hist = normalize_streak_history(raw)
    today_d = _parse_iso_day(today_day_key)
    best = 1
    max_age = max(0, int(lookback_days))
    for row in hist:
        mult = max(1, coerce_int(row.get("multiplier"), 1))
        row_d = _parse_iso_day(str(row.get("day") or ""))
        if today_d is not None and row_d is not None:
            age_days = (today_d - row_d).days
            if age_days < 0 or age_days > max_age:
                continue
        if mult > best:
            best = mult
    return best


def compute_hourly_spin_pacing(
    raw: object, *, now_ts: float, extra_spin_ts: float | None = None, extra_spin_count: int = 1
) -> tuple[list[float], int, bool, float]:
    """Prune recent spin timestamps to a rolling 1-hour window and evaluate the `15/h` cap."""
    cutoff, upper = now_ts - TRANSMITTER_SPIN_RATE_WINDOW_SECONDS, now_ts + 60.0
    stamps: list[float] = []
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
        for item in raw:
            val = coerce_optional_finite_float(item)
            if val is not None and cutoff < val <= upper:
                stamps.append(round(val, 3))
    if extra_spin_ts is not None:
        ext = coerce_optional_finite_float(extra_spin_ts)
        cnt_add = max(0, min(MAX_TRANSMITTER_SPINS_MULTIPLIER_DAY, coerce_int(extra_spin_count, 1)))
        if ext is not None and cutoff < ext <= upper and cnt_add > 0:
            stamps.extend([round(ext, 3)] * cnt_add)
    stamps = sorted(stamps)[-60:]
    cnt = len(stamps)
    limited = cnt >= MAX_TRANSMITTER_SPINS_PER_HOUR
    cooldown_until = round(stamps[0] + TRANSMITTER_SPIN_RATE_WINDOW_SECONDS, 3) if limited else 0.0
    return stamps, cnt, limited, cooldown_until


def compute_transmitter_batch_headroom(
    *,
    spendable_spins: int | None,
    spins_last_hour: int,
    activations_today: int,
    daily_spin_cap: int,
    hourly_spin_cap: int = MAX_TRANSMITTER_SPINS_PER_HOUR,
) -> dict[str, int]:
    """Return hourly, daily, and net batch spin headroom without overshooting `15/h` or daily cap."""
    hourly_rem = max(
        0, coerce_int(hourly_spin_cap, MAX_TRANSMITTER_SPINS_PER_HOUR) - max(0, coerce_int(spins_last_hour, 0))
    )
    daily_rem = max(
        0, coerce_int(daily_spin_cap, MAX_TRANSMITTER_SPINS_PER_DAY) - max(0, coerce_int(activations_today, 0))
    )
    spend_i = max(0, coerce_int(spendable_spins, 0)) if spendable_spins is not None else 0
    return {
        "hourly_headroom": hourly_rem,
        "daily_headroom": daily_rem,
        "batch_headroom": min(spend_i, hourly_rem, daily_rem),
    }


def resolve_today_yield_multiplier(
    *,
    activated: bool,
    reward: str,
    prev_today_mult: int,
    observed_page_mult: int = 1,
    observed_home_mult: int = 1,
    latest_reward_day: str = "",
    latest_reward_text: str = "",
    today_day_key: str = "",
) -> int:
    """Resolve current server-day yield multiplier from latest reward and live banners (never latched)."""
    page_m = max(1, coerce_int(observed_page_mult, 1))
    home_m = max(1, coerce_int(observed_home_mult, 1))
    if activated and reward.strip():
        rew_m = parse_transmitter_multiplier(reward)
        if rew_m is not None:
            return max(rew_m, page_m)
        return page_m if page_m >= 2 else (home_m if home_m >= 2 else 1)
    if latest_reward_day and today_day_key and latest_reward_day == today_day_key and latest_reward_text.strip():
        hist_m = parse_transmitter_multiplier(latest_reward_text)
        return max(hist_m or 1, page_m, home_m)
    return max(1, coerce_int(prev_today_mult, 1), page_m, home_m)


def transmitter_action_priority(status: Mapping[str, object] | None) -> str:
    """Return `P1` when daily bonus is claimable, releasing multiplier/deadline spins, or recheck."""
    if not isinstance(status, Mapping) or not bool(status.get("due", False)):
        return "P2"
    if bool(status.get("daily_bonus_available", False)):
        return "P1"
    if bool(status.get("hold_active", False)):
        return "P2"
    free_rem, spend_rem = status.get("free_spins_remaining"), status.get("spendable_spins")
    disp = spend_rem if isinstance(spend_rem, int) and not isinstance(spend_rem, bool) else free_rem
    disp_i = coerce_int(disp, 0) if isinstance(disp, int) and not isinstance(disp, bool) else 0
    mult_val = coerce_int(status.get("yield_multiplier"), 1)
    rel_why = str(status.get("hold_release_reason") or "").strip().lower()
    raw_res = coerce_int(status.get("transmitter_hold_reserve_spins"), 0)
    if disp_i > 0 and (mult_val >= 2 or rel_why == "deadline_flush" or raw_res > 0):
        return "P1"
    today_key = str(status.get("today_day_key") or "").strip()
    last_act = str(status.get("last_activated_day") or "").strip()
    if today_key and (last_act == today_key or coerce_int(status.get("activations_today"), 0) > 0) and disp_i <= 0:
        return "P1"
    return "P2"


TRANSMITTER_FAILURE_FIRST_COOLDOWN_SECONDS: float = 1800.0


def compute_transmitter_failure_cooldown(
    prev_failures: int,
    prev_cooldown_until: float,
    *,
    now_ts: float | None = None,
) -> tuple[int, str, float, bool]:
    """Return `(consecutive_failures, utc_day, cooldown_until_ts, notify_operator)` after a spin failure."""
    raw_eff = coerce_optional_finite_float(now_ts)
    eff = raw_eff if (raw_eff is not None and raw_eff > 0.0) else time.time()
    dt = datetime.fromtimestamp(eff, tz=timezone.utc)
    cur_utc_day = dt.strftime("%Y-%m-%d")
    prev_cnt = max(0, coerce_int(prev_failures, 0))
    prev_cd = max(0.0, coerce_optional_finite_float(prev_cooldown_until) or 0.0)
    if prev_cnt >= 2 and eff >= prev_cd:
        prev_cnt = 0
    next_cnt = prev_cnt + 1
    if next_cnt >= 2:
        next_mid = datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc) + timedelta(days=1)
        return next_cnt, cur_utc_day, round(next_mid.timestamp(), 3), True
    return next_cnt, cur_utc_day, round(eff + TRANSMITTER_FAILURE_FIRST_COOLDOWN_SECONDS, 3), False


def merge_hourly_spin_timestamps(
    existing: object,
    observed_table_ts: Sequence[float],
    *,
    now_ts: float,
    match_window_seconds: float = 120.0,
) -> list[float]:
    """Merge persisted spin timestamps with live CET win-table timestamps (1-to-1 match, zero collapse)."""
    cutoff, upper = now_ts - TRANSMITTER_SPIN_RATE_WINDOW_SECONDS, now_ts + 60.0
    prev_stamps, _, _, _ = compute_hourly_spin_pacing(existing, now_ts=now_ts)
    matched: set[int] = set()
    merged: list[float] = []
    for raw_t in observed_table_ts:
        val = coerce_optional_finite_float(raw_t)
        if val is None or val <= cutoff or val > upper:
            continue
        best_j = min(
            (i for i, p in enumerate(prev_stamps) if i not in matched and abs(p - val) <= match_window_seconds),
            key=lambda i: abs(prev_stamps[i] - val),
            default=-1,
        )
        if best_j >= 0:
            matched.add(best_j)
        merged.append(round(val, 3))
    merged.extend(p for i, p in enumerate(prev_stamps) if i not in matched)
    return sorted(merged)[-60:]
