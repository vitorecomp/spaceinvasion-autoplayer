"""Persistent Merchant Assistant status mirror (`state_meta['merchant_status']`) and 6h sync."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import time
import weakref

from backend.core.merchant_status import (
    MERCHANT_CLAIM_LOOKBACK_SECONDS,
    MERCHANT_REFRESH_INTERVAL_SECONDS,
    MERCHANT_STATUS_META_KEY,
    apply_merchant_menu_refresh,
    apply_merchant_navi_observation,
    apply_merchant_page_read,
    apply_merchant_trade_result,
    build_merchant_eval_payload,
    clone_merchant_status,
    is_merchant_expired,
    is_merchant_in_cooldown,
    merchant_status_public_view,
    needs_merchant_end_menu_refresh,
    needs_merchant_space_pass_recheck,
    normalize_merchant_status,
)
from backend.core.model import GameState
from backend.parsing.trade import TRADE_RES_ID_TO_KEY, decode_merchant_target_id
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_float, safe_api_int
from backend.runtime.bridge._merchant_window import (
    is_merchant_post_end_open_failure,
    notify_merchant_trade_failure,
    read_and_record_merchant_page,
    run_merchant_end_menu_refresh,
)
from backend.session.client import GameBrowserClient
from backend.session.executor import ExecutionResult, navi_has_merchant_entry

_LOGGER = logging.getLogger(__name__)
_MERCHANT_STATUS_BY_CTX: weakref.WeakKeyDictionary[BridgeContext, dict[str, object]] = weakref.WeakKeyDictionary()


def _lookup_assistant_pack_claim_ts(ctx: BridgeContext, *, now_ts: float) -> float | None:
    if ctx.db is None:
        return None
    try:
        return ctx.db.get_latest_assistant_pack_claim_ts(
            now_ts=now_ts,
            window_seconds=MERCHANT_CLAIM_LOOKBACK_SECONDS,
        )
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to look up Assistant pack claim timestamp", exc_info=True)
        return None


def get_merchant_status(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return normalized persisted Merchant status (`WeakKeyDictionary` + `state_meta` + claim lookup)."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    claim_ts = _lookup_assistant_pack_claim_ts(ctx, now_ts=eff_now)
    cached = _MERCHANT_STATUS_BY_CTX.get(ctx)
    if cached is None:
        raw_db: object = None
        if ctx.db is not None:
            raw_db = ctx.db.load_meta_json(MERCHANT_STATUS_META_KEY)
        cached = normalize_merchant_status(raw_db, now_ts=eff_now, assistant_pack_claim_ts=claim_ts)
        _MERCHANT_STATUS_BY_CTX[ctx] = cached
        return clone_merchant_status(cached, now_ts=eff_now, assistant_pack_claim_ts=claim_ts)
    norm = clone_merchant_status(cached, now_ts=eff_now, assistant_pack_claim_ts=claim_ts)
    _MERCHANT_STATUS_BY_CTX[ctx] = norm
    return norm


def get_merchant_public_status(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return compact operator-facing `merchant_status` for `/dashboard` and `/bot_status`."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    return merchant_status_public_view(get_merchant_status(ctx, now_ts=eff_now), now_ts=eff_now)


def get_merchant_mem_status(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return lock-free in-memory `merchant_status` for busy `/bot_status` fallback."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    cached = _MERCHANT_STATUS_BY_CTX.get(ctx)
    return merchant_status_public_view(cached, now_ts=eff_now)


def build_merchant_eval_summary(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return `{active, trades_24h, given, received}` for `plan_eval_samples.empire_json['merchant']`."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    return build_merchant_eval_payload(get_merchant_status(ctx, now_ts=eff_now), now_ts=eff_now)


def _save_merchant_status(
    ctx: BridgeContext,
    raw_doc: Mapping[str, object],
    *,
    now_ts: float | None = None,
    assistant_pack_claim_ts: float | None = None,
) -> dict[str, object]:
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    clean = normalize_merchant_status(raw_doc, now_ts=eff_now, assistant_pack_claim_ts=assistant_pack_claim_ts)
    _MERCHANT_STATUS_BY_CTX[ctx] = clean
    if ctx.db is not None:
        ctx.db.save_meta_json(MERCHANT_STATUS_META_KEY, clean)
    ctx.invalidate_dashboard_cache()
    return clone_merchant_status(clean, now_ts=eff_now, assistant_pack_claim_ts=assistant_pack_claim_ts)


def record_merchant_navi_observation(
    ctx: BridgeContext,
    *,
    navi_has_merchant: bool,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Record whether `F_Navi` currently lists `internalTrade` (zero page loads)."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    claim_ts = _lookup_assistant_pack_claim_ts(ctx, now_ts=eff_now)
    prev = get_merchant_status(ctx, now_ts=eff_now)
    updated = apply_merchant_navi_observation(
        prev,
        navi_has_merchant=navi_has_merchant,
        now_ts=eff_now,
        assistant_pack_claim_ts=claim_ts,
    )
    return _save_merchant_status(ctx, updated, now_ts=eff_now, assistant_pack_claim_ts=claim_ts)


def record_merchant_menu_refresh(
    ctx: BridgeContext,
    *,
    navi_has_merchant: bool,
    now_ts: float | None = None,
    mark_end_refreshed: bool = False,
) -> dict[str, object]:
    """Update `merchant_status` after `menu_refresh`; clears expiry only with a newer Assistant pack claim."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    if not isinstance(ctx, BridgeContext):
        return apply_merchant_menu_refresh(
            None, navi_has_merchant=navi_has_merchant, now_ts=eff_now, mark_end_refreshed=mark_end_refreshed
        )
    claim_ts = _lookup_assistant_pack_claim_ts(ctx, now_ts=eff_now)
    prev = get_merchant_status(ctx, now_ts=eff_now)
    updated = apply_merchant_menu_refresh(
        prev,
        navi_has_merchant=navi_has_merchant,
        now_ts=eff_now,
        assistant_pack_claim_ts=claim_ts,
        mark_end_refreshed=mark_end_refreshed,
    )
    return _save_merchant_status(ctx, updated, now_ts=eff_now, assistant_pack_claim_ts=claim_ts)


def _extract_rates_from_details(details: Mapping[str, object]) -> dict[str, float]:
    raw_rates = details.get("rates")
    out: dict[str, float] = {}
    if isinstance(raw_rates, Mapping):
        for k, v in raw_rates.items():
            if isinstance(k, str) and not isinstance(v, bool) and isinstance(v, (int, float)) and float(v) > 0.0:
                out[k] = float(v)
    return out


def record_merchant_trade_outcome(
    ctx: BridgeContext,
    res: ExecutionResult,
    *,
    dry_run: bool,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Persist `merchant_status` after dry-run or live `MERCHANT_TRADE` (cooldown + alert on live failure)."""
    if res.action.kind != "MERCHANT_TRADE":
        return None
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    claim_ts = _lookup_assistant_pack_claim_ts(ctx, now_ts=eff_now)
    prev = get_merchant_status(ctx, now_ts=eff_now)
    details: Mapping[str, object] = res.details if isinstance(res.details, Mapping) else {}
    rates = _extract_rates_from_details(details)

    if is_merchant_post_end_open_failure(prev, res, now_ts=eff_now):
        updated_closed: dict[str, object] = {**prev, "active": False}
        err_l = bounded_api_str(res.validation_error or res.message, default="").lower()
        if "no such element" in err_l or "not found" in err_l:
            updated_closed["navi_has_merchant"] = False
        return _save_merchant_status(ctx, updated_closed, now_ts=eff_now, assistant_pack_claim_ts=claim_ts)

    if dry_run:
        if "key_present" not in details and "fee_detected" not in details:
            return None
        updated = apply_merchant_page_read(
            prev,
            rates=rates or None,
            fee_detected=bool(details.get("fee_detected", False)),
            key_present=bool(details.get("key_present", False)),
            error=bounded_api_str(res.validation_error, default="") if not res.validated else "",
            now_ts=eff_now,
            assistant_pack_claim_ts=claim_ts,
        )
        return _save_merchant_status(ctx, updated, now_ts=eff_now, assistant_pack_claim_ts=claim_ts)

    pair = decode_merchant_target_id(res.action.target_id)
    from_id = pair[0] if pair is not None else safe_api_int(details.get("from"), 0)
    to_id = pair[1] if pair is not None else safe_api_int(details.get("to"), 0)
    from_key = TRADE_RES_ID_TO_KEY.get(from_id, "")
    to_key = TRADE_RES_ID_TO_KEY.get(to_id, "")
    amount = safe_api_int(details.get("given", details.get("amount", res.action.target_level)), 0)
    received = safe_api_int(details.get("received", details.get("expected_receive")), 0)
    planet_id = safe_api_int(details.get("planet_id", res.action.planet_id), 0)
    err_msg = bounded_api_str(res.validation_error or res.message, default="Live merchant trade failed.").strip()

    updated = apply_merchant_trade_result(
        prev,
        succeeded=bool(res.executed),
        planet_id=planet_id,
        from_res=from_key,
        to_res=to_key,
        given=amount,
        received=received,
        rates=rates or None,
        error="" if res.executed else err_msg,
        now_ts=eff_now,
        assistant_pack_claim_ts=claim_ts,
    )
    saved = _save_merchant_status(ctx, updated, now_ts=eff_now, assistant_pack_claim_ts=claim_ts)
    if not res.executed:
        notify_merchant_trade_failure(
            ctx,
            res,
            from_id=from_id,
            to_id=to_id,
            amount=amount,
            error=err_msg,
        )
    return saved


def sync_merchant_status_if_due(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    _state: GameState | None,
    *,
    priority: str = "normal",
    now_ts: float | None = None,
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
    claim_ts = _lookup_assistant_pack_claim_ts(ctx, now_ts=eff_now)
    raw_before = _MERCHANT_STATUS_BY_CTX.get(ctx)
    if raw_before is None and ctx.db is not None:
        loaded = ctx.db.load_meta_json(MERCHANT_STATUS_META_KEY)
        raw_before = loaded if isinstance(loaded, dict) else None
    was_active = bool(raw_before.get("active")) if isinstance(raw_before, Mapping) else False
    prev_exp = raw_before.get("expired_started_ts") if isinstance(raw_before, Mapping) else None
    prev = get_merchant_status(ctx, now_ts=eff_now)

    # Closed at ends_ts_estimate - 120 s: run one menu_refresh at ends + 60 s, zero internalTrade loads.
    if is_merchant_expired(prev, now_ts=eff_now):
        if needs_merchant_end_menu_refresh(prev, now_ts=eff_now) and run_merchant_end_menu_refresh(
            ctx,
            client,
            prev,
            record_fn=record_merchant_menu_refresh,
            save_fn=_save_merchant_status,
            eff_now=eff_now,
            claim_ts=claim_ts,
            priority=priority,
        ):
            return True
        if was_active or prev_exp != prev.get("expired_started_ts"):
            _save_merchant_status(ctx, prev, now_ts=eff_now, assistant_pack_claim_ts=claim_ts)
        return False

    has_merchant = navi_has_merchant_entry(client)
    if has_merchant is False:
        if prev.get("navi_has_merchant") is not False or bool(prev.get("active")):
            record_merchant_navi_observation(ctx, navi_has_merchant=False, now_ts=eff_now)
        return False
    if has_merchant is not True:
        return False

    obs = apply_merchant_navi_observation(
        prev,
        navi_has_merchant=True,
        now_ts=eff_now,
        assistant_pack_claim_ts=claim_ts,
    )
    if prev.get("navi_has_merchant") is not True or prev.get("first_seen_ts") is None:
        obs = _save_merchant_status(ctx, obs, now_ts=eff_now, assistant_pack_claim_ts=claim_ts)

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
        save_fn=_save_merchant_status,
        eff_now=eff_now,
        claim_ts=claim_ts,
    )


def recheck_merchant_after_space_pass_read(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    *,
    priority: str = "normal",
    now_ts: float | None = None,
) -> bool:
    """Re-check `F_Navi` once on a daily Space Pass read when an expired window still had `internalTrade`."""
    if client is None or ctx.bot_control.get("captcha_blocked") or ctx.rate_limit_remaining() > 0.0:
        return False
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    prev = get_merchant_status(ctx, now_ts=eff_now)
    if not needs_merchant_space_pass_recheck(prev, now_ts=eff_now):
        return False
    claim_ts = _lookup_assistant_pack_claim_ts(ctx, now_ts=eff_now)
    return run_merchant_end_menu_refresh(
        ctx,
        client,
        prev,
        record_fn=record_merchant_menu_refresh,
        save_fn=_save_merchant_status,
        eff_now=eff_now,
        claim_ts=claim_ts,
        priority=priority,
    )


__all__ = [
    "build_merchant_eval_summary",
    "get_merchant_mem_status",
    "get_merchant_public_status",
    "get_merchant_status",
    "is_merchant_post_end_open_failure",
    "recheck_merchant_after_space_pass_read",
    "record_merchant_menu_refresh",
    "record_merchant_navi_observation",
    "record_merchant_trade_outcome",
    "sync_merchant_status_if_due",
]
