"""Persistent Merchant Assistant status mirror (`state_meta['merchant_status']`) and 6h sync."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import time
import weakref

from backend.core.merchant_status import (
    MERCHANT_STATUS_META_KEY,
    apply_merchant_activation,
    apply_merchant_menu_refresh,
    apply_merchant_navi_observation,
    apply_merchant_over_cap_probe,
    apply_merchant_page_read,
    apply_merchant_trade_result,
    build_merchant_eval_payload,
    clone_merchant_status,
    is_merchant_over_cap_probe,
    merchant_status_public_view,
    normalize_merchant_status,
)
from backend.core.model import GameState
from backend.parsing.trade import TRADE_RES_ID_TO_KEY, decode_merchant_target_id
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_float, safe_api_int
from backend.runtime.bridge._merchant_window import is_merchant_post_end_open_failure, notify_merchant_trade_failure
from backend.session.client import GameBrowserClient
from backend.session.executor import ExecutionResult

_LOGGER = logging.getLogger(__name__)
_MERCHANT_STATUS_BY_CTX: weakref.WeakKeyDictionary[BridgeContext, dict[str, object]] = weakref.WeakKeyDictionary()


def _lookup_assistant_pack_claim_info(ctx: BridgeContext, *, now_ts: float) -> tuple[float | None, float | None]:
    if ctx.db is None:
        return None, None
    try:
        info = ctx.db.get_latest_assistant_pack_claim_info(now_ts=now_ts)
        return info if info is not None else (None, None)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to look up Assistant pack claim metadata", exc_info=True)
        return None, None


def get_merchant_status(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return normalized persisted Merchant status (`WeakKeyDictionary` + `state_meta` + claim lookup)."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    claim_ts, claim_dur = _lookup_assistant_pack_claim_info(ctx, now_ts=eff_now)
    cached = _MERCHANT_STATUS_BY_CTX.get(ctx)
    if cached is None:
        raw_db: object = None
        if ctx.db is not None:
            raw_db = ctx.db.load_meta_json(MERCHANT_STATUS_META_KEY)
        cached = normalize_merchant_status(
            raw_db,
            now_ts=eff_now,
            assistant_pack_claim_ts=claim_ts,
            assistant_pack_duration_seconds=claim_dur,
        )
        _MERCHANT_STATUS_BY_CTX[ctx] = cached
        return clone_merchant_status(
            cached,
            now_ts=eff_now,
            assistant_pack_claim_ts=claim_ts,
            assistant_pack_duration_seconds=claim_dur,
        )
    norm = clone_merchant_status(
        cached,
        now_ts=eff_now,
        assistant_pack_claim_ts=claim_ts,
        assistant_pack_duration_seconds=claim_dur,
    )
    _MERCHANT_STATUS_BY_CTX[ctx] = norm
    return norm


def get_merchant_public_status(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return compact operator-facing `merchant_status` for `/dashboard` and `/bot_status`."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    return merchant_status_public_view(get_merchant_status(ctx, now_ts=eff_now), now_ts=eff_now)


def has_merchant_mem_status(ctx: BridgeContext) -> bool:
    """Return True when `ctx` has an in-memory Merchant status cache entry."""
    return ctx in _MERCHANT_STATUS_BY_CTX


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
    assistant_pack_duration_seconds: float | None = None,
) -> dict[str, object]:
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    clean = normalize_merchant_status(
        raw_doc,
        now_ts=eff_now,
        assistant_pack_claim_ts=assistant_pack_claim_ts,
        assistant_pack_duration_seconds=assistant_pack_duration_seconds,
    )
    _MERCHANT_STATUS_BY_CTX[ctx] = clean
    if ctx.db is not None:
        ctx.db.save_meta_json(MERCHANT_STATUS_META_KEY, clean)
    ctx.invalidate_dashboard_cache()
    return clone_merchant_status(
        clean,
        now_ts=eff_now,
        assistant_pack_claim_ts=assistant_pack_claim_ts,
        assistant_pack_duration_seconds=assistant_pack_duration_seconds,
    )


def record_merchant_activation(
    ctx: BridgeContext,
    *,
    source: str,
    now_ts: float | None = None,
    started_ts: float | None = None,
    duration_seconds: float | None = None,
    ends_ts: float | None = None,
) -> dict[str, object]:
    """Record explicit Merchant Assistant activation from `space_pass`, `advent`, `event_shop`, `transmitter`, or `menu`."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    prev = get_merchant_status(ctx, now_ts=eff_now)
    updated = apply_merchant_activation(
        prev,
        source=source,
        now_ts=eff_now,
        started_ts=started_ts,
        duration_seconds=duration_seconds,
        ends_ts=ends_ts,
    )
    return _save_merchant_status(ctx, updated, now_ts=eff_now)


def record_merchant_navi_observation(
    ctx: BridgeContext,
    *,
    navi_has_merchant: bool,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Record whether `F_Navi` currently lists `internalTrade` (zero page loads)."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    claim_ts, claim_dur = _lookup_assistant_pack_claim_info(ctx, now_ts=eff_now)
    prev = get_merchant_status(ctx, now_ts=eff_now)
    updated = apply_merchant_navi_observation(
        prev,
        navi_has_merchant=navi_has_merchant,
        now_ts=eff_now,
        assistant_pack_claim_ts=claim_ts,
        assistant_pack_duration_seconds=claim_dur,
    )
    return _save_merchant_status(
        ctx,
        updated,
        now_ts=eff_now,
        assistant_pack_claim_ts=claim_ts,
        assistant_pack_duration_seconds=claim_dur,
    )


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
    claim_ts, claim_dur = _lookup_assistant_pack_claim_info(ctx, now_ts=eff_now)
    prev = get_merchant_status(ctx, now_ts=eff_now)
    updated = apply_merchant_menu_refresh(
        prev,
        navi_has_merchant=navi_has_merchant,
        now_ts=eff_now,
        assistant_pack_claim_ts=claim_ts,
        assistant_pack_duration_seconds=claim_dur,
        mark_end_refreshed=mark_end_refreshed,
    )
    return _save_merchant_status(
        ctx,
        updated,
        now_ts=eff_now,
        assistant_pack_claim_ts=claim_ts,
        assistant_pack_duration_seconds=claim_dur,
    )


def _extract_rates_from_details(details: Mapping[str, object]) -> dict[str, float]:
    raw_rates = details.get("rates")
    out: dict[str, float] = {}
    if isinstance(raw_rates, Mapping):
        for k, v in raw_rates.items():
            if isinstance(k, str) and not isinstance(v, bool) and isinstance(v, (int, float)) and float(v) > 0.0:
                out[k] = float(v)
    return out


def _record_dry_run_merchant_read(
    ctx: BridgeContext,
    prev: Mapping[str, object],
    res: ExecutionResult,
    details: Mapping[str, object],
    rates: Mapping[str, float],
    *,
    eff_now: float,
    claim_ts: float | None,
    claim_dur: float | None,
) -> dict[str, object] | None:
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
        assistant_pack_duration_seconds=claim_dur,
    )
    return _save_merchant_status(
        ctx, updated, now_ts=eff_now, assistant_pack_claim_ts=claim_ts, assistant_pack_duration_seconds=claim_dur
    )


def record_merchant_trade_outcome(
    ctx: BridgeContext,
    res: ExecutionResult,
    *,
    dry_run: bool,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Persist `merchant_status` after dry-run or live `MERCHANT_TRADE` (probe, ledger, or 30m failure cooldown)."""
    if res.action.kind != "MERCHANT_TRADE":
        return None
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    claim_ts, claim_dur = _lookup_assistant_pack_claim_info(ctx, now_ts=eff_now)
    prev = get_merchant_status(ctx, now_ts=eff_now)
    details: Mapping[str, object] = res.details if isinstance(res.details, Mapping) else {}
    rates = _extract_rates_from_details(details)

    if is_merchant_post_end_open_failure(prev, res, now_ts=eff_now):
        updated_closed: dict[str, object] = {**prev, "active": False}
        err_l = bounded_api_str(res.validation_error or res.message, default="").lower()
        if "no such element" in err_l or "not found" in err_l:
            updated_closed["navi_has_merchant"] = False
        return _save_merchant_status(
            ctx,
            updated_closed,
            now_ts=eff_now,
            assistant_pack_claim_ts=claim_ts,
            assistant_pack_duration_seconds=claim_dur,
        )

    if dry_run:
        return _record_dry_run_merchant_read(
            ctx, prev, res, details, rates, eff_now=eff_now, claim_ts=claim_ts, claim_dur=claim_dur
        )

    pair = decode_merchant_target_id(res.action.target_id)
    from_id = pair[0] if pair is not None else safe_api_int(details.get("from"), 0)
    to_id = pair[1] if pair is not None else safe_api_int(details.get("to"), 0)
    from_key = TRADE_RES_ID_TO_KEY.get(from_id, "")
    to_key = TRADE_RES_ID_TO_KEY.get(to_id, "")
    amount = safe_api_int(details.get("given", details.get("amount", res.action.target_level)), 0)
    received = safe_api_int(details.get("received", details.get("expected_receive")), 0)
    planet_id = safe_api_int(details.get("planet_id", res.action.planet_id), 0)
    err_msg = bounded_api_str(res.validation_error or res.message, default="Live merchant trade failed.").strip()

    is_probe = is_merchant_over_cap_probe(res.action)
    if is_probe and not res.executed and not bool(details.get("fee_detected")) and details.get("before") is not None:
        probed_no = apply_merchant_over_cap_probe(
            prev,
            honored=False,
            now_ts=eff_now,
            note=f"Probe capped/refused ({err_msg[:180]}); keeping 95% cap",
        )
        return _save_merchant_status(
            ctx, probed_no, now_ts=eff_now, assistant_pack_claim_ts=claim_ts, assistant_pack_duration_seconds=claim_dur
        )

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
        assistant_pack_duration_seconds=claim_dur,
    )
    if is_probe and res.executed:
        actual = safe_api_int(details.get("actual_received_delta", details.get("to_delta", received)), received)
        updated = apply_merchant_over_cap_probe(
            updated,
            honored=True,
            now_ts=eff_now,
            note=f"Probe verified +{actual:,} {to_key} over cap",
        )
    saved = _save_merchant_status(
        ctx, updated, now_ts=eff_now, assistant_pack_claim_ts=claim_ts, assistant_pack_duration_seconds=claim_dur
    )
    if not res.executed:
        notify_merchant_trade_failure(ctx, res, from_id=from_id, to_id=to_id, amount=amount, error=err_msg)
    return saved


def sync_merchant_status_if_due(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    state: GameState | None,
    *,
    priority: str = "normal",
    now_ts: float | None = None,
) -> bool:
    """Inspect `F_Navi` (zero page loads); if active & not expired & 6h elapsed, refresh once."""
    from backend.runtime.bridge._merchant_sync import sync_merchant_status_if_due as _impl

    return _impl(
        ctx,
        client,
        state,
        priority=priority,
        now_ts=now_ts,
        lookup_claim_fn=_lookup_assistant_pack_claim_info,
        get_status_fn=get_merchant_status,
        save_fn=_save_merchant_status,
        record_navi_fn=record_merchant_navi_observation,
        record_menu_refresh_fn=record_merchant_menu_refresh,
        mem_cache=_MERCHANT_STATUS_BY_CTX,
    )


def recheck_merchant_after_space_pass_read(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    *,
    priority: str = "normal",
    now_ts: float | None = None,
) -> bool:
    """Re-check `F_Navi` once on a daily Space Pass read when an expired window still had `internalTrade`."""
    from backend.runtime.bridge._merchant_sync import recheck_merchant_after_space_pass_read as _impl

    return _impl(
        ctx,
        client,
        priority=priority,
        now_ts=now_ts,
        lookup_claim_fn=_lookup_assistant_pack_claim_info,
        get_status_fn=get_merchant_status,
        save_fn=_save_merchant_status,
        record_menu_refresh_fn=record_merchant_menu_refresh,
    )


__all__ = [
    "build_merchant_eval_summary",
    "get_merchant_mem_status",
    "get_merchant_public_status",
    "get_merchant_status",
    "has_merchant_mem_status",
    "is_merchant_post_end_open_failure",
    "recheck_merchant_after_space_pass_read",
    "record_merchant_activation",
    "record_merchant_menu_refresh",
    "record_merchant_navi_observation",
    "record_merchant_trade_outcome",
    "sync_merchant_status_if_due",
]
