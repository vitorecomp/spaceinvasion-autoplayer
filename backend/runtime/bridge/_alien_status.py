"""Persistent Alien Wave status mirror (`state_meta['alien_status']`) and periodic 6h scan."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import time
import weakref

from backend.core.alien_status import (
    ALIEN_SCAN_INTERVAL_SECONDS,
    ALIEN_STATUS_META_KEY,
    alien_status_from_scan_result,
    apply_alien_setup_to_status,
    clone_alien_status,
    normalize_alien_status,
)
from backend.core.model import GameState
from backend.runtime.bridge._alien_status_outcomes import record_alien_attack_outcome_impl
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError
from backend.session.executor import ExecutionResult, execute_alien_scan_impl, navi_has_alien_entry

_LOGGER = logging.getLogger(__name__)
_ALIEN_STATUS_BY_CTX: weakref.WeakKeyDictionary[BridgeContext, dict[str, object]] = weakref.WeakKeyDictionary()
_LAST_NAVI_CHECK_WALL_BY_CTX: weakref.WeakKeyDictionary[BridgeContext, float] = weakref.WeakKeyDictionary()
_FORCE_NAVI_RECHECK_BY_CTX: weakref.WeakKeyDictionary[BridgeContext, bool] = weakref.WeakKeyDictionary()
_ALIEN_NAVI_ACTIVE_RECHECK_SECONDS: float = 1800.0
_ALIEN_NAVI_IDLE_RECHECK_SECONDS: float = 300.0


def request_alien_navi_recheck(ctx: BridgeContext) -> None:
    """Bypass the idle `F_Navi` recheck throttle on the next `sync_alien_status_if_due` call."""
    _FORCE_NAVI_RECHECK_BY_CTX[ctx] = True


def get_alien_status(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return normalized persisted Alien Wave status (`WeakKeyDictionary` + `state_meta`)."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    cached = _ALIEN_STATUS_BY_CTX.get(ctx)
    if cached is None:
        raw_db: object = None
        if ctx.db is not None:
            raw_db = ctx.db.load_meta_json(ALIEN_STATUS_META_KEY)
        cached = normalize_alien_status(raw_db, now_ts=eff_now)
        _ALIEN_STATUS_BY_CTX[ctx] = cached
    return clone_alien_status(cached, now_ts=eff_now)


def has_alien_mem_status(ctx: BridgeContext) -> bool:
    """Return True when `ctx` has an already-hydrated in-memory Alien Wave status mirror."""
    return _ALIEN_STATUS_BY_CTX.get(ctx) is not None


def get_alien_mem_status(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return lock-free Alien Wave status from in-memory mirror without touching DB."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    cached = _ALIEN_STATUS_BY_CTX.get(ctx)
    return clone_alien_status(
        cached if cached is not None else normalize_alien_status(None, now_ts=eff_now), now_ts=eff_now
    )


def _save_alien_status(
    ctx: BridgeContext,
    raw_doc: Mapping[str, object],
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    clean = normalize_alien_status(raw_doc, now_ts=eff_now)
    _ALIEN_STATUS_BY_CTX[ctx] = clean
    if ctx.db is not None:
        ctx.db.save_meta_json(ALIEN_STATUS_META_KEY, clean)
    ctx.invalidate_dashboard_cache()
    return clone_alien_status(clean, now_ts=eff_now)


def save_alien_status(
    ctx: BridgeContext,
    raw_doc: Mapping[str, object],
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Persist normalized Alien Wave status into ctx cache and DB meta."""
    return _save_alien_status(ctx, raw_doc, now_ts=now_ts)


def record_alien_scan_result(
    ctx: BridgeContext,
    scan_result: Mapping[str, object],
    *,
    scanned_at_ts: float | None = None,
    navi_has_alien: bool | None = None,
) -> dict[str, object]:
    """Persist `alien_status` immediately after an operator or periodic `alien_scan`."""
    eff_now = safe_api_float(scanned_at_ts, time.time()) if scanned_at_ts is not None else time.time()
    prev = get_alien_status(ctx, now_ts=eff_now)
    updated = alien_status_from_scan_result(
        scan_result,
        prev_status=prev,
        scanned_at_ts=eff_now,
        navi_has_alien=navi_has_alien,
    )
    return _save_alien_status(ctx, updated, now_ts=eff_now)


def record_alien_setup_result(
    ctx: BridgeContext,
    res: ExecutionResult,
    *,
    dry_run: bool,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Update `alien_status` immediately after live `alien_wave_setup` composes a wave fleet."""
    if dry_run or not res.executed or res.action.kind != "ALIEN_WAVE_SETUP":
        return None
    details = res.details if isinstance(res.details, Mapping) else None
    parsed = details.get("parsed") if isinstance(details, Mapping) else None
    if not isinstance(parsed, Mapping):
        return None
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    prev = get_alien_status(ctx, now_ts=eff_now)
    updated = apply_alien_setup_to_status(prev, parsed, now_ts=eff_now)
    return _save_alien_status(ctx, updated, now_ts=eff_now)


def record_alien_attack_outcome(
    ctx: BridgeContext,
    res: ExecutionResult,
    *,
    dry_run: bool,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Update `alien_status` on `ALIEN_PROBE`, live `ALIEN_ATTACK` launch, AZ block, or error."""
    return record_alien_attack_outcome_impl(
        ctx,
        res,
        get_status=lambda c, ts: get_alien_status(c, now_ts=ts),
        save_status=lambda c, st, ts: _save_alien_status(c, st, now_ts=ts),
        dry_run=dry_run,
        now_ts=now_ts,
    )


def sync_alien_status_if_due(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    _state: GameState | None,
    *,
    priority: str = "normal",
    now_ts: float | None = None,
) -> bool:
    """Inspect `F_Navi` without page loads; if `internalAlien` exists and 6h elapsed, run `alien_scan`."""
    from backend.runtime.bridge._intel_messages import is_real_client_method

    if priority != "normal":
        return False
    if ctx.bot_control.get("captcha_blocked") or ctx.rate_limit_remaining() > 0.0:
        return False
    if client is None or not is_real_client_method(client, "open_alien_page"):
        return False
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    prev = get_alien_status(ctx, now_ts=eff_now)
    force_recheck = bool(_FORCE_NAVI_RECHECK_BY_CTX.pop(ctx, False))
    last_scan_ts = safe_api_float(prev.get("last_scan_ts"), 0.0)
    last_navi_ts = max(
        safe_api_float(prev.get("last_navi_check_ts"), 0.0),
        safe_api_float(_LAST_NAVI_CHECK_WALL_BY_CTX.get(ctx), 0.0),
    )
    prev_navi = prev.get("navi_has_alien")
    if (
        not force_recheck
        and prev_navi is True
        and last_scan_ts > 0.0
        and 0.0 <= (eff_now - last_scan_ts) < ALIEN_SCAN_INTERVAL_SECONDS
    ):
        last_probe = max(last_scan_ts, last_navi_ts)
        if 0.0 <= (eff_now - last_probe) < _ALIEN_NAVI_ACTIVE_RECHECK_SECONDS:
            return False
    elif (
        not force_recheck
        and prev_navi is False
        and last_navi_ts > 0.0
        and 0.0 <= (eff_now - last_navi_ts) < _ALIEN_NAVI_IDLE_RECHECK_SECONDS
    ):
        return False

    has_alien = navi_has_alien_entry(client)
    _LAST_NAVI_CHECK_WALL_BY_CTX[ctx] = eff_now
    if has_alien is False:
        if prev.get("navi_has_alien") is not False or bool(prev.get("wave_active")):
            _save_alien_status(
                ctx,
                {
                    **prev,
                    "wave_active": False,
                    "navi_has_alien": False,
                    "last_navi_check_ts": round(eff_now, 3),
                },
                now_ts=eff_now,
            )
        return False
    if has_alien is not True:
        return False

    last_scan_ts = safe_api_float(prev.get("last_scan_ts"), 0.0)
    just_appeared = prev.get("navi_has_alien") is False
    if last_scan_ts > 0.0 and not just_appeared and (eff_now - last_scan_ts) < ALIEN_SCAN_INTERVAL_SECONDS:
        return False

    try:
        scan_raw = execute_alien_scan_impl(client, priority=priority)
    except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
        raise
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Periodic normal alien_scan failed", exc_info=True)
        return False
    record_alien_scan_result(ctx, scan_raw, scanned_at_ts=eff_now, navi_has_alien=True)
    return True


__all__ = [
    "get_alien_status",
    "record_alien_attack_outcome",
    "record_alien_scan_result",
    "record_alien_setup_result",
    "request_alien_navi_recheck",
    "save_alien_status",
    "sync_alien_status_if_due",
]
