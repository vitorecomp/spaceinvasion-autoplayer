"""Live hold-state evaluation for Interdimensional Transmitter execution."""

from __future__ import annotations

from collections.abc import Mapping
import time

from backend.core.coercion import coerce_int, coerce_optional_finite_float
from backend.core.transmitter_hold import (
    MAX_TRANSMITTER_SPINS_PER_HOUR,
    TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC,
    TRANSMITTER_SEPARATE_GIFT_POOL_ENABLED,
    best_multiplier_in_lookback,
    compute_transmitter_hold_decision,
    detect_untracked_gift_jump,
    extract_prior_hold_inputs,
    resolve_today_yield_multiplier,
    server_day_key,
)
from backend.parsing._transmitter_extras import (
    parse_transmitter_date_day,
    parse_transmitter_history_entries,
    parse_transmitter_history_rows,
)
from backend.parsing.models import GameState
from backend.session.executor._types import safe_str


def compute_transmitter_hold_state(
    state: GameState,
    daily_info: Mapping[str, object],
    info: Mapping[str, object],
    *,
    daily_collected: bool,
    now_ts: float,
) -> dict[str, object]:
    """Compute live transmitter hold state combining DB reserve, multiplier banners, and untracked jumps."""
    today = server_day_key(now_ts)
    raw_status = state.raid_stats.get("transmitter_status")
    tm_status = raw_status if isinstance(raw_status, Mapping) else None
    prior_reserve, prev_free, prior_mult, prior_expiry = extract_prior_hold_inputs(tm_status, today_day_key=today)
    best_14d = (
        best_multiplier_in_lookback(tm_status.get("streak_multiplier_history"), today_day_key=today)
        if tm_status is not None
        else 1
    )
    hourly_limited = bool(tm_status is not None and tm_status.get("hourly_rate_limited"))
    spins_1h = coerce_int(tm_status.get("activations_last_hour"), 0) if tm_status is not None else 0
    hourly_cap = (
        coerce_int(tm_status.get("hourly_spin_cap"), MAX_TRANSMITTER_SPINS_PER_HOUR)
        if tm_status is not None
        else MAX_TRANSMITTER_SPINS_PER_HOUR
    )
    act_today = coerce_int(tm_status.get("activations_today"), 0) if tm_status is not None else 0
    deadline_utc = safe_str(
        state.raid_stats.get("transmitter_hold_deadline_utc") or TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC
    )
    free_before = coerce_int(info.get("free_spins"), 0)
    gift_spins = coerce_int(info.get("gift_spins"), 0)
    raw_gift_src = info.get("gift_src_id")
    gift_src_id = int(raw_gift_src) if isinstance(raw_gift_src, int) and not isinstance(raw_gift_src, bool) else None
    jump_added = detect_untracked_gift_jump(prev_free, free_before, daily_bonus_collected=daily_collected)
    raw_reserve = (
        max(prior_reserve + jump_added, gift_spins)
        if TRANSMITTER_SEPARATE_GIFT_POOL_ENABLED
        else (prior_reserve + jump_added)
    )
    recorded_added = max(0, raw_reserve - prior_reserve)
    untracked_pool_spins = gift_spins if (not TRANSMITTER_SEPARATE_GIFT_POOL_ENABLED and gift_spins > 0) else 0
    home_mult = max(1, coerce_int(daily_info.get("yield_multiplier"), 1))
    page_mult = max(1, coerce_int(info.get("yield_multiplier"), 1))
    latest_day = parse_transmitter_date_day(info.get("latest_date"))
    latest_rew = safe_str(info.get("latest_reward") or "")
    eff_mult = resolve_today_yield_multiplier(
        activated=False,
        reward=latest_rew,
        prev_today_mult=prior_mult,
        observed_page_mult=page_mult,
        observed_home_mult=home_mult,
        latest_reward_day=latest_day,
        latest_reward_text=latest_rew,
        today_day_key=today,
    )
    raw_page_exp = coerce_optional_finite_float(info.get("expiry_ts"))
    eff_expiry = raw_page_exp if (raw_page_exp is not None and raw_page_exp > 0.0) else prior_expiry
    decision = compute_transmitter_hold_decision(
        raw_reserve_spins=raw_reserve,
        free_spins_available=free_before,
        yield_multiplier=eff_mult,
        best_14d_multiplier=max(best_14d, eff_mult),
        page_expiry_ts=eff_expiry,
        deadline_utc=deadline_utc,
        now_ts=now_ts,
    )
    daily_cap = coerce_int(decision.get("daily_spin_cap"), 10)
    raw_sd = daily_info.get("consecutive_day")
    streak_day = int(raw_sd) if isinstance(raw_sd, int) and not isinstance(raw_sd, bool) and raw_sd > 0 else None
    return {
        **decision,
        "raw_reserve": raw_reserve,
        "recorded_added": recorded_added,
        "untracked_jump_added": recorded_added,
        "untracked_gift_pool_spins": untracked_pool_spins,
        "untracked_gift_pool_src_id": gift_src_id if untracked_pool_spins > 0 else None,
        "gift_pool_note": "",
        "expiry_ts": eff_expiry,
        "deadline_utc": deadline_utc,
        "login_streak_day": streak_day,
        "home_yield_multiplier": home_mult,
        "activations_last_hour": spins_1h,
        "hourly_spin_cap": hourly_cap,
        "activations_today": act_today,
        "hourly_rate_limited": hourly_limited or spins_1h >= hourly_cap,
        "daily_rate_limited": act_today >= daily_cap,
    }


def compute_post_spin_hold_extras(
    after_info: Mapping[str, object],
    after_html: str,
    hold_state: Mapping[str, object],
    *,
    spin_verified: bool,
    rew_changed: bool,
) -> dict[str, object]:
    """Compute post-spin transmitter hold decision, active multiplier, and history telemetry."""
    now_after = time.time()
    after_date = safe_str(after_info.get("latest_date") or "").strip()
    reward_txt = safe_str(after_info.get("latest_reward") or "").strip()
    latest_day_after = parse_transmitter_date_day(after_date)
    hist_entries = parse_transmitter_history_entries(after_html) if after_html else []
    eff_mult_after = resolve_today_yield_multiplier(
        activated=spin_verified,
        reward=reward_txt if rew_changed else "",
        prev_today_mult=coerce_int(hold_state.get("yield_multiplier"), 1),
        observed_page_mult=coerce_int(after_info.get("yield_multiplier"), 1),
        observed_home_mult=coerce_int(hold_state.get("home_yield_multiplier"), 1),
        latest_reward_day=latest_day_after,
        latest_reward_text=reward_txt,
        today_day_key=server_day_key(now_after),
    )
    post_exp = coerce_optional_finite_float(after_info.get("expiry_ts")) or coerce_optional_finite_float(
        hold_state.get("expiry_ts")
    )
    post_hold = compute_transmitter_hold_decision(
        raw_reserve_spins=coerce_int(hold_state.get("raw_reserve"), 0),
        free_spins_available=coerce_int(after_info.get("free_spins"), 0),
        yield_multiplier=eff_mult_after,
        best_14d_multiplier=max(coerce_int(hold_state.get("best_14d_multiplier"), 1), eff_mult_after),
        page_expiry_ts=post_exp,
        deadline_utc=safe_str(hold_state.get("deadline_utc") or TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC),
        now_ts=now_after,
    )
    return {
        **post_hold,
        "expiry_ts": post_exp,
        "latest_reward_day": latest_day_after,
        "history_entries": hist_entries,
        "untracked_jump_added": coerce_int(hold_state.get("untracked_jump_added"), 0),
        "untracked_gift_pool_spins": coerce_int(hold_state.get("untracked_gift_pool_spins"), 0),
        "untracked_gift_pool_src_id": hold_state.get("untracked_gift_pool_src_id"),
        "gift_pool_note": safe_str(hold_state.get("gift_pool_note") or ""),
        "login_streak_day": hold_state.get("login_streak_day"),
    }


def build_transmitter_idle_extra(
    html: str,
    info: Mapping[str, object],
    hold_state: Mapping[str, object],
) -> dict[str, object]:
    """Build combined pre-spin telemetry dictionary for `last_transmitter_info`."""
    return {
        **info,
        **hold_state,
        "latest_reward_day": parse_transmitter_date_day(info.get("latest_date")),
        "history_entries": parse_transmitter_history_entries(html) if html else [],
        "history_rows": parse_transmitter_history_rows(html) if html else [],
        "activated": False,
    }
