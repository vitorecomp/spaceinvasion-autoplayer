"""Pure Merchant Assistant status schema, rolling 24h trade totals, expiry, and cooldown helpers."""

from __future__ import annotations

from collections.abc import Mapping
import math
import time

from backend.core.universe_profile import resolve_universe_profile

MERCHANT_STATUS_META_KEY: str = "merchant_status"
MERCHANT_REFRESH_INTERVAL_SECONDS: float = 6.0 * 3600.0
MERCHANT_FAILURE_COOLDOWN_SECONDS: float = 30.0 * 60.0
MERCHANT_DURATION_SECONDS: float = 24.0 * 3600.0
MERCHANT_SWEEP_BEFORE_END_SECONDS: float = 90.0 * 60.0
MERCHANT_CLOSE_MARGIN_SECONDS: float = 120.0
MERCHANT_END_MENU_REFRESH_DELAY_SECONDS: float = 60.0
MERCHANT_CLAIM_LOOKBACK_SECONDS: float = 25.0 * 3600.0
MERCHANT_FINAL_SWEEP_OFFSET_SECONDS: float = MERCHANT_DURATION_SECONDS - MERCHANT_SWEEP_BEFORE_END_SECONDS
MERCHANT_FINAL_SWEEP_MIN_TRADE: int = 100_000
MERCHANT_TRADE_LOG_WINDOW_SECONDS: float = 24.0 * 3600.0
MERCHANT_MAX_LOG_ENTRIES: int = 200
MERCHANT_RES_KEYS: tuple[str, ...] = ("pig_iron", "metal", "kryptonite", "spice")


def _opt_ts(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    return round(val, 3) if math.isfinite(val) and val > 0.0 else None


def _clean_rates(raw: object) -> dict[str, float]:
    out: dict[str, float] = {}
    if not isinstance(raw, Mapping):
        return out
    for key in MERCHANT_RES_KEYS:
        val = raw.get(key)
        if not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val)) and float(val) > 0:
            out[key] = float(val)
    return out


def _clean_recent_trades(raw: object, *, now_ts: float) -> list[dict[str, object]]:
    if not isinstance(raw, (list, tuple)):
        return []
    cutoff = now_ts - MERCHANT_TRADE_LOG_WINDOW_SECONDS
    cleaned: list[dict[str, object]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        ts = _opt_ts(item.get("ts"))
        from_res = str(item.get("from_res") or "").strip().lower()
        to_res = str(item.get("to_res") or "").strip().lower()
        raw_given, raw_recv, raw_pid = item.get("given"), item.get("received"), item.get("planet_id")
        if (
            ts is None
            or ts < cutoff
            or from_res not in MERCHANT_RES_KEYS
            or to_res not in MERCHANT_RES_KEYS
            or from_res == to_res
            or isinstance(raw_given, bool)
            or not isinstance(raw_given, int)
            or raw_given <= 0
            or isinstance(raw_recv, bool)
            or not isinstance(raw_recv, int)
            or raw_recv < 0
        ):
            continue
        pid = int(raw_pid) if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0 else 0
        cleaned.append(
            {
                "ts": ts,
                "planet_id": pid,
                "from_res": from_res,
                "to_res": to_res,
                "given": raw_given,
                "received": raw_recv,
            }
        )
    return cleaned[-MERCHANT_MAX_LOG_ENTRIES:] if len(cleaned) > MERCHANT_MAX_LOG_ENTRIES else cleaned


def _summarize_trades(recent_trades: list[dict[str, object]]) -> tuple[int, dict[str, int], dict[str, int]]:
    given = {k: 0 for k in MERCHANT_RES_KEYS}
    received = {k: 0 for k in MERCHANT_RES_KEYS}
    for row in recent_trades:
        fk, tk, gv, rv = (
            str(row.get("from_res") or ""),
            str(row.get("to_res") or ""),
            row.get("given"),
            row.get("received"),
        )
        if fk in given and isinstance(gv, int) and not isinstance(gv, bool) and gv > 0:
            given[fk] += gv
        if tk in received and isinstance(rv, int) and not isinstance(rv, bool) and rv > 0:
            received[tk] += rv
    return len(recent_trades), given, received


def _is_recent_claim(claim_ts: float | None, *, now_ts: float) -> bool:
    return claim_ts is not None and (now_ts - MERCHANT_CLAIM_LOOKBACK_SECONDS) <= claim_ts <= (now_ts + 60.0)


def _compute_window_bounds(
    *,
    first_seen_ts: float | None,
    claim_ts: float | None,
    explicit_started_ts: float | None,
    now_ts: float,
) -> tuple[float | None, float | None, float | None]:
    if _is_recent_claim(claim_ts, now_ts=now_ts):
        started = claim_ts
    elif explicit_started_ts is not None and first_seen_ts is not None and explicit_started_ts <= first_seen_ts:
        started = explicit_started_ts
    else:
        started = first_seen_ts if first_seen_ts is not None else explicit_started_ts
    if started is None:
        return None, None, None
    ends = round(started + MERCHANT_DURATION_SECONDS, 3)
    return round(started, 3), ends, round(ends - MERCHANT_SWEEP_BEFORE_END_SECONDS, 3)


def normalize_merchant_status(
    raw: object,
    *,
    now_ts: float | None = None,
    assistant_pack_claim_ts: float | None = None,
    merchant_permanent: bool | None = None,
) -> dict[str, object]:
    """Normalize persisted or partial `merchant_status` into the canonical persisted dictionary."""
    eff_now = float(now_ts) if isinstance(now_ts, (int, float)) and math.isfinite(float(now_ts)) else time.time()
    doc: Mapping[str, object] = raw if isinstance(raw, Mapping) else {}
    is_permanent = (
        bool(merchant_permanent)
        if merchant_permanent is not None
        else bool(doc.get("permanent", False) or resolve_universe_profile().merchant_permanent)
    )
    raw_navi = doc.get("navi_has_merchant")
    navi_has: bool | None = raw_navi if isinstance(raw_navi, bool) else None
    last_error = str(doc.get("last_error") or "").strip()[:300]
    first_seen_ts, last_seen_ts = _opt_ts(doc.get("first_seen_ts")), _opt_ts(doc.get("last_seen_ts"))
    last_navi_check_ts, last_read_ts = _opt_ts(doc.get("last_navi_check_ts")), _opt_ts(doc.get("last_read_ts"))
    cooldown_until_ts = _opt_ts(doc.get("cooldown_until_ts"))
    expired_started_ts = _opt_ts(doc.get("expired_started_ts"))
    end_menu_refreshed_started_ts = _opt_ts(doc.get("end_menu_refreshed_started_ts"))
    stored_claim_ts = _opt_ts(doc.get("assistant_pack_claim_ts"))
    ext_claim_ts = _opt_ts(assistant_pack_claim_ts)
    if ext_claim_ts is not None and _is_recent_claim(ext_claim_ts, now_ts=eff_now):
        # Do not silently un-expire without a menu_refresh confirming internalTrade.
        eff_claim_ts = (
            stored_claim_ts if (expired_started_ts is not None and ext_claim_ts > expired_started_ts) else ext_claim_ts
        )
    else:
        eff_claim_ts = stored_claim_ts if _is_recent_claim(stored_claim_ts, now_ts=eff_now) else None

    started_ts, ends_ts_estimate, sweep_from_ts = _compute_window_bounds(
        first_seen_ts=first_seen_ts,
        claim_ts=eff_claim_ts,
        explicit_started_ts=_opt_ts(doc.get("started_ts")),
        now_ts=eff_now,
    )
    if is_permanent:
        ends_ts_estimate = None
        sweep_from_ts = None
        expired_started_ts = None
        still_expired = False
    else:
        expired_by_clock = ends_ts_estimate is not None and eff_now >= (
            ends_ts_estimate - MERCHANT_CLOSE_MARGIN_SECONDS
        )
        if expired_by_clock and started_ts is not None:
            expired_started_ts = max(expired_started_ts, started_ts) if expired_started_ts is not None else started_ts
        still_expired = expired_by_clock or (
            expired_started_ts is not None and (started_ts is None or started_ts <= expired_started_ts)
        )
    recent_trades = _clean_recent_trades(doc.get("recent_trades"), now_ts=eff_now)
    trades_24h, given, received = _summarize_trades(recent_trades)

    if still_expired or navi_has is False:
        active = False
    elif navi_has is True:
        active = not bool(last_error)
    else:
        raw_active = doc.get("active")
        active = bool(raw_active) and not bool(last_error) if isinstance(raw_active, bool) else False

    out: dict[str, object] = {
        "active": active,
        "first_seen_ts": first_seen_ts,
        "last_seen_ts": last_seen_ts,
        "started_ts": started_ts,
        "ends_ts_estimate": ends_ts_estimate,
        "sweep_from_ts": sweep_from_ts,
        "assistant_pack_claim_ts": eff_claim_ts,
        "expired_started_ts": expired_started_ts,
        "end_menu_refreshed_started_ts": end_menu_refreshed_started_ts,
        "last_error": last_error,
        "navi_has_merchant": navi_has,
        "last_navi_check_ts": last_navi_check_ts,
        "last_read_ts": last_read_ts,
        "cooldown_until_ts": cooldown_until_ts,
        "rates": _clean_rates(doc.get("rates")),
        "recent_trades": recent_trades,
        "trades_24h": trades_24h,
        "given": given,
        "received": received,
    }
    if is_permanent:
        out["permanent"] = True
        out["duration_s"] = None
        out["source"] = str(doc.get("source") or "universe_permanent")
    return out


def clone_merchant_status(
    raw: Mapping[str, object],
    *,
    now_ts: float | None = None,
    assistant_pack_claim_ts: float | None = None,
) -> dict[str, object]:
    """Return a fresh normalized copy of `merchant_status`."""
    return normalize_merchant_status(raw, now_ts=now_ts, assistant_pack_claim_ts=assistant_pack_claim_ts)


def merchant_status_public_view(
    raw: Mapping[str, object] | None,
    *,
    now_ts: float | None = None,
    assistant_pack_claim_ts: float | None = None,
) -> dict[str, object]:
    """Return the compact operator/API `merchant_status` payload for `/dashboard` and `/bot_status`."""
    norm = normalize_merchant_status(raw, now_ts=now_ts, assistant_pack_claim_ts=assistant_pack_claim_ts)
    return {
        "active": bool(norm["active"]),
        "first_seen_ts": norm["first_seen_ts"],
        "last_seen_ts": norm["last_seen_ts"],
        "started_ts": norm["started_ts"],
        "ends_ts_estimate": norm["ends_ts_estimate"],
        "sweep_from_ts": norm["sweep_from_ts"],
        "last_error": str(norm["last_error"]),
        "cooldown_until_ts": norm["cooldown_until_ts"],
        "last_read_ts": norm["last_read_ts"],
        "rates": dict(norm["rates"]) if isinstance(norm["rates"], Mapping) else {},
        "trades_24h": int(norm["trades_24h"]) if isinstance(norm["trades_24h"], int) else 0,
        "given": dict(norm["given"]) if isinstance(norm["given"], Mapping) else {k: 0 for k in MERCHANT_RES_KEYS},
        "received": dict(norm["received"])
        if isinstance(norm["received"], Mapping)
        else {k: 0 for k in MERCHANT_RES_KEYS},
    }


def build_merchant_eval_payload(
    raw: Mapping[str, object] | None,
    *,
    now_ts: float | None = None,
    assistant_pack_claim_ts: float | None = None,
) -> dict[str, object]:
    """Return the `plan_eval_samples.empire_json['merchant']` summary dictionary."""
    norm = normalize_merchant_status(raw, now_ts=now_ts, assistant_pack_claim_ts=assistant_pack_claim_ts)
    return {
        "active": bool(norm["active"]),
        "trades_24h": int(norm["trades_24h"]) if isinstance(norm["trades_24h"], int) else 0,
        "given": dict(norm["given"]) if isinstance(norm["given"], Mapping) else {k: 0 for k in MERCHANT_RES_KEYS},
        "received": dict(norm["received"])
        if isinstance(norm["received"], Mapping)
        else {k: 0 for k in MERCHANT_RES_KEYS},
    }


def _is_permanent_merchant(status: Mapping[str, object] | None) -> bool:
    if isinstance(status, Mapping) and bool(status.get("permanent", False)):
        return True
    return resolve_universe_profile().merchant_permanent


def _resolve_ends_ts(status: Mapping[str, object]) -> float | None:
    if _is_permanent_merchant(status):
        return None
    ends = _opt_ts(status.get("ends_ts_estimate"))
    if ends is not None:
        return ends
    started = _opt_ts(status.get("started_ts")) or _opt_ts(status.get("first_seen_ts"))
    return round(started + MERCHANT_DURATION_SECONDS, 3) if started is not None else None


def is_merchant_expired(status: Mapping[str, object] | None, *, now_ts: float) -> bool:
    """Return True once `ends_ts_estimate - 120 s` has elapsed without a newer menu-confirmed claim."""
    if not isinstance(status, Mapping):
        return False
    if _is_permanent_merchant(status):
        return False
    expired_started, started = _opt_ts(status.get("expired_started_ts")), _opt_ts(status.get("started_ts"))
    if expired_started is not None and (started is None or started <= expired_started):
        return True
    ends = _resolve_ends_ts(status)
    return ends is not None and now_ts >= (ends - MERCHANT_CLOSE_MARGIN_SECONDS)


def is_merchant_window_closed(status: Mapping[str, object] | None, *, now_ts: float) -> bool:
    """Return True when the Merchant window is closed (`>= ends - 120 s`), expired, or absent from `F_Navi`."""
    if not isinstance(status, Mapping):
        return False
    if status.get("navi_has_merchant") is False:
        return True
    return is_merchant_expired(status, now_ts=now_ts)


def needs_merchant_end_menu_refresh(status: Mapping[str, object] | None, *, now_ts: float) -> bool:
    """Return True once `ends_ts_estimate + 60 s` has passed and the one post-end `menu_refresh` has not run."""
    if not isinstance(status, Mapping) or status.get("navi_has_merchant") is False:
        return False
    if _is_permanent_merchant(status):
        return False
    started = _opt_ts(status.get("started_ts")) or _opt_ts(status.get("first_seen_ts"))
    ends = _resolve_ends_ts(status)
    if started is None or ends is None or now_ts < (ends + MERCHANT_END_MENU_REFRESH_DELAY_SECONDS):
        return False
    refreshed = _opt_ts(status.get("end_menu_refreshed_started_ts"))
    return refreshed is None or refreshed < started


def needs_merchant_space_pass_recheck(status: Mapping[str, object] | None, *, now_ts: float) -> bool:
    """Return True when an expired window still had `internalTrade` at `ends + 60 s` and should re-check on Space Pass."""
    if not isinstance(status, Mapping) or status.get("navi_has_merchant") is not True:
        return False
    if not is_merchant_expired(status, now_ts=now_ts) or _opt_ts(status.get("end_menu_refreshed_started_ts")) is None:
        return False
    last_check = _opt_ts(status.get("last_navi_check_ts"))
    return last_check is None or (now_ts - last_check) >= 60.0


def apply_merchant_navi_observation(
    prev: Mapping[str, object] | None,
    *,
    navi_has_merchant: bool,
    now_ts: float,
    assistant_pack_claim_ts: float | None = None,
) -> dict[str, object]:
    """Update `merchant_status` after inspecting `F_Navi` (zero page loads)."""
    base = normalize_merchant_status(prev, now_ts=now_ts, assistant_pack_claim_ts=assistant_pack_claim_ts)
    updated: dict[str, object] = {
        **base,
        "navi_has_merchant": bool(navi_has_merchant),
        "last_navi_check_ts": round(now_ts, 3),
    }
    if navi_has_merchant and not is_merchant_expired(base, now_ts=now_ts):
        if base.get("first_seen_ts") is None or base.get("navi_has_merchant") is False:
            updated["first_seen_ts"] = round(now_ts, 3)
        updated["last_seen_ts"] = round(now_ts, 3)
        updated["active"] = not bool(base.get("last_error"))
    elif not navi_has_merchant:
        updated["active"] = False
    return normalize_merchant_status(updated, now_ts=now_ts, assistant_pack_claim_ts=assistant_pack_claim_ts)


def apply_merchant_menu_refresh(
    prev: Mapping[str, object] | None,
    *,
    navi_has_merchant: bool,
    now_ts: float,
    assistant_pack_claim_ts: float | None = None,
    mark_end_refreshed: bool = False,
) -> dict[str, object]:
    """Update `merchant_status` after a live `menu_refresh`; clears expiry only with a newer claim."""
    base = normalize_merchant_status(prev, now_ts=now_ts)
    started_ts = _opt_ts(base.get("started_ts")) or _opt_ts(base.get("first_seen_ts"))
    expired_started = _opt_ts(base.get("expired_started_ts"))
    updated: dict[str, object] = {
        **base,
        "navi_has_merchant": bool(navi_has_merchant),
        "last_navi_check_ts": round(now_ts, 3),
    }
    if not navi_has_merchant:
        updated["active"] = False
        if started_ts is not None and (mark_end_refreshed or expired_started is not None):
            updated["end_menu_refreshed_started_ts"] = started_ts
        return normalize_merchant_status(updated, now_ts=now_ts)

    ext_claim = _opt_ts(assistant_pack_claim_ts)
    has_newer_claim = (
        ext_claim is not None
        and _is_recent_claim(ext_claim, now_ts=now_ts)
        and (expired_started is None or ext_claim > expired_started)
    )
    if expired_started is not None:
        if not has_newer_claim:
            updated["active"] = False
            if mark_end_refreshed and started_ts is not None:
                updated["end_menu_refreshed_started_ts"] = started_ts
            return normalize_merchant_status(updated, now_ts=now_ts)
        updated.update(
            expired_started_ts=None,
            end_menu_refreshed_started_ts=None,
            assistant_pack_claim_ts=ext_claim,
            started_ts=ext_claim,
            first_seen_ts=round(now_ts, 3),
            last_seen_ts=round(now_ts, 3),
            last_error="",
            cooldown_until_ts=None,
            active=True,
        )
        return normalize_merchant_status(updated, now_ts=now_ts, assistant_pack_claim_ts=ext_claim)

    if base.get("first_seen_ts") is None or base.get("navi_has_merchant") is False:
        updated["first_seen_ts"] = round(now_ts, 3)
    if has_newer_claim and ext_claim is not None:
        updated["assistant_pack_claim_ts"] = ext_claim
    updated["last_seen_ts"] = round(now_ts, 3)
    updated["active"] = not bool(base.get("last_error"))
    return normalize_merchant_status(updated, now_ts=now_ts, assistant_pack_claim_ts=ext_claim)


def apply_merchant_page_read(
    prev: Mapping[str, object] | None,
    *,
    rates: Mapping[str, float] | None,
    fee_detected: bool,
    key_present: bool,
    error: str = "",
    now_ts: float,
    assistant_pack_claim_ts: float | None = None,
) -> dict[str, object]:
    """Update `merchant_status` after reading `internalTrade` (success or failure)."""
    base = normalize_merchant_status(prev, now_ts=now_ts, assistant_pack_claim_ts=assistant_pack_claim_ts)
    err_msg = error.strip()
    if not err_msg and fee_detected:
        err_msg = "Merchant page shows fee or urplasma marker inside #tradeForm."
    if not err_msg and not key_present:
        err_msg = "Merchant page is missing trade key token inside #tradeForm."
    updated: dict[str, object] = {**base, "last_read_ts": round(now_ts, 3)}
    if err_msg:
        updated.update(last_error=err_msg[:300], active=False)
    else:
        if base.get("first_seen_ts") is None:
            updated["first_seen_ts"] = round(now_ts, 3)
        updated.update(last_seen_ts=round(now_ts, 3), navi_has_merchant=True, last_error="", active=True)
        if rates:
            updated["rates"] = dict(rates)
    return normalize_merchant_status(updated, now_ts=now_ts, assistant_pack_claim_ts=assistant_pack_claim_ts)


def apply_merchant_trade_result(
    prev: Mapping[str, object] | None,
    *,
    succeeded: bool,
    planet_id: int,
    from_res: str,
    to_res: str,
    given: int,
    received: int,
    rates: Mapping[str, float] | None = None,
    error: str = "",
    now_ts: float,
    assistant_pack_claim_ts: float | None = None,
) -> dict[str, object]:
    """Record a live `MERCHANT_TRADE` execution outcome (success ledger or 30m failure cooldown)."""
    base = normalize_merchant_status(prev, now_ts=now_ts, assistant_pack_claim_ts=assistant_pack_claim_ts)
    raw_recent = base.get("recent_trades")
    recent: list[dict[str, object]] = list(raw_recent) if isinstance(raw_recent, list) else []
    updated: dict[str, object] = {**base, "last_read_ts": round(now_ts, 3)}
    if rates:
        updated["rates"] = dict(rates)
    if succeeded:
        if base.get("first_seen_ts") is None:
            updated["first_seen_ts"] = round(now_ts, 3)
        updated.update(
            last_seen_ts=round(now_ts, 3), navi_has_merchant=True, last_error="", cooldown_until_ts=None, active=True
        )
        if from_res in MERCHANT_RES_KEYS and to_res in MERCHANT_RES_KEYS and from_res != to_res and given > 0:
            recent.append(
                {
                    "ts": round(now_ts, 3),
                    "planet_id": max(0, int(planet_id)),
                    "from_res": from_res,
                    "to_res": to_res,
                    "given": int(given),
                    "received": max(0, int(received)),
                }
            )
            updated["recent_trades"] = recent
    else:
        updated.update(
            last_error=(error.strip() or "Live merchant trade failed.")[:300],
            cooldown_until_ts=round(now_ts + MERCHANT_FAILURE_COOLDOWN_SECONDS, 3),
            active=False,
        )
    return normalize_merchant_status(updated, now_ts=now_ts, assistant_pack_claim_ts=assistant_pack_claim_ts)


def is_merchant_in_cooldown(status: Mapping[str, object] | None, *, now_ts: float) -> bool:
    """Return True when the 30-minute post-failure cooldown is active."""
    until = _opt_ts(status.get("cooldown_until_ts")) if isinstance(status, Mapping) else None
    return until is not None and now_ts < until


def is_merchant_final_sweep(status: Mapping[str, object] | None, *, now_ts: float) -> bool:
    """Return True inside `[sweep_from_ts, ends_ts_estimate - 120 s)` while the window is open."""
    if not isinstance(status, Mapping) or is_merchant_window_closed(status, now_ts=now_ts):
        return False
    ends = _resolve_ends_ts(status)
    if ends is not None and now_ts >= (ends - MERCHANT_CLOSE_MARGIN_SECONDS):
        return False
    sweep_from = _opt_ts(status.get("sweep_from_ts"))
    if sweep_from is not None:
        return now_ts >= sweep_from
    if ends is not None:
        return now_ts >= (ends - MERCHANT_SWEEP_BEFORE_END_SECONDS)
    started = _opt_ts(status.get("started_ts")) or _opt_ts(status.get("first_seen_ts"))
    return started is not None and now_ts >= (started + MERCHANT_FINAL_SWEEP_OFFSET_SECONDS)


__all__ = [
    "MERCHANT_CLAIM_LOOKBACK_SECONDS",
    "MERCHANT_CLOSE_MARGIN_SECONDS",
    "MERCHANT_DURATION_SECONDS",
    "MERCHANT_END_MENU_REFRESH_DELAY_SECONDS",
    "MERCHANT_FAILURE_COOLDOWN_SECONDS",
    "MERCHANT_FINAL_SWEEP_MIN_TRADE",
    "MERCHANT_FINAL_SWEEP_OFFSET_SECONDS",
    "MERCHANT_MAX_LOG_ENTRIES",
    "MERCHANT_REFRESH_INTERVAL_SECONDS",
    "MERCHANT_RES_KEYS",
    "MERCHANT_STATUS_META_KEY",
    "MERCHANT_SWEEP_BEFORE_END_SECONDS",
    "MERCHANT_TRADE_LOG_WINDOW_SECONDS",
    "apply_merchant_menu_refresh",
    "apply_merchant_navi_observation",
    "apply_merchant_page_read",
    "apply_merchant_trade_result",
    "build_merchant_eval_payload",
    "clone_merchant_status",
    "is_merchant_expired",
    "is_merchant_final_sweep",
    "is_merchant_in_cooldown",
    "is_merchant_window_closed",
    "merchant_status_public_view",
    "needs_merchant_end_menu_refresh",
    "needs_merchant_space_pass_recheck",
    "normalize_merchant_status",
]
