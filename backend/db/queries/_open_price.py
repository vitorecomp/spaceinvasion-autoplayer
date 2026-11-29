"""Dynamic 14-day PostgreSQL query feeding `compute_open_price_economics`."""

from __future__ import annotations

from collections.abc import Mapping
import json
import time

from sqlalchemy import asc, select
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
_CONV_WINDOW_SECONDS: float = 6.0 * 3600.0
_MIN_CONV_SAMPLES: int = 10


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
    rows = session.execute(
        select(MetaEntry.key, MetaEntry.value).where(
            MetaEntry.key.in_(("value_plan_state", "value_plan", "starbase_value_weights"))
        )
    ).all()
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
            RuntimeEvent.kind.in_(("gate_detected", "gate_cleared")),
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
        coords = extract_coords_from_text(f"{r.target_name or ''} {r.reason or ''} {r.message or ''}")
        if kind == "SPY" and coords:
            spy_events.append((ts_val, coords))
        elif kind == "ATTACK" and coords:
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


def _load_inflows_and_battles(
    session: Session, *, since_ts: float, eff_now: float
) -> tuple[list[tuple[float, tuple[int, int, int, int]]], list[tuple[int, int, int, int]]]:
    br_rows = session.execute(
        select(
            BattleReport.ts, BattleReport.pig_iron, BattleReport.metal, BattleReport.kryptonite, BattleReport.spice
        ).where(BattleReport.ts >= since_ts, BattleReport.ts <= eff_now + 60.0)
    ).all()
    rr_rows = session.execute(
        select(
            RecycleReport.ts,
            RecycleReport.harvested_pig_iron,
            RecycleReport.harvested_metal,
            RecycleReport.harvested_kryptonite,
            RecycleReport.harvested_spice,
        ).where(RecycleReport.ts >= since_ts, RecycleReport.ts <= eff_now + 60.0)
    ).all()
    battle_loots: list[tuple[int, int, int, int]] = [
        (
            max(0, coerce_int(r.pig_iron, 0)),
            max(0, coerce_int(r.metal, 0)),
            max(0, coerce_int(r.kryptonite, 0)),
            max(0, coerce_int(r.spice, 0)),
        )
        for r in br_rows
    ]
    fleet_inflows: list[tuple[float, tuple[int, int, int, int]]] = [
        (coerce_finite_float(r.ts, 0.0), bl) for r, bl in zip(br_rows, battle_loots, strict=True)
    ]
    fleet_inflows.extend(
        (
            coerce_finite_float(r.ts, 0.0),
            (
                max(0, coerce_int(r.harvested_pig_iron, 0)),
                max(0, coerce_int(r.harvested_metal, 0)),
                max(0, coerce_int(r.harvested_kryptonite, 0)),
                max(0, coerce_int(r.harvested_spice, 0)),
            ),
        )
        for r in rr_rows
    )
    return fleet_inflows, battle_loots


def query_open_price_economics(
    session: Session,
    *,
    now: float | None = None,
    lookback_days: int = OPEN_PRICE_LOOKBACK_DAYS,
) -> dict[str, object]:
    """Query PostgreSQL telemetry over `lookback_days` and compute dynamic `open_price_economics`."""
    eff_now = time.time() if now is None else float(now)
    eff_days = max(1, int(lookback_days))
    since_ts = eff_now - eff_days * 86400.0
    try:
        weights = _load_meta_weights(session)
        gate_events = _load_gate_events(session, gate_since_ts=since_ts - 86400.0, eff_now=eff_now)
        fleet_opens, starbase_orders, spy_events, attack_coords_ts, first_sb_ts, first_act_ts = _load_action_telemetry(
            session, since_ts=since_ts, eff_now=eff_now
        )
        hr_first = session.execute(
            select(HourlyProductionHistory.recorded_at)
            .where(HourlyProductionHistory.recorded_at >= since_ts, HourlyProductionHistory.recorded_at <= eff_now)
            .order_by(asc(HourlyProductionHistory.recorded_at))
            .limit(1)
        ).scalar_one_or_none()
        min_act = coerce_finite_float(hr_first, 0.0) if hr_first is not None else (first_act_ts or since_ts)
        if first_act_ts is not None and min_act > first_act_ts:
            min_act = first_act_ts
        fleet_inflows, battle_loots = _load_inflows_and_battles(session, since_ts=since_ts, eff_now=eff_now)
    except SQLAlchemyError:
        return default_open_price_economics()

    return compute_open_price_economics(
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


__all__ = ["query_open_price_economics"]
