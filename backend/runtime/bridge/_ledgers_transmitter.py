"""Daily Interdimensional Transmitter and login-bonus telemetry helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
import time

from backend.core.coercion import coerce_int
from backend.core.model import GameState
from backend.core.transmitter_hold import (
    TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC,
    detect_untracked_gift_jump,
    server_day_key,
)
from backend.parsing._transmitter_extras import (
    parse_transmitter_date_day,
    parse_transmitter_history_entries,
    parse_transmitter_history_rows,
)
from backend.parsing.account_pages import parse_transmitter_page
from backend.runtime.bridge._advent_state import load_advent_meta, sync_daily_login_bonus_present
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float
from backend.runtime.bridge._stacking_check import maybe_detect_transmitter_multi_prod
from backend.runtime.bridge._transmitter_common import (
    apply_daily_bonus_seen_payload,
    build_transmitter_record_payload,
    build_transmitter_reserve_payload,
    build_transmitter_status,
)
from backend.runtime.bridge._transmitter_multi import load_transmitter_multi_lock
from backend.runtime.bridge._transmitter_reconcile import (
    persist_transmitter_failure,
    reconcile_transmitter_history_rows,
)


def _deadline_from_ctx(ctx: BridgeContext) -> str:
    try:
        return str(ctx.strategy_config.transmitter_hold_deadline_utc)
    except AttributeError:
        return TRANSMITTER_HOLD_DEFAULT_DEADLINE_UTC


def attach_transmitter_execution_state(ctx: BridgeContext, state: GameState) -> GameState:
    """Attach `transmitter_status`, hold deadline, and active multi-spin request/lock onto `state.raid_stats`."""
    extra_rs: dict[str, object] = {
        **state.raid_stats,
        "transmitter_status": get_transmitter_status(ctx),
        "transmitter_hold_deadline_utc": _deadline_from_ctx(ctx),
        "transmitter_multi_lock": load_transmitter_multi_lock(ctx),
    }
    if ctx.pending_transmitter_request is not None:
        extra_rs["transmitter_request"] = dict(ctx.pending_transmitter_request)
    return replace(state, raid_stats=extra_rs)


def _apply_advent_daily_bonus_sync(
    ctx: BridgeContext,
    status: dict[str, object],
    *,
    eff_now: float,
) -> dict[str, object]:
    today = str(status.get("today_day_key") or "").strip()
    col_day = str(status.get("daily_bonus_collected_day") or "").strip()
    if not today or col_day == today or bool(status.get("daily_bonus_available", False)):
        return status
    try:
        bot_ctrl: object = ctx.bot_control
    except AttributeError:
        bot_ctrl = None
    bc_val = bot_ctrl.get("daily_login_bonus_present") if isinstance(bot_ctrl, Mapping) else None
    adv_present = bool(load_advent_meta(ctx, now_ts=eff_now).get("daily_login_bonus_present"))
    if bc_val is True or (bc_val is not False and adv_present):
        status["daily_bonus_available"] = True
        status["daily_bonus_available_day"] = today
        cd_until = safe_api_float(status.get("failure_cooldown_until_ts"), 0.0)
        if cd_until <= 0.0 or eff_now >= cd_until:
            status["due"] = True
    return status


def get_transmitter_status(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return daily Interdimensional Transmitter and login-bonus status with gift-hold math."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    deadline = _deadline_from_ctx(ctx)
    boot_recheck = not ctx.transmitter_boot_page_synced
    if ctx.db is not None:
        st = dict(ctx.db.get_transmitter_status(now_ts=eff_now, deadline_utc=deadline, boot_recheck=boot_recheck))
    else:
        st = build_transmitter_status(
            ctx.transmitter_state_mem, now_ts=eff_now, deadline_utc=deadline, boot_recheck=boot_recheck
        )
    return _apply_advent_daily_bonus_sync(ctx, st, eff_now=eff_now)


def record_transmitter_state(
    ctx: BridgeContext,
    *,
    activated: bool,
    activation_count: int = 1,
    free_spins_remaining: int | None = None,
    reward: str = "",
    latest_reward_day: str = "",
    history_entries: Sequence[tuple[str, str, int | None]] | None = None,
    history_rows: Sequence[tuple[str, float, str, str, bool]] | None = None,
    prizes: Sequence[str] | None = None,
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
) -> dict[str, object]:
    """Persist transmitter activation/check telemetry to DB or in-memory mirror."""
    ctx.transmitter_boot_page_synced = True
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    deadline = _deadline_from_ctx(ctx)
    added_reconciled, added_free_ts = reconcile_transmitter_history_rows(
        ctx,
        history_rows,
        exclude_live_ts=(eff_now if activated else None),
        exclude_live_reward=(reward if activated else ""),
        exclude_live_prizes=(prizes if activated else None),
        exclude_live_count=(max(1, int(activation_count)) if activated else 1),
        now_ts=eff_now,
    )
    if ctx.db is not None:
        res_st = dict(
            ctx.db.record_transmitter_state(
                activated=activated,
                activation_count=activation_count,
                free_spins_remaining=free_spins_remaining,
                reward=reward,
                latest_reward_day=latest_reward_day,
                history_entries=history_entries,
                history_rows=history_rows,
                reconciled_added_total=added_reconciled,
                reconciled_free_timestamps=added_free_ts,
                daily_bonus_checked=daily_bonus_checked,
                daily_bonus_collected=daily_bonus_collected,
                daily_bonus_available=daily_bonus_available,
                login_streak_day=login_streak_day,
                yield_multiplier=yield_multiplier,
                expiry_ts=expiry_ts,
                untracked_jump_added=untracked_jump_added,
                untracked_gift_pool_spins=untracked_gift_pool_spins,
                untracked_gift_pool_src_id=untracked_gift_pool_src_id,
                gift_pool_note=gift_pool_note,
                ts=eff_now,
                deadline_utc=deadline,
            )
        )
        maybe_detect_transmitter_multi_prod(ctx, reward=reward, history_entries=history_entries, ts=eff_now)
        if daily_bonus_collected is True:
            sync_daily_login_bonus_present(ctx, False, ts=eff_now, force_bot_control=True)
        return _apply_advent_daily_bonus_sync(ctx, res_st, eff_now=eff_now)
    _, payload = build_transmitter_record_payload(
        ctx.transmitter_state_mem,
        activated=activated,
        activation_count=activation_count,
        free_spins_remaining=free_spins_remaining,
        reward=reward,
        latest_reward_day=latest_reward_day,
        history_entries=history_entries,
        history_rows=history_rows,
        reconciled_added_total=added_reconciled,
        reconciled_free_timestamps=added_free_ts,
        daily_bonus_checked=daily_bonus_checked,
        daily_bonus_collected=daily_bonus_collected,
        daily_bonus_available=daily_bonus_available,
        login_streak_day=login_streak_day,
        yield_multiplier=yield_multiplier,
        expiry_ts=expiry_ts,
        untracked_jump_added=untracked_jump_added,
        untracked_gift_pool_spins=untracked_gift_pool_spins,
        untracked_gift_pool_src_id=untracked_gift_pool_src_id,
        gift_pool_note=gift_pool_note,
        ts=eff_now,
        deadline_utc=deadline,
    )
    ctx.transmitter_state_mem.clear()
    ctx.transmitter_state_mem.update(payload)
    if daily_bonus_collected is True:
        sync_daily_login_bonus_present(ctx, False, ts=eff_now, force_bot_control=True)
    mem_st = build_transmitter_status(ctx.transmitter_state_mem, now_ts=eff_now, deadline_utc=deadline)
    return _apply_advent_daily_bonus_sync(ctx, mem_st, eff_now=eff_now)


def record_transmitter_failure(
    ctx: BridgeContext,
    *,
    reason: str,
    history_rows: Sequence[tuple[str, float, str, str, bool]] | None = None,
    ts: float | None = None,
) -> dict[str, object]:
    """Reconcile any visible wins, then apply 30m / next-UTC-day failure cooldown and alert at >=2."""
    ctx.transmitter_boot_page_synced = True
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    if history_rows:
        record_transmitter_state(ctx, activated=False, history_rows=history_rows, ts=eff_now)
    return persist_transmitter_failure(ctx, reason=reason, get_status_fn=get_transmitter_status, ts=eff_now)


def add_transmitter_hold_reserve_spins(
    ctx: BridgeContext,
    added_spins: int,
    *,
    expiry_ts: float | None = None,
    ts: float | None = None,
) -> dict[str, object]:
    """Raise `transmitter_hold_reserve_spins` and `free_spins_remaining` when gift spins are claimed."""
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    deadline = _deadline_from_ctx(ctx)
    if ctx.db is not None:
        return dict(
            ctx.db.add_transmitter_hold_reserve_spins(
                added_spins, expiry_ts=expiry_ts, ts=eff_now, deadline_utc=deadline
            )
        )
    _, payload = build_transmitter_reserve_payload(
        ctx.transmitter_state_mem, added_spins, expiry_ts=expiry_ts, ts=eff_now, deadline_utc=deadline
    )
    ctx.transmitter_state_mem.clear()
    ctx.transmitter_state_mem.update(payload)
    return build_transmitter_status(ctx.transmitter_state_mem, now_ts=eff_now, deadline_utc=deadline)


def note_daily_login_bonus_seen(
    ctx: BridgeContext,
    present: bool,
    *,
    daily_info: Mapping[str, object] | None = None,
    login_streak_day: int | None = None,
    yield_multiplier: int | None = None,
    ts: float | None = None,
) -> dict[str, object]:
    """Record whether the daily login bonus banner (and streak/multiplier) was seen on `internalHome`."""
    if isinstance(daily_info, Mapping):
        raw_sd, raw_ym = daily_info.get("consecutive_day"), daily_info.get("yield_multiplier")
        if login_streak_day is None and isinstance(raw_sd, int) and not isinstance(raw_sd, bool):
            login_streak_day = raw_sd
        if yield_multiplier is None and isinstance(raw_ym, int) and not isinstance(raw_ym, bool):
            yield_multiplier = raw_ym
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    deadline = _deadline_from_ctx(ctx)
    if ctx.db is not None:
        res_st = dict(
            ctx.db.note_daily_login_bonus_seen(
                present=present,
                login_streak_day=login_streak_day,
                yield_multiplier=yield_multiplier,
                ts=eff_now,
                deadline_utc=deadline,
            )
        )
    else:
        _, changed, payload = apply_daily_bonus_seen_payload(
            ctx.transmitter_state_mem,
            present=present,
            login_streak_day=login_streak_day,
            yield_multiplier=yield_multiplier,
            ts=eff_now,
            deadline_utc=deadline,
        )
        if changed:
            ctx.transmitter_state_mem.clear()
            ctx.transmitter_state_mem.update(payload)
        res_st = build_transmitter_status(ctx.transmitter_state_mem, now_ts=eff_now, deadline_utc=deadline)
    if not present:
        sync_daily_login_bonus_present(ctx, False, ts=eff_now)
    elif bool(res_st.get("daily_bonus_available", False)):
        sync_daily_login_bonus_present(ctx, True, ts=eff_now)
    return _apply_advent_daily_bonus_sync(ctx, res_st, eff_now=eff_now)


def observe_transmitter_html(
    ctx: BridgeContext,
    html: str,
    *,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Persist passive `internalTransmitter` page charges, multiplier, and history into telemetry."""
    if not html:
        return None
    tm = parse_transmitter_page(html)
    if not tm.get("has_form"):
        return None
    ctx.transmitter_boot_page_synced = True
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    today = server_day_key(eff_now)
    cur = get_transmitter_status(ctx, now_ts=eff_now)
    prev_free_raw = cur.get("free_spins_remaining")
    prev_free = int(prev_free_raw) if isinstance(prev_free_raw, int) and not isinstance(prev_free_raw, bool) else None
    free_total = max(0, coerce_int(tm.get("free_spins"), 0))
    jump_added = detect_untracked_gift_jump(prev_free, free_total, daily_bonus_collected=False)
    latest_date = str(tm.get("latest_date") or "")
    latest_rew = str(tm.get("latest_reward") or "")
    latest_day = parse_transmitter_date_day(latest_date)
    hist_entries = parse_transmitter_history_entries(html)
    hist_rows = parse_transmitter_history_rows(html)
    raw_exp = tm.get("expiry_ts")
    exp_val = float(raw_exp) if isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool) else None
    return record_transmitter_state(
        ctx,
        activated=False,
        free_spins_remaining=free_total,
        reward=(latest_rew if latest_day == today else ""),
        latest_reward_day=latest_day,
        history_entries=hist_entries,
        history_rows=hist_rows,
        yield_multiplier=max(1, coerce_int(tm.get("yield_multiplier"), 1)),
        expiry_ts=exp_val,
        untracked_jump_added=jump_added,
        ts=eff_now,
    )
