"""Pure history merging, toplist rank interpolation, and Speed-Bonus-aware daily simulation (zero DB imports)."""

from __future__ import annotations

import calendar
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import math

from backend.combat._points_helpers import (
    MAX_JSON_SAFE,
    cap_eta_float,
    safe_big_float,
    safe_optional_finite_float,
    safe_optional_finite_int,
    safe_speedup_factor,
)
from backend.core.model import GameState
from backend.core.rank_watch import ToplistSample
from backend.core.spy_hygiene import attack_zone_for_points

MAX_VALID_TS: float = 32_503_680_000.0
AZ_LADDER_MAX_DAYS: int = 1825
PeriodMeta = tuple[str, str, str, date, date]


@dataclass(frozen=True)
class ObsDay:
    """Latest observed empire score and rank on one UTC calendar day."""

    day: date
    ts: float
    points: float
    has_server_pts: bool
    rank: int | None
    planets: int | None


@dataclass(frozen=True)
class SimCurve:
    """Daily steady & compound Speed-Bonus-aware forecast arrays plus AZ crossing ETAs."""

    steady: tuple[float, ...]
    comp: tuple[float, ...]
    spd: tuple[float, ...]
    steady_pts_per_day: float
    speed_bonus_modeled: bool
    az_comp_hours: dict[int, float]


def safe_valid_ts(raw: object) -> float | None:
    """Return finite epoch timestamp in `(0, MAX_VALID_TS]`, or `None`."""
    val = safe_optional_finite_float(raw)
    return float(val) if (val is not None and 0.0 < val <= MAX_VALID_TS) else None


def opt_nonneg_float(raw: object) -> float | None:
    """Return finite non-negative float (handling arbitrarily huge ints), or `None`."""
    if raw is None or isinstance(raw, (bool, Mapping, list, tuple, set, frozenset)):
        return None
    if isinstance(raw, int):
        return None if raw < 0 else safe_big_float(raw)
    val = safe_optional_finite_float(raw)
    return cap_eta_float(val) if (val is not None and val >= 0.0) else None


def parse_iso_day(raw: object) -> date | None:
    """Parse canonical `YYYY-MM-DD` date within `[1970, 3000]`, or `None`."""
    if not isinstance(raw, str) or len(raw.strip()) != 10:
        return None
    try:
        parsed = date.fromisoformat(raw.strip())
    except ValueError:
        return None
    return parsed if 1970 <= parsed.year <= 3000 else None


def shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    """Shift `(year, month)` by `delta` calendar months."""
    idx = (year * 12 + (month - 1)) + delta
    return idx // 12, (idx % 12) + 1


def day_meta(day: date) -> PeriodMeta:
    """Return `(key, label, short_label, start, end)` for one UTC calendar day."""
    return day.isoformat(), day.strftime("%b %d, %Y"), day.strftime("%b %d"), day, day


def month_bounds(year: int, month: int) -> PeriodMeta:
    """Return `(key, label, short_label, start, end)` for one UTC calendar month."""
    start = date(year, month, 1)
    end = date(year, month, calendar.monthrange(year, month)[1])
    return f"{year:04d}-{month:02d}", start.strftime("%b %Y"), start.strftime("%b '%y"), start, end


def week_bounds(day: date) -> PeriodMeta:
    """Return `(key, label, short_label, monday, sunday)` for the ISO week containing `day`."""
    iso_y, iso_w, iso_d = day.isocalendar()
    mon = day - timedelta(days=iso_d - 1)
    sun = mon + timedelta(days=6)
    lbl = f"W{iso_w:02d} · {mon.strftime('%b %d')}–{sun.strftime('%b %d')}"
    return f"{iso_y:04d}-W{iso_w:02d}", lbl, f"W{iso_w:02d}", mon, sun


def az_label_for_pts(pts: float) -> str:
    """Return canonical Attack Zone label (`AZ 1`..`AZ 20`) for `pts`."""
    return str(attack_zone_for_points(pts)["label"])


def diff_pts(cur: float, prev: float) -> float:
    """Return finite rounded signed point difference."""
    return round(cap_eta_float(cur - prev, allow_negative=True), 1)


def diff_rank(prev_rk: int | None, cur_rk: int | None) -> int | None:
    """Return signed rank climb (positive = improved rank), or `None`."""
    if prev_rk is None or cur_rk is None:
        return None
    return max(-MAX_JSON_SAFE, min(MAX_JSON_SAFE, prev_rk - cur_rk))


def _tier_factor(
    pts: float,
    tiers: tuple[tuple[float, float], ...],
    spice_per_pt: float,
    spice_first: float,
    fallback: float,
) -> float:
    if not tiers or spice_first <= 0.0 or spice_per_pt <= 0.0:
        return fallback
    share_pct = (pts / spice_first) * spice_per_pt * 100.0
    if not math.isfinite(share_pct):
        return 1.0
    for max_pct, factor in tiers:
        if share_pct < max_pct:
            return max(1.0, factor)
    return 1.0


def merge_observed_history(
    daily_history: Sequence[Mapping[str, object]] | None,
    history: Sequence[Mapping[str, object]] | None,
    *,
    today: date,
    eff_now: float,
) -> tuple[dict[date, ObsDay], list[tuple[float, float]], float]:
    """Merge `daily_history` + `history` by UTC day, preferring latest `ts` and `server_points`."""
    by_day: dict[date, ObsDay] = {}
    raw_samples: list[tuple[float, float]] = []
    for row in (*(daily_history or ()), *(history or ())):
        if not isinstance(row, Mapping):
            continue
        ts = safe_valid_ts(row.get("ts"))
        if ts is None:
            continue
        srv = opt_nonneg_float(row.get("server_points"))
        est = opt_nonneg_float(row.get("estimated_points"))
        pts = srv if srv is not None else est
        if pts is None:
            continue
        if ts <= eff_now + 60.0:
            raw_samples.append((ts, pts))
        day_d = parse_iso_day(row.get("day_utc")) or datetime.fromtimestamp(ts, tz=timezone.utc).date()
        if day_d > today:
            continue
        rk_raw = safe_optional_finite_int(row.get("server_rank"))
        pl_raw = safe_optional_finite_int(row.get("planets"))
        rk = min(MAX_JSON_SAFE, rk_raw) if (rk_raw is not None and rk_raw > 0) else None
        pl = min(MAX_JSON_SAFE, pl_raw) if (pl_raw is not None and pl_raw >= 0) else None
        cand = ObsDay(day=day_d, ts=ts, points=pts, has_server_pts=(srv is not None), rank=rk, planets=pl)
        prev = by_day.get(day_d)
        if (
            prev is None
            or cand.ts > prev.ts
            or (cand.ts == prev.ts and cand.has_server_pts and not prev.has_server_pts)
        ):
            by_day[day_d] = cand
    return by_day, raw_samples, min((t for t, _ in raw_samples), default=eff_now)


def compute_observed_rate_7d(
    raw_samples: Sequence[tuple[float, float]],
    *,
    eff_now: float,
    base_pts: float,
) -> float | None:
    """Compute observed hourly point gain over the trailing 7-day window."""
    cutoff = eff_now - 7.5 * 86_400.0
    pts_by_ts: dict[float, float] = {t: p for t, p in raw_samples if cutoff <= t <= eff_now + 60.0}
    pts_by_ts[eff_now] = base_pts
    ordered = sorted(pts_by_ts.items())
    if len(ordered) < 2:
        return None
    dt_hr = (ordered[-1][0] - ordered[0][0]) / 3600.0
    if not math.isfinite(dt_hr) or dt_hr < 0.05:
        return None
    rate = (ordered[-1][1] - ordered[0][1]) / dt_hr
    return round(cap_eta_float(rate, allow_negative=True), 2) if math.isfinite(rate) else None


def build_toplist_curve(
    toplist_rows: Sequence[Mapping[str, object] | ToplistSample] | None,
    *,
    own_rank: int | None,
    base_pts: float,
) -> tuple[tuple[int, float], ...]:
    """Extract sorted `(rank, points)` pairs from the newest UTC day of `toplist_rows`."""
    latest_day = ""
    parsed: list[tuple[str, float, int, float]] = []
    for raw in toplist_rows or ():
        if isinstance(raw, ToplistSample):
            if raw.rank > 0 and raw.points >= 0 and raw.day_utc and math.isfinite(raw.ts):
                parsed.append((raw.day_utc, raw.ts, min(MAX_JSON_SAFE, raw.rank), safe_big_float(raw.points)))
                latest_day = max(latest_day, raw.day_utc)
        elif isinstance(raw, Mapping):
            rk = safe_optional_finite_int(raw.get("rank"))
            pts = opt_nonneg_float(raw.get("points"))
            ts = safe_valid_ts(raw.get("ts"))
            if rk is not None and rk > 0 and pts is not None and ts is not None:
                day_d = parse_iso_day(raw.get("day_utc"))
                day_s = day_d.isoformat() if day_d else datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()
                parsed.append((day_s, ts, min(MAX_JSON_SAFE, rk), pts))
                latest_day = max(latest_day, day_s)
    if not parsed:
        return ()
    by_rank: dict[int, tuple[float, float]] = {}
    for day_s, ts, rk, pts in parsed:
        if day_s == latest_day and (rk not in by_rank or ts >= by_rank[rk][0]):
            by_rank[rk] = (ts, pts)
    curve = sorted(((rk, pts) for rk, (_, pts) in by_rank.items()), key=lambda item: item[0])
    if own_rank is not None and own_rank > 0 and own_rank not in by_rank:
        hi_ok = all(p >= base_pts for r, p in curve if r < own_rank)
        lo_ok = all(p <= base_pts for r, p in curve if r > own_rank)
        if hi_ok and lo_ok:
            curve.append((own_rank, base_pts))
            curve.sort(key=lambda item: item[0])
    return tuple(curve)


def estimate_rank(target_pts: float, curve: Sequence[tuple[int, float]]) -> int | None:
    """Estimate future rank from `curve` (exact above-count on contiguous ranks, interpolated across gaps)."""
    if not curve:
        return None
    above = next(((rk, pts) for rk, pts in reversed(curve) if pts > target_pts), None)
    min_rk = above[0] if above is not None else 0
    below = next(((rk, pts) for rk, pts in curve if rk > min_rk and pts <= target_pts), None)
    if above is None:
        return max(1, min(MAX_JSON_SAFE, curve[0][0]))
    if below is None or below[0] <= above[0] + 1:
        return max(1, min(MAX_JSON_SAFE, above[0] + 1))
    frac = max(0.0, min(1.0, (above[1] - target_pts) / max(1.0, above[1] - below[1])))
    est = round(above[0] + frac * (below[0] - above[0]))
    return max(above[0] + 1, min(MAX_JSON_SAFE, min(below[0], est)))


def run_progression_simulation(
    state: GameState,
    *,
    base_pts: float,
    steady_hr: float,
    speedup_factor: float,
    sim_days: int,
    az_targets: Sequence[int],
) -> SimCurve:
    """Simulate steady and Speed-Bonus-tier-aware compound points daily up to `max(sim_days, 1825)`."""
    eff_spd = cap_eta_float(max(1.0, safe_speedup_factor(speedup_factor)), default=1.0)
    sb = state.speed_bonus
    tiers: tuple[tuple[float, float], ...] = ()
    sp_first = 0.0
    spp = 0.0
    if sb is not None:
        sf = opt_nonneg_float(sb.spice_first)
        so = opt_nonneg_float(sb.spice_own)
        valid_tiers = sorted(
            (float(t.max_spice_share_pct), cap_eta_float(float(t.factor), default=1.0))
            for t in sb.tiers
            if math.isfinite(t.max_spice_share_pct)
            and t.max_spice_share_pct > 0.0
            and math.isfinite(t.factor)
            and t.factor > 0.0
        )
        if sf and so and valid_tiers:
            sp_first = sf
            spp = cap_eta_float(so / max(1.0, base_pts))
            tiers = tuple(valid_tiers)
    modeled = bool(tiers)
    base_hr = cap_eta_float(steady_hr / eff_spd)
    steady_day = cap_eta_float(steady_hr * 24.0)
    cur_spd = _tier_factor(base_pts, tiers, spp, sp_first, eff_spd) if modeled else eff_spd
    steady_arr: list[float] = [base_pts]
    comp_arr: list[float] = [base_pts]
    spd_arr: list[float] = [cur_spd]
    pending = sorted(t for t in az_targets if t > base_pts)
    az_hours: dict[int, float] = {}
    max_steps = max(sim_days, AZ_LADDER_MAX_DAYS if (pending and steady_hr > 0.0) else sim_days)
    pts_s = base_pts
    pts_c = base_pts
    denom = max(1000.0, base_pts)
    p_idx = 0
    for day_i in range(1, max_steps + 1):
        tier_f = _tier_factor(pts_c, tiers, spp, sp_first, eff_spd) if modeled else eff_spd
        ratio = max(pts_c, base_pts) / denom
        scale = 50.0 if (not math.isfinite(ratio) or ratio >= 80_000.0) else min(50.0, max(1.0, ratio) ** 0.35)
        eff_hr = cap_eta_float(base_hr * scale * tier_f)
        prev_c = pts_c
        pts_c = cap_eta_float(pts_c + eff_hr * 24.0)
        pts_s = cap_eta_float(pts_s + steady_day)
        while p_idx < len(pending) and pts_c >= pending[p_idx]:
            gain = pts_c - prev_c
            frac = (pending[p_idx] - prev_c) / gain if gain > 0.0 else 0.0
            az_hours[pending[p_idx]] = ((day_i - 1) + max(0.0, min(1.0, frac))) * 24.0
            p_idx += 1
        if day_i <= sim_days:
            steady_arr.append(pts_s)
            comp_arr.append(pts_c)
            spd_arr.append(_tier_factor(pts_c, tiers, spp, sp_first, eff_spd) if modeled else eff_spd)
        elif p_idx >= len(pending):
            break
    return SimCurve(tuple(steady_arr), tuple(comp_arr), tuple(spd_arr), steady_day, modeled, az_hours)


def group_past_weeks_months(
    past_days: Sequence[ObsDay],
    *,
    cur_w_mon: date,
    today: date,
) -> tuple[
    list[tuple[PeriodMeta, int, ObsDay, ObsDay]],
    ObsDay | None,
    list[tuple[PeriodMeta, int, ObsDay, ObsDay]],
    ObsDay | None,
]:
    """Group past observed daily records into ISO weeks and UTC calendar months."""
    wk_map: dict[date, list[ObsDay]] = {}
    mo_map: dict[tuple[int, int], list[ObsDay]] = {}
    cur_wk: list[ObsDay] = []
    cur_mo: list[ObsDay] = []
    for obs in past_days:
        w_mon = week_bounds(obs.day)[3]
        (cur_wk if w_mon == cur_w_mon else wk_map.setdefault(w_mon, [])).append(obs)
        ym = (obs.day.year, obs.day.month)
        (cur_mo if ym == (today.year, today.month) else mo_map.setdefault(ym, [])).append(obs)
    wk_groups = [(week_bounds(m), (m - cur_w_mon).days // 7, g[0], g[-1]) for m, g in sorted(wk_map.items())]
    mo_groups = [
        (month_bounds(y, m), (y * 12 + m) - (today.year * 12 + today.month), g[0], g[-1])
        for (y, m), g in sorted(mo_map.items())
    ]
    return wk_groups, (cur_wk[0] if cur_wk else None), mo_groups, (cur_mo[0] if cur_mo else None)
