"""In-memory per-context 72-hour shipyard order fallback cache for live `BUILD_SHIP` executions."""

from __future__ import annotations

from collections.abc import Mapping
import re
import threading
import time
from weakref import WeakKeyDictionary

from backend.core._inflight import parse_ship_counts_text
from backend.core.catalog import cap_json_int
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.colony_escape_reserve import COLONY_ESCAPE_RESERVE_TAG
from backend.core.coords import normalize_coords
from backend.core.shipyard_ledger import (
    SHIPYARD_LEDGER_WINDOW_SECONDS,
    parse_ordered_message_qty_ship,
    resolve_ship_id,
)
from backend.runtime.bridge._context import BridgeContext
from backend.session.executor import ExecutionResult

_SHIPYARD_LEDGER_LOCK = threading.Lock()
_SHIPYARD_ORDERS_BY_CTX: WeakKeyDictionary[BridgeContext, dict[int, list[dict[str, object]]]] = WeakKeyDictionary()
_RESERVE_ORDERS_BY_CTX: WeakKeyDictionary[BridgeContext, dict[str, list[dict[str, object]]]] = WeakKeyDictionary()
_RESERVE_S3_RE = re.compile(r"\b(\d{1,9})x\s*s3\b", re.IGNORECASE | re.ASCII)


def extract_build_ship_id_qty(res: ExecutionResult) -> tuple[int | None, int | None]:
    """Extract canonical `(ship_id, quantity)` from a `BUILD_SHIP` `ExecutionResult`."""
    act = res.action
    sid = resolve_ship_id(
        act.target_id,
        target_name=str(act.target_name or ""),
        message=str(res.message or ""),
    )
    msg_qty, _msg_sid = parse_ordered_message_qty_ship(str(res.message or ""))
    if msg_qty is not None and msg_qty > 0:
        qty: int | None = msg_qty
    elif act.target_level is not None and coerce_int(act.target_level, 0) > 0:
        qty = coerce_int(act.target_level, 0)
    else:
        qty = None
    return sid, qty


def record_shipyard_order_if_executed(
    ctx: BridgeContext,
    res: ExecutionResult,
    *,
    dry_run: bool,
    ts: float | None = None,
) -> None:
    """Record an executed live `BUILD_SHIP` order in `ctx`'s memory cache when no DB ledger is attached."""
    if not res.executed or dry_run or res.action.kind != "BUILD_SHIP" or ctx.db is not None:
        return
    sid, qty = extract_build_ship_id_qty(res)
    if sid is None or sid <= 0 or qty is None or qty <= 0:
        return
    now = coerce_finite_float(ts, 0.0) if ts is not None else time.time()
    if now <= 0.0:
        now = time.time()
    pid = max(0, coerce_int(res.action.planet_id, 0))
    coords = normalize_coords(str(res.action.planet_coords or ""))
    if pid <= 0 and not coords:
        return
    entry: dict[str, object] = {"ts": round(now, 3), "ship_id": int(sid), "quantity": cap_json_int(int(qty))}
    if coords:
        entry["planet_coords"] = coords
    cutoff = now - SHIPYARD_LEDGER_WINDOW_SECONDS
    with _SHIPYARD_LEDGER_LOCK:
        per_ctx = _SHIPYARD_ORDERS_BY_CTX.get(ctx)
        if per_ctx is None:
            per_ctx = {}
            _SHIPYARD_ORDERS_BY_CTX[ctx] = per_ctx
        bucket = [r for r in per_ctx.get(pid, ()) if coerce_finite_float(r.get("ts"), 0.0) >= cutoff]
        bucket.append(entry)
        per_ctx[pid] = bucket


def get_shipyard_orders_mem(ctx: BridgeContext, *, now: float | None = None) -> dict[int, list[dict[str, object]]]:
    """Return trailing 72h in-memory `BUILD_SHIP` orders for `ctx` grouped by `planet_id`."""
    ref_now = coerce_finite_float(now, 0.0) if now is not None else time.time()
    if ref_now <= 0.0:
        ref_now = time.time()
    cutoff = ref_now - SHIPYARD_LEDGER_WINDOW_SECONDS
    with _SHIPYARD_LEDGER_LOCK:
        per_ctx = _SHIPYARD_ORDERS_BY_CTX.get(ctx)
        if not per_ctx:
            return {}
        out: dict[int, list[dict[str, object]]] = {}
        for pid, rows in per_ctx.items():
            kept = [dict(r) for r in rows if coerce_finite_float(r.get("ts"), 0.0) >= cutoff]
            if kept:
                out[int(pid)] = kept
        return out


def merge_build_ship_extra_details(
    res: ExecutionResult,
    extra_details: Mapping[str, object] | None,
    *,
    dry_run: bool,
) -> Mapping[str, object] | None:
    """Attach canonical `ship_id` and `quantity` to `extra_details` for live `BUILD_SHIP` executions."""
    if not res.executed or dry_run or res.action.kind != "BUILD_SHIP":
        return extra_details
    sid, qty = extract_build_ship_id_qty(res)
    if sid is None or qty is None:
        return extra_details
    merged = dict(extra_details) if extra_details is not None else {}
    merged.setdefault("ship_id", sid)
    merged.setdefault("quantity", qty)
    return merged


def merge_shipyard_orders_maps(*sources: object) -> dict[str, list[dict[str, object]]]:
    """Merge per-planet `{pid: [orders]}` mappings into JSON-friendly string-keyed buckets."""
    merged: dict[str, list[dict[str, object]]] = {}
    for src in sources:
        if not isinstance(src, Mapping):
            continue
        for raw_pid, raw_rows in src.items():
            pid_key = str(max(0, coerce_int(raw_pid, 0)))
            if not isinstance(raw_rows, (list, tuple)):
                continue
            bucket = merged.setdefault(pid_key, [])
            for item in raw_rows:
                if isinstance(item, Mapping):
                    bucket.append(dict(item))
    return merged


__all__ = [
    "extract_build_ship_id_qty",
    "get_colony_reserve_orders_mem",
    "get_shipyard_orders_mem",
    "merge_build_ship_extra_details",
    "merge_colony_escape_reserve_ledgers",
    "merge_shipyard_orders_maps",
    "record_colony_escape_reserve_order_if_executed",
    "record_shipyard_order_if_executed",
]


def _resolve_mem_now(ts: float | None) -> float:
    now = coerce_finite_float(ts, 0.0) if ts is not None else time.time()
    return now if now > 0.0 else time.time()


def _extract_reserve_station_qty(res: ExecutionResult) -> int:
    for txt in (str(res.action.target_name or ""), str(res.action.reason or ""), str(res.message or "")):
        if m := _RESERVE_S3_RE.search(txt):
            return max(0, coerce_int(m.group(1), 0))
        if (cnt := parse_ship_counts_text(txt).get("s3", 0)) > 0:
            return int(cnt)
    return 0


def record_colony_escape_reserve_order_if_executed(
    ctx: BridgeContext,
    res: ExecutionResult,
    *,
    dry_run: bool,
    ts: float | None = None,
) -> None:
    """Record live `[Colony escape reserve]` `BUILD_SHIP`/`STATION` `s3` in memory when no DB is attached."""
    if not res.executed or dry_run or ctx.db is not None:
        return
    if COLONY_ESCAPE_RESERVE_TAG not in str(res.action.reason or ""):
        return
    now = _resolve_mem_now(ts)
    cutoff = now - SHIPYARD_LEDGER_WINDOW_SECONDS
    if res.action.kind == "BUILD_SHIP":
        sid, qty = extract_build_ship_id_qty(res)
        if sid != 3 or qty is None or qty <= 0:
            return
        bucket_name = "hub_orders"
        row: dict[str, object] = {
            "ts": round(now, 3),
            "planet_id": max(0, coerce_int(res.action.planet_id, 0)),
            "quantity": cap_json_int(int(qty)),
        }
    elif res.action.kind == "STATION":
        qty_s = _extract_reserve_station_qty(res)
        if qty_s <= 0:
            return
        bucket_name = "station_orders"
        row = {"ts": round(now, 3), "quantity": cap_json_int(int(qty_s))}
    else:
        return
    with _SHIPYARD_LEDGER_LOCK:
        per_ctx = _RESERVE_ORDERS_BY_CTX.get(ctx)
        if per_ctx is None:
            per_ctx = {"hub_orders": [], "station_orders": []}
            _RESERVE_ORDERS_BY_CTX[ctx] = per_ctx
        kept = [r for r in per_ctx.get(bucket_name, ()) if coerce_finite_float(r.get("ts"), 0.0) >= cutoff]
        kept.append(row)
        per_ctx[bucket_name] = kept


def get_colony_reserve_orders_mem(ctx: BridgeContext, *, now: float | None = None) -> dict[str, object]:
    """Return trailing 72h/1h in-memory `[Colony escape reserve]` order/station ledger for `ctx`."""
    ref_now = _resolve_mem_now(now)
    cutoff_72h = ref_now - SHIPYARD_LEDGER_WINDOW_SECONDS
    cutoff_1h = ref_now - 3600.0
    with _SHIPYARD_LEDGER_LOCK:
        per_ctx = _RESERVE_ORDERS_BY_CTX.get(ctx)
        if not per_ctx:
            return {}
        hub_rows = [
            dict(r) for r in per_ctx.get("hub_orders", ()) if coerce_finite_float(r.get("ts"), 0.0) >= cutoff_72h
        ]
        st_rows = [
            dict(r) for r in per_ctx.get("station_orders", ()) if coerce_finite_float(r.get("ts"), 0.0) >= cutoff_72h
        ]
    if not hub_rows and not st_rows:
        return {}
    ord_72h = sum(max(0, coerce_int(r.get("quantity"), 0)) for r in hub_rows)
    ord_1h = sum(
        max(0, coerce_int(r.get("quantity"), 0)) for r in hub_rows if coerce_finite_float(r.get("ts"), 0.0) >= cutoff_1h
    )
    st_72h = sum(max(0, coerce_int(r.get("quantity"), 0)) for r in st_rows)
    return {
        "ordered_1h": cap_json_int(ord_1h),
        "ordered_72h": cap_json_int(ord_72h),
        "stationed_72h": cap_json_int(st_72h),
        "hub_orders": hub_rows,
    }


def merge_colony_escape_reserve_ledgers(base_ledger: object, mem_ledger: object) -> dict[str, object] | None:
    """Merge persisted DB reserve ledger with in-memory `[Colony escape reserve]` entries."""
    base = dict(base_ledger) if isinstance(base_ledger, Mapping) else {}
    mem = dict(mem_ledger) if isinstance(mem_ledger, Mapping) else {}
    if not base and not mem:
        return None
    if not mem:
        return base
    if not base:
        return mem
    base_orders = [dict(r) for r in (base.get("hub_orders") or ()) if isinstance(r, Mapping)]
    mem_orders = [dict(r) for r in (mem.get("hub_orders") or ()) if isinstance(r, Mapping)]
    return {
        "ordered_1h": cap_json_int(coerce_int(base.get("ordered_1h"), 0) + coerce_int(mem.get("ordered_1h"), 0)),
        "ordered_72h": cap_json_int(coerce_int(base.get("ordered_72h"), 0) + coerce_int(mem.get("ordered_72h"), 0)),
        "stationed_72h": cap_json_int(
            coerce_int(base.get("stationed_72h"), 0) + coerce_int(mem.get("stationed_72h"), 0)
        ),
        "hub_orders": [*base_orders, *mem_orders],
    }
