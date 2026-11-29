"""Hourly hub event-class inflow attribution for `value-plan` event-horizon capping."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
import re
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.coords import normalize_coords
from backend.core.event_income_horizon import (
    EventIncomeWindow,
    parse_transmitter_prize_multiplier,
    window_for_timestamp,
)
from backend.db.models import ActionHistory, PlanetSnapshot
from backend.db.queries._hub_ledger_inflow import copy_res, extract_inspection_map, zero_res
from backend.db.queries._hub_ledger_inflow_db import load_latest_state_context
from backend.db.queries._hub_ledger_snaps import load_returned_loot_events
from backend.db.queries._hub_lender_inflows import parse_json_mapping
from backend.db.repos._helpers import RESOURCE_KEYS, to_float, to_int

_BERLIN_TZ = ZoneInfo("Europe/Berlin")
_TRANSMITTER_PRIZE_RE = re.compile(
    r"\bobtain:\s*([\d,]+)\s+(Pig iron|Metal|Kryptonite|Spice)\b",
    re.IGNORECASE | re.ASCII,
)
_PRIZE_KEY_MAP: dict[str, str] = {
    "pig iron": "pig_iron",
    "metal": "metal",
    "kryptonite": "kryptonite",
    "spice": "spice",
}
_TRANSPORT_LOOKBACK_S: float = 86_400.0


def _bucket_bounds_for_ts(
    ts: float,
    *,
    since_ts: float,
    until_ts: float,
    bucket_seconds: int,
) -> tuple[int, float] | None:
    if ts < since_ts or ts >= until_ts:
        return None
    bsec = float(bucket_seconds)
    idx = int((ts - since_ts) // bsec)
    cur = since_ts + idx * bsec
    b_end = until_ts if (until_ts - (cur + bsec)) < 1.0 else min(until_ts, cur + bsec)
    dur_h = max(1e-6, (b_end - cur) / 3600.0)
    return int(round(b_end)), dur_h


def _fallback_transmitter_end_ts(ts: float) -> float:
    local_day = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(_BERLIN_TZ).date()
    end_day = local_day + timedelta(days=6 - local_day.weekday()) if local_day.weekday() >= 4 else local_day
    nxt = end_day + timedelta(days=1)
    return datetime(nxt.year, nxt.month, nxt.day, 0, 0, 0, tzinfo=_BERLIN_TZ).astimezone(timezone.utc).timestamp()


def _parse_prize(msg: str) -> dict[str, int]:
    out = zero_res()
    for amt_s, lbl in _TRANSMITTER_PRIZE_RE.findall(msg):
        if rk := _PRIZE_KEY_MAP.get(lbl.lower()):
            out[rk] += max(0, to_int(amt_s.replace(",", ""), 0))
    return out


def _add_bucket_event(
    acc: dict[tuple[int, str, str, int], tuple[str, str, float, float, dict[str, float]]],
    *,
    b_end: int,
    dur_h: float,
    slug: str,
    income_class: str,
    end_ts: float,
    amounts: Mapping[str, float],
) -> None:
    if not any(v > 0.0 for v in amounts.values()):
        return
    key = (b_end, slug, income_class, int(round(end_ts)))
    slot = acc.get(key)
    if slot is None:
        slot = (slug, income_class, end_ts, dur_h, dict.fromkeys(RESOURCE_KEYS, 0.0))
        acc[key] = slot
    for rk in RESOURCE_KEYS:
        slot[4][rk] += max(0.0, float(amounts.get(rk, 0.0)))


def _load_coords_to_pid(session: Session, *, since_ts: float, until_ts: float) -> dict[str, int]:
    coords_to_pid: dict[str, int] = {}
    _pid, _coords, gs = load_latest_state_context(session)
    if gs is not None:
        for p in gs.planets:
            nc = normalize_coords(str(p.coords or ""))
            if nc and int(p.planet_id) > 0:
                coords_to_pid[nc] = int(p.planet_id)
    rows = session.execute(
        select(PlanetSnapshot.planet_id, PlanetSnapshot.coords)
        .where(PlanetSnapshot.ts >= max(0.0, since_ts - _TRANSPORT_LOOKBACK_S), PlanetSnapshot.ts <= until_ts + 3600.0)
        .distinct()
    ).all()
    for pid_r, c_r in rows:
        pid = to_int(pid_r, 0)
        nc = normalize_coords(str(c_r or ""))
        if pid > 0 and nc and nc not in coords_to_pid:
            coords_to_pid[nc] = pid
    return coords_to_pid


def _accumulate_transmitter_events(
    session: Session,
    *,
    hub_planet_id: int,
    since_ts: float,
    until_ts: float,
    bucket_seconds: int,
    windows: Sequence[EventIncomeWindow],
    acc: dict[tuple[int, str, str, int], tuple[str, str, float, float, dict[str, float]]],
) -> None:
    rows = session.execute(
        select(ActionHistory.ts, ActionHistory.message)
        .where(
            ActionHistory.kind == "ACTIVATE_TRANSMITTER",
            ActionHistory.planet_id == hub_planet_id,
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= since_ts,
            ActionHistory.ts < until_ts,
        )
        .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
    ).all()
    for ts_r, msg_r in rows:
        ts_val = to_float(ts_r, 0.0)
        msg = str(msg_r or "")
        prize = _parse_prize(msg)
        if not any(prize.values()):
            continue
        bounds = _bucket_bounds_for_ts(ts_val, since_ts=since_ts, until_ts=until_ts, bucket_seconds=bucket_seconds)
        if bounds is None:
            continue
        b_end, dur_h = bounds
        win = window_for_timestamp(windows, ts_val, income_class="transmitter")
        parsed_mult = parse_transmitter_prize_multiplier(msg)
        eff_mult = max(parsed_mult, int(round(win.multiplier)) if win is not None else 1)
        if eff_mult < 2 and win is None:
            continue
        share = ((float(eff_mult) - 1.0) / float(eff_mult)) if eff_mult >= 2 else (win.event_share if win else 0.0)
        if share <= 0.0:
            continue
        end_ts = win.end_ts if win is not None else _fallback_transmitter_end_ts(ts_val)
        slug = win.slug if win is not None else "transmitter_multiplier"
        _add_bucket_event(
            acc,
            b_end=b_end,
            dur_h=dur_h,
            slug=slug,
            income_class="transmitter",
            end_ts=end_ts,
            amounts={rk: float(prize[rk]) * share for rk in RESOURCE_KEYS},
        )


def _load_hub_convoy_arrivals_by_bucket(
    session: Session,
    *,
    hub_planet_id: int,
    hub_coords: str,
    since_ts: float,
    until_ts: float,
    bucket_seconds: int,
) -> dict[int, tuple[float, dict[str, float]]]:
    rows = session.execute(
        select(ActionHistory.ts, ActionHistory.target_id, ActionHistory.details_json)
        .where(
            ActionHistory.kind == "TRANSPORT",
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= max(0.0, since_ts - _TRANSPORT_LOOKBACK_S),
            ActionHistory.ts < until_ts,
        )
        .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
    ).all()
    by_b: dict[int, tuple[float, dict[str, float]]] = {}
    for ts_r, tid_r, det_r in rows:
        det = parse_json_mapping(det_r)
        insp = extract_inspection_map(det)
        dpid = to_int(det.get("target_planet_id"), 0) or to_int(tid_r, 0)
        dest_c = normalize_coords(
            str(det.get("target_coords") or det.get("dest_coords") or insp.get("dest_coords") or "")
        )
        if dpid != hub_planet_id and (not hub_coords or dest_c != hub_coords):
            continue
        raw_c = det.get("cost")
        cargo = copy_res(raw_c if isinstance(raw_c, Mapping) else None)
        if not any(cargo.values()):
            continue
        rt_s = max(0.0, to_float(det.get("flight_seconds_round_trip"), 3600.0))
        ow_s = max(0.0, to_float(det.get("flight_seconds_one_way"), rt_s * 0.5))
        arr_ts = to_float(ts_r, 0.0) + ow_s
        bounds = _bucket_bounds_for_ts(arr_ts, since_ts=since_ts, until_ts=until_ts, bucket_seconds=bucket_seconds)
        if bounds is None:
            continue
        b_end, dur_h = bounds
        slot = by_b.get(b_end)
        if slot is None:
            slot = (dur_h, dict.fromkeys(RESOURCE_KEYS, 0.0))
            by_b[b_end] = slot
        for rk in RESOURCE_KEYS:
            slot[1][rk] += float(cargo[rk])
    return by_b


def _accumulate_loot_and_convoy_events(
    session: Session,
    *,
    hub_planet_id: int,
    since_ts: float,
    until_ts: float,
    bucket_seconds: int,
    windows: Sequence[EventIncomeWindow],
    acc: dict[tuple[int, str, str, int], tuple[str, str, float, float, dict[str, float]]],
) -> None:
    coords_to_pid = _load_coords_to_pid(session, since_ts=since_ts, until_ts=until_ts)
    hub_coords = next((c for c, pid in coords_to_pid.items() if pid == hub_planet_id), "")
    loots = load_returned_loot_events(session, since_ts=since_ts, until_ts=until_ts, coords_to_pid=coords_to_pid)

    need_recycle = any(w.matches_class("recycle") for w in windows)
    non_hub_rec_by_b: dict[int, tuple[EventIncomeWindow, dict[str, float]]] = {}
    for ev in loots:
        ic = "recycle" if ev.kind == "recycle" else "raid"
        win = window_for_timestamp(windows, ev.return_ts, income_class=ic)
        if win is None:
            continue
        bounds = _bucket_bounds_for_ts(
            ev.return_ts, since_ts=since_ts, until_ts=until_ts, bucket_seconds=bucket_seconds
        )
        if bounds is None:
            continue
        b_end, dur_h = bounds
        share = win.event_share
        scaled = {rk: float(ev.resources.get(rk, 0)) * share for rk in RESOURCE_KEYS}
        if ev.origin_pid == hub_planet_id:
            _add_bucket_event(
                acc, b_end=b_end, dur_h=dur_h, slug=win.slug, income_class=ic, end_ts=win.end_ts, amounts=scaled
            )
        elif ic == "recycle" and need_recycle:
            slot = non_hub_rec_by_b.get(b_end)
            if slot is None:
                slot = (win, dict.fromkeys(RESOURCE_KEYS, 0.0))
                non_hub_rec_by_b[b_end] = slot
            for rk in RESOURCE_KEYS:
                slot[1][rk] += scaled[rk]

    if not non_hub_rec_by_b:
        return
    convoys_by_b = _load_hub_convoy_arrivals_by_bucket(
        session,
        hub_planet_id=hub_planet_id,
        hub_coords=hub_coords,
        since_ts=since_ts,
        until_ts=until_ts,
        bucket_seconds=bucket_seconds,
    )
    pool = dict.fromkeys(RESOURCE_KEYS, 0.0)
    active_win: EventIncomeWindow | None = None
    last_rec_b_end: int = 0
    for b_end in sorted(non_hub_rec_by_b.keys() | convoys_by_b.keys()):
        if b_end in non_hub_rec_by_b:
            w_rec, rec_map = non_hub_rec_by_b[b_end]
            if active_win is not None and w_rec.end_ts != active_win.end_ts:
                pool = dict.fromkeys(RESOURCE_KEYS, 0.0)
            active_win = w_rec
            last_rec_b_end = b_end
            for rk in RESOURCE_KEYS:
                pool[rk] += rec_map[rk]
        if b_end not in convoys_by_b or active_win is None:
            continue
        if (b_end - last_rec_b_end) > 6 * 3600:
            pool = dict.fromkeys(RESOURCE_KEYS, 0.0)
            continue
        dur_h, conv = convoys_by_b[b_end]
        taken = {rk: min(pool[rk], conv[rk]) for rk in RESOURCE_KEYS}
        for rk in RESOURCE_KEYS:
            pool[rk] = max(0.0, pool[rk] - taken[rk])
        _add_bucket_event(
            acc,
            b_end=b_end,
            dur_h=dur_h,
            slug=active_win.slug,
            income_class="recycle",
            end_ts=active_win.end_ts,
            amounts=taken,
        )


def query_hub_event_inflows_hourly(
    session: Session,
    *,
    hub_planet_id: int,
    since_ts: float,
    until_ts: float,
    windows: Sequence[EventIncomeWindow],
    bucket_seconds: int = 3600,
) -> dict[int, list[dict[str, object]]]:
    """Return per-hour hub event-class inflow components keyed by `int(round(bucket_end))`."""
    eff_since = float(since_ts)
    eff_until = float(until_ts)
    eff_bsec = max(60, int(bucket_seconds))
    if hub_planet_id <= 0 or eff_until <= eff_since:
        return {}
    acc: dict[tuple[int, str, str, int], tuple[str, str, float, float, dict[str, float]]] = {}
    _accumulate_transmitter_events(
        session,
        hub_planet_id=hub_planet_id,
        since_ts=eff_since,
        until_ts=eff_until,
        bucket_seconds=eff_bsec,
        windows=windows,
        acc=acc,
    )
    if any(w.matches_class("recycle") or w.matches_class("raid") for w in windows):
        _accumulate_loot_and_convoy_events(
            session,
            hub_planet_id=hub_planet_id,
            since_ts=eff_since,
            until_ts=eff_until,
            bucket_seconds=eff_bsec,
            windows=windows,
            acc=acc,
        )
    out: dict[int, list[dict[str, object]]] = {}
    for (b_end, _slug, _ic, _end_i), (slug, ic, end_ts, dur_h, amounts) in sorted(acc.items()):
        out.setdefault(b_end, []).append(
            {
                "slug": slug,
                "income_class": ic,
                "end_ts": round(end_ts, 3),
                "per_hour": {rk: round(amounts[rk] / dur_h, 4) for rk in RESOURCE_KEYS},
            }
        )
    return out


__all__ = ["query_hub_event_inflows_hourly"]
