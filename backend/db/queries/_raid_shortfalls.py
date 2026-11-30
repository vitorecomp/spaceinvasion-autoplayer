"""24h matched raid shortfall measurement across `action_history`, `spy_reports`, and `battle_reports`."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping
from dataclasses import dataclass
import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.battle_loot_fallback import has_unsplit_battle_loot
from backend.core.catalog import SHIP_SLUG_BY_KEY, SHIPS
from backend.core.coords import extract_coords_from_text
from backend.core.raid_ships import parse_raid_fleet_note
from backend.db.models import ActionHistory, BattleReport, SpyReportRecord
from backend.db.repos._battle_loot import load_target_reference_loot_history, resolve_battle_row_with_history
from backend.db.repos._helpers import (
    RESOURCE_KEYS,
    clamp_int64,
    is_battle_win,
    normalize_coords,
    sanitize_text,
    to_float,
    to_int,
)

_WINDOW_S: float = 86_400.0
_MAX_FLIGHT_S: float = 172_800.0
_MAX_SPY_AGE_S: float = 7.0 * 86_400.0
_CLOCK_SKEW_S: float = 120.0
_SCRAPE_BUCKET_S: float = 180.0
_MAX_SHORTFALL_ROWS: int = 500


@dataclass(frozen=True)
class _DispatchRow:
    action_id: int
    ts: float
    target_coords: str
    origin_coords: str
    rt_s: float
    ships: dict[str, int]
    base_cargo: int


@dataclass(frozen=True)
class _BattleRow:
    report_id: int
    ts: float
    target_coords: str
    won: bool
    loot: tuple[int, int, int, int]
    won_total: int


@dataclass(frozen=True)
class _SpyRow:
    ts: float
    stock: tuple[int, int, int, int]


def _ship_base_cargo(ship_key: str) -> int:
    slug = SHIP_SLUG_BY_KEY.get(ship_key)
    info = SHIPS.get(slug) if slug else None
    stats = info.get("stats") if isinstance(info, Mapping) else None
    return max(0, to_int(stats.get("cargo"), 0)) if isinstance(stats, Mapping) else 0


def _fleet_base_cargo(ships: Mapping[str, int]) -> int:
    return sum(max(0, qty) * _ship_base_cargo(sk) for sk, qty in ships.items() if qty > 0)


def _parse_details_dict(raw: object) -> Mapping[str, object]:
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, Mapping):
                return parsed
        except (ValueError, TypeError):
            return {}
    return {}


def _extract_dispatch_ships(details: Mapping[str, object], raw_reason: object) -> dict[str, int]:
    plan_obj = details.get("plan")
    plan_reason = plan_obj.get("reason") if isinstance(plan_obj, Mapping) else None
    ships = parse_raid_fleet_note(plan_reason) or parse_raid_fleet_note(raw_reason)
    if ships:
        return ships
    raw_ships = details.get("ships")
    if isinstance(raw_ships, Mapping):
        out: dict[str, int] = {}
        for sk, cnt in raw_ships.items():
            cnt_i = to_int(cnt, 0)
            if cnt_i > 0 and str(sk) in SHIP_SLUG_BY_KEY:
                out[str(sk)] = cnt_i
        return out
    return {}


def _load_attack_dispatches(session: Session, *, min_ts: float, max_ts: float) -> dict[str, list[_DispatchRow]]:
    rows = session.execute(
        select(
            ActionHistory.id,
            ActionHistory.ts,
            ActionHistory.planet_coords,
            ActionHistory.target_name,
            ActionHistory.reason,
            ActionHistory.details_json,
        )
        .where(
            ActionHistory.kind == "ATTACK",
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= min_ts,
            ActionHistory.ts <= max_ts,
        )
        .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
    ).all()
    by_target: dict[str, list[_DispatchRow]] = {}
    for row_id, raw_ts, raw_orig, raw_tgt, raw_reason, raw_details in rows:
        target_c = normalize_coords(extract_coords_from_text(str(raw_tgt or "")))
        if not target_c:
            continue
        details = _parse_details_dict(raw_details)
        ships = _extract_dispatch_ships(details, raw_reason)
        rt_s = max(0.0, to_float(details.get("flight_seconds_round_trip"), 0.0))
        by_target.setdefault(target_c, []).append(
            _DispatchRow(
                action_id=to_int(row_id, 0),
                ts=to_float(raw_ts, 0.0),
                target_coords=target_c,
                origin_coords=normalize_coords(str(raw_orig or "")),
                rt_s=rt_s,
                ships=ships,
                base_cargo=_fleet_base_cargo(ships),
            )
        )
    return by_target


def _load_battles(session: Session, *, min_ts: float, max_ts: float) -> list[_BattleRow]:
    rows = session.execute(
        select(
            BattleReport.id,
            BattleReport.ts,
            BattleReport.target_coords,
            BattleReport.outcome,
            BattleReport.pig_iron,
            BattleReport.metal,
            BattleReport.kryptonite,
            BattleReport.spice,
            BattleReport.rounds,
            BattleReport.loot_spice_eq,
        )
        .where(BattleReport.ts >= min_ts, BattleReport.ts <= max_ts)
        .order_by(BattleReport.ts.asc(), BattleReport.id.asc())
    ).all()
    stub_coords = {
        str(r[2] or "")
        for r in rows
        if has_unsplit_battle_loot(
            rounds=to_int(r[8], 0),
            pig_iron=to_int(r[4], 0),
            metal=to_int(r[5], 0),
            kryptonite=to_int(r[6], 0),
            spice=to_int(r[7], 0),
            loot_spice_eq=to_float(r[9], 0.0),
        )
    }
    hist_map = load_target_reference_loot_history(session, target_coords=stub_coords) if stub_coords else {}
    out: list[_BattleRow] = []
    for row in rows:
        rid, ts_v, coords, outcome, pig, met, kry, spi, rnd, speq = (
            row[0],
            row[1],
            row[2],
            row[3],
            row[4],
            row[5],
            row[6],
            row[7],
            row[8],
            row[9],
        )
        target_c = normalize_coords(str(coords or ""))
        if not target_c:
            continue
        ts_val = to_float(ts_v, 0.0)
        ep, em, ek, es, _eq, _fb = resolve_battle_row_with_history(
            target_coords=target_c,
            ts=ts_val,
            rounds=to_int(rnd, 0),
            pig_iron=to_int(pig, 0),
            metal=to_int(met, 0),
            kryptonite=to_int(kry, 0),
            spice=to_int(spi, 0),
            loot_spice_eq=to_float(speq, 0.0),
            target_history_map=hist_map,
        )
        loot = (
            clamp_int64(ep),
            clamp_int64(em),
            clamp_int64(ek),
            clamp_int64(es),
        )
        out.append(
            _BattleRow(
                report_id=to_int(rid, 0),
                ts=ts_val,
                target_coords=target_c,
                won=is_battle_win(sanitize_text(outcome or "")),
                loot=loot,
                won_total=sum(loot),
            )
        )
    return out


def _match_battles(
    battles: list[_BattleRow],
    dispatches_by_target: Mapping[str, list[_DispatchRow]],
    *,
    max_flight_s: float,
) -> dict[int, _DispatchRow]:
    consumed: set[int] = set()
    matched: dict[int, _DispatchRow] = {}
    for b in battles:
        cands = dispatches_by_target.get(b.target_coords, ())
        best: _DispatchRow | None = None
        best_key: tuple[int, int, int, float] = (10**9, 2, 10**18, 1e18)
        for disp in cands:
            if disp.action_id in consumed or disp.ts > b.ts + _CLOCK_SKEW_S or (b.ts - disp.ts) > max_flight_s:
                continue
            one_way = disp.rt_s / 2.0 if disp.rt_s > 0.0 else 0.0
            err = abs((disp.ts + one_way) - b.ts) if one_way > 0.0 else (b.ts - disp.ts)
            over_cap = 0 if (disp.base_cargo <= 0 or b.won_total <= disp.base_cargo * 1.25) else 1
            cap_miss = abs(disp.base_cargo - b.won_total) if disp.base_cargo > 0 else 10**17
            key = (int(round(err / _SCRAPE_BUCKET_S)), over_cap, cap_miss, err)
            if key < best_key:
                best_key = key
                best = disp
        if best is not None:
            consumed.add(best.action_id)
            matched[b.report_id] = best
    return matched


def _load_spies_by_target(
    session: Session,
    targets: set[str],
    *,
    min_ts: float,
    max_ts: float,
) -> dict[str, tuple[list[float], list[_SpyRow]]]:
    if not targets:
        return {}
    rows = session.execute(
        select(
            SpyReportRecord.target_coords,
            SpyReportRecord.ts,
            SpyReportRecord.pig_iron,
            SpyReportRecord.metal,
            SpyReportRecord.kryptonite,
            SpyReportRecord.spice,
        )
        .where(
            SpyReportRecord.target_coords.in_(sorted(targets)),
            SpyReportRecord.ts >= min_ts,
            SpyReportRecord.ts <= max_ts,
        )
        .order_by(SpyReportRecord.ts.asc(), SpyReportRecord.id.asc())
    ).all()
    grouped: dict[str, tuple[list[float], list[_SpyRow]]] = {}
    for coords, ts_v, pig, met, kry, spi in rows:
        tc = normalize_coords(str(coords or ""))
        if not tc:
            continue
        ts_f = to_float(ts_v, 0.0)
        stock = (
            clamp_int64(max(0, to_int(pig, 0))),
            clamp_int64(max(0, to_int(met, 0))),
            clamp_int64(max(0, to_int(kry, 0))),
            clamp_int64(max(0, to_int(spi, 0))),
        )
        ts_list, spy_list = grouped.setdefault(tc, ([], []))
        ts_list.append(ts_f)
        spy_list.append(_SpyRow(ts=ts_f, stock=stock))
    return grouped


def _remaining_stock_before_battle(
    battle: _BattleRow,
    dispatch: _DispatchRow,
    spies_by_target: Mapping[str, tuple[list[float], list[_SpyRow]]],
    battles_by_target: Mapping[str, list[_BattleRow]],
    matched_by_report_id: Mapping[int, _DispatchRow],
) -> dict[str, int] | None:
    entry = spies_by_target.get(battle.target_coords)
    if entry is None:
        return None
    ts_list, spy_list = entry
    idx = bisect_right(ts_list, dispatch.ts) - 1
    if idx < 0:
        return None
    spy = spy_list[idx]
    rem = list(spy.stock)
    for ob in battles_by_target.get(battle.target_coords, ()):
        if not ob.won or ob.report_id == battle.report_id or ob.ts < spy.ts:
            continue
        ob_disp = matched_by_report_id.get(ob.report_id)
        ob_dts = ob_disp.ts if ob_disp is not None else ob.ts
        if ob.ts < battle.ts - 1.0 or (abs(ob.ts - battle.ts) <= 1.0 and ob_dts < dispatch.ts):
            for i in range(4):
                rem[i] = max(0, rem[i] - ob.loot[i])
    return dict(zip(RESOURCE_KEYS, rem, strict=True))


def query_raid_shortfalls_24h(session: Session, *, now: float | None = None) -> list[dict[str, object]]:
    """Return 24h matched won raid records with remaining spied stock, hulls sent, and round-trip duration."""
    ref_now = to_float(now, 0.0) if now is not None else 0.0
    if ref_now <= 0.0:
        latest_ts = session.execute(
            select(BattleReport.ts).order_by(BattleReport.ts.desc()).limit(1)
        ).scalar_one_or_none()
        ref_now = to_float(latest_ts, 0.0)
    if ref_now <= 0.0:
        return []

    win_start = ref_now - _WINDOW_S
    hist_start = max(0.0, win_start - _MAX_FLIGHT_S)
    max_ts = ref_now + _CLOCK_SKEW_S

    battles = _load_battles(session, min_ts=hist_start, max_ts=max_ts)
    recent_won = [b for b in battles if b.ts >= win_start and b.won]
    if not recent_won:
        return []

    dispatches_by_target = _load_attack_dispatches(session, min_ts=max(0.0, win_start - _MAX_FLIGHT_S), max_ts=max_ts)
    matched = _match_battles(battles, dispatches_by_target, max_flight_s=_MAX_FLIGHT_S)
    targets = {b.target_coords for b in recent_won if b.report_id in matched}
    spies_by_target = _load_spies_by_target(
        session,
        targets,
        min_ts=max(0.0, hist_start - _MAX_SPY_AGE_S),
        max_ts=max_ts,
    )
    battles_by_target: dict[str, list[_BattleRow]] = {}
    for b in battles:
        if b.target_coords in targets:
            battles_by_target.setdefault(b.target_coords, []).append(b)

    out: list[dict[str, object]] = []
    for b in recent_won:
        disp = matched.get(b.report_id)
        if disp is None or disp.rt_s <= 0.0 or disp.base_cargo <= 0 or not disp.ships:
            continue
        rem_stock = _remaining_stock_before_battle(b, disp, spies_by_target, battles_by_target, matched)
        if rem_stock is None:
            continue
        out.append(
            {
                "ts": b.ts,
                "dispatch_ts": disp.ts,
                "target_coords": b.target_coords,
                "origin_coords": disp.origin_coords,
                "ships": dict(disp.ships),
                "cargo_sent": disp.base_cargo,
                "remaining_stock": rem_stock,
                "won_loot": dict(zip(RESOURCE_KEYS, b.loot, strict=True)),
                "won_total": b.won_total,
                "rt_s": round(disp.rt_s, 3),
            }
        )
    return out[-_MAX_SHORTFALL_ROWS:]


__all__ = ["query_raid_shortfalls_24h"]
