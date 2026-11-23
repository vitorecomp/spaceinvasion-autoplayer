"""Daily Interdimensional Transmitter and login-bonus telemetry helpers."""

from __future__ import annotations

import time

from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float
from backend.runtime.bridge._transmitter_common import (
    apply_daily_bonus_seen_payload,
    build_transmitter_record_payload,
    build_transmitter_status,
)


def get_transmitter_status(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return daily Interdimensional Transmitter and daily login bonus status."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    if ctx.db is not None:
        return dict(ctx.db.get_transmitter_status(now_ts=eff_now))
    return build_transmitter_status(ctx.transmitter_state_mem, now_ts=eff_now)


def record_transmitter_state(
    ctx: BridgeContext,
    *,
    activated: bool,
    free_spins_remaining: int | None = None,
    reward: str = "",
    daily_bonus_checked: bool | None = None,
    daily_bonus_collected: bool | None = None,
    daily_bonus_available: bool | None = None,
    ts: float | None = None,
) -> dict[str, object]:
    """Persist transmitter activation/check telemetry to DB or in-memory mirror."""
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    if ctx.db is not None:
        return dict(
            ctx.db.record_transmitter_state(
                activated=activated,
                free_spins_remaining=free_spins_remaining,
                reward=reward,
                daily_bonus_checked=daily_bonus_checked,
                daily_bonus_collected=daily_bonus_collected,
                daily_bonus_available=daily_bonus_available,
                ts=eff_now,
            )
        )
    _, payload = build_transmitter_record_payload(
        ctx.transmitter_state_mem,
        activated=activated,
        free_spins_remaining=free_spins_remaining,
        reward=reward,
        daily_bonus_checked=daily_bonus_checked,
        daily_bonus_collected=daily_bonus_collected,
        daily_bonus_available=daily_bonus_available,
        ts=eff_now,
    )
    ctx.transmitter_state_mem.clear()
    ctx.transmitter_state_mem.update(payload)
    return build_transmitter_status(ctx.transmitter_state_mem, now_ts=eff_now)


def note_daily_login_bonus_seen(
    ctx: BridgeContext,
    present: bool,
    *,
    ts: float | None = None,
) -> dict[str, object]:
    """Record whether the daily login bonus banner was observed on `internalHome`."""
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    if ctx.db is not None:
        return dict(ctx.db.note_daily_login_bonus_seen(present=present, ts=eff_now))
    _, changed, payload = apply_daily_bonus_seen_payload(ctx.transmitter_state_mem, present=present, ts=eff_now)
    if changed:
        ctx.transmitter_state_mem.clear()
        ctx.transmitter_state_mem.update(payload)
    return build_transmitter_status(ctx.transmitter_state_mem, now_ts=eff_now)
