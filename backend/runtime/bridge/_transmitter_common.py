"""Shared pure helpers for Interdimensional Transmitter daily spin status and gift-spin hold."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import time

from backend.core.catalog import cap_json_int
from backend.core.coercion import coerce_optional_finite_float
from backend.core.transmitter_hold import (
    MAX_TRANSMITTER_SPINS_MULTIPLIER_DAY,
    MAX_TRANSMITTER_SPINS_PER_DAY,
    MAX_TRANSMITTER_SPINS_PER_HOUR,
    TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC,
    detect_untracked_gift_jump,
    resolve_today_yield_multiplier,
    upsert_streak_history,
)
from backend.runtime.bridge._db_gateway_common import _clean_str, _safe_float, _safe_int, server_day_key
from backend.runtime.bridge._transmitter_payloads import (
    apply_daily_bonus_seen_payload_from_norm,
    build_transmitter_reserve_payload_from_norm,
    extract_transmitter_pool_tail,
    reconcile_transmitter_counts_from_rows,
    resolve_status_hold_and_pacing,
)

__all__ = [
    "MAX_TRANSMITTER_SPINS_MULTIPLIER_DAY",
    "MAX_TRANSMITTER_SPINS_PER_DAY",
    "apply_daily_bonus_seen_payload",
    "build_transmitter_record_payload",
    "build_transmitter_reserve_payload",
    "build_transmitter_status",
    "detect_untracked_gift_jump",
]


def _activations_for_day(data: Mapping[str, object], today: str, last_act_day: str) -> int:
    act_day = _clean_str(data.get("activations_today_day")).strip()
    raw_act = data.get("activations_today")
    if act_day == today:
        return max(0, _safe_int(raw_act, 0))
    if act_day == "" and last_act_day == today:
        return max(1, _safe_int(raw_act, 1))
    return 0


def _compute_due_today(
    data: Mapping[str, object],
    *,
    today: str,
    last_chk_day: str,
    bonus_chk_day: str,
    bonus_avail: bool,
    activations_today: int,
    daily_cap: int,
    hourly_limited: bool,
    spend_opt: int | None,
    recheck_after_ts: float,
    boot_recheck: bool,
    eff_now: float = 0.0,
    bonus_col_day: str = "",
) -> bool:
    cooldown_until = _safe_float(data.get("failure_cooldown_until_ts"), 0.0)
    if cooldown_until > 0.0 and eff_now > 0.0 and eff_now < cooldown_until:
        return False
    if bonus_avail and bonus_col_day != today:
        return True
    last_chk_ts = _safe_float(data.get("last_checked_ts"), 0.0)
    legacy_untracked = last_chk_day == today and "recent_activation_timestamps" not in data
    needs_page_recheck = (
        (recheck_after_ts > 0.0 and last_chk_ts < recheck_after_ts)
        or (boot_recheck and last_chk_day == today)
        or legacy_untracked
    )
    if activations_today >= daily_cap or hourly_limited:
        return False
    if needs_page_recheck:
        return True
    need_daily_check = (bonus_chk_day != today) or bonus_avail
    checked_empty = (not need_daily_check) and last_chk_day == today and spend_opt == 0
    spun_empty = activations_today > 0 and (not bonus_avail) and (spend_opt is None or spend_opt == 0)
    return not (checked_empty or spun_empty)


def build_transmitter_status(
    data: Mapping[str, object],
    *,
    now_ts: float | None = None,
    deadline_utc: str = TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC,
    recheck_after_ts: float = 0.0,
    boot_recheck: bool = False,
) -> dict[str, object]:
    """Compute the normalized transmitter telemetry dictionary from raw persisted/in-memory fields."""
    eff_now = _safe_float(now_ts, time.time()) if now_ts is not None else time.time()
    today = server_day_key(eff_now)
    last_act_day = _clean_str(data.get("last_activated_day")).strip()
    last_chk_day = _clean_str(data.get("last_checked_day")).strip()
    bonus_chk_day = _clean_str(data.get("daily_bonus_checked_day")).strip()
    bonus_col_day = _clean_str(data.get("daily_bonus_collected_day")).strip()
    bonus_avail_day = _clean_str(data.get("daily_bonus_available_day")).strip()
    bonus_avail = bool(data.get("daily_bonus_available", False)) and (bonus_avail_day in ("", today))
    free_rem = data.get("free_spins_remaining")
    free_opt = cap_json_int(max(0, _safe_int(free_rem, 0))) if free_rem is not None else None
    activations_today = _activations_for_day(data, today, last_act_day)
    (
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
    ) = resolve_status_hold_and_pacing(data, today=today, eff_now=eff_now, deadline_utc=deadline_utc, free_opt=free_opt)
    daily_cap = _safe_int(hold["daily_spin_cap"], MAX_TRANSMITTER_SPINS_PER_DAY)
    spend_opt = _safe_int(hold["spendable_spins"], 0) if hold["spendable_spins"] is not None else None
    due_today = _compute_due_today(
        data,
        today=today,
        last_chk_day=last_chk_day,
        bonus_chk_day=bonus_chk_day,
        bonus_avail=bonus_avail,
        activations_today=activations_today,
        daily_cap=daily_cap,
        hourly_limited=hourly_limited,
        spend_opt=spend_opt,
        recheck_after_ts=recheck_after_ts,
        boot_recheck=boot_recheck,
        eff_now=eff_now,
        bonus_col_day=bonus_col_day,
    )
    return {
        "today_day_key": today,
        "due": due_today,
        "last_activated_day": last_act_day,
        "last_checked_day": last_chk_day,
        "daily_bonus_checked_day": bonus_chk_day,
        "daily_bonus_collected_day": bonus_col_day,
        "daily_bonus_available": bonus_avail,
        "daily_bonus_available_day": bonus_avail_day if bonus_avail else "",
        "last_activated_ts": _safe_float(data.get("last_activated_ts"), 0.0),
        "last_checked_ts": _safe_float(data.get("last_checked_ts"), 0.0),
        "free_spins_remaining": free_opt,
        "transmitter_hold_reserve_spins": cap_json_int(raw_reserve),
        "transmitter_hold_expiry_ts": page_exp,
        "held_spins": cap_json_int(_safe_int(hold["held_spins"], 0)),
        "spendable_spins": cap_json_int(spend_opt) if spend_opt is not None else None,
        "hold_active": bool(hold["hold_active"]),
        "hold_release_reason": str(hold["hold_release_reason"] or ""),
        "daily_spin_cap": cap_json_int(daily_cap),
        "best_14d_multiplier": cap_json_int(best_14d),
        "login_streak_day": streak_day,
        "login_streak_day_date": _clean_str(data.get("login_streak_day_date")).strip(),
        "yield_multiplier": cap_json_int(today_mult),
        "yield_multiplier_day": today
        if (today_mult > 1 or _clean_str(data.get("yield_multiplier_day")).strip() == today)
        else "",
        "streak_multiplier_history": hist,
        "recent_activation_timestamps": recent_ts,
        "activations_last_hour": cap_json_int(spins_1h),
        "hourly_spin_cap": MAX_TRANSMITTER_SPINS_PER_HOUR,
        "hourly_rate_limited": hourly_limited,
        "hourly_cooldown_until_ts": hourly_cooldown,
        "consecutive_failures": cap_json_int(max(0, _safe_int(data.get("consecutive_failures"), 0))),
        "failure_cooldown_until_ts": round(max(0.0, _safe_float(data.get("failure_cooldown_until_ts"), 0.0)), 3),
        **extract_transmitter_pool_tail(data),
        "total_activations": cap_json_int(max(0, _safe_int(data.get("total_activations"), 0))),
        "activations_today": cap_json_int(activations_today),
        "activations_today_day": today if activations_today > 0 else "",
    }


def _resolve_gift_pool_record_fields(
    cur_norm: Mapping[str, object],
    *,
    untracked_gift_pool_spins: int | None,
    untracked_gift_pool_src_id: int | None,
    gift_pool_note: str | None,
) -> dict[str, object]:
    spins = (
        cap_json_int(max(0, _safe_int(untracked_gift_pool_spins, 0)))
        if untracked_gift_pool_spins is not None
        else cur_norm["untracked_gift_pool_spins"]
    )
    if untracked_gift_pool_src_id is not None and _safe_int(untracked_gift_pool_src_id, 0) > 0:
        src_id: object = cap_json_int(_safe_int(untracked_gift_pool_src_id, 0))
    elif untracked_gift_pool_spins == 0:
        src_id = None
    else:
        src_id = cur_norm["untracked_gift_pool_src_id"]
    note = _clean_str(gift_pool_note, 200).strip() if gift_pool_note is not None else cur_norm["gift_pool_note"]
    return {"untracked_gift_pool_spins": spins, "untracked_gift_pool_src_id": src_id, "gift_pool_note": note}


def _resolve_hold_record_fields(
    cur_norm: Mapping[str, object],
    *,
    today: str,
    activated: bool,
    free_spins_remaining: int | None,
    reward: str,
    latest_reward_day: str,
    history_entries: Sequence[tuple[str, str, int | None]] | None,
    login_streak_day: int | None,
    yield_multiplier: int | None,
    expiry_ts: float | None,
    untracked_jump_added: int,
) -> dict[str, object]:
    next_free = (
        cap_json_int(max(0, _safe_int(free_spins_remaining, 0)))
        if free_spins_remaining is not None
        else cur_norm["free_spins_remaining"]
    )
    cur_res = max(0, _safe_int(cur_norm.get("transmitter_hold_reserve_spins"), 0)) + max(
        0, _safe_int(untracked_jump_added, 0)
    )
    next_res = min(cur_res, _safe_int(next_free, cur_res)) if next_free is not None else cur_res
    raw_exp = coerce_optional_finite_float(expiry_ts)
    prev_exp = coerce_optional_finite_float(cur_norm.get("transmitter_hold_expiry_ts"))
    eff_exp = None if next_res <= 0 else (raw_exp if (raw_exp is not None and raw_exp > 0.0) else prev_exp)
    prev_m = _safe_int(cur_norm.get("yield_multiplier"), 1) if cur_norm.get("yield_multiplier_day") == today else 1
    obs_m = max(1, _safe_int(yield_multiplier, 1)) if yield_multiplier is not None else 1
    eff_rew_day = today if (activated and reward) else latest_reward_day
    next_m = resolve_today_yield_multiplier(
        activated=activated,
        reward=reward,
        prev_today_mult=prev_m,
        observed_page_mult=obs_m,
        latest_reward_day=eff_rew_day,
        latest_reward_text=reward,
        today_day_key=today,
    )
    sd_val = (
        int(login_streak_day)
        if (login_streak_day is not None and not isinstance(login_streak_day, bool) and int(login_streak_day) > 0)
        else None
    )
    next_sd = cap_json_int(sd_val) if sd_val is not None else cur_norm.get("login_streak_day")
    sd_date = today if sd_val is not None else cur_norm.get("login_streak_day_date", "")
    hist_raw: object = cur_norm.get("streak_multiplier_history")
    for h_day, _h_rew, h_mult in history_entries or ():
        if h_day and h_mult is not None and h_mult >= 2:
            hist_raw = upsert_streak_history(hist_raw, day=h_day, streak_day=None, multiplier=h_mult)
    return {
        "free_spins_remaining": next_free,
        "transmitter_hold_reserve_spins": cap_json_int(max(0, next_res)),
        "transmitter_hold_expiry_ts": eff_exp,
        "login_streak_day": next_sd,
        "login_streak_day_date": sd_date,
        "yield_multiplier": cap_json_int(next_m),
        "yield_multiplier_day": today,
        "streak_multiplier_history": upsert_streak_history(
            hist_raw, day=today, streak_day=int(next_sd) if isinstance(next_sd, int) else None, multiplier=next_m
        ),
    }


def build_transmitter_record_payload(
    cur: Mapping[str, object],
    *,
    activated: bool,
    activation_count: int = 1,
    free_spins_remaining: int | None = None,
    reward: str = "",
    latest_reward_day: str = "",
    history_entries: Sequence[tuple[str, str, int | None]] | None = None,
    history_rows: Sequence[tuple[str, float, str, str, bool]] | None = None,
    reconciled_added_total: int = 0,
    reconciled_free_timestamps: Sequence[float] | None = None,
    daily_bonus_checked: bool | None = None,
    daily_bonus_collected: bool | None = None,
    daily_bonus_available: bool | None = None,
    login_streak_day: int | None = None,
    yield_multiplier: int | None = None,
    expiry_ts: float | None = None,
    untracked_jump_added: int = 0,
    untracked_gift_pool_spins: int | None = None,
    untracked_gift_pool_src_id: int | None = None,
    gift_pool_note: str | None = None,
    ts: float | None = None,
    deadline_utc: str = TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC,
) -> tuple[float, dict[str, object]]:
    """Build the next persisted transmitter state dictionary for DB or in-memory storage."""
    eff_now = round(_safe_float(ts, time.time()) if ts is not None else time.time(), 3)
    today = server_day_key(eff_now)
    cur_norm = build_transmitter_status(cur, now_ts=eff_now, deadline_utc=deadline_utc)
    checked_day = (
        today if (daily_bonus_checked is True or daily_bonus_collected is True) else cur_norm["daily_bonus_checked_day"]
    )
    collected_day = today if daily_bonus_collected is True else cur_norm["daily_bonus_collected_day"]
    avail_flag = (
        bool(daily_bonus_available)
        if daily_bonus_available is not None
        else (
            False
            if (activated or daily_bonus_collected is True or daily_bonus_checked is True)
            else bool(cur_norm["daily_bonus_available"])
        )
    )
    tot_act = _safe_int(cur_norm["total_activations"], 0)
    add_act = max(0, _safe_int(activation_count, 1)) if activated else 0
    next_today_act, recent_ts = reconcile_transmitter_counts_from_rows(
        cur_norm,
        history_rows,
        activated=activated,
        activation_count=add_act,
        today=today,
        now_ts=eff_now,
        reconciled_free_timestamps=reconciled_free_timestamps,
    )
    add_tot = add_act + max(0, _safe_int(reconciled_added_total, 0))
    latest_free_ts = max((float(r[1]) for r in (history_rows or ()) if r[4]), default=0.0)
    payload: dict[str, object] = {
        "last_activated_day": today if (activated or next_today_act > 0) else cur_norm["last_activated_day"],
        "last_checked_day": today,
        "daily_bonus_checked_day": checked_day,
        "daily_bonus_collected_day": collected_day,
        "daily_bonus_available": avail_flag,
        "daily_bonus_available_day": today if avail_flag else "",
        "last_activated_ts": eff_now
        if activated
        else max(_safe_float(cur_norm["last_activated_ts"], 0.0), latest_free_ts),
        "last_checked_ts": eff_now,
        "consecutive_failures": 0
        if activated
        else cap_json_int(max(0, _safe_int(cur_norm.get("consecutive_failures"), 0))),
        "failure_cooldown_until_ts": 0.0
        if activated
        else round(max(0.0, _safe_float(cur_norm.get("failure_cooldown_until_ts"), 0.0)), 3),
        "recent_activation_timestamps": recent_ts,
        **_resolve_hold_record_fields(
            cur_norm,
            today=today,
            activated=activated,
            free_spins_remaining=free_spins_remaining,
            reward=reward,
            latest_reward_day=latest_reward_day,
            history_entries=history_entries,
            login_streak_day=login_streak_day,
            yield_multiplier=yield_multiplier,
            expiry_ts=expiry_ts,
            untracked_jump_added=untracked_jump_added,
        ),
        "last_reward": _clean_str(reward, 160).strip() if reward else cur_norm["last_reward"],
        **_resolve_gift_pool_record_fields(
            cur_norm,
            untracked_gift_pool_spins=untracked_gift_pool_spins,
            untracked_gift_pool_src_id=untracked_gift_pool_src_id,
            gift_pool_note=gift_pool_note,
        ),
        "total_activations": cap_json_int(tot_act + add_tot),
        "activations_today": cap_json_int(next_today_act),
        "activations_today_day": today if next_today_act > 0 else "",
    }
    return eff_now, payload


def build_transmitter_reserve_payload(
    cur: Mapping[str, object],
    added_spins: int,
    *,
    expiry_ts: float | None = None,
    ts: float | None = None,
    deadline_utc: str = TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC,
) -> tuple[float, dict[str, object]]:
    """Raise `transmitter_hold_reserve_spins` and `free_spins_remaining` when a gift claim succeeds."""
    eff_now = round(_safe_float(ts, time.time()) if ts is not None else time.time(), 3)
    cur_norm = build_transmitter_status(cur, now_ts=eff_now, deadline_utc=deadline_utc)
    return build_transmitter_reserve_payload_from_norm(cur_norm, added_spins, expiry_ts=expiry_ts, ts=eff_now)


def apply_daily_bonus_seen_payload(
    cur: Mapping[str, object],
    *,
    present: bool,
    login_streak_day: int | None = None,
    yield_multiplier: int | None = None,
    ts: float | None = None,
    deadline_utc: str = TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC,
) -> tuple[float, bool, dict[str, object]]:
    """Compute updated transmitter state when Command Central daily login bonus is passively observed."""
    eff_now = round(_safe_float(ts, time.time()) if ts is not None else time.time(), 3)
    cur_norm = build_transmitter_status(cur, now_ts=eff_now, deadline_utc=deadline_utc)
    return apply_daily_bonus_seen_payload_from_norm(
        cur_norm,
        present=present,
        login_streak_day=login_streak_day,
        yield_multiplier=yield_multiplier,
        ts=eff_now,
        deadline_utc=deadline_utc,
    )
