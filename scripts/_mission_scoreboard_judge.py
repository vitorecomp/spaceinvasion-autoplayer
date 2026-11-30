"""Read-only `--judge` landing scoreboard metrics comparing `[since, until)` vs 24 h earlier."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import math
import re
from typing import Protocol

from backend.combat.cargo import fleet_cargo_capacity
from backend.core._inflight import parse_ship_counts_text
from backend.core.coords import extract_coords_from_text, normalize_coords
from scripts._mission_scoreboard_metrics import (
    extract_manual_config_changes,
    manual_settings_for_day,
    pages_with_galaxy_for_period,
)
from scripts._plan_outcomes_metrics import RESOURCES, PageSample, Period, SeriesRow, running_stats

_DAY_S: float = 86_400.0
_HOUR_S: float = 3_600.0
_SNAP_MAX_GAP_S: float = 1_800.0
_SNAP_END_PAD_S: float = 900.0
_LOOKBACK_S: float = 172_800.0
_STARBASE_RECIPE: tuple[tuple[str, float], ...] = (
    ("metal", 3_000_000.0),
    ("kryptonite", 2_000_000.0),
    ("spice", 500_000.0),
)
_MKS_KEYS: tuple[str, ...] = ("metal", "kryptonite", "spice")
_SHIP_COUNT_RE = re.compile(r"\b(\d{1,9})\s*x\s*(s\d{1,3})\b", re.IGNORECASE | re.ASCII)


class _CursorLike(Protocol):
    def fetchall(self) -> list[tuple[object, ...]]: ...


class _ConnLike(Protocol):
    def execute(self, query: str, params: Sequence[object] | None = None) -> _CursorLike: ...


@dataclass(frozen=True)
class _SnapPt:
    ts: float
    planet_id: int
    stocks: dict[str, int]


@dataclass(frozen=True)
class _ActionRec:
    ts: float
    kind: str
    pid: int
    p_coords: str
    tid: int
    tlvl: int
    tname: str
    reason: str
    details: dict[str, object]


@dataclass(frozen=True)
class _BattleRec:
    ts: float
    outcome: str
    loot: dict[str, float]


@dataclass(frozen=True)
class _JudgeInputs:
    hub_pid: int
    hub_coords: str
    miner_spec: int
    snaps_by_pid: dict[int, list[_SnapPt]]
    actions: list[_ActionRec]
    battles: list[_BattleRec]
    runtime_events: list[tuple[float, str, dict[str, object]]]
    series: list[SeriesRow]
    pages: list[PageSample]
    galaxy_scans: list[float]
    manual_changes: list[tuple[float, dict[str, tuple[object, object]]]]
    site_snaps: dict[float, tuple[float | None, dict[str, object]]]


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
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
        except ValueError:
            return []
        if isinstance(parsed, list):
            return parsed
    return []


def _res_i(raw: object) -> dict[str, int]:
    src = _jmap(raw)
    return {rk: max(0, _i(src.get(rk), 0)) for rk in RESOURCES}


def _extract_ships(det: Mapping[str, object], plan_rsn: str, reason: str) -> dict[str, int]:
    raw_ships = det.get("ships")
    if isinstance(raw_ships, Mapping):
        out = {str(k).lower(): max(0, _i(v, 0)) for k, v in raw_ships.items() if _i(v, 0) > 0}
        if out:
            return out
    for txt in (plan_rsn, reason):
        out = {}
        for qty_s, sk_raw in _SHIP_COUNT_RE.findall(txt):
            sk = sk_raw.lower()
            out[sk] = out.get(sk, 0) + max(0, _i(qty_s, 0))
        if out:
            return out
    return {}


def _is_standing_save(reason: str, plan: Mapping[str, object]) -> bool:
    if str(plan.get("tag") or "").lower() == "standing_save":
        return True
    lo = reason.lower()
    return "[standing save]" in lo or "[standing_save]" in lo


def _resolve_hub_and_miner(
    state_txt: str | None, pes_empire_txt: str | None, override_pid: int | None
) -> tuple[int, str, int]:
    st = _jmap(state_txt)
    emp = _jmap(pes_empire_txt)
    specs = _jmap(st.get("specs"))
    miner_spec = max(0, _i(specs.get("miner"), 0))
    planets = [p for p in _jlist(st.get("planets")) if isinstance(p, Mapping)]
    coords_by_pid = {
        _i(p.get("planet_id"), 0): normalize_coords(str(p.get("coords") or ""))
        for p in planets
        if _i(p.get("planet_id"), 0) > 0
    }
    if override_pid is not None and override_pid > 0:
        return override_pid, coords_by_pid.get(override_pid, ""), miner_spec
    sb_hub = _i(_jmap(emp.get("starbases")).get("hub_planet_id"), 0)
    if sb_hub > 0:
        return sb_hub, coords_by_pid.get(sb_hub, ""), miner_spec
    if planets:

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
        best_pid = _i(best.get("planet_id"), 0)
        return best_pid, coords_by_pid.get(best_pid, ""), miner_spec
    return 0, "", miner_spec


def _eval_snap_stocks(snaps: Sequence[_SnapPt], ts: float) -> dict[str, int] | None:
    if not snaps:
        return None
    ts_list = [s.ts for s in snaps]
    pos = bisect_right(ts_list, ts)
    if pos == 0:
        return dict(snaps[0].stocks) if (snaps[0].ts - ts) <= _SNAP_END_PAD_S else None
    if pos >= len(snaps):
        return dict(snaps[-1].stocks) if (ts - snaps[-1].ts) <= _SNAP_END_PAD_S else None
    p0, p1 = snaps[pos - 1], snaps[pos]
    span = p1.ts - p0.ts
    if span <= 0.0:
        return dict(p1.stocks)
    if span <= _SNAP_MAX_GAP_S:
        w = (ts - p0.ts) / span
        return {rk: int(round(p0.stocks[rk] + w * (p1.stocks[rk] - p0.stocks[rk]))) for rk in RESOURCES}
    near = p0 if (ts - p0.ts) <= (p1.ts - ts) else p1
    return dict(near.stocks) if abs(ts - near.ts) <= _SNAP_END_PAD_S else None


def _pre_escape_avail_mks(ts_esc: float, cargo_mks: int, snaps: Sequence[_SnapPt]) -> int | None:
    """Recover colony M+K+S right before escape dispatch, handling `-2.4s` post-dispatch snapshots."""
    if not snaps:
        return None
    ts_list = [s.ts for s in snaps]
    idx_pre = bisect_right(ts_list, ts_esc) - 1
    pre = snaps[idx_pre] if idx_pre >= 0 and (ts_esc - snaps[idx_pre].ts) <= 1_200.0 else None
    pre2 = snaps[idx_pre - 1] if idx_pre >= 1 else None
    idx_post = bisect_left(ts_list, ts_esc)
    post = snaps[idx_post] if idx_post < len(snaps) and (snaps[idx_post].ts - ts_esc) <= 600.0 else None
    if pre is not None:
        pre_mks = sum(pre.stocks[k] for k in _MKS_KEYS)
        dt_pre = ts_esc - pre.ts
        dropped_pre2 = (
            pre2 is not None
            and cargo_mks > 0
            and sum(max(0, pre2.stocks[k] - pre.stocks[k]) for k in _MKS_KEYS) >= int(0.6 * cargo_mks)
        )
        no_drop_to_post = (
            post is not None
            and cargo_mks > 0
            and sum(max(0, pre.stocks[k] - post.stocks[k]) for k in _MKS_KEYS) < int(0.4 * cargo_mks)
        )
        if dt_pre <= 30.0 and (dropped_pre2 or no_drop_to_post):
            return pre_mks + cargo_mks
        return pre_mks
    if post is not None:
        return sum(post.stocks[k] for k in _MKS_KEYS) + cargo_mks
    return None


def _transmitter_sit(state_map: Mapping[str, object], hub_pid: int) -> tuple[int, int, int]:
    """Count `(hub, colonies, in_flight)` Transmitters (`s3`) from one `state_snapshots.state_json`."""
    hub_s3 = col_s3 = 0
    for pl in _jlist(state_map.get("planets")):
        if not isinstance(pl, Mapping):
            continue
        cnt = max(0, _i(_jmap(pl.get("ships")).get("s3"), 0))
        if _i(pl.get("planet_id"), 0) == hub_pid:
            hub_s3 += cnt
        else:
            col_s3 += cnt
    in_flight_s3 = 0
    fleets = [fl for fl in _jlist(state_map.get("fleets")) if isinstance(fl, Mapping)]
    if fleets and any(_jmap(fl.get("ships")) for fl in fleets):
        for fl in fleets:
            if not bool(fl.get("is_hostile", False)):
                in_flight_s3 += max(0, _i(_jmap(fl.get("ships")).get("s3"), 0))
    else:
        for q in _jlist(state_map.get("active_queues")):
            if not isinstance(q, Mapping) or str(q.get("category") or "").lower() != "fleet":
                continue
            if bool(q.get("hostile", False)):
                continue
            det = str(q.get("detail") or "")
            if det.strip().lower().startswith(("shipyard", "weapons factory")):
                continue
            in_flight_s3 += max(0, _i(parse_ship_counts_text(det).get("s3"), 0))
    return hub_s3, col_s3, in_flight_s3


def _load_snaps_and_actions(
    conn: _ConnLike, *, prev_since: float, until: float
) -> tuple[dict[int, list[_SnapPt]], list[_ActionRec]]:
    snap_rows = conn.execute(
        "SELECT ts, planet_id, pig_iron, metal, kryptonite, spice FROM planet_snapshots "
        "WHERE ts >= %s AND ts < %s ORDER BY ts, id",
        (prev_since - _SNAP_MAX_GAP_S, until + _SNAP_MAX_GAP_S),
    ).fetchall()
    snaps_by_pid: dict[int, list[_SnapPt]] = {}
    for r in snap_rows:
        pid = _i(r[1], 0)
        snaps_by_pid.setdefault(pid, []).append(
            _SnapPt(
                _f(r[0], 0.0),
                pid,
                {"pig_iron": _i(r[2], 0), "metal": _i(r[3], 0), "kryptonite": _i(r[4], 0), "spice": _i(r[5], 0)},
            )
        )
    act_rows = conn.execute(
        "SELECT ts, kind, coalesce(planet_id, 0), coalesce(planet_coords, ''), coalesce(target_id, 0), "
        "coalesce(target_level, 0), coalesce(target_name, ''), coalesce(reason, ''), details_json::text "
        "FROM action_history WHERE executed = 1 AND dry_run = 0 AND ts >= %s AND ts < %s ORDER BY ts, id",
        (prev_since - _LOOKBACK_S, until),
    ).fetchall()
    actions = [
        _ActionRec(
            _f(r[0], 0.0),
            str(r[1] or "").upper(),
            _i(r[2], 0),
            normalize_coords(str(r[3] or "")),
            _i(r[4], 0),
            _i(r[5], 0),
            str(r[6] or ""),
            str(r[7] or ""),
            _jmap(r[8]),
        )
        for r in act_rows
    ]
    return snaps_by_pid, actions


def _load_telemetry_streams(
    conn: _ConnLike, *, prev_since: float, until: float
) -> tuple[
    list[_BattleRec],
    list[tuple[float, str, dict[str, object]]],
    list[SeriesRow],
    list[PageSample],
    list[float],
    list[tuple[float, dict[str, tuple[object, object]]]],
]:
    from scripts._scoreboard_battle_fallback import resolve_scoreboard_battles

    bat_rows = conn.execute(
        "SELECT ts, coalesce(outcome, ''), pig_iron, metal, kryptonite, spice, "
        "0, coalesce(rounds, 0), coalesce(target_coords, ''), coalesce(loot_spice_eq, 0.0) "
        "FROM battle_reports WHERE ts >= %s AND ts < %s ORDER BY ts, id",
        (prev_since, until),
    ).fetchall()
    resolved_rows, _missing = resolve_scoreboard_battles(conn, bat_rows)
    battles = [
        _BattleRec(r[0], r[1].lower(), {"pig_iron": r[2], "metal": r[3], "kryptonite": r[4], "spice": r[5]})
        for r in resolved_rows
    ]
    ev_rows = conn.execute(
        "SELECT ts, kind, details_json::text FROM runtime_events "
        "WHERE kind IN ('escape_recalled', 'escape_left_behind', 'escape_blocked_no_slot') "
        "AND ts >= %s AND ts < %s ORDER BY ts, id",
        (prev_since, until),
    ).fetchall()
    runtime_events = [(_f(r[0], 0.0), str(r[1] or ""), _jmap(r[2])) for r in ev_rows]
    ser_rows = conn.execute(
        "SELECT recorded_at, active_builders, pig_iron_per_hour, metal_per_hour, kryptonite_per_hour, spice_per_hour "
        "FROM hourly_production_history WHERE recorded_at >= %s AND recorded_at < %s ORDER BY minute_bucket",
        (prev_since - _HOUR_S, until),
    ).fetchall()
    series: list[SeriesRow] = [
        (_f(r[0], 0.0), _i(r[1], 0), _f(r[2], 0.0), _f(r[3], 0.0), _f(r[4], 0.0), _f(r[5], 0.0)) for r in ser_rows
    ]
    emp_rows = conn.execute(
        "SELECT ts, coalesce(empire_json->'runtime'->>'boot_id', ''), (empire_json->'pages'->'by_purpose')::text "
        "FROM plan_eval_samples WHERE ts >= %s AND ts < %s ORDER BY ts, id",
        (prev_since - _HOUR_S, until),
    ).fetchall()
    pages: list[PageSample] = [(_f(r[0], 0.0), str(r[1] or ""), _res_i_map(r[2])) for r in emp_rows if r[2] is not None]
    gscan_rows = conn.execute(
        "SELECT ts FROM galaxy_scan_history WHERE ts >= %s AND ts < %s ORDER BY ts", (prev_since, until)
    ).fetchall()
    galaxy_scans = [_f(r[0], 0.0) for r in gscan_rows]
    cfg_rows = conn.execute(
        "SELECT id, ts, config_json::text FROM config_history WHERE ts < %s ORDER BY id", (until,)
    ).fetchall()
    manual_changes, _hyd = extract_manual_config_changes([(_i(r[0], 0), _f(r[1], 0.0), _jmap(r[2])) for r in cfg_rows])
    return battles, runtime_events, series, pages, galaxy_scans, manual_changes


def _load_judge_inputs(conn: _ConnLike, *, since: float, until: float, hub_planet_id: int | None) -> _JudgeInputs:
    prev_since, prev_until = since - _DAY_S, until - _DAY_S
    hot_rows = conn.execute("SELECT state_json::text FROM latest_state_hot ORDER BY id DESC LIMIT 1").fetchall()
    pes_latest = conn.execute(
        "SELECT empire_json::text FROM plan_eval_samples WHERE ts <= %s ORDER BY ts DESC, id DESC LIMIT 1",
        (until,),
    ).fetchall()
    hub_pid, hub_coords, miner_spec = _resolve_hub_and_miner(
        str(hot_rows[0][0]) if hot_rows else None,
        str(pes_latest[0][0]) if pes_latest else None,
        hub_planet_id,
    )
    snaps_by_pid, actions = _load_snaps_and_actions(conn, prev_since=prev_since, until=until)
    battles, runtime_events, series, pages, galaxy_scans, manual_changes = _load_telemetry_streams(
        conn, prev_since=prev_since, until=until
    )
    site_snaps: dict[float, tuple[float | None, dict[str, object]]] = {}
    for w_end in (prev_until, until):
        ss = conn.execute(
            "SELECT ts, state_json::text FROM state_snapshots WHERE ts <= %s ORDER BY ts DESC, id DESC LIMIT 1",
            (w_end,),
        ).fetchall()
        site_snaps[w_end] = (_f(ss[0][0]), _jmap(ss[0][1])) if ss else (None, {})
    return _JudgeInputs(
        hub_pid=hub_pid,
        hub_coords=hub_coords,
        miner_spec=miner_spec,
        snaps_by_pid=snaps_by_pid,
        actions=actions,
        battles=battles,
        runtime_events=runtime_events,
        series=series,
        pages=pages,
        galaxy_scans=galaxy_scans,
        manual_changes=manual_changes,
        site_snaps=site_snaps,
    )


def _res_i_map(val: object) -> dict[str, float]:
    return {k: _f(v, 0.0) for k, v in _jmap(val).items()}


def _convoy_metrics(data: _JudgeInputs, w_s: float, w_e: float, hours: float) -> dict[str, object]:
    deliv = {"metal": 0.0, "kryptonite": 0.0, "spice": 0.0}
    deliv_cnt = 0
    disp_cnt = 0
    cap_sum = 0
    load_sum = 0
    fills: list[float] = []
    hulls: dict[str, int] = {}
    hulls_missing = 0
    for act in data.actions:
        if act.kind != "TRANSPORT":
            continue
        plan = _jmap(act.details.get("plan"))
        preason = str(plan.get("reason") or "")
        is_convoy = (
            str(plan.get("tag") or "") == "hub_convoy"
            or act.reason.startswith("Hub convoy:")
            or preason.startswith("Hub convoy:")
        )
        if not is_convoy:
            continue
        dest_c = normalize_coords(
            extract_coords_from_text(act.tname)
            or extract_coords_from_text(preason)
            or extract_coords_from_text(act.reason)
        )
        dest_pid = act.tid if act.tid > 0 else (data.hub_pid if dest_c and dest_c == data.hub_coords else 0)
        if act.pid == data.hub_pid or dest_pid != data.hub_pid:
            continue
        cargo = _res_i(act.details.get("cost") if isinstance(act.details.get("cost"), Mapping) else plan.get("cost"))
        rt_s = max(0.0, _f(act.details.get("flight_seconds_round_trip"), _HOUR_S))
        arr_ts = act.ts + 0.5 * rt_s
        if w_s <= arr_ts < w_e:
            deliv_cnt += 1
            for rk in _MKS_KEYS:
                deliv[rk] += float(cargo[rk])
        if w_s <= act.ts < w_e:
            disp_cnt += 1
            ships = _extract_ships(act.details, preason, act.reason)
            if not ships:
                hulls_missing += 1
            for sk, q in ships.items():
                hulls[sk] = hulls.get(sk, 0) + q
            cap = fleet_cargo_capacity(ships, miner_spec_level=data.miner_spec) if ships else 0
            loaded = sum(cargo.values())
            cap_sum += cap
            load_sum += loaded
            if cap > 0:
                fills.append(100.0 * loaded / cap)
    return {
        "dispatched_count": disp_cnt,
        "delivered_count": deliv_cnt,
        "delivered_metal": deliv["metal"],
        "delivered_kryptonite": deliv["kryptonite"],
        "delivered_metal_per_hour": deliv["metal"] / hours if hours > 0.0 else 0.0,
        "delivered_kryptonite_per_hour": deliv["kryptonite"] / hours if hours > 0.0 else 0.0,
        "hulls": dict(sorted(hulls.items())),
        "hulls_missing": hulls_missing,
        "total_capacity": cap_sum,
        "total_loaded": load_sum,
        "overall_fill_pct": round(100.0 * load_sum / cap_sum, 2) if cap_sum > 0 else None,
        "mean_fill_pct": round(sum(fills) / len(fills), 2) if fills else None,
    }


def _standing_save_in_flight(actions: Sequence[_ActionRec], hub_pid: int, ts_at: float) -> dict[str, int]:
    out = dict.fromkeys(_MKS_KEYS, 0)
    for act in actions:
        if act.kind != "ESCAPE_FLIGHT" or act.pid != hub_pid or act.ts > ts_at:
            continue
        plan = _jmap(act.details.get("plan"))
        if not _is_standing_save(act.reason, plan):
            continue
        rt_s = max(0.0, _f(act.details.get("flight_seconds_round_trip"), _HOUR_S))
        if ts_at < act.ts + rt_s:
            cargo = _res_i(
                act.details.get("cost") if isinstance(act.details.get("cost"), Mapping) else plan.get("cost")
            )
            for k in _MKS_KEYS:
                out[k] += cargo[k]
    return out


def _idle_sb_metrics(data: _JudgeInputs, w_s: float, w_e: float) -> dict[str, object]:
    hub_snaps = data.snaps_by_pid.get(data.hub_pid, ())
    short_h = {"metal": 0.0, "kryptonite": 0.0, "spice": 0.0}
    w_sum_m = w_sum_k = w_sum_s = h_meas = 0.0
    cur = w_s
    while cur < w_e - 1e-6:
        b_hi = min(w_e, cur + _HOUR_S)
        dur_h = (b_hi - cur) / _HOUR_S
        cur = b_hi
        stocks = _eval_snap_stocks(hub_snaps, b_hi)
        if stocks is None:
            continue
        extra = _standing_save_in_flight(data.actions, data.hub_pid, b_hi)
        units = {rk: float(stocks[rk] + extra[rk]) / req for rk, req in _STARBASE_RECIPE}
        pairable = min(units.values())
        short_rk = min(_STARBASE_RECIPE, key=lambda item: units[item[0]])[0]
        short_h[short_rk] += dur_h
        h_meas += dur_h
        w_sum_m += (units["metal"] - pairable) * dur_h
        w_sum_k += (units["kryptonite"] - pairable) * dur_h
        w_sum_s += (units["spice"] - pairable) * dur_h
    return {
        "hours_measured": round(h_meas, 2),
        "idle_metal_sb_units_mean": round(w_sum_m / h_meas, 3) if h_meas > 0.0 else None,
        "idle_kryptonite_sb_units_mean": round(w_sum_k / h_meas, 3) if h_meas > 0.0 else None,
        "idle_spice_sb_units_mean": round(w_sum_s / h_meas, 3) if h_meas > 0.0 else None,
        "short_hours": {k: round(v, 2) for k, v in short_h.items()},
    }


def _collect_action_and_escape_metrics(
    data: _JudgeInputs, w_s: float, w_e: float
) -> tuple[dict[str, int], dict[str, object]]:
    counts = {
        "starbases_ordered": 0,
        "builds_started": 0,
        "researches_started": 0,
        "attacks_launched": 0,
        "tx_ordered": 0,
    }
    esc_count = esc_matched = standing_cnt = esc_lifted = esc_avail = 0
    for act in data.actions:
        if not (w_s <= act.ts < w_e):
            continue
        if act.kind == "BUILD":
            counts["builds_started"] += 1
        elif act.kind == "RESEARCH":
            counts["researches_started"] += 1
        elif act.kind == "ATTACK":
            counts["attacks_launched"] += 1
        elif act.kind == "BUILD_SHIP":
            ship_id = _i(act.details.get("ship_id"), act.tid)
            qty = max(1, _i(act.details.get("quantity"), max(1, act.tlvl)))
            tlow = act.tname.lower()
            if ship_id == 16 or "starbase" in tlow:
                counts["starbases_ordered"] += qty
            elif ship_id == 3 or "transmitter" in tlow:
                counts["tx_ordered"] += qty
        elif act.kind == "ESCAPE_FLIGHT":
            plan = _jmap(act.details.get("plan"))
            if _is_standing_save(act.reason, plan):
                standing_cnt += 1
                continue
            esc_count += 1
            ec = _jmap(act.details.get("escape_cargo"))
            cargo = _res_i(
                ec.get("cargo")
                if ec
                else (act.details.get("cost") if isinstance(act.details.get("cost"), Mapping) else plan.get("cost"))
            )
            lifted = sum(cargo[k] for k in _MKS_KEYS)
            esc_lifted += lifted
            sb_raw = _jmap(ec.get("stock_before"))
            avail = (
                sum(max(0, _i(sb_raw.get(k), 0)) for k in _MKS_KEYS)
                if any(_i(sb_raw.get(k), 0) > 0 for k in _MKS_KEYS)
                else _pre_escape_avail_mks(act.ts, lifted, data.snaps_by_pid.get(act.pid, ()))
            )
            if avail is not None and avail > 0:
                esc_matched += 1
                esc_avail += avail
    escapes: dict[str, object] = {
        "count": esc_count,
        "matched_stock_count": esc_matched,
        "standing_save_count": standing_cnt,
        "lifted_mks_total": esc_lifted,
        "available_mks_total": esc_avail,
        "share_mks_lifted_pct": round(100.0 * esc_lifted / esc_avail, 2) if esc_avail > 0 else None,
    }
    return counts, escapes


def _collect_battles_and_escape_events(
    data: _JudgeInputs, w_s: float, w_e: float, hours: float
) -> tuple[dict[str, float], int, int, float, int, int, int, int]:
    loot_by_res = dict.fromkeys(RESOURCES, 0.0)
    wins = losses = 0
    for bat in data.battles:
        if not (w_s <= bat.ts < w_e):
            continue
        if bat.outcome == "win":
            wins += 1
        elif bat.outcome == "loss":
            losses += 1
        for rk in RESOURCES:
            loot_by_res[rk] += bat.loot[rk]
    loot_tot = sum(loot_by_res.values())
    rec_rows = left_rows = blocked_rows = left_mks = 0
    for ev_ts, ev_kind, ev_det in data.runtime_events:
        if not (w_s <= ev_ts < w_e):
            continue
        if ev_kind == "escape_recalled":
            rec_rows += 1
        elif ev_kind == "escape_left_behind":
            left_rows += 1
            left_mks += max(0, _i(ev_det.get("left_behind_mks"), 0))
        elif ev_kind == "escape_blocked_no_slot":
            blocked_rows += 1
    loot_h = {rk: loot_by_res[rk] / hours for rk in RESOURCES}
    return loot_h, wins, losses, loot_tot, rec_rows, left_rows, left_mks, blocked_rows


def _evaluate_window(data: _JudgeInputs, w_s: float, w_e: float, label: str) -> dict[str, object]:
    hours = max(1e-9, (w_e - w_s) / _HOUR_S)
    period = Period(label, w_s, w_e)
    run = running_stats(data.series, period)
    running_h = float(run.get("running_hours", 0.0))
    pg = pages_with_galaxy_for_period(data.pages, data.galaxy_scans, period, running_hours=running_h)
    counts, escapes = _collect_action_and_escape_metrics(data, w_s, w_e)
    loot_h, wins, losses, loot_tot, rec_rows, left_rows, left_mks, blocked_rows = _collect_battles_and_escape_events(
        data, w_s, w_e, hours
    )
    escapes["escape_recalled_rows"] = rec_rows
    escapes["escape_left_behind_rows"] = left_rows
    escapes["escape_left_behind_mks_total"] = left_mks
    escapes["escape_blocked_no_slot_rows"] = blocked_rows
    snap_ts, state_map = data.site_snaps.get(w_e, (None, {}))
    tx_hub, tx_col, tx_fly = _transmitter_sit(state_map, data.hub_pid) if state_map else (0, 0, 0)
    return {
        "since": w_s,
        "until": w_e,
        "hours": round(hours, 4),
        "running_hours": round(running_h, 4),
        "convoys": _convoy_metrics(data, w_s, w_e, hours),
        "hub_starbase_units": _idle_sb_metrics(data, w_s, w_e),
        "starbases_ordered": counts["starbases_ordered"],
        "builds_started": counts["builds_started"],
        "researches_started": counts["researches_started"],
        "raids": {
            "attacks_launched": counts["attacks_launched"],
            "raids_per_hour": counts["attacks_launched"] / hours,
            "battles_won": wins,
            "battles_lost": losses,
            "loot_total": loot_tot,
            "loot_total_per_hour": loot_tot / hours,
            "loot_per_hour_by_resource": loot_h,
        },
        "escapes": escapes,
        "transmitters": {
            "ordered": counts["tx_ordered"],
            "has_snapshot": snap_ts is not None,
            "snapshot_ts": snap_ts,
            "snapshot_age_s": round(w_e - snap_ts, 1) if snap_ts is not None else None,
            "sit_hub": tx_hub,
            "sit_colonies": tx_col,
            "sit_in_flight": tx_fly,
            "sit_total": tx_hub + tx_col + tx_fly,
        },
        "pages": pg,
        "manual_settings": manual_settings_for_day(data.manual_changes, period),
    }


def _verification_checks(cur: Mapping[str, object], prev: Mapping[str, object]) -> list[dict[str, object]]:
    cur_conv = _jmap(cur.get("convoys"))
    cur_raids = _jmap(cur.get("raids"))
    prev_raids = _jmap(prev.get("raids"))
    cur_esc = _jmap(cur.get("escapes"))
    cur_tx = _jmap(cur.get("transmitters"))
    cur_pg = _jmap(cur.get("pages"))
    cur_ms = _jmap(cur.get("manual_settings"))

    fill_pct = cur_conv.get("overall_fill_pct")
    fill_ok = _i(cur_conv.get("dispatched_count"), 0) == 0 or (
        isinstance(fill_pct, (int, float)) and float(fill_pct) >= 80.0 and _i(cur_conv.get("hulls_missing"), 0) == 0
    )
    raids_h = _f(cur_raids.get("raids_per_hour"), 0.0)
    cur_lph = _f(cur_raids.get("loot_total_per_hour"), 0.0)
    prev_lph = _f(prev_raids.get("loot_total_per_hour"), 0.0)
    loot_vs_prev = ((cur_lph - prev_lph) / prev_lph * 100.0) if prev_lph > 0.0 else None
    esc_ok = (
        _i(cur_esc.get("count"), 0) == _i(cur_esc.get("matched_stock_count"), 0)
        and _i(cur_esc.get("escape_blocked_no_slot_rows"), 0) == 0
    )
    tx_sum_ok = (not bool(cur_tx.get("has_snapshot"))) or (
        _i(cur_tx.get("sit_hub")) + _i(cur_tx.get("sit_colonies")) + _i(cur_tx.get("sit_in_flight"))
        == _i(cur_tx.get("sit_total"))
    )
    run_h = _f(cur.get("running_hours"), 0.0)
    return [
        {
            "name": "running_hours_positive",
            "ok": run_h > 0.0 and bool(cur_pg.get("has_page_ledger")),
            "detail": f"{run_h:.2f}h running, pages_ledger={bool(cur_pg.get('has_page_ledger'))}",
        },
        {
            "name": "convoy_fill_ge_80pct",
            "ok": fill_ok,
            "detail": f"fill={fill_pct}% hulls_missing={_i(cur_conv.get('hulls_missing'), 0)}",
        },
        {
            "name": "raids_per_hour_ge_3",
            "ok": raids_h >= 3.0,
            "detail": f"{raids_h:.2f}/h ({_i(cur_raids.get('attacks_launched'), 0)} launched)",
        },
        {
            "name": "loot_vs_24h_earlier",
            "ok": prev_lph <= 0.0 or cur_lph >= 0.9 * prev_lph,
            "detail": f"cur={cur_lph / 1e6:.2f}M/h vs prev={prev_lph / 1e6:.2f}M/h"
            + (f" ({loot_vs_prev:+.1f}%)" if loot_vs_prev is not None else ""),
        },
        {
            "name": "escape_stock_matched_no_slot_block",
            "ok": esc_ok,
            "detail": f"matched {_i(cur_esc.get('matched_stock_count'))}/{_i(cur_esc.get('count'))}, no_slot={_i(cur_esc.get('escape_blocked_no_slot_rows'))}",
        },
        {
            "name": "transmitter_site_accounting",
            "ok": tx_sum_ok,
            "detail": f"hub={_i(cur_tx.get('sit_hub'))} col={_i(cur_tx.get('sit_colonies'))} fly={_i(cur_tx.get('sit_in_flight'))} tot={_i(cur_tx.get('sit_total'))}",
        },
        {
            "name": "settings_clean",
            "ok": _i(cur_ms.get("count"), 0) == 0,
            "detail": f"manual_changes={_i(cur_ms.get('count'), 0)}",
        },
    ]


def build_judge_board(
    conn: _ConnLike,
    *,
    since: float,
    until: float,
    hub_planet_id: int | None = None,
) -> dict[str, object]:
    """Build `[since, until)` vs 24 h earlier landing-judgment scoreboard from read-only PostgreSQL."""
    if not (math.isfinite(since) and math.isfinite(until)) or since >= until:
        raise ValueError("--since must be strictly earlier than --until")
    data = _load_judge_inputs(conn, since=since, until=until, hub_planet_id=hub_planet_id)
    cur = _evaluate_window(data, since, until, "current")
    prev = _evaluate_window(data, since - _DAY_S, until - _DAY_S, "prior_24h")
    return {
        "hub_planet_id": data.hub_pid,
        "hub_coords": data.hub_coords,
        "miner_spec_level": data.miner_spec,
        "current": cur,
        "prior_24h": prev,
        "checks": _verification_checks(cur, prev),
    }


__all__ = ["build_judge_board"]
