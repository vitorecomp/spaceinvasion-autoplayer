"""Reserve and passive daily-bonus payload builders for Interdimensional Transmitter state."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import time

from backend.core.catalog import cap_json_int
from backend.core.coercion import coerce_optional_finite_float
from backend.core.transmitter_hold import (
    TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC,
    TRANSMITTER_SPIN_RATE_WINDOW_SECONDS,
    best_multiplier_in_lookback,
    compute_hourly_spin_pacing,
    compute_transmitter_failure_cooldown,
    compute_transmitter_hold_decision,
    merge_hourly_spin_timestamps,
    normalize_streak_history,
    upsert_streak_history,
)
from backend.runtime.bridge._db_gateway_common import _clean_str, _safe_float, _safe_int, server_day_key


def extract_transmitter_pool_tail(data: Mapping[str, object]) -> dict[str, object]:
    """Extract normalized reward and gift-pool status fields from raw transmitter data."""
    raw_src = data.get("untracked_gift_pool_src_id")
    src_val = cap_json_int(_safe_int(raw_src, 0)) if (raw_src is not None and _safe_int(raw_src, 0) > 0) else None
    return {
        "last_reward": _clean_str(data.get("last_reward"), 160).strip(),
        "untracked_gift_pool_spins": cap_json_int(max(0, _safe_int(data.get("untracked_gift_pool_spins"), 0))),
        "untracked_gift_pool_src_id": src_val,
        "gift_pool_note": _clean_str(data.get("gift_pool_note"), 200).strip(),
    }


_DERIVED_KEYS: frozenset[str] = frozenset(
    {
        "today_day_key",
        "due",
        "held_spins",
        "spendable_spins",
        "hold_active",
        "hold_release_reason",
        "daily_spin_cap",
        "best_14d_multiplier",
        "activations_last_hour",
        "hourly_spin_cap",
        "hourly_rate_limited",
        "hourly_cooldown_until_ts",
    }
)


def strip_derived_transmitter_keys(cur_norm: Mapping[str, object]) -> dict[str, object]:
    """Strip computed telemetry keys before saving raw persisted transmitter state."""
    return {str(k): v for k, v in cur_norm.items() if str(k) not in _DERIVED_KEYS}


def build_transmitter_reserve_payload_from_norm(
    cur_norm: Mapping[str, object],
    added_spins: int,
    *,
    expiry_ts: float | None = None,
    ts: float | None = None,
) -> tuple[float, dict[str, object]]:
    """Raise `transmitter_hold_reserve_spins` and `free_spins_remaining` when gift spins are claimed."""
    eff_now = round(_safe_float(ts, time.time()) if ts is not None else time.time(), 3)
    payload = strip_derived_transmitter_keys(cur_norm)
    add_i = max(0, _safe_int(added_spins, 0))
    if add_i <= 0:
        return eff_now, payload
    cur_reserve = max(0, _safe_int(cur_norm.get("transmitter_hold_reserve_spins"), 0))
    cur_free_raw = cur_norm.get("free_spins_remaining")
    cur_free = max(0, _safe_int(cur_free_raw, 0)) if cur_free_raw is not None else 0
    payload["transmitter_hold_reserve_spins"] = cap_json_int(cur_reserve + add_i)
    payload["free_spins_remaining"] = cap_json_int(cur_free + add_i)
    raw_exp = coerce_optional_finite_float(expiry_ts)
    if raw_exp is not None and raw_exp > 0.0:
        prev_exp = coerce_optional_finite_float(payload.get("transmitter_hold_expiry_ts"))
        payload["transmitter_hold_expiry_ts"] = (
            min(prev_exp, raw_exp) if (prev_exp is not None and prev_exp > 0.0) else raw_exp
        )
    return eff_now, payload


def apply_daily_bonus_seen_payload_from_norm(
    cur_norm: Mapping[str, object],
    *,
    present: bool,
    login_streak_day: int | None = None,
    yield_multiplier: int | None = None,
    ts: float | None = None,
    deadline_utc: str = TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC,
) -> tuple[float, bool, dict[str, object]]:
    """Compute updated transmitter state when Command Central daily login bonus is passively observed."""
    _ = deadline_utc
    eff_now = round(_safe_float(ts, time.time()) if ts is not None else time.time(), 3)
    today = server_day_key(eff_now)
    payload = strip_derived_transmitter_keys(cur_norm)
    changed = False

    if present:
        if not (
            cur_norm["last_activated_day"] == today
            or cur_norm["daily_bonus_collected_day"] == today
            or cur_norm["daily_bonus_available"]
        ):
            payload["daily_bonus_available"] = True
            payload["daily_bonus_available_day"] = today
            changed = True
    elif cur_norm["daily_bonus_available"]:
        payload["daily_bonus_available"] = False
        payload["daily_bonus_available_day"] = ""
        changed = True

    if login_streak_day is not None and not isinstance(login_streak_day, bool) and int(login_streak_day) > 0:
        sd_i = cap_json_int(int(login_streak_day))
        if payload.get("login_streak_day") != sd_i or payload.get("login_streak_day_date") != today:
            payload["login_streak_day"] = sd_i
            payload["login_streak_day_date"] = today
            changed = True

    if yield_multiplier is not None and not isinstance(yield_multiplier, bool) and int(yield_multiplier) >= 1:
        prev_m = _safe_int(cur_norm.get("yield_multiplier"), 1) if cur_norm.get("yield_multiplier_day") == today else 1
        next_m = cap_json_int(max(1, prev_m, int(yield_multiplier)))
        if payload.get("yield_multiplier") != next_m or payload.get("yield_multiplier_day") != today:
            payload["yield_multiplier"] = next_m
            payload["yield_multiplier_day"] = today
            changed = True

    if changed or (present and (login_streak_day or (yield_multiplier and int(yield_multiplier) >= 2))):
        cur_sd = payload.get("login_streak_day")
        cur_mult = _safe_int(payload.get("yield_multiplier"), 1)
        next_hist = upsert_streak_history(
            payload.get("streak_multiplier_history"),
            day=today,
            streak_day=int(cur_sd) if isinstance(cur_sd, int) else None,
            multiplier=cur_mult,
        )
        if next_hist != payload.get("streak_multiplier_history"):
            payload["streak_multiplier_history"] = next_hist
            changed = True

    return eff_now, changed, (payload if changed else dict(cur_norm))


def build_transmitter_failure_payload_from_norm(
    cur_norm: Mapping[str, object],
    *,
    ts: float | None = None,
) -> tuple[float, dict[str, object], int, str, float, bool]:
    """Advance failure streak and return `(eff_now, payload, count, utc_day, cooldown_until, notify)`."""
    eff_now = round(_safe_float(ts, time.time()) if ts is not None else time.time(), 3)
    prev_cnt = _safe_int(cur_norm.get("consecutive_failures"), 0)
    prev_cd = _safe_float(cur_norm.get("failure_cooldown_until_ts"), 0.0)
    next_cnt, utc_day, next_cd, notify = compute_transmitter_failure_cooldown(prev_cnt, prev_cd, now_ts=eff_now)
    payload = strip_derived_transmitter_keys(cur_norm)
    payload["consecutive_failures"] = cap_json_int(next_cnt)
    payload["failure_cooldown_until_ts"] = next_cd
    payload["last_checked_ts"] = eff_now
    return eff_now, payload, next_cnt, utc_day, next_cd, notify


def reconcile_transmitter_counts_from_rows(
    cur_norm: Mapping[str, object],
    history_rows: Sequence[tuple[str, float, str, str, bool]] | None,
    *,
    activated: bool,
    activation_count: int = 1,
    today: str,
    now_ts: float,
    reconciled_free_timestamps: Sequence[float] | None = None,
) -> tuple[int, list[float]]:
    """Merge live CET win-table rows into today's activation count and 1h timestamp pacing."""
    rows = list(history_rows or ())
    today_free = sum(1 for _ts_s, r_ts, _dk, _rew, is_free in rows if is_free and server_day_key(float(r_ts)) == today)
    add_act = max(0, _safe_int(activation_count, 1)) if activated else 0
    base_today = _safe_int(cur_norm.get("activations_today"), 0) + add_act
    next_today = max(base_today, today_free)
    base_recent, _, _, _ = compute_hourly_spin_pacing(
        cur_norm.get("recent_activation_timestamps"),
        now_ts=now_ts,
        extra_spin_ts=(now_ts if add_act > 0 else None),
        extra_spin_count=add_act,
    )
    if reconciled_free_timestamps is not None:
        cutoff, upper = now_ts - TRANSMITTER_SPIN_RATE_WINDOW_SECONDS, now_ts + 60.0
        added = [round(float(t), 3) for t in reconciled_free_timestamps if cutoff < float(t) <= upper]
        return next_today, sorted([*base_recent, *added])[-60:]
    table_ts = [float(r_ts) for _ts_s, r_ts, _dk, _rew, is_free in rows if is_free]
    recent_ts = merge_hourly_spin_timestamps(base_recent, table_ts, now_ts=now_ts)
    return next_today, recent_ts


def resolve_status_hold_and_pacing(
    data: Mapping[str, object],
    *,
    today: str,
    eff_now: float,
    deadline_utc: str,
    free_opt: int | None,
) -> tuple[
    int | None,
    float | None,
    int,
    int,
    list[dict[str, object]],
    int,
    list[float],
    int,
    bool,
    float,
    dict[str, object],
]:
    """Compute streak, lookback, hourly pacing, and hold-release decision for `build_transmitter_status`."""
    raw_reserve = max(0, _safe_int(data.get("transmitter_hold_reserve_spins"), 0))
    raw_exp = coerce_optional_finite_float(data.get("transmitter_hold_expiry_ts"))
    page_exp = raw_exp if (raw_exp is not None and raw_exp > 0.0) else None
    today_mult = (
        max(1, _safe_int(data.get("yield_multiplier"), 1))
        if _clean_str(data.get("yield_multiplier_day")).strip() == today
        else 1
    )
    streak_raw = data.get("login_streak_day")
    streak_day = (
        cap_json_int(_safe_int(streak_raw, 0)) if (streak_raw is not None and _safe_int(streak_raw, 0) > 0) else None
    )
    hist = normalize_streak_history(data.get("streak_multiplier_history"))
    best_14d = best_multiplier_in_lookback(hist, today_day_key=today)
    recent_ts, spins_1h, hourly_limited, hourly_cooldown = compute_hourly_spin_pacing(
        data.get("recent_activation_timestamps"), now_ts=eff_now
    )
    hold = compute_transmitter_hold_decision(
        raw_reserve_spins=raw_reserve,
        free_spins_available=free_opt,
        yield_multiplier=today_mult,
        best_14d_multiplier=best_14d,
        page_expiry_ts=page_exp,
        deadline_utc=deadline_utc,
        now_ts=eff_now,
    )
    return (
        streak_day,
        page_exp,
        raw_reserve,
        today_mult,
        hist,
        best_14d,
        recent_ts,
        spins_1h,
        hourly_limited,
        hourly_cooldown,
        hold,
    )
