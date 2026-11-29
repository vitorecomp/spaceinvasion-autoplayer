"""Read-only per-gate exposure, landed-asset, fleet-loss, and day/night totals (`--gate-cost`)."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import datetime as dt
import json
import math
import re
from statistics import median

from backend.core._inflight import parse_ship_counts_text
from backend.core.coords import extract_coords_from_text, normalize_coords
from scripts._mission_scoreboard_metrics import (
    GateInterval,
    build_utc_days,
    running_income_stats,
)
from scripts._plan_outcomes_metrics import RESOURCES, Period, SeriesRow

NIGHT_START_UTC_HOUR: int = 23
NIGHT_END_UTC_HOUR: int = 6
OPERATOR_TZ: dt.tzinfo = dt.timezone(dt.timedelta(hours=-3))
WAVE_AFTER_CLEAR_WINDOW_SECONDS: float = 1800.0

_HOUR_S: float = 3600.0
_DAY_S: float = 86_400.0
_DETAIL_SPLIT_RE = re.compile(r"^(Returning|Outbound)\s*[·|•:]\s*(.+)$", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class GateSnapshotRow:
    """Single `state_snapshots` row decoded into minimal dict structures."""

    ts: float
    planets: tuple[Mapping[str, object], ...]
    active_queues: tuple[Mapping[str, object], ...]


@dataclass(frozen=True)
class StandingSaveLaunch:
    """Standing starbase save action recorded in `action_history`."""

    ts: float
    origin_coords: str
    dest_coords: str
    s16: int
    round_trip_s: float


@dataclass(frozen=True)
class HostileAlertEvent:
    """Recorded `hostile_alert_detected` or `hostile_alert_resolved` row."""

    ts: float
    kind: str
    attacker: str
    mission: str
    alert_key: str


@dataclass
class _DayBucket:
    gates_opened: int = 0
    minutes_stopped: float = 0.0
    hours_stopped: float = 0.0
    fleet_resources_lost: float = 0.0

    def add_span(self, seconds: float, fleet_run_h: float) -> None:
        self.minutes_stopped += seconds / 60.0
        self.hours_stopped += seconds / _HOUR_S
        if math.isfinite(fleet_run_h):
            self.fleet_resources_lost += fleet_run_h * (seconds / _HOUR_S)

    def add_bucket(self, other: _DayBucket) -> None:
        self.gates_opened += other.gates_opened
        self.minutes_stopped += other.minutes_stopped
        self.hours_stopped += other.hours_stopped
        self.fleet_resources_lost += other.fleet_resources_lost

    def to_dict(self, *, fleet_valid: bool) -> dict[str, object]:
        return {
            "gates_opened": self.gates_opened,
            "minutes_stopped": self.minutes_stopped,
            "hours_stopped": self.hours_stopped,
            "fleet_resources_lost": self.fleet_resources_lost if fleet_valid else float("nan"),
        }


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


def _utc_iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def is_night_utc(ts: float) -> bool:
    """Return True when `ts` falls in night hours (`23:00-06:00` UTC)."""
    hr = dt.datetime.fromtimestamp(ts, dt.timezone.utc).hour
    return hr >= NIGHT_START_UTC_HOUR or hr < NIGHT_END_UTC_HOUR


def split_interval_day_night(t_start: float, t_end: float) -> list[tuple[str, bool, float]]:
    """Split `[t_start, t_end)` across UTC midnight and `06:00`/`23:00` day/night boundaries."""
    if not (math.isfinite(t_start) and math.isfinite(t_end)) or t_end <= t_start:
        return []
    out: list[tuple[str, bool, float]] = []
    cur = t_start
    while cur < t_end:
        cur_dt = dt.datetime.fromtimestamp(cur, dt.timezone.utc)
        day_lbl = cur_dt.strftime("%Y-%m-%d")
        midnight = cur_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        hr = cur_dt.hour
        if hr < NIGHT_END_UTC_HOUR:
            bound = (midnight + dt.timedelta(hours=NIGHT_END_UTC_HOUR)).timestamp()
            night = True
        elif hr < NIGHT_START_UTC_HOUR:
            bound = (midnight + dt.timedelta(hours=NIGHT_START_UTC_HOUR)).timestamp()
            night = False
        else:
            bound = (midnight + dt.timedelta(days=1)).timestamp()
            night = True
        seg_end = min(t_end, bound)
        if seg_end > cur:
            out.append((day_lbl, night, seg_end - cur))
        cur = seg_end
    return out


def _resolve_hub_pid(
    planets: Sequence[Mapping[str, object]],
    *,
    hub_pid_override: int | None,
    hub_hint_by_ts: Sequence[tuple[float, int]],
    at_ts: float,
) -> int:
    if hub_pid_override is not None and hub_pid_override > 0:
        return hub_pid_override
    if hub_hint_by_ts:
        idx = bisect_right([row[0] for row in hub_hint_by_ts], at_ts) - 1
        if idx >= 0 and hub_hint_by_ts[idx][1] > 0:
            return hub_hint_by_ts[idx][1]
    if not planets:
        return 0

    def _score(pl: Mapping[str, object]) -> tuple[int, int, int, int, int]:
        sh = _jmap(pl.get("ships"))
        bd = _jmap(pl.get("buildings"))
        return (
            _i(sh.get("s16"), 0),
            _i(bd.get("b9"), 0),
            _i(bd.get("b17"), 0),
            _i(bd.get("b2"), 0),
            -_i(pl.get("planet_id"), 0),
        )

    best = max(planets, key=_score)
    return _i(best.get("planet_id"), 0)


def _match_standing_return_ts(
    launches: Sequence[StandingSaveLaunch],
    *,
    snap_ts: float,
    finish_ts: float,
    origin_coords: str,
    dest_coords: str,
    s16_count: int,
) -> float | None:
    best_ts: float | None = None
    best_score = -1.0
    for rec in launches:
        if rec.ts > snap_ts or rec.ts < snap_ts - _DAY_S:
            continue
        if origin_coords and rec.origin_coords and rec.origin_coords != origin_coords:
            continue
        if s16_count > 0 and rec.s16 != s16_count:
            continue
        if dest_coords and rec.dest_coords and rec.dest_coords != dest_coords:
            continue
        if rec.ts > best_score:
            best_score = rec.ts
            best_ts = rec.ts + rec.round_trip_s
    if best_ts is not None:
        return best_ts
    if finish_ts > snap_ts:
        return finish_ts + (finish_ts - snap_ts)
    return None


def _parse_fleet_queue_item(
    q: Mapping[str, object],
    *,
    snap_ts: float,
) -> tuple[str, str, bool, dict[str, int], float, str, str]:
    name = str(q.get("name") or "")
    detail = str(q.get("detail") or "")
    m_det = _DETAIL_SPLIT_RE.match(detail)
    dir_word = m_det.group(1).lower() if m_det else ""
    ship_txt = m_det.group(2) if m_det else detail
    ships = parse_ship_counts_text(ship_txt)
    finish_ts = _f(q.get("finish_ts"), 0.0)
    if finish_ts <= 0.0:
        rem_s = _f(q.get("remaining_seconds"), 0.0)
        if rem_s > 0.0:
            finish_ts = snap_ts + rem_s
    origin = normalize_coords(str(q.get("origin_coords") or ""))
    dest = normalize_coords(extract_coords_from_text(name) or "")
    return name, dir_word, bool(dir_word == "returning" or "↩" in name), ships, finish_ts, origin, dest


def _summarize_docked_planets(
    planets: Sequence[Mapping[str, object]],
    *,
    hub_pid: int,
) -> tuple[str, dict[str, int] | None, list[dict[str, object]], int, int, int]:
    hub_coords = ""
    hub_pad_stock: dict[str, int] | None = None
    per_planet: list[dict[str, object]] = []
    dock_s16 = dock_s11 = dock_s3 = 0
    for pl in planets:
        pid = _i(pl.get("planet_id"), 0)
        coords = normalize_coords(str(pl.get("coords") or ""))
        pname = str(pl.get("name") or "").strip()
        sh = _jmap(pl.get("ships"))
        p16, p11, p3 = max(0, _i(sh.get("s16"), 0)), max(0, _i(sh.get("s11"), 0)), max(0, _i(sh.get("s3"), 0))
        dock_s16 += p16
        dock_s11 += p11
        dock_s3 += p3
        per_planet.append({"planet_id": pid, "coords": coords, "name": pname, "s16": p16, "s11": p11, "s3": p3})
        if pid == hub_pid or (hub_pid == 0 and not hub_coords):
            hub_coords = coords
            res_map = _jmap(pl.get("resources"))
            pad = {rk: max(0, _i(res_map.get(rk), 0)) for rk in RESOURCES}
            pad["mks"] = pad["metal"] + pad["kryptonite"] + pad["spice"]
            pad["total"] = pad["mks"] + pad["pig_iron"]
            hub_pad_stock = pad
    return hub_coords, hub_pad_stock, per_planet, dock_s16, dock_s11, dock_s3


def _collect_landed_fleets(
    snap: GateSnapshotRow,
    *,
    t_det: float,
    t_end: float,
    standing_launches: Sequence[StandingSaveLaunch],
) -> tuple[list[dict[str, object]], int, dict[str, object]]:
    standing_returns: list[dict[str, object]] = []
    standing_ret_s16 = other_ret_s16 = landed_s11 = landed_s3 = 0
    landed_cargo: dict[str, int] = {rk: 0 for rk in RESOURCES}
    for q in snap.active_queues:
        if str(q.get("category") or "").lower() != "fleet":
            continue
        name, dir_word, is_ret, ships, finish_ts, origin, dest = _parse_fleet_queue_item(q, snap_ts=snap.ts)
        s16, s11, s3 = ships.get("s16", 0), ships.get("s11", 0), ships.get("s3", 0)
        is_escape = name.lower().startswith("escape flight")
        has_launch = any(ln.ts <= snap.ts and ln.origin_coords == origin and ln.s16 == s16 for ln in standing_launches)
        is_pure_standing = is_escape and s16 > 0 and set(ships.keys()) == {"s16"}
        matched_ret_ts: float | None = None
        if is_escape and s16 > 0 and not is_ret:
            matched_ret_ts = _match_standing_return_ts(
                standing_launches,
                snap_ts=snap.ts,
                finish_ts=finish_ts,
                origin_coords=origin,
                dest_coords=dest,
                s16_count=s16,
            )
            arr_ts = matched_ret_ts if matched_ret_ts is not None and (is_pure_standing or has_launch) else finish_ts
        else:
            arr_ts = finish_ts

        if arr_ts is None or not (t_det < arr_ts <= t_end):
            continue
        is_standing = (
            is_escape and s16 > 0 and (is_pure_standing or has_launch) and (is_ret or matched_ret_ts is not None)
        )
        is_station_outbound = (not is_ret) and name.lower().startswith("station")
        if is_standing:
            standing_ret_s16 += s16
            standing_returns.append(
                {
                    "starbases": s16,
                    "return_ts": round(arr_ts, 3),
                    "return_utc": _utc_iso(arr_ts),
                    "direction": dir_word or ("returning" if is_ret else "outbound"),
                    "origin_coords": origin,
                    "dest_coords": dest,
                }
            )
        elif is_ret or is_station_outbound:
            other_ret_s16 += s16
        if is_ret or is_station_outbound:
            landed_s11 += s11
            landed_s3 += s3
            if is_ret:
                cmap = _jmap(q.get("cargo"))
                for rk in RESOURCES:
                    landed_cargo[rk] += max(0, _i(cmap.get(rk), 0))

    standing_returns.sort(key=lambda item: _f(item.get("return_ts"), 0.0))
    landed = {
        "standing_save_s16": standing_ret_s16,
        "other_s16": other_ret_s16,
        "recyclers_s11": landed_s11,
        "transmitters_s3": landed_s3,
        "cargo": landed_cargo,
        "cargo_total": sum(landed_cargo.values()),
    }
    return standing_returns, standing_ret_s16, landed


def _extract_gate_exposure(
    snap: GateSnapshotRow | None,
    *,
    t_det: float,
    t_end: float,
    hub_pid_override: int | None,
    hub_hint_by_ts: Sequence[tuple[float, int]],
    standing_launches: Sequence[StandingSaveLaunch],
) -> dict[str, object]:
    if snap is None:
        return {
            "snapshot_ts": None,
            "snapshot_age_seconds": None,
            "hub_planet_id": hub_pid_override or 0,
            "hub_coords": "",
            "hub_pad_stock": None,
            "starbases_docked": 0,
            "starbases_returning_standing_save": 0,
            "starbases_exposed": 0,
            "standing_save_returns": [],
            "docked_s11_total": 0,
            "docked_s3_total": 0,
            "docked_per_planet": [],
            "landed_during_stop": {
                "standing_save_s16": 0,
                "other_s16": 0,
                "recyclers_s11": 0,
                "transmitters_s3": 0,
                "cargo": {rk: 0 for rk in RESOURCES},
                "cargo_total": 0,
            },
        }
    hub_pid = _resolve_hub_pid(
        snap.planets, hub_pid_override=hub_pid_override, hub_hint_by_ts=hub_hint_by_ts, at_ts=t_det
    )
    hub_coords, hub_pad_stock, per_planet, dock_s16, dock_s11, dock_s3 = _summarize_docked_planets(
        snap.planets, hub_pid=hub_pid
    )
    standing_returns, standing_ret_s16, landed = _collect_landed_fleets(
        snap, t_det=t_det, t_end=t_end, standing_launches=standing_launches
    )
    return {
        "snapshot_ts": snap.ts,
        "snapshot_age_seconds": round(t_det - snap.ts, 1),
        "hub_planet_id": hub_pid,
        "hub_coords": hub_coords,
        "hub_pad_stock": hub_pad_stock,
        "starbases_docked": dock_s16,
        "starbases_returning_standing_save": standing_ret_s16,
        "starbases_exposed": dock_s16 + standing_ret_s16,
        "standing_save_returns": standing_returns,
        "docked_s11_total": dock_s11,
        "docked_s3_total": dock_s3,
        "docked_per_planet": per_planet,
        "landed_during_stop": landed,
    }


def _detect_wave_after_clear(
    alerts: Sequence[HostileAlertEvent], *, t_end: float, is_cleared: bool
) -> tuple[bool | None, float | None, str, bool]:
    if not is_cleared:
        return None, None, "", False
    active_keys: set[str] = set()
    first_post: HostileAlertEvent | None = None
    for ev in alerts:
        if ev.ts < t_end:
            if ev.kind == "hostile_alert_detected":
                active_keys.add(ev.alert_key)
            elif ev.kind == "hostile_alert_resolved":
                active_keys.discard(ev.alert_key)
            continue
        if ev.kind == "hostile_alert_detected" and ev.ts <= t_end + WAVE_AFTER_CLEAR_WINDOW_SECONDS:
            if first_post is None:
                first_post = ev
        if ev.ts > t_end + WAVE_AFTER_CLEAR_WINDOW_SECONDS:
            break
    if first_post is not None:
        return True, round((first_post.ts - t_end) / 60.0, 1), first_post.attacker, bool(active_keys)
    return False, None, "", bool(active_keys)


def _build_day_totals(
    days: Sequence[Period],
    day_acc: Mapping[str, Mapping[str, _DayBucket]],
    *,
    fleet_valid: bool,
) -> tuple[list[dict[str, object]], dict[str, dict[str, object]]]:
    day_out: list[dict[str, object]] = []
    tot_day, tot_night = _DayBucket(), _DayBucket()
    for d in days:
        db, nb = day_acc[d.label]["day"], day_acc[d.label]["night"]
        comb = _DayBucket()
        comb.add_bucket(db)
        comb.add_bucket(nb)
        tot_day.add_bucket(db)
        tot_night.add_bucket(nb)
        day_out.append(
            {
                "date": d.label,
                "day": db.to_dict(fleet_valid=fleet_valid),
                "night": nb.to_dict(fleet_valid=fleet_valid),
                "total": comb.to_dict(fleet_valid=fleet_valid),
            }
        )
    tot_all = _DayBucket()
    tot_all.add_bucket(tot_day)
    tot_all.add_bucket(tot_night)
    return day_out, {
        "day": tot_day.to_dict(fleet_valid=fleet_valid),
        "night": tot_night.to_dict(fleet_valid=fleet_valid),
        "total": tot_all.to_dict(fleet_valid=fleet_valid),
    }


def _resolve_first_phone_alert_ts(
    *,
    t_det: float,
    t_end: float,
    phone_alerts_since_ts: float | None,
    active_alert_block: Mapping[str, object] | None,
) -> tuple[float | None, str]:
    if isinstance(active_alert_block, Mapping):
        kind = str(active_alert_block.get("kind") or "").strip().lower()
        announced = bool(active_alert_block.get("announced", True))
        started_ts = _f(active_alert_block.get("started_ts"), 0.0)
        if kind == "captcha_gate" and announced and (t_det - 5.0) <= started_ts <= t_end:
            return max(t_det, started_ts), "recorded_active_block"
    if phone_alerts_since_ts is not None:
        if math.isinf(phone_alerts_since_ts) or t_end <= phone_alerts_since_ts:
            return None, "pre_phone_alerts"
        if t_det < phone_alerts_since_ts < t_end:
            return phone_alerts_since_ts, "alert_enabled_mid_gate"
    return t_det, "gate_detected_sync"


def _summarize_reaction_bucket(rows: Sequence[Mapping[str, object]]) -> dict[str, object]:
    cleared: list[float] = []
    open_vals: list[float] = []
    unalerted = 0
    checks: list[dict[str, object]] = []
    for g in rows:
        idx = _i(g.get("index"), 0)
        alert_ts = g.get("first_phone_alert_ts")
        if alert_ts is None:
            unalerted += 1
            continue
        is_cleared = bool(g.get("is_cleared"))
        mins = _f(g.get("alert_to_clear_minutes" if is_cleared else "alert_elapsed_minutes"), 0.0)
        checks.append(
            {
                "index": idx,
                "first_phone_alert_utc": g.get("first_phone_alert_utc"),
                "is_cleared": is_cleared,
                "minutes": round(mins, 2),
                "is_night": bool(g.get("alert_is_night")),
            }
        )
        if is_cleared:
            cleared.append(mins)
        else:
            open_vals.append(round(mins, 2))
    return {
        "cleared_count": len(cleared),
        "open_count": len(open_vals),
        "unalerted_count": unalerted,
        "min_minutes": round(min(cleared), 2) if cleared else None,
        "median_minutes": round(float(median(cleared)), 2) if cleared else None,
        "mean_minutes": round(sum(cleared) / len(cleared), 2) if cleared else None,
        "max_minutes": round(max(cleared), 2) if cleared else None,
        "open_elapsed_minutes": open_vals,
        "checks": checks,
    }


def _build_reaction_times(gate_rows: Sequence[Mapping[str, object]]) -> dict[str, object]:
    day_rows = [g for g in gate_rows if not bool(g.get("alert_is_night"))]
    night_rows = [g for g in gate_rows if bool(g.get("alert_is_night"))]
    return {
        "day": _summarize_reaction_bucket(day_rows),
        "night": _summarize_reaction_bucket(night_rows),
        "all": _summarize_reaction_bucket(gate_rows),
    }


def evaluate_gate_cost(
    *,
    intervals: Sequence[GateInterval],
    snapshots: Sequence[GateSnapshotRow],
    standing_launches: Sequence[StandingSaveLaunch],
    alerts: Sequence[HostileAlertEvent],
    hub_hint_by_ts: Sequence[tuple[float, int]],
    series: Sequence[SeriesRow],
    loot: Sequence[tuple[float, float, float]],
    since: float,
    until: float,
    hub_planet_id: int | None = None,
    phone_alerts_since_ts: float | None = None,
    active_alert_block: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Compute per-gate exposure, landed assets, fleet loss, wave, reaction time, and day/night UTC totals."""
    win_inc = running_income_stats(series, loot, Period("income_window", min(since, until - _DAY_S), until))
    fleet_run_h = float(win_inc["fleet_per_running_hour"])
    fleet_valid = math.isfinite(fleet_run_h)
    snap_ts_list = [s.ts for s in snapshots]
    days = build_utc_days(since, until)
    day_acc: dict[str, dict[str, _DayBucket]] = {d.label: {"day": _DayBucket(), "night": _DayBucket()} for d in days}
    gate_rows: list[dict[str, object]] = []
    for idx, (t_det, t_end, is_cleared) in enumerate(intervals, 1):
        if t_end <= since or t_det >= until:
            continue
        s_idx = bisect_right(snap_ts_list, t_det) - 1
        snap = snapshots[s_idx] if s_idx >= 0 else None
        exp = _extract_gate_exposure(
            snap,
            t_det=t_det,
            t_end=t_end,
            hub_pid_override=hub_planet_id,
            hub_hint_by_ts=hub_hint_by_ts,
            standing_launches=standing_launches,
        )
        full_s = max(0.0, t_end - t_det)
        win_s = max(0.0, min(until, t_end) - max(since, t_det))
        fleet_lost = fleet_run_h * (full_s / _HOUR_S) if fleet_valid else float("nan")
        brt_dt = dt.datetime.fromtimestamp(t_det, OPERATOR_TZ)
        wave_det, wave_min, wave_att, wave_active = _detect_wave_after_clear(alerts, t_end=t_end, is_cleared=is_cleared)
        alert_ts, alert_src = _resolve_first_phone_alert_ts(
            t_det=t_det,
            t_end=t_end,
            phone_alerts_since_ts=phone_alerts_since_ts,
            active_alert_block=active_alert_block,
        )
        alert_span_m = round(max(0.0, t_end - alert_ts) / 60.0, 2) if alert_ts is not None else None
        if since <= t_det < until:
            det_day = dt.datetime.fromtimestamp(t_det, dt.timezone.utc).strftime("%Y-%m-%d")
            if det_day in day_acc:
                day_acc[det_day]["night" if is_night_utc(t_det) else "day"].gates_opened += 1
        for dlbl, night, seg_s in split_interval_day_night(max(since, t_det), min(until, t_end)):
            if dlbl in day_acc:
                day_acc[dlbl]["night" if night else "day"].add_span(seg_s, fleet_run_h)
        gate_rows.append(
            {
                "index": idx,
                "opened_ts": t_det,
                "opened_utc": _utc_iso(t_det),
                "cleared_ts": t_end if is_cleared else None,
                "cleared_utc": _utc_iso(t_end) if is_cleared else None,
                "is_cleared": is_cleared,
                "minutes_stopped": round(full_s / 60.0, 2),
                "window_minutes_stopped": round(win_s / 60.0, 2),
                "local_hour_utc_minus_3": brt_dt.hour,
                "local_time_utc_minus_3": brt_dt.strftime("%Y-%m-%d %H:%M"),
                "is_night_start": is_night_utc(t_det),
                "first_phone_alert_ts": alert_ts,
                "first_phone_alert_utc": _utc_iso(alert_ts) if alert_ts is not None else None,
                "first_phone_alert_source": alert_src,
                "alert_to_clear_minutes": alert_span_m if is_cleared else None,
                "alert_elapsed_minutes": None if is_cleared else alert_span_m,
                "alert_is_night": is_night_utc(alert_ts) if alert_ts is not None else is_night_utc(t_det),
                "fleet_resources_lost": fleet_lost,
                "wave_after_clear_detected": wave_det,
                "wave_after_clear_delay_minutes": wave_min,
                "wave_after_clear_attacker": wave_att,
                "wave_active_at_clear": wave_active,
                **exp,
            }
        )

    day_out, totals = _build_day_totals(days, day_acc, fleet_valid=fleet_valid)
    p_since = (
        phone_alerts_since_ts if (phone_alerts_since_ts is not None and math.isfinite(phone_alerts_since_ts)) else None
    )
    return {
        "since": since,
        "until": until,
        "fleet_income_per_running_hour": fleet_run_h,
        "running_hours": float(win_inc["running_hours"]),
        "phone_alerts_since_ts": p_since,
        "phone_alerts_since_utc": _utc_iso(p_since) if p_since is not None else None,
        "gates": gate_rows,
        "days": day_out,
        "totals": totals,
        "reaction_times": _build_reaction_times(gate_rows),
    }


__all__ = [
    "GateSnapshotRow",
    "HostileAlertEvent",
    "NIGHT_END_UTC_HOUR",
    "NIGHT_START_UTC_HOUR",
    "OPERATOR_TZ",
    "StandingSaveLaunch",
    "WAVE_AFTER_CLEAR_WINDOW_SECONDS",
    "evaluate_gate_cost",
    "is_night_utc",
    "split_interval_day_night",
]
