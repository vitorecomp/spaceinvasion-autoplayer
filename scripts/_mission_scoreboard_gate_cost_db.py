"""Read-only PostgreSQL queries supporting `scripts/mission_scoreboard.py --gate-cost`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math
import re
from typing import Protocol

from backend.core._inflight import parse_ship_counts_text
from backend.core.coords import extract_coords_from_text, normalize_coords
from scripts._mission_scoreboard_gate_cost import (
    WAVE_AFTER_CLEAR_WINDOW_SECONDS,
    GateSnapshotRow,
    HostileAlertEvent,
    StandingSaveLaunch,
    evaluate_gate_cost,
)
from scripts._mission_scoreboard_metrics import pair_gate_intervals
from scripts._plan_outcomes_metrics import SeriesRow

_DAY_S: float = 86_400.0
_RT_TAG_RE = re.compile(r"\[RT:\s*(\d+)s\]", re.IGNORECASE | re.ASCII)


class _CursorLike(Protocol):
    def fetchall(self) -> list[tuple[object, ...]]: ...


class _ConnLike(Protocol):
    def execute(self, query: str, params: Sequence[object] | None = None) -> _CursorLike: ...


def _f(val: object, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        out = float(str(val))
    except ValueError:
        return default
    return out if math.isfinite(out) else default


def _i(val: object, default: int = 0) -> int:
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, int):
        return val
    return int(round(_f(val, float(default))))


def _jmap(val: object) -> dict[str, object]:
    if isinstance(val, Mapping):
        return {str(k): v for k, v in val.items()}
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
        except ValueError:
            return {}
        if isinstance(parsed, Mapping):
            return {str(k): v for k, v in parsed.items()}
    return {}


def _jlist(val: object) -> list[object]:
    if isinstance(val, list):
        return val
    if isinstance(val, tuple):
        return list(val)
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
        except ValueError:
            return []
        if isinstance(parsed, list):
            return parsed
    return []


def _decode_standing_launch(row: tuple[object, ...]) -> StandingSaveLaunch | None:
    ts = _f(row[0], 0.0)
    reason = str(row[1] or "")
    p_coords = normalize_coords(str(row[2] or ""))
    tname = str(row[3] or "")
    det = _jmap(row[4])
    plan = _jmap(det.get("plan"))
    if str(plan.get("tag") or "").lower() != "standing_save" and "[standing save]" not in reason.lower():
        return None
    insp = _jmap(det.get("inspection"))
    ships_raw = _jmap(insp.get("ships"))
    s16 = _i(ships_raw.get("s16"), 0)
    if s16 <= 0:
        s16 = parse_ship_counts_text(reason).get("s16", 0)
    m_rt = _RT_TAG_RE.search(reason)
    rt_s = float(int(m_rt.group(1))) if m_rt else _f(det.get("flight_seconds_round_trip"), 0.0)
    dest = normalize_coords(str(insp.get("dest_coords") or "") or extract_coords_from_text(tname or reason))
    if s16 <= 0 or rt_s <= 0.0:
        return None
    return StandingSaveLaunch(ts=ts, origin_coords=p_coords, dest_coords=dest, s16=s16, round_trip_s=rt_s)


def _read_phone_alert_context(conn: _ConnLike, *, until: float) -> tuple[float | None, dict[str, object] | None]:
    cfg_alert = conn.execute(
        "SELECT count(*), min(ts) FILTER "
        "(WHERE jsonb_exists_any(config_json, ARRAY['operator_alert_repeat_minutes', 'operator_alert_idle_minutes'])) "
        "FROM config_history WHERE ts < %s",
        (until,),
    ).fetchall()
    phone_alerts_since_ts: float | None = None
    if cfg_alert:
        total_cfg = _i(cfg_alert[0][0], 0)
        first_cfg = cfg_alert[0][1]
        if first_cfg is not None:
            phone_alerts_since_ts = _f(first_cfg, 0.0)
        elif total_cfg > 0:
            phone_alerts_since_ts = float("inf")

    meta_raw = conn.execute("SELECT value FROM meta WHERE key = 'operator_alerts_state'").fetchall()
    alerts_meta = _jmap(meta_raw[0][0]) if meta_raw else {}
    active_alert_block = _jmap(alerts_meta.get("active_block"))
    return phone_alerts_since_ts, (active_alert_block or None)


def build_gate_cost_report(
    conn: _ConnLike,
    *,
    since: float,
    until: float,
    hub_planet_id: int | None = None,
) -> dict[str, object]:
    """Read PostgreSQL state snapshots, gate events, alerts, and income to build `--gate-cost`."""
    inc_lo = min(since - 3_600.0, until - _DAY_S)
    gate_rows = conn.execute(
        "SELECT ts, kind FROM runtime_events WHERE kind IN ('gate_detected', 'gate_cleared') AND ts < %s ORDER BY ts, id",
        (until,),
    ).fetchall()
    intervals = pair_gate_intervals([(float(_f(r[0], 0.0)), str(r[1] or "")) for r in gate_rows], until=until)

    snap_floor = min([since - _DAY_S, *(iv[0] - _DAY_S for iv in intervals if iv[1] > since and iv[0] < until)])
    snap_raw = conn.execute(
        "SELECT ts, (state_json->'planets')::text, (state_json->'active_queues')::text "
        "FROM state_snapshots WHERE ts >= %s AND ts < %s ORDER BY ts, id",
        (snap_floor, until),
    ).fetchall()
    snapshots = [
        GateSnapshotRow(
            ts=_f(r[0], 0.0),
            planets=tuple(p for p in _jlist(r[1]) if isinstance(p, Mapping)),
            active_queues=tuple(q for q in _jlist(r[2]) if isinstance(q, Mapping)),
        )
        for r in snap_raw
    ]

    act_raw = conn.execute(
        "SELECT ts, coalesce(reason, ''), coalesce(planet_coords, ''), coalesce(target_name, ''), details_json::text "
        "FROM action_history WHERE executed = 1 AND dry_run = 0 AND kind = 'ESCAPE_FLIGHT' "
        "AND ts >= %s AND ts < %s ORDER BY ts, id",
        (snap_floor - _DAY_S, until),
    ).fetchall()
    standing_launches = [rec for rec in (_decode_standing_launch(r) for r in act_raw) if rec is not None]

    alert_raw = conn.execute(
        "SELECT ts, kind, details_json::text FROM runtime_events "
        "WHERE kind IN ('hostile_alert_detected', 'hostile_alert_resolved') AND ts >= %s AND ts < %s ORDER BY ts, id",
        (since - _DAY_S, until + WAVE_AFTER_CLEAR_WINDOW_SECONDS),
    ).fetchall()
    alerts = [
        HostileAlertEvent(
            ts=_f(r[0], 0.0),
            kind=str(r[1] or ""),
            attacker=str(_jmap(r[2]).get("attacker") or ""),
            mission=str(_jmap(r[2]).get("mission") or ""),
            alert_key=str(_jmap(r[2]).get("alert_key") or ""),
        )
        for r in alert_raw
    ]

    hint_raw = conn.execute(
        "SELECT ts, coalesce((empire_json->'starbases'->>'hub_planet_id')::bigint, 0) "
        "FROM plan_eval_samples WHERE ts >= %s AND ts < %s ORDER BY ts, id",
        (snap_floor, until),
    ).fetchall()
    hub_hints = [(_f(r[0], 0.0), _i(r[1], 0)) for r in hint_raw if _i(r[1], 0) > 0]

    series_raw = conn.execute(
        "SELECT recorded_at, active_builders, pig_iron_per_hour, metal_per_hour, kryptonite_per_hour, spice_per_hour "
        "FROM hourly_production_history WHERE recorded_at >= %s AND recorded_at < %s ORDER BY minute_bucket",
        (inc_lo - 7_200.0, until),
    ).fetchall()
    series: list[SeriesRow] = [(_f(r[0]), _i(r[1]), _f(r[2]), _f(r[3]), _f(r[4]), _f(r[5])) for r in series_raw]
    loot_raw = conn.execute(
        "SELECT hour_bucket, stolen_total, recycled_total FROM loot_recycle_hourly "
        "WHERE hour_bucket >= %s AND hour_bucket < %s ORDER BY hour_bucket",
        (inc_lo - 7_200.0, until),
    ).fetchall()
    loot = [(_f(r[0]), _f(r[1]), _f(r[2])) for r in loot_raw]
    phone_alerts_since_ts, active_alert_block = _read_phone_alert_context(conn, until=until)

    return evaluate_gate_cost(
        intervals=intervals,
        snapshots=snapshots,
        standing_launches=standing_launches,
        alerts=alerts,
        hub_hint_by_ts=hub_hints,
        series=series,
        loot=loot,
        since=since,
        until=until,
        hub_planet_id=hub_planet_id,
        phone_alerts_since_ts=phone_alerts_since_ts,
        active_alert_block=active_alert_block,
    )


__all__ = ["build_gate_cost_report"]
