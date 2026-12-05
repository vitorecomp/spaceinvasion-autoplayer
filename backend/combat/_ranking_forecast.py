"""Empire Day/Week/Month progression series, long horizons, and AZ 2..20 ladder (zero DB imports)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import time

from backend.combat._points_helpers import (
    MAX_JSON_SAFE,
    cap_eta_float,
    format_eta,
    safe_big_float,
    safe_optional_finite_float,
    safe_optional_finite_int,
)
from backend.combat._ranking_sim import (
    AZ_LADDER_MAX_DAYS,
    ObsDay,
    PeriodMeta,
    SimCurve,
    az_label_for_pts,
    build_toplist_curve,
    compute_observed_rate_7d,
    day_meta,
    diff_pts,
    diff_rank,
    estimate_rank,
    group_past_weeks_months,
    merge_observed_history,
    month_bounds,
    run_progression_simulation,
    safe_valid_ts,
    shift_month,
    week_bounds,
)
from backend.core.model import GameState
from backend.core.rank_watch import ToplistSample
from backend.core.spy_hygiene import ATTACK_ZONES, NEWBIE_PROTECTION_POINTS

_FORECAST_DAYS: int = 364
_FORECAST_WEEKS: int = 52
_FORECAST_MONTHS: int = 12
_MAX_PAST_DAYS: int = 180
_LONG_HORIZON_DEFS: tuple[tuple[str, str, int], ...] = (
    ("14d", "+2 Weeks", 14),
    ("30d", "+1 Month", 30),
    ("90d", "+3 Months", 90),
    ("180d", "+26 Weeks", 180),
    ("294d", "+42 Weeks", 294),
    ("365d", "+1 Year", 365),
)


@dataclass(frozen=True)
class _SeriesCtx:
    today: date
    base_pts: float
    cur_rank: int | None
    cur_planets: int | None
    sim: SimCurve
    curve: tuple[tuple[int, float], ...]


def _bucket(meta: PeriodMeta, offset: int, kind: str, az_label: str, **vals: object) -> dict[str, object]:
    out: dict[str, object] = {
        "key": meta[0],
        "label": meta[1],
        "short_label": meta[2],
        "start_day": meta[3].isoformat(),
        "end_day": meta[4].isoformat(),
        "offset": offset,
        "kind": kind,
        "actual_points": None,
        "actual_delta": None,
        "actual_rank": None,
        "rank_delta": None,
        "steady_points": None,
        "steady_delta": None,
        "compound_points": None,
        "compound_delta": None,
        "az_label": az_label,
        "steady_az": None,
        "speedup_factor": None,
        "pts_per_day": None,
        "est_rank": None,
        "planets": None,
    }
    out.update(vals)
    return out


def _build_period_series(
    ctx: _SeriesCtx,
    *,
    past_groups: Sequence[tuple[PeriodMeta, int, ObsDay, ObsDay]],
    cur_meta: PeriodMeta,
    cur_first_obs: ObsDay | None,
    future_specs: Sequence[tuple[PeriodMeta, int]],
    prev_anchor: ObsDay | None = None,
) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    prev_obs = prev_anchor
    for meta, offset, first_o, last_o in past_groups:
        ref = prev_obs if prev_obs is not None else (first_o if last_o.day > first_o.day else None)
        act_d = diff_pts(last_o.points, ref.points) if ref is not None else None
        span = max(1, (last_o.day - ref.day).days) if ref is not None else 1
        ppd = round(cap_eta_float(act_d / span, allow_negative=True), 1) if act_d is not None else None
        out.append(
            _bucket(
                meta,
                offset,
                "past",
                az_label_for_pts(last_o.points),
                actual_points=round(last_o.points, 1),
                actual_delta=act_d,
                actual_rank=last_o.rank,
                rank_delta=diff_rank(ref.rank, last_o.rank) if ref is not None else None,
                pts_per_day=ppd,
                est_rank=last_o.rank,
                planets=last_o.planets,
            )
        )
        prev_obs = last_o
    c_ref = prev_obs if prev_obs is not None else cur_first_obs
    c_az = az_label_for_pts(ctx.base_pts)
    out.append(
        _bucket(
            cur_meta,
            0,
            "current",
            c_az,
            actual_points=round(ctx.base_pts, 1),
            actual_delta=diff_pts(ctx.base_pts, c_ref.points) if c_ref is not None else None,
            actual_rank=ctx.cur_rank,
            rank_delta=diff_rank(c_ref.rank, ctx.cur_rank) if c_ref is not None else None,
            steady_points=round(ctx.base_pts, 1),
            steady_delta=0.0,
            compound_points=round(ctx.base_pts, 1),
            compound_delta=0.0,
            steady_az=c_az,
            speedup_factor=round(ctx.sim.spd[0], 2),
            pts_per_day=round(ctx.sim.steady_pts_per_day, 1),
            est_rank=ctx.cur_rank,
            planets=ctx.cur_planets,
        )
    )
    for meta, offset in future_specs:
        d_end = max(1, (meta[4] - ctx.today).days)
        d_prev = max(0, (meta[3] - timedelta(days=1) - ctx.today).days)
        s_pts = ctx.sim.steady[d_end]
        c_pts = ctx.sim.comp[d_end]
        c_del = diff_pts(c_pts, ctx.sim.comp[d_prev])
        out.append(
            _bucket(
                meta,
                offset,
                "future",
                az_label_for_pts(c_pts),
                steady_points=round(s_pts, 1),
                steady_delta=diff_pts(s_pts, ctx.sim.steady[d_prev]),
                compound_points=round(c_pts, 1),
                compound_delta=c_del,
                steady_az=az_label_for_pts(s_pts),
                speedup_factor=round(ctx.sim.spd[d_end], 2),
                pts_per_day=round(cap_eta_float(c_del / max(1, d_end - d_prev), allow_negative=True), 1),
                est_rank=estimate_rank(c_pts, ctx.curve),
            )
        )
    return out


def _build_az_ladder(
    *,
    base_pts: float,
    steady_hr: float,
    eff_now: float,
    sim: SimCurve,
    targets: Sequence[tuple[int | None, str, int, int]],
) -> list[dict[str, object]]:
    max_hours = float(AZ_LADDER_MAX_DAYS * 24)
    rows: list[dict[str, object]] = []
    for zone, label, target_pts, prev_min in targets:
        if target_pts <= base_pts:
            continue
        missing = round(cap_eta_float(max(0.0, target_pts - base_pts)), 1)
        if base_pts <= prev_min:
            pct = 0.0
        else:
            pct = round(max(0.0, min(100.0, ((base_pts - prev_min) / max(1.0, target_pts - prev_min)) * 100.0)), 1)
        steady_h = cap_eta_float(missing / steady_hr) if steady_hr > 0.0 else None
        comp_h = sim.az_comp_hours.get(target_pts)
        steady_date = (
            datetime.fromtimestamp(eff_now + steady_h * 3600.0, tz=timezone.utc).date().isoformat()
            if (steady_h is not None and steady_h <= max_hours)
            else None
        )
        comp_date = (
            datetime.fromtimestamp(eff_now + comp_h * 3600.0, tz=timezone.utc).date().isoformat()
            if (comp_h is not None and comp_h <= max_hours)
            else None
        )
        rows.append(
            {
                "zone": zone,
                "label": label,
                "target_points": target_pts,
                "missing_points": missing,
                "progress_pct": pct,
                "steady_eta": format_eta(steady_h),
                "steady_date": steady_date,
                "compound_eta": format_eta(comp_h),
                "compound_date": comp_date,
            }
        )
    return rows


def _build_summary_and_horizons(
    *,
    today: date,
    eff_now: float,
    first_obs_ts: float,
    base_pts: float,
    steady_hr: float,
    raw_samples: Sequence[tuple[float, float]],
    obs_counts: tuple[int, int, int],
    sim: SimCurve,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    horizons = [
        {
            "key": k,
            "label": lbl,
            "days": d,
            "date_utc": (today + timedelta(days=d)).isoformat(),
            "steady_points": round(sim.steady[d], 1),
            "steady_delta": diff_pts(sim.steady[d], base_pts),
            "steady_az": az_label_for_pts(sim.steady[d]),
            "compound_points": round(sim.comp[d], 1),
            "compound_delta": diff_pts(sim.comp[d], base_pts),
            "compound_az": az_label_for_pts(sim.comp[d]),
            "compound_speedup": round(sim.spd[d], 2),
        }
        for k, lbl, d in _LONG_HORIZON_DEFS
    ]
    summary: dict[str, object] = {
        "first_observed_ts": round(first_obs_ts, 3),
        "now_ts": round(eff_now, 3),
        "observed_days": obs_counts[0],
        "observed_weeks": obs_counts[1],
        "observed_months": obs_counts[2],
        "forecast_days": _FORECAST_DAYS,
        "forecast_weeks": _FORECAST_WEEKS,
        "forecast_months": _FORECAST_MONTHS,
        "baseline_points": round(base_pts, 1),
        "steady_pts_per_hr": round(steady_hr, 2),
        "observed_pts_per_hr_7d": compute_observed_rate_7d(raw_samples, eff_now=eff_now, base_pts=base_pts),
        "speedup_factor": round(sim.spd[0], 2),
        "speed_bonus_modeled": sim.speed_bonus_modeled,
        "w42_steady_points": round(sim.steady[294], 1),
        "w42_compound_points": round(sim.comp[294], 1),
        "w42_steady_az": az_label_for_pts(sim.steady[294]),
        "w42_compound_az": az_label_for_pts(sim.comp[294]),
        "w52_steady_points": round(sim.steady[364], 1),
        "w52_compound_points": round(sim.comp[364], 1),
        "w52_steady_az": az_label_for_pts(sim.steady[364]),
        "w52_compound_az": az_label_for_pts(sim.comp[364]),
    }
    return summary, horizons


def build_ranking_progression(
    state: GameState,
    *,
    baseline_pts: float,
    rate_hr: float,
    speedup_factor: float,
    daily_history: Sequence[Mapping[str, object]] | None = None,
    history: Sequence[Mapping[str, object]] | None = None,
    toplist_rows: Sequence[Mapping[str, object] | ToplistSample] | None = None,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Build Day/Week/Month empire progression rollups, 52-week forecast, long horizons, and AZ 2..20 ladder."""
    eff_now = safe_valid_ts(now_ts) or safe_valid_ts(state.timestamp) or time.time()
    today = datetime.fromtimestamp(eff_now, tz=timezone.utc).date()
    base_pts = cap_eta_float(max(0.0, safe_big_float(baseline_pts)))
    steady_hr = cap_eta_float(max(0.0, safe_optional_finite_float(rate_hr) or 0.0))
    by_day, raw_samples, first_obs_ts = merge_observed_history(daily_history, history, today=today, eff_now=eff_now)
    today_obs = by_day.get(today)
    rk_s = safe_optional_finite_int(state.account_rank)
    cur_rank = min(MAX_JSON_SAFE, rk_s) if (rk_s is not None and rk_s > 0) else (today_obs.rank if today_obs else None)
    cur_planets = len(state.planets) if state.planets else (today_obs.planets if today_obs else 0)

    cur_w_meta = week_bounds(today)
    cur_m_meta = month_bounds(today.year, today.month)
    f_days = [(day_meta(today + timedelta(days=i)), i) for i in range(1, _FORECAST_DAYS + 1)]
    f_weeks = [(week_bounds(cur_w_meta[3] + timedelta(days=i * 7)), i) for i in range(1, _FORECAST_WEEKS + 1)]
    f_months = [(month_bounds(*shift_month(today.year, today.month, i)), i) for i in range(1, _FORECAST_MONTHS + 1)]
    sim_days = max(365, (f_weeks[-1][0][4] - today).days, (f_months[-1][0][4] - today).days)
    az_targets: list[tuple[int | None, str, int, int]] = [
        (b.zone, f"{b.label} Entry", b.min_pts, ATTACK_ZONES[b.zone - 2].min_pts) for b in ATTACK_ZONES if b.zone >= 2
    ]
    if base_pts < NEWBIE_PROTECTION_POINTS:
        az_targets.append((None, "Newbie Shield End", NEWBIE_PROTECTION_POINTS, 0))
    az_targets.sort(key=lambda item: item[2])

    sim = run_progression_simulation(
        state,
        base_pts=base_pts,
        steady_hr=steady_hr,
        speedup_factor=speedup_factor,
        sim_days=sim_days,
        az_targets=[t[2] for t in az_targets],
    )
    curve = build_toplist_curve(toplist_rows, own_rank=cur_rank, base_pts=base_pts)
    past_days = [obs for d, obs in sorted(by_day.items()) if d < today]
    wk_g, cur_wk_first, mo_g, cur_mo_first = group_past_weeks_months(past_days, cur_w_mon=cur_w_meta[3], today=today)
    s_ctx = _SeriesCtx(today, base_pts, cur_rank, cur_planets, sim, curve)
    day_anchor = past_days[-_MAX_PAST_DAYS - 1] if len(past_days) > _MAX_PAST_DAYS else None
    daily = _build_period_series(
        s_ctx,
        past_groups=[(day_meta(o.day), (o.day - today).days, o, o) for o in past_days[-_MAX_PAST_DAYS:]],
        cur_meta=day_meta(today),
        cur_first_obs=None,
        future_specs=f_days,
        prev_anchor=day_anchor,
    )
    weekly = _build_period_series(
        s_ctx, past_groups=wk_g, cur_meta=cur_w_meta, cur_first_obs=cur_wk_first, future_specs=f_weeks
    )
    monthly = _build_period_series(
        s_ctx, past_groups=mo_g, cur_meta=cur_m_meta, cur_first_obs=cur_mo_first, future_specs=f_months
    )
    summary, long_horizons = _build_summary_and_horizons(
        today=today,
        eff_now=eff_now,
        first_obs_ts=first_obs_ts,
        base_pts=base_pts,
        steady_hr=steady_hr,
        raw_samples=raw_samples,
        obs_counts=(len(past_days) + 1, len(wk_g) + 1, len(mo_g) + 1),
        sim=sim,
    )
    return {
        "summary": summary,
        "daily": daily,
        "weekly": weekly,
        "monthly": monthly,
        "long_horizons": long_horizons,
        "az_ladder": _build_az_ladder(
            base_pts=base_pts, steady_hr=steady_hr, eff_now=eff_now, sim=sim, targets=az_targets
        ),
    }
