"""Bridge Merchant Assistant 6h sync and Space Pass expiry recheck collaborators."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import time
import weakref

from backend.core.merchant_status import (
    MERCHANT_REFRESH_INTERVAL_SECONDS,
    MERCHANT_STATUS_META_KEY,
    apply_merchant_navi_observation,
    is_merchant_expired,
    is_merchant_in_cooldown,
    needs_merchant_end_menu_refresh,
    needs_merchant_space_pass_recheck,
    parse_assistant_duration_seconds,
    shortest_duration_for_source,
)
from backend.core.model import GameState
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float
from backend.runtime.bridge._merchant_window import read_and_record_merchant_page, run_merchant_end_menu_refresh
from backend.session.client import GameBrowserClient
from backend.session.executor import navi_has_merchant_entry

_MERCHANT_NAVI_CHECK_WALL_BY_CTX: weakref.WeakKeyDictionary[BridgeContext, float] = weakref.WeakKeyDictionary()
_MERCHANT_NAVI_RECHECK_SECONDS: float = 300.0


def _handle_expired_merchant_sync(
    ctx: BridgeContext,
    client: GameBrowserClient,
    prev: Mapping[str, object],
    *,
    was_active: bool,
    prev_exp: object,
    eff_now: float,
    claim_ts: float | None,
    claim_dur: float | None,
    priority: str,
    save_fn: Callable[..., dict[str, object]],
    record_menu_refresh_fn: Callable[..., dict[str, object]],
) -> bool:
    if needs_merchant_end_menu_refresh(prev, now_ts=eff_now) and run_merchant_end_menu_refresh(
        ctx,
        client,
        prev,
        record_fn=record_menu_refresh_fn,
        save_fn=save_fn,
        eff_now=eff_now,
        claim_ts=claim_ts,
        priority=priority,
    ):
        return True
    if was_active or prev_exp != prev.get("expired_started_ts"):
        save_fn(ctx, prev, now_ts=eff_now, assistant_pack_claim_ts=claim_ts, assistant_pack_duration_seconds=claim_dur)
    return False


def _poll_navi_merchant_presence(
    ctx: BridgeContext,
    client: GameBrowserClient,
    prev: Mapping[str, object],
    *,
    eff_now: float,
    claim_ts: float | None,
    record_navi_fn: Callable[..., dict[str, object]],
) -> bool:
    last_navi_ts = max(
        safe_api_float(prev.get("last_navi_check_ts"), 0.0),
        safe_api_float(_MERCHANT_NAVI_CHECK_WALL_BY_CTX.get(ctx), 0.0),
    )
    has_newer_claim = claim_ts is not None and claim_ts > last_navi_ts
    if (
        prev.get("navi_has_merchant") in (True, False)
        and not has_newer_claim
        and last_navi_ts > 0.0
        and 0.0 <= (eff_now - last_navi_ts) < _MERCHANT_NAVI_RECHECK_SECONDS
    ):
        return False

    has_merchant = navi_has_merchant_entry(client)
    _MERCHANT_NAVI_CHECK_WALL_BY_CTX[ctx] = eff_now
    if has_merchant is False:
        if prev.get("navi_has_merchant") is not False or bool(prev.get("active")):
            record_navi_fn(ctx, navi_has_merchant=False, now_ts=eff_now)
        return False
    return has_merchant is True


def sync_merchant_status_if_due(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    _state: GameState | None,
    *,
    priority: str = "normal",
    now_ts: float | None = None,
    lookup_claim_fn: Callable[..., tuple[float | None, float | None]],
    get_status_fn: Callable[..., dict[str, object]],
    save_fn: Callable[..., dict[str, object]],
    record_navi_fn: Callable[..., dict[str, object]],
    record_menu_refresh_fn: Callable[..., dict[str, object]],
    mem_cache: Mapping[BridgeContext, dict[str, object]],
) -> bool:
    """Inspect `F_Navi` (zero page loads); if active & not expired & 6h elapsed, refresh once."""
    from backend.runtime.bridge._gate_hygiene import is_post_gate_sync_allowed
    from backend.runtime.bridge._intel_messages import is_real_client_method

    if (
        priority != "normal"
        or ctx.bot_control.get("captcha_blocked")
        or ctx.rate_limit_remaining() > 0.0
        or not is_post_gate_sync_allowed("merchant")
    ):
        return False
    if client is None or not is_real_client_method(client, "navigate_menu"):
        return False
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    claim_ts, claim_dur = lookup_claim_fn(ctx, now_ts=eff_now)
    raw_before = mem_cache.get(ctx)
    if raw_before is None and ctx.db is not None:
        loaded = ctx.db.load_meta_json(MERCHANT_STATUS_META_KEY)
        raw_before = loaded if isinstance(loaded, dict) else None
    prev = get_status_fn(ctx, now_ts=eff_now)

    # Closed at ends_ts_estimate - 600 s: run one menu_refresh at ends + 60 s, zero internalTrade loads.
    if is_merchant_expired(prev, now_ts=eff_now):
        return _handle_expired_merchant_sync(
            ctx,
            client,
            prev,
            was_active=bool(raw_before.get("active")) if isinstance(raw_before, Mapping) else False,
            prev_exp=raw_before.get("expired_started_ts") if isinstance(raw_before, Mapping) else None,
            eff_now=eff_now,
            claim_ts=claim_ts,
            claim_dur=claim_dur,
            priority=priority,
            save_fn=save_fn,
            record_menu_refresh_fn=record_menu_refresh_fn,
        )

    if not _poll_navi_merchant_presence(
        ctx,
        client,
        prev,
        eff_now=eff_now,
        claim_ts=claim_ts,
        record_navi_fn=record_navi_fn,
    ):
        return False

    obs = apply_merchant_navi_observation(
        prev,
        navi_has_merchant=True,
        now_ts=eff_now,
        assistant_pack_claim_ts=claim_ts,
        assistant_pack_duration_seconds=claim_dur,
    )
    if (
        prev.get("navi_has_merchant") is not True
        or prev.get("first_seen_ts") is None
        or prev.get("started_ts") != obs.get("started_ts")
    ):
        obs = save_fn(
            ctx, obs, now_ts=eff_now, assistant_pack_claim_ts=claim_ts, assistant_pack_duration_seconds=claim_dur
        )

    if is_merchant_expired(obs, now_ts=eff_now) or is_merchant_in_cooldown(obs, now_ts=eff_now):
        return False

    last_read_ts = safe_api_float(obs.get("last_read_ts"), 0.0)
    just_appeared = prev.get("navi_has_merchant") is False
    cooldown_expired_with_err = bool(obs.get("last_error")) and not is_merchant_in_cooldown(obs, now_ts=eff_now)
    if (
        last_read_ts > 0.0
        and not just_appeared
        and not cooldown_expired_with_err
        and (eff_now - last_read_ts) < MERCHANT_REFRESH_INTERVAL_SECONDS
    ):
        return False
    return read_and_record_merchant_page(
        ctx,
        client,
        obs,
        save_fn=save_fn,
        eff_now=eff_now,
        claim_ts=claim_ts,
        claim_dur=claim_dur,
    )


def recheck_merchant_after_space_pass_read(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    *,
    priority: str = "normal",
    now_ts: float | None = None,
    lookup_claim_fn: Callable[..., tuple[float | None, float | None]],
    get_status_fn: Callable[..., dict[str, object]],
    save_fn: Callable[..., dict[str, object]],
    record_menu_refresh_fn: Callable[..., dict[str, object]],
) -> bool:
    """Re-check `F_Navi` once on a daily Space Pass read when an expired window still had `internalTrade`."""
    if client is None or ctx.bot_control.get("captcha_blocked") or ctx.rate_limit_remaining() > 0.0:
        return False
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    prev = get_status_fn(ctx, now_ts=eff_now)
    if not needs_merchant_space_pass_recheck(prev, now_ts=eff_now):
        return False
    claim_ts, _claim_dur = lookup_claim_fn(ctx, now_ts=eff_now)
    return run_merchant_end_menu_refresh(
        ctx,
        client,
        prev,
        record_fn=record_menu_refresh_fn,
        save_fn=save_fn,
        eff_now=eff_now,
        claim_ts=claim_ts,
        priority=priority,
    )


def record_transmitter_merchant_activation(ctx: BridgeContext, reward_text: str) -> None:
    """Record a Merchant Assistant reward won from IDT (`transmitter`), if `reward_text` names one."""
    if not reward_text or (
        parse_assistant_duration_seconds(reward_text, require_keyword=True) is None
        and not any(tok in reward_text.lower() for tok in ("merchant", "assistant pack", "handelsassistent"))
    ):
        return
    from backend.runtime.bridge.merchant_status import record_merchant_activation

    _MERCHANT_NAVI_CHECK_WALL_BY_CTX.pop(ctx, None)
    dur = parse_assistant_duration_seconds(reward_text) or shortest_duration_for_source("transmitter")
    record_merchant_activation(ctx, source="transmitter", now_ts=time.time(), duration_seconds=dur)


__all__ = [
    "recheck_merchant_after_space_pass_read",
    "record_transmitter_merchant_activation",
    "sync_merchant_status_if_due",
]
