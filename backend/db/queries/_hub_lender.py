"""24h Hub lender loan telemetry, 6h convoy churn metric, and per-colony cooldowns."""

from __future__ import annotations

from collections.abc import Mapping
import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.catalog import cap_json_int
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.db.models import ActionHistory
from backend.db.repos._helpers import RESOURCE_KEYS, to_float, to_int

_WINDOW_SECONDS: float = 86_400.0
_RETURN_CHURN_WINDOW_S: float = 21_600.0


def _parse_details(raw: object) -> Mapping[str, object]:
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


def query_hub_lender_stats_24h(
    session: Session,
    *,
    now: float,
) -> tuple[dict[str, object], dict[str, float]]:
    """Return `(hub_lender_stats_24h, hub_lender_cooldowns_by_colony)` from `action_history`."""
    since_ts = max(0.0, float(now) - _WINDOW_SECONDS)
    rows = session.execute(
        select(
            ActionHistory.ts,
            ActionHistory.planet_id,
            ActionHistory.planet_coords,
            ActionHistory.target_id,
            ActionHistory.target_name,
            ActionHistory.reason,
            ActionHistory.details_json,
        )
        .where(
            ActionHistory.kind == "TRANSPORT",
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= since_ts,
        )
        .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
    ).all()

    flights = 0
    sent: dict[str, int] = dict.fromkeys(RESOURCE_KEYS, 0)
    loans: list[tuple[float, int, str]] = []
    convoys: list[tuple[float, int, str]] = []
    cooldowns: dict[str, float] = {}

    for raw_ts, raw_pid, raw_coords, raw_tid, raw_tname, raw_reason, raw_details in rows:
        row_ts = to_float(raw_ts, 0.0)
        if row_ts <= 0.0:
            continue
        reason_s = str(raw_reason or "")
        details = _parse_details(raw_details)
        plan_obj = details.get("plan")
        plan_tag = str(plan_obj.get("tag") or "") if isinstance(plan_obj, Mapping) else ""
        plan_reason = str(plan_obj.get("reason") or "") if isinstance(plan_obj, Mapping) else ""

        is_loan = reason_s.startswith("Hub loan:") or plan_tag == "hub_lender" or plan_reason.startswith("Hub loan:")
        is_convoy = (
            reason_s.startswith("Hub convoy:") or plan_tag == "hub_convoy" or plan_reason.startswith("Hub convoy:")
        )
        if is_loan:
            flights += 1
            cost_obj = details.get("cost")
            if not isinstance(cost_obj, Mapping) and isinstance(plan_obj, Mapping):
                cost_obj = plan_obj.get("cost")
            if isinstance(cost_obj, Mapping):
                for rk in RESOURCE_KEYS:
                    sent[rk] += max(0, to_int(cost_obj.get(rk, 0), 0))
            dest_pid = to_int(raw_tid, 0)
            dest_coords = normalize_coords(
                extract_coords_from_text(str(raw_tname or ""))
                or extract_coords_from_text(plan_reason)
                or extract_coords_from_text(reason_s)
            )
            rt_s = to_float(details.get("flight_seconds_round_trip"), 0.0)
            landed_ts = row_ts + (rt_s / 2.0 if rt_s > 0.0 else 0.0)
            loans.append((landed_ts, dest_pid, dest_coords))
            if dest_pid > 0:
                key_p = str(dest_pid)
                cooldowns[key_p] = max(cooldowns.get(key_p, 0.0), landed_ts)
            if dest_coords:
                cooldowns[dest_coords] = max(cooldowns.get(dest_coords, 0.0), landed_ts)
        elif is_convoy:
            orig_pid = to_int(raw_pid, 0)
            orig_coords = normalize_coords(
                str(raw_coords or "") or extract_coords_from_text(plan_reason) or extract_coords_from_text(reason_s)
            )
            convoys.append((row_ts, orig_pid, orig_coords))

    returned_6h = 0
    for landed_ts, d_pid, d_coords in loans:
        if any(
            ((d_pid > 0 and c_pid == d_pid) or (d_coords and c_coords == d_coords))
            and (landed_ts - 1e-6) <= c_ts <= (landed_ts + _RETURN_CHURN_WINDOW_S)
            for c_ts, c_pid, c_coords in convoys
        ):
            returned_6h += 1

    return (
        {
            "flights_24h": flights,
            "sent_24h": {k: cap_json_int(v) for k, v in sent.items()},
            "returned_within_6h": returned_6h,
        },
        cooldowns,
    )


def query_hub_lender_payloads_24h(session: Session, *, now: float) -> dict[str, object]:
    """Return `{'hub_lender': ..., 'hub_lender_cooldowns': ...}` for `raid_stats`."""
    stats, cooldowns = query_hub_lender_stats_24h(session, now=now)
    return {"hub_lender": stats, "hub_lender_cooldowns": cooldowns}


__all__ = ["query_hub_lender_payloads_24h", "query_hub_lender_stats_24h"]
