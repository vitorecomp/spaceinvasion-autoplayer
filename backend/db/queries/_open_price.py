"""Dynamic 14-day PostgreSQL query feeding `compute_open_price_economics`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
import json
import threading
import time

from sqlalchemy import asc, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.core._shipyard_ledger_parse import parse_ordered_message_qty_ship, resolve_ship_id
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.coords import extract_coords_from_text
from backend.core.open_price import (
    DEFAULT_RESPY_SPY_CONVERSION,
    DEFAULT_UNSPIED_SPY_CONVERSION,
    OPEN_PRICE_LOOKBACK_DAYS,
    compute_open_price_economics,
    default_open_price_economics,
    is_night_open_price_hour,
)
from backend.core.shipyard_ledger import STARBASE_SHIP_ID
from backend.core.starbase_value import StarbaseValueWeights, coerce_resource_weights
from backend.db.models.messages import BattleReport, RecycleReport
from backend.db.models.plan_eval import RuntimeEvent
from backend.db.models.settings import MetaEntry
from backend.db.models.telemetry import ActionHistory, HourlyProductionHistory
from backend.db.queries._spy_opens import _PRE_PAGE_SPY_ABORT_MARKERS

_FLEET_KINDS: tuple[str, ...] = ("ATTACK", "RECYCLE", "SPY", "TRANSPORT", "STATION", "COLONIZE")
_QUERY_KINDS: tuple[str, ...] = (*_FLEET_KINDS, "BUILD_SHIP")
_GATE_EVENT_KINDS: tuple[str, ...] = ("gate_detected", "gate_cleared")
_WEIGHT_META_KEYS: tuple[str, ...] = ("value_plan_state", "value_plan", "starbase_value_weights")
_CONV_WINDOW_SECONDS: float = 6.0 * 3600.0
_MIN_CONV_SAMPLES: int = 10
_OPEN_PRICE_CACHE_TTL_S: float = 30.0
_OPEN_PRICE_CACHE_LOCK = threading.Lock()
# Maps (bind_key, lookback_days, is_night) -> (mono_ts, eff_now, explicit_now_or_open, watermark, payload).
_OpenPriceCacheEntry = tuple[float, float, bool, tuple[object, ...], dict[str, object]]
_OPEN_PRICE_CACHE: dict[tuple[object, int, bool], _OpenPriceCacheEntry] = {}


def _json_dict(raw: str | None) -> dict[str, object]:
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return dict(obj) if isinstance(obj, Mapping) else {}


def _coerce_weights(raw: object) -> StarbaseValueWeights | None:
    if not isinstance(raw, Mapping):
        return None
    clean: dict[str, float] = {str(k): coerce_finite_float(v, 0.0) for k, v in raw.items()}
    return coerce_resource_weights(clean)


def _load_meta_weights(session: Session) -> StarbaseValueWeights | None:
    rows = session.execute(select(MetaEntry.key, MetaEntry.value).where(MetaEntry.key.in_(_WEIGHT_META_KEYS))).all()
    by_key = {str(r.key): str(r.value or "") for r in rows}
    for key in ("value_plan_state", "value_plan"):
        doc = _json_dict(by_key.get(key))
        if doc and (w := _coerce_weights(doc.get("prices") or doc.get("weights"))) is not None:
            return w
    if svw_raw := _json_dict(by_key.get("starbase_value_weights")):
        return _coerce_weights(svw_raw)
    return None


def _is_fleet_open_abort(message: str | None) -> bool:
    low = str(message or "").lower()
    return bool(low) and any(marker in low for marker in _PRE_PAGE_SPY_ABORT_MARKERS)


def _extract_spy_conversion(
    spy_events: list[tuple[float, str]],
    attack_coords_ts: dict[str, list[float]],
) -> tuple[float, float]:
    seen_targets: set[str] = set()
    u_tot, u_hit = 0, 0
    r_tot, r_hit = 0, 0
    for s_ts, coords in sorted(spy_events):
        is_respy = coords in seen_targets
        seen_targets.add(coords)
        atk_times = attack_coords_ts.get(coords, ())
        converted = any(s_ts <= ats <= (s_ts + _CONV_WINDOW_SECONDS) for ats in atk_times)
        if is_respy:
            r_tot += 1
            if converted:
                r_hit += 1
        else:
            u_tot += 1
            if converted:
                u_hit += 1
    u_rate = (u_hit / u_tot) if u_tot >= _MIN_CONV_SAMPLES else DEFAULT_UNSPIED_SPY_CONVERSION
    r_rate = (r_hit / r_tot) if r_tot >= _MIN_CONV_SAMPLES else DEFAULT_RESPY_SPY_CONVERSION
    return u_rate, r_rate


def _parse_starbase_order_qty(row: object) -> int | None:
    msg = str(getattr(row, "message", "") or "")
    tname = str(getattr(row, "target_name", "") or "")
    tid = getattr(row, "target_id", None)
    tlvl = coerce_int(getattr(row, "target_level", 0), 0)
    qty_msg, sid_msg = parse_ordered_message_qty_ship(msg)
    sid = sid_msg if sid_msg is not None else resolve_ship_id(tid, target_name=tname, message=msg)
    if sid != STARBASE_SHIP_ID:
        return None
    if qty_msg is not None and qty_msg > 0:
        return qty_msg
    return max(1, tlvl) if tlvl > 0 else 1


def _load_gate_events(session: Session, *, gate_since_ts: float, eff_now: float) -> list[tuple[float, str, str, str]]:
    gate_rows = session.execute(
        select(RuntimeEvent.ts, RuntimeEvent.kind, RuntimeEvent.details_json)
        .where(
            RuntimeEvent.kind.in_(_GATE_EVENT_KINDS),
            RuntimeEvent.ts >= gate_since_ts,
            RuntimeEvent.ts <= eff_now + 60.0,
        )
        .order_by(asc(RuntimeEvent.ts))
    ).all()
    out: list[tuple[float, str, str, str]] = []
    for r in gate_rows:
        det = _json_dict(r.details_json)
        out.append(
            (
                coerce_finite_float(r.ts, 0.0),
                str(r.kind or ""),
                str(det.get("requested_page") or ""),
                str(det.get("command_kind") or ""),
            )
        )
    return out


def _load_action_telemetry(
    session: Session,
    *,
    since_ts: float,
    eff_now: float,
) -> tuple[
    list[tuple[float, str]],
    list[tuple[float, int]],
    list[tuple[float, str]],
    dict[str, list[float]],
    float | None,
    float | None,
]:
    action_rows = session.execute(
        select(
            ActionHistory.ts,
            ActionHistory.kind,
            ActionHistory.target_id,
            ActionHistory.target_name,
            ActionHistory.target_level,
            ActionHistory.reason,
            ActionHistory.message,
        )
        .where(
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.kind.in_(_QUERY_KINDS),
            ActionHistory.ts >= since_ts,
            ActionHistory.ts <= eff_now + 60.0,
        )
        .order_by(asc(ActionHistory.ts))
    ).all()
    fleet_opens: list[tuple[float, str]] = []
    starbase_orders: list[tuple[float, int]] = []
    spy_events: list[tuple[float, str]] = []
    attack_coords_ts: dict[str, list[float]] = {}
    first_sb_ts: float | None = None
    first_act_ts: float | None = None
    for r in action_rows:
        ts_val = coerce_finite_float(r.ts, 0.0)
        if ts_val <= 0.0:
            continue
        kind = str(r.kind or "").upper()
        if kind == "BUILD_SHIP":
            if (sb_qty := _parse_starbase_order_qty(r)) is not None:
                starbase_orders.append((ts_val, sb_qty))
                if first_sb_ts is None or ts_val < first_sb_ts:
                    first_sb_ts = ts_val
            continue
        if _is_fleet_open_abort(r.message):
            continue
        if first_act_ts is None or ts_val < first_act_ts:
            first_act_ts = ts_val
        fleet_opens.append((ts_val, kind))
        if kind in ("SPY", "ATTACK"):
            coords = extract_coords_from_text(f"{r.target_name or ''} {r.reason or ''} {r.message or ''}")
            if coords:
                if kind == "SPY":
                    spy_events.append((ts_val, coords))
                else:
                    attack_coords_ts.setdefault(coords, []).append(ts_val)
    if first_sb_ts is not None:
        prior = session.execute(
            select(
                ActionHistory.ts,
                ActionHistory.target_id,
                ActionHistory.target_name,
                ActionHistory.target_level,
                ActionHistory.message,
            )
            .where(
                ActionHistory.executed == 1,
                ActionHistory.dry_run == 0,
                ActionHistory.kind == "BUILD_SHIP",
                ActionHistory.ts < since_ts,
            )
            .limit(200)
        ).all()
        if any(_parse_starbase_order_qty(pr) is not None for pr in prior):
            first_sb_ts = None
    return fleet_opens, starbase_orders, spy_events, attack_coords_ts, first_sb_ts, first_act_ts


def _session_bind_key(session: Session) -> object:
    try:
        bind = session.get_bind()
    except SQLAlchemyError:
        return id(session)
    url_str = str(getattr(bind, "url", "") or "")
    if url_str and ":memory:" not in url_str:
        return url_str
    return id(bind)


def _query_watermark_and_hr_first(
    session: Session, *, since_ts: float, eff_now: float
) -> tuple[tuple[object, ...], float | None]:
    rt_ok = RuntimeEvent.kind.in_(_GATE_EVENT_KINDS)
    ah_ok = (ActionHistory.executed == 1) & (ActionHistory.dry_run == 0) & ActionHistory.kind.in_(_QUERY_KINDS)
    mk_ok = MetaEntry.key.in_(_WEIGHT_META_KEYS)
    row = session.execute(
        select(
            select(func.count(RuntimeEvent.id)).where(rt_ok).scalar_subquery(),
            select(func.coalesce(func.max(RuntimeEvent.id), 0)).where(rt_ok).scalar_subquery(),
            select(func.count(ActionHistory.id)).where(ah_ok).scalar_subquery(),
            select(func.coalesce(func.max(ActionHistory.id), 0)).where(ah_ok).scalar_subquery(),
            select(func.count(BattleReport.id)).scalar_subquery(),
            select(func.coalesce(func.max(BattleReport.id), 0)).scalar_subquery(),
            select(func.count(RecycleReport.id)).scalar_subquery(),
            select(func.coalesce(func.max(RecycleReport.id), 0)).scalar_subquery(),
            select(func.min(HourlyProductionHistory.recorded_at))
            .where(HourlyProductionHistory.recorded_at >= since_ts, HourlyProductionHistory.recorded_at <= eff_now)
            .scalar_subquery(),
            select(func.coalesce(func.max(MetaEntry.updated_ts), -1.0)).where(mk_ok).scalar_subquery(),
            select(func.max(MetaEntry.value)).where(mk_ok).scalar_subquery(),
            select(func.min(MetaEntry.value)).where(mk_ok).scalar_subquery(),
        )
    ).one()
    raw_hr = row[8]
    hr_first = coerce_finite_float(raw_hr, 0.0) if raw_hr is not None else None
    return (*tuple(row[:8]), hr_first, row[9], row[10], row[11]), hr_first


def _clean_res4(r0: object, r1: object, r2: object, r3: object) -> tuple[int, int, int, int]:
    return (max(0, coerce_int(r0, 0)), max(0, coerce_int(r1, 0)), max(0, coerce_int(r2, 0)), max(0, coerce_int(r3, 0)))


def _unpack_preloaded_battle(item: object) -> tuple[float, tuple[int, int, int, int]] | None:
    if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (tuple, list)):
        raw_bl = item[1]
        return coerce_finite_float(item[0], 0.0), _clean_res4(raw_bl[0], raw_bl[1], raw_bl[2], raw_bl[3])
    loot = getattr(item, "loot", None)
    if isinstance(loot, Mapping):
        return coerce_finite_float(getattr(item, "ts", 0.0), 0.0), _clean_res4(
            loot.get("pig_iron"), loot.get("metal"), loot.get("kryptonite"), loot.get("spice")
        )
    return None


def _load_inflows_and_battles(
    session: Session,
    *,
    since_ts: float,
    eff_now: float,
    preloaded_battles: Sequence[object] | None = None,
) -> tuple[list[tuple[float, tuple[int, int, int, int]]], list[tuple[int, int, int, int]]]:
    battle_items: list[tuple[float, tuple[int, int, int, int]]] = []
    if preloaded_battles is not None:
        for item in preloaded_battles:
            if (parsed := _unpack_preloaded_battle(item)) is not None and since_ts <= parsed[0] <= eff_now + 60.0:
                battle_items.append(parsed)
    else:
        br_rows = session.execute(
            select(
                BattleReport.ts, BattleReport.pig_iron, BattleReport.metal, BattleReport.kryptonite, BattleReport.spice
            ).where(BattleReport.ts >= since_ts, BattleReport.ts <= eff_now + 60.0)
        ).all()
        battle_items = [
            (coerce_finite_float(r.ts, 0.0), _clean_res4(r.pig_iron, r.metal, r.kryptonite, r.spice)) for r in br_rows
        ]
    battle_loots = [bl for _ts, bl in battle_items]
    fleet_inflows = list(battle_items)
    rr_rows = session.execute(
        select(
            RecycleReport.ts,
            RecycleReport.harvested_pig_iron,
            RecycleReport.harvested_metal,
            RecycleReport.harvested_kryptonite,
            RecycleReport.harvested_spice,
        ).where(RecycleReport.ts >= since_ts, RecycleReport.ts <= eff_now + 60.0)
    ).all()
    fleet_inflows.extend(
        (
            coerce_finite_float(r.ts, 0.0),
            _clean_res4(r.harvested_pig_iron, r.harvested_metal, r.harvested_kryptonite, r.harvested_spice),
        )
        for r in rr_rows
    )
    return fleet_inflows, battle_loots


def query_open_price_economics(
    session: Session,
    *,
    now: float | None = None,
    lookback_days: int = OPEN_PRICE_LOOKBACK_DAYS,
    preloaded_battles: Sequence[object] | None = None,
    preloaded_window_seconds: float | None = None,
) -> dict[str, object]:
    """Query PostgreSQL telemetry over `lookback_days` and compute dynamic `open_price_economics`."""
    eff_now = time.time() if now is None else float(now)
    eff_days = max(1, int(lookback_days))
    since_ts = eff_now - eff_days * 86400.0
    use_preloaded = (
        preloaded_battles
        if (
            preloaded_battles is not None
            and (
                preloaded_window_seconds is None
                or coerce_finite_float(preloaded_window_seconds, -1.0) >= eff_days * 86400.0
            )
        )
        else None
    )
    cache_key = (_session_bind_key(session), eff_days, is_night_open_price_hour(eff_now))
    mono_now = time.monotonic()
    try:
        watermark, hr_first = _query_watermark_and_hr_first(session, since_ts=since_ts, eff_now=eff_now)
        with _OPEN_PRICE_CACHE_LOCK:
            cached = _OPEN_PRICE_CACHE.get(cache_key)
        if cached is not None:
            c_mono, c_eff_now, c_open_checks, c_wm, c_payload = cached
            max_dt = 0.0 if (now is not None and c_open_checks) else (5.0 if c_open_checks else _OPEN_PRICE_CACHE_TTL_S)
            if (
                (mono_now - c_mono) <= _OPEN_PRICE_CACHE_TTL_S
                and abs(eff_now - c_eff_now) <= max_dt
                and c_wm == watermark
            ):
                return copy.deepcopy(c_payload)

        weights = _load_meta_weights(session)
        gate_events = _load_gate_events(session, gate_since_ts=since_ts - 86400.0, eff_now=eff_now)
        fleet_opens, starbase_orders, spy_events, attack_coords_ts, first_sb_ts, first_act_ts = _load_action_telemetry(
            session, since_ts=since_ts, eff_now=eff_now
        )
        min_act = hr_first if hr_first is not None else (first_act_ts or since_ts)
        if first_act_ts is not None and min_act > first_act_ts:
            min_act = first_act_ts
        fleet_inflows, battle_loots = _load_inflows_and_battles(
            session, since_ts=since_ts, eff_now=eff_now, preloaded_battles=use_preloaded
        )
    except SQLAlchemyError:
        return default_open_price_economics()

    payload = compute_open_price_economics(
        gate_events=gate_events,
        fleet_opens=fleet_opens,
        starbase_orders=starbase_orders,
        fleet_inflows=fleet_inflows,
        weights=weights,
        now_ts=eff_now,
        lookback_days=eff_days,
        starbase_unlock_ts=first_sb_ts,
        spy_conversion=_extract_spy_conversion(spy_events, attack_coords_ts),
        min_activity_ts=min_act,
        battle_loots=battle_loots,
    )
    has_open = coerce_int(payload.get("open_checks_included"), 0) > 0
    with _OPEN_PRICE_CACHE_LOCK:
        _OPEN_PRICE_CACHE[cache_key] = (mono_now, eff_now, has_open, watermark, copy.deepcopy(payload))
    return payload


__all__ = ["query_open_price_economics"]
