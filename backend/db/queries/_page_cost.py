"""Rolling 7-day PostgreSQL query feeding `compute_page_cost_economics`."""

from __future__ import annotations

from collections.abc import Mapping
import json

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.page_cost import (
    PAGE_COST_TRACKED_KINDS,
    PAGE_COST_WINDOW_SECONDS,
    GateEventRow,
    LootBucketRow,
    PageSample,
    _pages_by_purpose_in_window,
    compute_page_cost_economics,
    default_page_cost_economics,
)
from backend.db.models import (
    ActionHistory,
    GalaxyScanHistory,
    HourlyProductionHistory,
    LootRecycleHourly,
    PlanEvalSample,
    RuntimeEvent,
)
from backend.db.queries._query_watermark_cache import WatermarkedValueCache, query_table_watermark, session_bind_key
from backend.db.repos._helpers import to_float, to_int

_LEAD_SECONDS: float = 7_200.0
_PAGE_SAMPLE_CACHE = WatermarkedValueCache()


def _parse_by_purpose_obj(raw_by_p: object) -> dict[str, float] | None:
    obj: object = raw_by_p
    if isinstance(raw_by_p, str) and raw_by_p.strip():
        try:
            obj = json.loads(raw_by_p)
        except (ValueError, TypeError):
            return None
    if not isinstance(obj, Mapping) or not obj:
        return None
    clean: dict[str, float] = {}
    for k, v in obj.items():
        fv = to_float(v, 0.0)
        if fv > 0.0:
            clean[str(k)] = fv
    return clean or None


def _load_page_samples_in_window(session: Session, *, lead_start: float, eff_now: float) -> list[PageSample]:
    bkey = session_bind_key(session)
    wm = query_table_watermark(session, PlanEvalSample.id, PlanEvalSample.ts)
    cached = _PAGE_SAMPLE_CACHE.get(bkey, wm, required_floor_ts=lead_start)
    if not isinstance(cached, tuple):
        load_floor = max(0.0, float(lead_start) - 3600.0)
        raw_samples = session.execute(
            select(
                PlanEvalSample.ts,
                PlanEvalSample.empire_json["runtime"]["boot_id"].as_string(),
                PlanEvalSample.empire_json["pages"]["by_purpose"],
            )
            .where(PlanEvalSample.ts >= load_floor)
            .order_by(PlanEvalSample.ts.asc(), PlanEvalSample.id.asc())
        ).all()
        parsed_all: list[PageSample] = []
        for ts_v, boot_raw, by_p_raw in raw_samples:
            clean = _parse_by_purpose_obj(by_p_raw)
            if clean is not None:
                parsed_all.append((to_float(ts_v, 0.0), str(boot_raw or ""), clean))
        cached = tuple(parsed_all)
        _PAGE_SAMPLE_CACHE.put(bkey, wm, cached, floor_ts=load_floor)
    hi = eff_now + 60.0
    return [ps for ps in cached if lead_start <= ps[0] <= hi]


def query_inactive_refresh_pages_24h(
    session: Session,
    *,
    now: float,
    purpose: str = "inactive_galaxy_refresh",
    live_boot_id: str = "",
    live_by_purpose: Mapping[str, float] | None = None,
) -> int:
    """Return rolling 24h page loads logged under `purpose` across restarts + live in-memory counters."""
    eff_now = float(now)
    win_start = max(0.0, eff_now - 86_400.0)
    lead_start = max(0.0, win_start - _LEAD_SECONDS)
    samples = _load_page_samples_in_window(session, lead_start=lead_start, eff_now=eff_now)
    if live_by_purpose:
        live_clean: dict[str, float] = {
            str(k): fv for k, v in live_by_purpose.items() if (fv := to_float(v, 0.0)) > 0.0
        }
        if live_clean:
            samples.append((eff_now, str(live_boot_id or ""), live_clean))
    if samples and samples[0][0] >= win_start:
        # Preserve single/first in-window sample counts instead of skipping samples[0] as a pre-window baseline.
        samples.insert(0, (win_start, "__window_start_baseline__", {}))
    pages = _pages_by_purpose_in_window(samples, win_start, eff_now + 60.0)
    return max(0, int(round(pages.get(purpose, 0.0))))


def _extract_gate_galaxy_views(raw_details: object) -> int:
    det_obj: object = raw_details
    if isinstance(raw_details, str) and raw_details.strip():
        try:
            det_obj = json.loads(raw_details)
        except (ValueError, TypeError):
            return 0
    if isinstance(det_obj, Mapping):
        return max(
            0,
            to_int(det_obj.get("galaxy_views_since_previous_gate", det_obj.get("galaxy_views_since_gate")), 0),
        )
    return 0


def query_page_cost_economics_7d(session: Session, *, now: float) -> dict[str, object]:
    """Query 7-day gate downtime, page ledger, income, and mission counts for `page_cost_economics`."""
    eff_now = float(now)
    win_start = max(0.0, eff_now - PAGE_COST_WINDOW_SECONDS)
    lead_start = max(0.0, win_start - _LEAD_SECONDS)

    page_samples = _load_page_samples_in_window(session, lead_start=lead_start, eff_now=eff_now)

    valid_ts = [s[0] for s in page_samples if win_start <= s[0] < eff_now]
    if not valid_ts:
        return default_page_cost_economics()
    eff_start = valid_ts[0]

    gscan_rows = session.execute(
        select(GalaxyScanHistory.ts)
        .where(GalaxyScanHistory.ts >= eff_start, GalaxyScanHistory.ts <= eff_now + 60.0)
        .order_by(GalaxyScanHistory.ts.asc(), GalaxyScanHistory.id.asc())
    ).all()
    gscan_ts = [to_float(r[0], 0.0) for r in gscan_rows]

    gate_rows = session.execute(
        select(RuntimeEvent.ts, RuntimeEvent.kind, RuntimeEvent.details_json)
        .where(
            RuntimeEvent.kind.in_(("gate_detected", "gate_cleared")),
            RuntimeEvent.ts >= max(0.0, eff_start - _LEAD_SECONDS),
            RuntimeEvent.ts <= eff_now + 60.0,
        )
        .order_by(RuntimeEvent.ts.asc(), RuntimeEvent.id.asc())
    ).all()
    gate_events: list[GateEventRow] = []
    gate_galaxy_views: dict[float, int] = {}
    for raw_ts, raw_kind, raw_details in gate_rows:
        ts_val = to_float(raw_ts, 0.0)
        kind_str = str(raw_kind or "")
        gate_events.append((ts_val, kind_str))
        if kind_str == "gate_detected" and raw_details:
            gv_val = _extract_gate_galaxy_views(raw_details)
            if gv_val > 0:
                gate_galaxy_views[ts_val] = gv_val

    series_rows = session.execute(
        select(HourlyProductionHistory.recorded_at)
        .where(
            HourlyProductionHistory.recorded_at >= max(0.0, eff_start - _LEAD_SECONDS),
            HourlyProductionHistory.recorded_at <= eff_now + 60.0,
        )
        .order_by(HourlyProductionHistory.minute_bucket.asc())
    ).all()
    series_ts = [to_float(r[0], 0.0) for r in series_rows]

    loot_rows = session.execute(
        select(LootRecycleHourly.hour_bucket, LootRecycleHourly.stolen_total, LootRecycleHourly.recycled_total)
        .where(
            LootRecycleHourly.hour_bucket >= int(max(0.0, eff_start - 3600.0)),
            LootRecycleHourly.hour_bucket <= int(eff_now + 3600.0),
        )
        .order_by(LootRecycleHourly.hour_bucket.asc())
    ).all()
    loot: list[LootBucketRow] = [(to_float(r[0], 0.0), to_float(r[1], 0.0), to_float(r[2], 0.0)) for r in loot_rows]

    act_rows = session.execute(
        select(ActionHistory.kind, func.count(ActionHistory.id))
        .where(
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.kind.in_(PAGE_COST_TRACKED_KINDS),
            ActionHistory.ts >= eff_start,
            ActionHistory.ts <= eff_now + 60.0,
        )
        .group_by(ActionHistory.kind)
    ).all()
    action_counts = {str(r[0] or "").upper(): max(0, to_int(r[1], 0)) for r in act_rows}

    return compute_page_cost_economics(
        page_samples,
        gscan_ts,
        gate_events,
        series_ts,
        loot,
        action_counts,
        now_ts=eff_now,
        gate_galaxy_views=gate_galaxy_views,
    )


__all__ = ["query_page_cost_economics_7d"]
