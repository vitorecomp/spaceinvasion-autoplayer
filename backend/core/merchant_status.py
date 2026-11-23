"""Pure Merchant Assistant status schema, rolling 24h trade totals, and cooldown helpers."""

from __future__ import annotations

from collections.abc import Mapping
import math
import time

MERCHANT_STATUS_META_KEY: str = "merchant_status"
MERCHANT_REFRESH_INTERVAL_SECONDS: float = 6.0 * 3600.0
MERCHANT_FAILURE_COOLDOWN_SECONDS: float = 30.0 * 60.0
MERCHANT_FINAL_SWEEP_OFFSET_SECONDS: float = 23.0 * 3600.0
MERCHANT_FINAL_SWEEP_MIN_TRADE: int = 100_000
MERCHANT_TRADE_LOG_WINDOW_SECONDS: float = 24.0 * 3600.0
MERCHANT_MAX_LOG_ENTRIES: int = 200
MERCHANT_RES_KEYS: tuple[str, ...] = ("pig_iron", "metal", "kryptonite", "spice")


def _opt_ts(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    if not math.isfinite(val) or val <= 0.0:
        return None
    return round(val, 3)


def _clean_rates(raw: object) -> dict[str, float]:
    out: dict[str, float] = {}
    if not isinstance(raw, Mapping):
        return out
    for key in MERCHANT_RES_KEYS:
        val = raw.get(key)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        fval = float(val)
        if math.isfinite(fval) and fval > 0.0:
            out[key] = fval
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
        if ts is None or ts < cutoff:
            continue
        from_res = str(item.get("from_res") or "").strip().lower()
        to_res = str(item.get("to_res") or "").strip().lower()
        if from_res not in MERCHANT_RES_KEYS or to_res not in MERCHANT_RES_KEYS or from_res == to_res:
            continue
        raw_given = item.get("given")
        raw_recv = item.get("received")
        if isinstance(raw_given, bool) or not isinstance(raw_given, int) or raw_given <= 0:
            continue
        if isinstance(raw_recv, bool) or not isinstance(raw_recv, int) or raw_recv < 0:
            continue
        raw_pid = item.get("planet_id")
        pid = int(raw_pid) if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0 else 0
        cleaned.append(
            {
                "ts": ts,
                "planet_id": pid,
                "from_res": from_res,
                "to_res": to_res,
                "given": int(raw_given),
                "received": int(raw_recv),
            }
        )
    if len(cleaned) > MERCHANT_MAX_LOG_ENTRIES:
        cleaned = cleaned[-MERCHANT_MAX_LOG_ENTRIES:]
    return cleaned


def _summarize_trades(recent_trades: list[dict[str, object]]) -> tuple[int, dict[str, int], dict[str, int]]:
    given = {k: 0 for k in MERCHANT_RES_KEYS}
    received = {k: 0 for k in MERCHANT_RES_KEYS}
    for row in recent_trades:
        fk = str(row.get("from_res") or "")
        tk = str(row.get("to_res") or "")
        gv = row.get("given")
        rv = row.get("received")
        if fk in given and isinstance(gv, int) and not isinstance(gv, bool) and gv > 0:
            given[fk] += gv
        if tk in received and isinstance(rv, int) and not isinstance(rv, bool) and rv > 0:
            received[tk] += rv
    return len(recent_trades), given, received


def normalize_merchant_status(raw: object, *, now_ts: float | None = None) -> dict[str, object]:
    """Normalize persisted or partial `merchant_status` into the canonical persisted dictionary."""
    eff_now = float(now_ts) if isinstance(now_ts, (int, float)) and math.isfinite(float(now_ts)) else time.time()
    doc: Mapping[str, object] = raw if isinstance(raw, Mapping) else {}
    raw_navi = doc.get("navi_has_merchant")
    navi_has: bool | None = raw_navi if isinstance(raw_navi, bool) else None
    last_error = str(doc.get("last_error") or "").strip()[:300]
    first_seen_ts = _opt_ts(doc.get("first_seen_ts"))
    last_seen_ts = _opt_ts(doc.get("last_seen_ts"))
    last_navi_check_ts = _opt_ts(doc.get("last_navi_check_ts"))
    last_read_ts = _opt_ts(doc.get("last_read_ts"))
    cooldown_until_ts = _opt_ts(doc.get("cooldown_until_ts"))
    rates = _clean_rates(doc.get("rates"))
    recent_trades = _clean_recent_trades(doc.get("recent_trades"), now_ts=eff_now)
    trades_24h, given, received = _summarize_trades(recent_trades)

    if navi_has is False:
        active = False
    elif navi_has is True:
        active = not bool(last_error)
    else:
        raw_active = doc.get("active")
        active = bool(raw_active) and not bool(last_error) if isinstance(raw_active, bool) else False

    return {
        "active": active,
        "first_seen_ts": first_seen_ts,
        "last_seen_ts": last_seen_ts,
        "last_error": last_error,
        "navi_has_merchant": navi_has,
        "last_navi_check_ts": last_navi_check_ts,
        "last_read_ts": last_read_ts,
        "cooldown_until_ts": cooldown_until_ts,
        "rates": rates,
        "recent_trades": recent_trades,
        "trades_24h": trades_24h,
        "given": given,
        "received": received,
    }


def clone_merchant_status(raw: Mapping[str, object], *, now_ts: float | None = None) -> dict[str, object]:
    """Return a fresh normalized copy of `merchant_status`."""
    return normalize_merchant_status(raw, now_ts=now_ts)


def merchant_status_public_view(raw: Mapping[str, object] | None, *, now_ts: float | None = None) -> dict[str, object]:
    """Return the compact operator/API `merchant_status` payload for `/dashboard` and `/bot_status`."""
    norm = normalize_merchant_status(raw, now_ts=now_ts)
    return {
        "active": bool(norm["active"]),
        "first_seen_ts": norm["first_seen_ts"],
        "last_seen_ts": norm["last_seen_ts"],
        "last_error": str(norm["last_error"]),
        "cooldown_until_ts": norm["cooldown_until_ts"],
        "last_read_ts": norm["last_read_ts"],
        "rates": dict(norm["rates"]) if isinstance(norm["rates"], Mapping) else {},
        "trades_24h": int(norm["trades_24h"]) if isinstance(norm["trades_24h"], int) else 0,
        "given": dict(norm["given"]) if isinstance(norm["given"], Mapping) else {k: 0 for k in MERCHANT_RES_KEYS},
        "received": (
            dict(norm["received"]) if isinstance(norm["received"], Mapping) else {k: 0 for k in MERCHANT_RES_KEYS}
        ),
    }


def build_merchant_eval_payload(raw: Mapping[str, object] | None, *, now_ts: float | None = None) -> dict[str, object]:
    """Return the `plan_eval_samples.empire_json['merchant']` summary dictionary."""
    norm = normalize_merchant_status(raw, now_ts=now_ts)
    return {
        "active": bool(norm["active"]),
        "trades_24h": int(norm["trades_24h"]) if isinstance(norm["trades_24h"], int) else 0,
        "given": dict(norm["given"]) if isinstance(norm["given"], Mapping) else {k: 0 for k in MERCHANT_RES_KEYS},
        "received": (
            dict(norm["received"]) if isinstance(norm["received"], Mapping) else {k: 0 for k in MERCHANT_RES_KEYS}
        ),
    }


def apply_merchant_navi_observation(
    prev: Mapping[str, object] | None,
    *,
    navi_has_merchant: bool,
    now_ts: float,
) -> dict[str, object]:
    """Update `merchant_status` after inspecting `F_Navi` (zero page loads)."""
    base = normalize_merchant_status(prev, now_ts=now_ts)
    updated: dict[str, object] = {
        **base,
        "navi_has_merchant": bool(navi_has_merchant),
        "last_navi_check_ts": round(now_ts, 3),
    }
    if navi_has_merchant:
        if base.get("first_seen_ts") is None or base.get("navi_has_merchant") is False:
            updated["first_seen_ts"] = round(now_ts, 3)
        updated["last_seen_ts"] = round(now_ts, 3)
        updated["active"] = not bool(base.get("last_error"))
    else:
        updated["active"] = False
    return normalize_merchant_status(updated, now_ts=now_ts)


def apply_merchant_page_read(
    prev: Mapping[str, object] | None,
    *,
    rates: Mapping[str, float] | None,
    fee_detected: bool,
    key_present: bool,
    error: str = "",
    now_ts: float,
) -> dict[str, object]:
    """Update `merchant_status` after reading `internalTrade` (success or failure)."""
    base = normalize_merchant_status(prev, now_ts=now_ts)
    err_msg = error.strip()
    if not err_msg and fee_detected:
        err_msg = "Merchant page shows fee or urplasma marker inside #tradeForm."
    if not err_msg and not key_present:
        err_msg = "Merchant page is missing trade key token inside #tradeForm."
    updated: dict[str, object] = {
        **base,
        "last_read_ts": round(now_ts, 3),
    }
    if err_msg:
        updated["last_error"] = err_msg[:300]
        updated["active"] = False
    else:
        if base.get("first_seen_ts") is None:
            updated["first_seen_ts"] = round(now_ts, 3)
        updated["last_seen_ts"] = round(now_ts, 3)
        updated["navi_has_merchant"] = True
        updated["last_error"] = ""
        updated["active"] = True
        if rates:
            updated["rates"] = dict(rates)
    return normalize_merchant_status(updated, now_ts=now_ts)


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
) -> dict[str, object]:
    """Record a live `MERCHANT_TRADE` execution outcome (success ledger or 30m failure cooldown)."""
    base = normalize_merchant_status(prev, now_ts=now_ts)
    recent_raw = base.get("recent_trades")
    recent: list[dict[str, object]] = list(recent_raw) if isinstance(recent_raw, list) else []
    updated: dict[str, object] = {
        **base,
        "last_read_ts": round(now_ts, 3),
    }
    if rates:
        updated["rates"] = dict(rates)
    if succeeded:
        if base.get("first_seen_ts") is None:
            updated["first_seen_ts"] = round(now_ts, 3)
        updated["last_seen_ts"] = round(now_ts, 3)
        updated["navi_has_merchant"] = True
        updated["last_error"] = ""
        updated["cooldown_until_ts"] = None
        updated["active"] = True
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
        updated["last_error"] = (error.strip() or "Live merchant trade failed.")[:300]
        updated["cooldown_until_ts"] = round(now_ts + MERCHANT_FAILURE_COOLDOWN_SECONDS, 3)
        updated["active"] = False
    return normalize_merchant_status(updated, now_ts=now_ts)


def is_merchant_in_cooldown(status: Mapping[str, object] | None, *, now_ts: float) -> bool:
    """Return True when the 30-minute post-failure cooldown is active."""
    if not isinstance(status, Mapping):
        return False
    until = _opt_ts(status.get("cooldown_until_ts"))
    return until is not None and now_ts < until


def is_merchant_final_sweep(status: Mapping[str, object] | None, *, now_ts: float) -> bool:
    """Return True from `first_seen_ts + 23h` onward so bulk `min_trade` drops to `100,000`."""
    if not isinstance(status, Mapping):
        return False
    first_seen = _opt_ts(status.get("first_seen_ts"))
    return first_seen is not None and now_ts >= (first_seen + MERCHANT_FINAL_SWEEP_OFFSET_SECONDS)


__all__ = [
    "MERCHANT_FAILURE_COOLDOWN_SECONDS",
    "MERCHANT_FINAL_SWEEP_MIN_TRADE",
    "MERCHANT_FINAL_SWEEP_OFFSET_SECONDS",
    "MERCHANT_MAX_LOG_ENTRIES",
    "MERCHANT_REFRESH_INTERVAL_SECONDS",
    "MERCHANT_RES_KEYS",
    "MERCHANT_STATUS_META_KEY",
    "MERCHANT_TRADE_LOG_WINDOW_SECONDS",
    "apply_merchant_navi_observation",
    "apply_merchant_page_read",
    "apply_merchant_trade_result",
    "build_merchant_eval_payload",
    "clone_merchant_status",
    "is_merchant_final_sweep",
    "is_merchant_in_cooldown",
    "merchant_status_public_view",
    "normalize_merchant_status",
]
