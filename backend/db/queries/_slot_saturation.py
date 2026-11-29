"""48h per-planet fleet-slot saturation and measured marginal yield queries."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
import json
import statistics

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.coords import normalize_coords
from backend.db.models import ActionHistory, LootRecycleHourly, PlanEvalSample
from backend.db.repos._helpers import RESOURCE_KEYS, to_float, to_int

_WINDOW_SECONDS: float = 48.0 * 3600.0
_LOOKBACK_BUFFER_SECONDS: float = 12.0 * 3600.0
_HIGH_MISSIONS: tuple[str, ...] = (
    "attack",
    "transport",
    "station",
    "escape",
    "escape_flight",
    "colonize",
    "alien_attack",
)
_FLEET_KINDS: tuple[str, ...] = ("ATTACK", "RECYCLE", "TRANSPORT", "STATION", "SPY", "COLONIZE", "ESCAPE_FLIGHT")
_MIN_MARGINAL_SAMPLES: int = 3


def _parse_json_obj(raw: object, *, expect_list: bool = False) -> object:
    if isinstance(raw, list if expect_list else Mapping):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list if expect_list else Mapping):
                return parsed
        except (ValueError, TypeError):
            return [] if expect_list else {}
    return [] if expect_list else {}


def _percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = max(0.0, min(1.0, q)) * (len(sorted_vals) - 1)
    lo = int(pos)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _sweep_peaks(events: list[tuple[float, float, bool]], win_start: float, win_end: float) -> tuple[int, int]:
    points: list[tuple[float, int, bool]] = []
    for s_t, e_t, is_hi in events:
        if e_t < win_start or s_t > win_end:
            continue
        points.append((max(s_t, win_start), 1, is_hi))
        points.append((min(e_t, win_end), -1, is_hi))
    points.sort(key=lambda item: (item[0], item[1]))
    cur_hi = cur_tot = pk_hi = pk_tot = 0
    for _t, delta, is_hi in points:
        cur_tot += delta
        if is_hi:
            cur_hi += delta
        pk_tot = max(pk_tot, cur_tot)
        pk_hi = max(pk_hi, cur_hi)
    return pk_hi, pk_tot


def _resource_shares_48h(session: Session, since_ts: float, *, use_recycled: bool) -> dict[str, float]:
    since_bucket = int(since_ts // 3600.0)
    row = session.execute(
        select(
            func.coalesce(func.sum(LootRecycleHourly.recycled_pig_iron), 0.0),
            func.coalesce(func.sum(LootRecycleHourly.recycled_metal), 0.0),
            func.coalesce(func.sum(LootRecycleHourly.recycled_kryptonite), 0.0),
            func.coalesce(func.sum(LootRecycleHourly.recycled_spice), 0.0),
            func.coalesce(func.sum(LootRecycleHourly.stolen_pig_iron), 0.0),
            func.coalesce(func.sum(LootRecycleHourly.stolen_metal), 0.0),
            func.coalesce(func.sum(LootRecycleHourly.stolen_kryptonite), 0.0),
            func.coalesce(func.sum(LootRecycleHourly.stolen_spice), 0.0),
        ).where(LootRecycleHourly.hour_bucket >= since_bucket)
    ).one()
    rec_vals = [max(0.0, to_float(row[i], 0.0)) for i in range(4)]
    atk_vals = [max(0.0, to_float(row[4 + i], 0.0)) for i in range(4)]
    chosen = rec_vals if (use_recycled and sum(rec_vals) > 0.0) else (atk_vals if sum(atk_vals) > 0.0 else rec_vals)
    tot = sum(chosen)
    if tot <= 0.0:
        return {rk: 0.25 for rk in RESOURCE_KEYS}
    return {rk: chosen[i] / tot for i, rk in enumerate(RESOURCE_KEYS)}


def _accumulate_plan_eval_slots(
    eval_rows: Sequence[object],
) -> tuple[dict[int, dict[str, int]], dict[int, str]]:
    by_pid: dict[int, dict[str, int]] = {}
    coords_by_pid: dict[int, str] = {}
    for raw_cols in eval_rows:
        cols = _parse_json_obj(raw_cols, expect_list=True)
        if not isinstance(cols, list):
            continue
        for col in cols:
            if not isinstance(col, Mapping):
                continue
            pid = to_int(col.get("planet_id"), 0)
            slots = col.get("slots")
            if pid <= 0 or not isinstance(slots, Mapping):
                continue
            norm_c = normalize_coords(str(col.get("coords") or ""))
            if norm_c:
                coords_by_pid[pid] = norm_c
            lim = to_int(slots.get("limit"), -1)
            used = max(0, to_int(slots.get("used"), 0))
            lvl = max(0, to_int(slots.get("level"), 0))
            rec = by_pid.setdefault(
                pid,
                {
                    "peak_hi_p01_48h": 0,
                    "peak_total_48h": 0,
                    "hi_cap_samples": 0,
                    "total_cap_samples": 0,
                    "samples": 0,
                    "last_limit": lim,
                    "last_level": lvl,
                },
            )
            rec["last_limit"] = lim
            rec["last_level"] = lvl
            if lim <= 0:
                continue
            missions = slots.get("missions")
            m_map = missions if isinstance(missions, Mapping) else {}
            explicit_hp = slots.get("high_or_p01")
            hi_p01 = (
                max(0, to_int(explicit_hp, 0))
                if explicit_hp is not None
                else sum(max(0, to_int(m_map.get(mk), 0)) for mk in _HIGH_MISSIONS)
            )
            rec["samples"] += 1
            rec["peak_hi_p01_48h"] = max(rec["peak_hi_p01_48h"], hi_p01)
            rec["peak_total_48h"] = max(rec["peak_total_48h"], used)
            if hi_p01 >= lim:
                rec["hi_cap_samples"] += 1
            if used >= lim:
                rec["total_cap_samples"] += 1
    return by_pid, coords_by_pid


def _collect_action_history_events(
    act_rows: Sequence[tuple[object, ...]],
    since_ts: float,
    coords_by_pid: dict[int, str],
) -> tuple[dict[int, list[tuple[float, float, bool]]], list[float], list[float], dict[int, list[float]]]:
    events_by_pid: dict[int, list[tuple[float, float, bool]]] = defaultdict(list)
    rec_rphs: list[float] = []
    atk_rphs: list[float] = []
    rec_rphs_by_pid: dict[int, list[float]] = defaultdict(list)
    for row_ts, raw_kind, raw_prio, raw_pid, raw_coords, raw_details in act_rows:
        det_obj = _parse_json_obj(raw_details)
        det = det_obj if isinstance(det_obj, Mapping) else {}
        pid = to_int(det.get("origin_planet_id"), 0) or to_int(raw_pid, 0)
        if pid <= 0:
            continue
        norm_c = normalize_coords(str(raw_coords or ""))
        if norm_c and pid not in coords_by_pid:
            coords_by_pid[pid] = norm_c
        ts_f = to_float(row_ts, 0.0)
        kind_u = str(raw_kind or "").upper()
        prio_u = str(raw_prio or "").upper()
        rt_s = to_float(det.get("flight_seconds_round_trip"), 0.0)
        dur_s = 0.5 * rt_s if (rt_s > 0.0 and kind_u in ("STATION", "COLONIZE")) else (rt_s if rt_s > 0.0 else 1800.0)
        cls_raw = str(det.get("slot_class") or "").strip().lower()
        is_hi = (
            prio_u in ("P0", "P1")
            or kind_u in ("TRANSPORT", "STATION", "COLONIZE", "ESCAPE_FLIGHT")
            or (kind_u == "ATTACK" and cls_raw != "low")
        )
        events_by_pid[pid].append((ts_f, ts_f + dur_s, is_hi))
        if ts_f >= since_ts:
            rph = to_float(det.get("value_per_slot_hour"), 0.0)
            if rph > 0.0:
                if kind_u == "RECYCLE" or cls_raw == "low":
                    rec_rphs.append(rph)
                    rec_rphs_by_pid[pid].append(rph)
                elif kind_u == "ATTACK":
                    atk_rphs.append(rph)
    return events_by_pid, rec_rphs, atk_rphs, rec_rphs_by_pid


def _resolve_marginal_rph(rec_rphs: list[float], atk_rphs: list[float]) -> tuple[float, str]:
    if len(rec_rphs) >= _MIN_MARGINAL_SAMPLES or (rec_rphs and not atk_rphs):
        return float(statistics.median(rec_rphs)), "measured_recycle_median"
    if atk_rphs:
        return _percentile(sorted(atk_rphs), 0.10), "measured_attack_p10"
    return 0.0, "none"


def query_slot_saturation_48h(session: Session, *, now: float) -> dict[str, object]:
    """Measure per-planet 48h high-value + P0/P1 concurrency vs slot limit and marginal slot yield."""
    eff_now = max(0.0, float(now))
    since_ts = max(0.0, eff_now - _WINDOW_SECONDS)
    eval_rows = (
        session.execute(
            select(PlanEvalSample.colonies_json)
            .where(PlanEvalSample.ts >= since_ts)
            .order_by(PlanEvalSample.ts.asc(), PlanEvalSample.id.asc())
        )
        .scalars()
        .all()
    )
    by_pid, coords_by_pid = _accumulate_plan_eval_slots(eval_rows)

    act_rows = session.execute(
        select(
            ActionHistory.ts,
            ActionHistory.kind,
            ActionHistory.priority,
            ActionHistory.planet_id,
            ActionHistory.planet_coords,
            ActionHistory.details_json,
        )
        .where(
            ActionHistory.kind.in_(_FLEET_KINDS),
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= max(0.0, since_ts - _LOOKBACK_BUFFER_SECONDS),
        )
        .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
    ).all()
    events_by_pid, rec_rphs, atk_rphs, rec_rphs_by_pid = _collect_action_history_events(
        act_rows, since_ts, coords_by_pid
    )
    for pid, evs in events_by_pid.items():
        rec = by_pid.get(pid)
        if rec is None or rec["samples"] == 0:
            pk_hi, pk_tot = _sweep_peaks(evs, since_ts, eff_now)
            if rec is None:
                by_pid[pid] = {
                    "peak_hi_p01_48h": pk_hi,
                    "peak_total_48h": pk_tot,
                    "hi_cap_samples": 0,
                    "total_cap_samples": 0,
                    "samples": 0,
                    "last_limit": -1,
                    "last_level": 0,
                }
            else:
                rec["peak_hi_p01_48h"] = max(rec["peak_hi_p01_48h"], pk_hi)
                rec["peak_total_48h"] = max(rec["peak_total_48h"], pk_tot)

    marginal_rph, marginal_basis = _resolve_marginal_rph(rec_rphs, atk_rphs)
    shares = _resource_shares_48h(session, since_ts, use_recycled=(marginal_basis == "measured_recycle_median"))
    atk_marg_rph = _percentile(sorted(atk_rphs), 0.10) if atk_rphs else 0.0
    atk_shares = _resource_shares_48h(session, since_ts, use_recycled=False) if atk_marg_rph > 0.0 else shares
    by_planet_out: dict[str, dict[str, object]] = {}
    for pid, entry in sorted(by_pid.items()):
        p_rec = rec_rphs_by_pid.get(pid, [])
        p_marg = float(statistics.median(p_rec)) if len(p_rec) >= _MIN_MARGINAL_SAMPLES else marginal_rph
        payload: dict[str, object] = {**entry, "marginal_rph": round(p_marg, 2)}
        by_planet_out[str(pid)] = payload
        if pid in coords_by_pid and coords_by_pid[pid] not in by_planet_out:
            by_planet_out[coords_by_pid[pid]] = payload

    result: dict[str, object] = {
        "window_hours": 48.0,
        "marginal_rph": round(marginal_rph, 2),
        "marginal_basis": marginal_basis,
        "marginal_hourly": {rk: round(marginal_rph * shares[rk], 2) for rk in RESOURCE_KEYS},
        "recycle_samples": len(rec_rphs),
        "attack_samples": len(atk_rphs),
        "by_planet": by_planet_out,
    }
    if atk_marg_rph > 0.0:
        result["attack_marginal_rph"] = round(atk_marg_rph, 2)
        result["attack_marginal_hourly"] = {rk: round(atk_marg_rph * atk_shares[rk], 2) for rk in RESOURCE_KEYS}
    return result


__all__ = ["query_slot_saturation_48h"]
