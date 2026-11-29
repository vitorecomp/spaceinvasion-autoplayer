"""Cached read-only summary of active and historical incoming hostile attacks for `/dashboard`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import threading
import time

from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import (
    alert_watch_key,
    is_attack_alert_active,
    is_hostile_attack_alert,
    normalize_alert_mission,
    resolve_alert_target_planets,
    resolve_starbase_hub_planet_id,
)
from backend.core.model import GameState
from backend.core.redaction import redact_text
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int

_LOGGER = logging.getLogger(__name__)
_HOSTILE_HISTORY_KINDS: tuple[str, str] = ("hostile_alert_detected", "hostile_alert_resolved")
_CACHE_LOCK = threading.Lock()
_CACHE_TTL_S = 15.0
_DB_ROWS_CACHE: dict[int, tuple[tuple[tuple[int, int, int] | None, int], float, list[dict[str, object]]]] = {}
_MAX_CACHE_ENTRIES = 8


def invalidate_hostile_attack_history_cache(ctx: BridgeContext) -> None:
    """Drop cached DB hostile history rows for `ctx` after new lifecycle events are logged."""
    with _CACHE_LOCK:
        _DB_ROWS_CACHE.pop(id(ctx), None)


def _clean_text(val: object) -> str:
    return redact_text(str(val or "").strip())


def _clean_opt_ts(val: object) -> float | None:
    num = safe_api_float(val, 0.0)
    return round(num, 3) if num > 0.0 else None


def _clean_pids(raw: object) -> list[int]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    out: list[int] = []
    for item in raw:
        pid = safe_api_int(item, 0)
        if pid > 0 and pid not in out:
            out.append(pid)
    return out


def _load_db_hostile_rows_cached(ctx: BridgeContext, *, db_limit: int) -> list[dict[str, object]]:
    if ctx.db is None:
        return []
    tok = ctx.db_total_changes_token()
    now_mono = time.monotonic()
    cache_key = id(ctx)
    with _CACHE_LOCK:
        cached = _DB_ROWS_CACHE.get(cache_key)
        if cached is not None and cached[0] == (tok, db_limit) and (now_mono - cached[1]) < _CACHE_TTL_S:
            return [dict(r) for r in cached[2]]
    try:
        raw = ctx.db.get_runtime_events(kinds=_HOSTILE_HISTORY_KINDS, limit=db_limit)
    except (OSError, RuntimeError, TypeError, ValueError):
        _LOGGER.debug("Failed loading hostile attack history from runtime_events", exc_info=True)
        return []
    rows = [dict(r) for r in raw if isinstance(r, Mapping)] if isinstance(raw, Sequence) else []
    with _CACHE_LOCK:
        if len(_DB_ROWS_CACHE) >= _MAX_CACHE_ENTRIES:
            _DB_ROWS_CACHE.clear()
        _DB_ROWS_CACHE[cache_key] = ((tok, db_limit), now_mono, [dict(r) for r in rows])
    return rows


def _merge_event_row(by_key: dict[str, dict[str, object]], row: Mapping[str, object]) -> None:
    kind = str(row.get("kind") or "").strip().lower()
    raw_det = row.get("details")
    det: Mapping[str, object] = raw_det if isinstance(raw_det, Mapping) else {}
    ev_ts = _clean_opt_ts(row.get("ts"))
    raw_key = str(det.get("alert_key") or "").strip()
    key = raw_key or f"ev:{safe_api_int(row.get('id'), 0)}"
    cur = by_key.get(key)
    if cur is None:
        cur = {
            "alert_key": key,
            "status": "detected",
            "mission": "ATTACK",
            "attacker": "",
            "attacker_id": None,
            "origin_coords": "",
            "target_coords": "",
            "target_pids": [],
            "ships_detail": "",
            "first_seen_ts": None,
            "last_seen_ts": None,
            "arrival_ts": None,
            "resolved_ts": None,
            "outcome": "",
        }
        by_key[key] = cur

    if mission := normalize_alert_mission(det.get("mission")):
        cur["mission"] = mission
    if attacker := _clean_text(det.get("attacker")):
        cur["attacker"] = attacker
    att_id = safe_api_int(det.get("attacker_id"), 0)
    if att_id > 0:
        cur["attacker_id"] = att_id
    if origin := normalize_coords(str(det.get("origin_coords") or "")):
        cur["origin_coords"] = origin
    if target := normalize_coords(str(det.get("target_coords") or "")):
        cur["target_coords"] = target
    if pids := _clean_pids(det.get("target_pids")):
        cur["target_pids"] = pids
    if ships := _clean_text(det.get("ships_detail")):
        cur["ships_detail"] = ships

    first_ts = _clean_opt_ts(det.get("first_seen_ts")) or ev_ts
    last_ts = _clean_opt_ts(det.get("last_seen_ts")) or ev_ts
    arr_ts = _clean_opt_ts(det.get("arrival_ts"))
    if first_ts is not None and (
        cur["first_seen_ts"] is None or first_ts < safe_api_float(cur["first_seen_ts"], first_ts)
    ):
        cur["first_seen_ts"] = first_ts
    if last_ts is not None and (cur["last_seen_ts"] is None or last_ts > safe_api_float(cur["last_seen_ts"], 0.0)):
        cur["last_seen_ts"] = last_ts
    if arr_ts is not None:
        cur["arrival_ts"] = arr_ts

    if kind == "hostile_alert_resolved":
        outcome = str(det.get("outcome") or "").strip().lower() or "resolved"
        cur["outcome"] = outcome
        cur["status"] = outcome
        cur["resolved_ts"] = _clean_opt_ts(det.get("resolved_ts")) or ev_ts


def _overlay_active_alerts(
    by_key: dict[str, dict[str, object]],
    dash_state: GameState | None,
    *,
    now_ts: float,
) -> None:
    if dash_state is None:
        return
    hub_id = resolve_starbase_hub_planet_id(dash_state)
    for fa in dash_state.fleet_alerts or ():
        if not is_hostile_attack_alert(fa) or not is_attack_alert_active(fa, now_ts=now_ts):
            continue
        key = alert_watch_key(fa)
        targets = resolve_alert_target_planets(dash_state, fa, hub_planet_id=hub_id)
        pids = [int(p.planet_id) for p in targets if int(p.planet_id) > 0]
        target_coords = normalize_coords(str(fa.target_coords or "")) or (
            normalize_coords(targets[0].coords) if targets else ""
        )
        arr_ts = _clean_opt_ts(fa.arrival_ts)
        if arr_ts is None and fa.remaining_seconds is not None:
            rem = safe_api_float(fa.remaining_seconds, 0.0)
            if rem > 0.0:
                arr_ts = round(now_ts + rem, 3)
        cur = by_key.get(key)
        first_seen = _clean_opt_ts(cur.get("first_seen_ts")) if cur is not None else None
        by_key[key] = {
            "alert_key": key,
            "status": "active",
            "mission": normalize_alert_mission(fa.mission),
            "attacker": _clean_text(fa.attacker) or (str(cur.get("attacker") or "") if cur else ""),
            "attacker_id": fa.attacker_id if fa.attacker_id else (cur.get("attacker_id") if cur else None),
            "origin_coords": normalize_coords(str(fa.origin_coords or ""))
            or (str(cur.get("origin_coords") or "") if cur else ""),
            "target_coords": target_coords or (str(cur.get("target_coords") or "") if cur else ""),
            "target_pids": pids or (_clean_pids(cur.get("target_pids")) if cur else []),
            "ships_detail": _clean_text(fa.ships_detail) or (str(cur.get("ships_detail") or "") if cur else ""),
            "first_seen_ts": first_seen or round(now_ts, 3),
            "last_seen_ts": round(now_ts, 3),
            "arrival_ts": arr_ts or (_clean_opt_ts(cur.get("arrival_ts")) if cur else None),
            "resolved_ts": None,
            "outcome": "",
        }


def _sort_key(item: Mapping[str, object]) -> tuple[int, float]:
    if str(item.get("status") or "") == "active":
        arr = safe_api_float(item.get("arrival_ts"), 9e12)
        return (0, arr)
    ref_ts = max(
        safe_api_float(item.get("resolved_ts"), 0.0),
        safe_api_float(item.get("first_seen_ts"), 0.0),
        safe_api_float(item.get("arrival_ts"), 0.0),
    )
    return (1, -ref_ts)


def get_hostile_attack_history(
    ctx: BridgeContext,
    dash_state: GameState | None,
    *,
    limit: int = 200,
    now_ts: float | None = None,
) -> list[dict[str, object]]:
    """Return deduplicated active + historical incoming hostile attacks (active first, then newest)."""
    eff_now = safe_api_float(now_ts, 0.0) if now_ts is not None else time.time()
    if eff_now <= 0.0:
        eff_now = time.time()
    rows = _load_db_hostile_rows_cached(ctx, db_limit=max(100, min(1000, int(limit) * 3)))
    by_key: dict[str, dict[str, object]] = {}
    for row in rows:
        _merge_event_row(by_key, row)
    _overlay_active_alerts(by_key, dash_state, now_ts=eff_now)
    for item in by_key.values():
        if item["status"] == "detected":
            arr = safe_api_float(item.get("arrival_ts"), 0.0)
            if arr > 0.0 and eff_now >= arr:
                item["status"] = "expired"
                item["outcome"] = "expired"
    ordered = sorted(by_key.values(), key=_sort_key)
    return ordered[: max(1, int(limit))]
