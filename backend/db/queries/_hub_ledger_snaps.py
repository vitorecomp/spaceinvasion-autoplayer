"""Snapshot, mine/furnace production, and battle/recycle loot loaders for hub ledger."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.catalog import mine_production_per_hour
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.db.models import ActionHistory, BattleReport, PlanetSnapshot, RecycleReport
from backend.db.queries._hub_ledger_inflow import RES_KEYS, HubStockPoint, eval_stock_boundary
from backend.db.queries._hub_lender_inflows import parse_json_mapping
from backend.db.repos._helpers import to_float, to_int

_LOOKBACK_S: float = 172_800.0
_SNAPSHOT_PAD_S: float = 7_200.0
_MAX_BATTLE_MATCH_S: float = 28_800.0
_BRACKET_COORDS_RE = re.compile(r"\[(\d{1,2}:\d{1,3}:\d{1,2})\]")

_RATE_KEYS: tuple[tuple[int, str, str], ...] = (
    (1, "resource1", "pig_iron"),
    (2, "resource2", "metal"),
    (3, "resource3", "kryptonite"),
    (4, "resource4", "spice"),
)


@dataclass(frozen=True)
class PlanetSnapRow:
    """Typed normalized snapshot row from `planet_snapshots`."""

    ts: float
    planet_id: int
    coords: str
    name: str
    planet_type: str
    temperature: int
    stocks: dict[str, int]
    buildings: dict[str, int]
    rates: dict[str, int]
    researches: dict[str, int]


@dataclass(frozen=True)
class LootReturnEvent:
    """Battle loot or recycler harvest returning to an origin planet."""

    return_ts: float
    origin_pid: int
    kind: str
    resources: dict[str, int]


def _infer_impact_ts(raw_ts: float, date_text: str) -> float:
    txt = date_text.strip()
    if txt:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                naive = datetime.strptime(txt, fmt).replace(tzinfo=timezone.utc).timestamp()
                diff = raw_ts - naive
                if abs(diff) <= 86_400.0:
                    return naive + round(diff / 3600.0) * 3600.0
            except ValueError:
                continue
    return raw_ts


def _extract_target_coords_for_battle(target_coords: str, raw_text: str) -> str:
    norm = normalize_coords(target_coords)
    if norm:
        return norm
    if raw_text:
        if m := _BRACKET_COORDS_RE.search(raw_text):
            return normalize_coords(m.group(1))
        return normalize_coords(extract_coords_from_text(raw_text))
    return ""


def load_window_snapshots(
    session: Session, *, since_ts: float, until_ts: float
) -> tuple[dict[int, list[PlanetSnapRow]], dict[int, tuple[str, str]], dict[str, int]]:
    """Load `planet_snapshots` grouped by `planet_id` across `[since_ts - pad, until_ts + pad]`."""
    rows = session.execute(
        select(
            PlanetSnapshot.ts,
            PlanetSnapshot.planet_id,
            PlanetSnapshot.coords,
            PlanetSnapshot.name,
            PlanetSnapshot.planet_type,
            PlanetSnapshot.temperature,
            PlanetSnapshot.pig_iron,
            PlanetSnapshot.metal,
            PlanetSnapshot.kryptonite,
            PlanetSnapshot.spice,
            PlanetSnapshot.buildings_json,
            PlanetSnapshot.economy_rates_json,
            PlanetSnapshot.researches_json,
        )
        .where(
            PlanetSnapshot.ts >= max(0.0, float(since_ts) - _SNAPSHOT_PAD_S),
            PlanetSnapshot.ts <= float(until_ts) + _SNAPSHOT_PAD_S,
        )
        .order_by(PlanetSnapshot.planet_id.asc(), PlanetSnapshot.ts.asc(), PlanetSnapshot.id.asc())
    ).all()

    by_pid: dict[int, list[PlanetSnapRow]] = {}
    meta: dict[int, tuple[str, str]] = {}
    coords_to_pid: dict[str, int] = {}
    for raw in rows:
        rm = raw._mapping
        pid = to_int(rm["planet_id"], 0)
        if pid <= 0:
            continue
        ptype = str(rm["planet_type"] or "normal").strip().lower()
        coords = normalize_coords(str(rm["coords"] or ""))
        name = str(rm["name"] or coords or f"#{pid}").strip()
        snap = PlanetSnapRow(
            ts=to_float(rm["ts"], 0.0),
            planet_id=pid,
            coords=coords,
            name=name,
            planet_type=ptype,
            temperature=to_int(rm["temperature"], 0),
            stocks={
                "pig_iron": max(0, to_int(rm["pig_iron"], 0)),
                "metal": max(0, to_int(rm["metal"], 0)),
                "kryptonite": max(0, to_int(rm["kryptonite"], 0)),
                "spice": max(0, to_int(rm["spice"], 0)),
            },
            buildings={str(k): max(0, to_int(v, 0)) for k, v in parse_json_mapping(rm["buildings_json"]).items()},
            rates={
                str(k): max(0, min(100, to_int(v, 100)))
                for k, v in parse_json_mapping(rm["economy_rates_json"]).items()
            },
            researches={str(k): max(0, to_int(v, 0)) for k, v in parse_json_mapping(rm["researches_json"]).items()},
        )
        by_pid.setdefault(pid, []).append(snap)
        if ptype != "raid":
            meta[pid] = (coords, name)
            if coords:
                coords_to_pid[coords] = pid
    return by_pid, meta, coords_to_pid


def eval_planet_stocks_at(snaps: Sequence[PlanetSnapRow], target_ts: float) -> dict[str, int]:
    """Interpolate/clamp planet stock at `target_ts` using boundary rules."""
    pts = [HubStockPoint(ts=s.ts, stocks=s.stocks) for s in snaps]
    ts_list = [p.ts for p in pts]
    stocks, _ = eval_stock_boundary(pts, ts_list, target_ts)
    return stocks


def _snap_rates_per_hour(snap: PlanetSnapRow, *, default_r1: int, speedup: float) -> dict[str, float]:
    r1 = snap.researches.get("r1", default_r1)
    out = {rk: 0.0 for rk in RES_KEYS}
    for bid, rate_key, res_key in _RATE_KEYS:
        lvl = snap.buildings.get(f"b{bid}", 0)
        if lvl <= 0:
            continue
        pct = snap.rates.get(rate_key, 100) / 100.0
        base = mine_production_per_hour(bid, lvl, temperature=snap.temperature, mining_tech_level=r1)
        rate = base * speedup * pct
        out[res_key] += rate
        if bid == 2:
            out["pig_iron"] -= 2.0 * rate
    return out


def integrate_planet_mines(
    snaps: Sequence[PlanetSnapRow], *, t_lo: float, t_hi: float, default_r1: int = 0, speedup: float = 1.0
) -> dict[str, float]:
    """Integrate catalog mine + 2:1 Blast furnace net production over `[t_lo, t_hi)`."""
    if not snaps or t_hi <= t_lo:
        return {rk: 0.0 for rk in RES_KEYS}
    ts_list = [s.ts for s in snaps]
    idx0 = max(0, bisect_right(ts_list, t_lo) - 1)
    active = snaps[idx0]
    acc = {rk: 0.0 for rk in RES_KEYS}
    cur = t_lo
    for s in snaps[idx0:]:
        if s.ts <= t_lo:
            active = s
            continue
        if s.ts >= t_hi:
            break
        dt_h = max(0.0, (s.ts - cur) / 3600.0)
        if dt_h > 0.0:
            rates = _snap_rates_per_hour(active, default_r1=default_r1, speedup=speedup)
            for rk in RES_KEYS:
                acc[rk] += rates[rk] * dt_h
        cur = s.ts
        active = s
    rem_h = max(0.0, (t_hi - cur) / 3600.0)
    if rem_h > 0.0:
        rates = _snap_rates_per_hour(active, default_r1=default_r1, speedup=speedup)
        for rk in RES_KEYS:
            acc[rk] += rates[rk] * rem_h
    return acc


def _load_attack_recycle_launches(
    session: Session, *, fetch_lo: float, fetch_hi: float, coords_to_pid: Mapping[str, int]
) -> dict[str, list[tuple[float, int, float]]]:
    act_rows = session.execute(
        select(
            ActionHistory.kind,
            ActionHistory.ts,
            ActionHistory.planet_id,
            ActionHistory.planet_coords,
            ActionHistory.target_name,
            ActionHistory.reason,
            ActionHistory.details_json,
        )
        .where(
            ActionHistory.kind.in_(("ATTACK", "RECYCLE")),
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= fetch_lo,
            ActionHistory.ts <= fetch_hi,
        )
        .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
    ).all()
    launches: dict[str, list[tuple[float, int, float]]] = {}
    for kind_r, ts_r, pid_r, pc_r, tname_r, rsn_r, det_r in act_rows:
        det = parse_json_mapping(det_r)
        opid = to_int(det.get("origin_planet_id"), 0) or to_int(pid_r, 0)
        if opid <= 0:
            opid = coords_to_pid.get(normalize_coords(str(pc_r or "")), 0)
        if opid <= 0:
            continue
        dest_c = normalize_coords(str(det.get("target_coords") or ""))
        if not dest_c:
            for cand in (tname_r, rsn_r):
                if m_b := _BRACKET_COORDS_RE.search(str(cand or "")):
                    dest_c = normalize_coords(m_b.group(1))
                    break
            if not dest_c:
                dest_c = normalize_coords(extract_coords_from_text(str(tname_r or rsn_r or "")))
        if dest_c:
            ow_est = to_float(det.get("flight_seconds_one_way"), 0.0)
            if ow_est <= 0.0 and (rt_v := to_float(det.get("flight_seconds_round_trip"), 0.0)) > 0.0:
                ow_est = 0.45 * rt_v
            launches.setdefault(f"{str(kind_r)}:{dest_c}", []).append((to_float(ts_r, 0.0), opid, ow_est))
    return launches


def _pick_wave_launch(
    cands: Sequence[tuple[float, int, float]], used: set[tuple[str, int]], coords: str, imp_ts: float
) -> int:
    eligible: list[tuple[float, int]] = []
    for i, (ats, _opid, ow_est) in enumerate(cands):
        if (coords, i) in used or not (ats <= imp_ts <= ats + _MAX_BATTLE_MATCH_S):
            continue
        dt_ow = imp_ts - ats
        if ow_est > 600.0 and dt_ow < 0.25 * ow_est:
            continue
        eligible.append((abs(dt_ow - ow_est) if ow_est > 0.0 else dt_ow, i))
    if eligible:
        eligible.sort(key=lambda item: (item[0], item[1]))
        return eligible[0][1]
    return next(
        (
            i
            for i in range(len(cands) - 1, -1, -1)
            if (coords, i) not in used and cands[i][0] <= imp_ts <= cands[i][0] + _MAX_BATTLE_MATCH_S
        ),
        -1,
    )


def _extract_row_res(p_r: object, m_r: object, k_r: object, s_r: object) -> dict[str, int]:
    return {
        "pig_iron": max(0, to_int(p_r, 0)),
        "metal": max(0, to_int(m_r, 0)),
        "kryptonite": max(0, to_int(k_r, 0)),
        "spice": max(0, to_int(s_r, 0)),
    }


def _match_battle_loots(
    session: Session,
    *,
    fetch_lo: float,
    since_ts: float,
    until_ts: float,
    launches: Mapping[str, list[tuple[float, int, float]]],
) -> list[LootReturnEvent]:
    br_rows = session.execute(
        select(
            BattleReport.ts,
            BattleReport.target_coords,
            BattleReport.msg_date_text,
            BattleReport.outcome,
            BattleReport.pig_iron,
            BattleReport.metal,
            BattleReport.kryptonite,
            BattleReport.spice,
            BattleReport.raw_text,
        )
        .where(BattleReport.ts >= fetch_lo, BattleReport.ts <= float(until_ts) + 3600.0)
        .order_by(BattleReport.ts.asc(), BattleReport.id.asc())
    ).all()
    parsed: list[tuple[float, float, str, dict[str, int]]] = []
    for ts_r, tc_r, mdt_r, outc_r, p_r, m_r, k_r, s_r, raw_r in br_rows:
        if str(outc_r or "").strip().lower() != "win":
            continue
        res = _extract_row_res(p_r, m_r, k_r, s_r)
        if not any(res.values()):
            continue
        coords = _extract_target_coords_for_battle(str(tc_r or ""), str(raw_r or ""))
        imp_ts = _infer_impact_ts(to_float(ts_r, 0.0), str(mdt_r or ""))
        parsed.append((imp_ts, to_float(ts_r, 0.0), coords, res))
    parsed.sort(key=lambda item: (item[0], item[1]))

    used_atk: set[tuple[str, int]] = set()
    out: list[LootReturnEvent] = []
    for imp_ts, _ts_r, coords, res in parsed:
        cands = launches.get(f"ATTACK:{coords}", ())
        matched_idx = _pick_wave_launch(cands, used_atk, coords, imp_ts)
        if matched_idx < 0:
            continue
        used_atk.add((coords, matched_idx))
        ats, opid, _ow = cands[matched_idx]
        ret_ts = 2.0 * imp_ts - ats
        if float(since_ts) <= ret_ts < float(until_ts):
            out.append(LootReturnEvent(return_ts=ret_ts, origin_pid=opid, kind="raid", resources=res))
    return out


def _match_recycle_loots(
    session: Session,
    *,
    fetch_lo: float,
    since_ts: float,
    until_ts: float,
    launches: Mapping[str, list[tuple[float, int, float]]],
) -> list[LootReturnEvent]:
    rr_rows = session.execute(
        select(
            RecycleReport.ts,
            RecycleReport.coords,
            RecycleReport.msg_date_text,
            RecycleReport.harvested_pig_iron,
            RecycleReport.harvested_metal,
            RecycleReport.harvested_kryptonite,
            RecycleReport.harvested_spice,
        )
        .where(RecycleReport.ts >= fetch_lo, RecycleReport.ts <= float(until_ts) + 3600.0)
        .order_by(RecycleReport.ts.asc(), RecycleReport.id.asc())
    ).all()
    out: list[LootReturnEvent] = []
    for ts_r, c_r, mdt_r, p_r, m_r, k_r, s_r in rr_rows:
        res = _extract_row_res(p_r, m_r, k_r, s_r)
        if not any(res.values()):
            continue
        coords = normalize_coords(str(c_r or ""))
        imp_ts = _infer_impact_ts(to_float(ts_r, 0.0), str(mdt_r or ""))
        best = next(
            (
                (a, p)
                for a, p, _ in reversed(launches.get(f"RECYCLE:{coords}", ()))
                if a <= imp_ts <= a + _MAX_BATTLE_MATCH_S
            ),
            None,
        )
        if best is not None and float(since_ts) <= (ret_ts := 2.0 * imp_ts - best[0]) < float(until_ts):
            out.append(LootReturnEvent(return_ts=ret_ts, origin_pid=best[1], kind="recycle", resources=res))
    return out


def load_returned_loot_events(
    session: Session, *, since_ts: float, until_ts: float, coords_to_pid: Mapping[str, int]
) -> list[LootReturnEvent]:
    """Load won battle loot and recycle harvests returning inside `[since_ts, until_ts)`."""
    fetch_lo = max(0.0, float(since_ts) - _LOOKBACK_S)
    launches = _load_attack_recycle_launches(
        session, fetch_lo=fetch_lo, fetch_hi=float(until_ts) + 60.0, coords_to_pid=coords_to_pid
    )
    out = _match_battle_loots(session, fetch_lo=fetch_lo, since_ts=since_ts, until_ts=until_ts, launches=launches)
    out.extend(
        _match_recycle_loots(session, fetch_lo=fetch_lo, since_ts=since_ts, until_ts=until_ts, launches=launches)
    )
    return out


__all__ = [
    "LootReturnEvent",
    "PlanetSnapRow",
    "eval_planet_stocks_at",
    "integrate_planet_mines",
    "load_returned_loot_events",
    "load_window_snapshots",
]
