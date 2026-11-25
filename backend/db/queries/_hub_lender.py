"""24h Hub lender loan telemetry, per-resource 6h churn/locks, and inflow/station payloads."""

from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.catalog import cap_json_int
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.db.models import ActionHistory
from backend.db.queries._hub_lender_inflows import (
    parse_json_mapping,
    query_hub_inflows_48h,
    query_station_received_6h,
    query_station_s11_peak_48h,
)
from backend.db.repos._helpers import RESOURCE_KEYS, to_float, to_int

_WINDOW_SECONDS: float = 86_400.0
_RETURN_CHURN_WINDOW_S: float = 21_600.0


def _extract_cost_map(details: Mapping[str, object], plan_obj: object) -> dict[str, int]:
    cost_obj = details.get("cost")
    if not isinstance(cost_obj, Mapping) and isinstance(plan_obj, Mapping):
        cost_obj = plan_obj.get("cost")
    out = dict.fromkeys(RESOURCE_KEYS, 0)
    if isinstance(cost_obj, Mapping):
        for rk in RESOURCE_KEYS:
            out[rk] = max(0, to_int(cost_obj.get(rk, 0), 0))
    return out


def _has_same_resource_overlap(loan_cost: Mapping[str, int], convoy_cost: Mapping[str, int]) -> bool:
    return any(loan_cost.get(rk, 0) > 0 and convoy_cost.get(rk, 0) > 0 for rk in RESOURCE_KEYS)


def _accumulate_resource_locks(
    locks: dict[str, dict[str, int]],
    keys: tuple[str, ...],
    loan_cost: Mapping[str, int],
) -> None:
    for key in keys:
        if not key:
            continue
        bucket = locks.setdefault(key, dict.fromkeys(RESOURCE_KEYS, 0))
        for rk in RESOURCE_KEYS:
            bucket[rk] += max(0, int(loan_cost.get(rk, 0)))


def _count_returned_within_6h(
    loans: list[tuple[float, int, str, dict[str, int]]],
    convoys: list[tuple[float, int, str, dict[str, int]]],
) -> int:
    returned_6h = 0
    for landed_ts, d_pid, d_coords, l_cost in loans:
        if any(
            ((d_pid > 0 and c_pid == d_pid) or (d_coords and c_coords == d_coords))
            and (landed_ts - 1e-6) <= c_ts <= (landed_ts + _RETURN_CHURN_WINDOW_S)
            and _has_same_resource_overlap(l_cost, c_cost)
            for c_ts, c_pid, c_coords, c_cost in convoys
        ):
            returned_6h += 1
    return returned_6h


def query_hub_lender_stats_24h(
    session: Session,
    *,
    now: float,
) -> tuple[dict[str, object], dict[str, float], dict[str, dict[str, int]]]:
    """Return `(hub_lender_stats_24h, hub_lender_cooldowns, hub_lender_resource_locks)` from `action_history`."""
    ref_now = max(0.0, float(now))
    since_ts = max(0.0, ref_now - _WINDOW_SECONDS)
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
    loans: list[tuple[float, int, str, dict[str, int]]] = []
    convoys: list[tuple[float, int, str, dict[str, int]]] = []
    cooldowns: dict[str, float] = {}
    resource_locks: dict[str, dict[str, int]] = {}

    for raw_ts, raw_pid, raw_coords, raw_tid, raw_tname, raw_reason, raw_details in rows:
        row_ts = to_float(raw_ts, 0.0)
        if row_ts <= 0.0:
            continue
        reason_s = str(raw_reason or "")
        details = parse_json_mapping(raw_details)
        plan_obj = details.get("plan")
        plan_tag = str(plan_obj.get("tag") or "") if isinstance(plan_obj, Mapping) else ""
        plan_reason = str(plan_obj.get("reason") or "") if isinstance(plan_obj, Mapping) else ""

        is_loan = reason_s.startswith("Hub loan:") or plan_tag == "hub_lender" or plan_reason.startswith("Hub loan:")
        is_convoy = (
            reason_s.startswith("Hub convoy:") or plan_tag == "hub_convoy" or plan_reason.startswith("Hub convoy:")
        )
        if is_loan:
            flights += 1
            cost_map = _extract_cost_map(details, plan_obj)
            for rk in RESOURCE_KEYS:
                sent[rk] += cost_map[rk]
            dest_pid = to_int(raw_tid, 0)
            dest_coords = normalize_coords(
                extract_coords_from_text(str(raw_tname or ""))
                or extract_coords_from_text(plan_reason)
                or extract_coords_from_text(reason_s)
            )
            rt_s = to_float(details.get("flight_seconds_round_trip"), 0.0)
            landed_ts = row_ts + (rt_s / 2.0 if rt_s > 0.0 else 0.0)
            loans.append((landed_ts, dest_pid, dest_coords, cost_map))
            if dest_pid > 0:
                key_p = str(dest_pid)
                cooldowns[key_p] = max(cooldowns.get(key_p, 0.0), landed_ts)
            if dest_coords:
                cooldowns[dest_coords] = max(cooldowns.get(dest_coords, 0.0), landed_ts)
            if row_ts <= ref_now + 60.0 and (ref_now - landed_ts) < _RETURN_CHURN_WINDOW_S:
                _accumulate_resource_locks(
                    resource_locks, (str(dest_pid) if dest_pid > 0 else "", dest_coords), cost_map
                )
        elif is_convoy:
            cost_map = _extract_cost_map(details, plan_obj)
            orig_pid = to_int(raw_pid, 0)
            orig_coords = normalize_coords(
                str(raw_coords or "") or extract_coords_from_text(plan_reason) or extract_coords_from_text(reason_s)
            )
            convoys.append((row_ts, orig_pid, orig_coords, cost_map))

    capped_locks = {k: {rk: cap_json_int(v.get(rk, 0)) for rk in RESOURCE_KEYS} for k, v in resource_locks.items()}
    return (
        {
            "flights_24h": flights,
            "sent_24h": {k: cap_json_int(v) for k, v in sent.items()},
            "returned_within_6h": _count_returned_within_6h(loans, convoys),
        },
        cooldowns,
        capped_locks,
    )


def query_hub_lender_payloads_24h(session: Session, *, now: float) -> dict[str, object]:
    """Return `hub_lender`, cooldowns, 6h resource locks, 48h inflows, and STATION telemetry for `raid_stats`."""
    stats, cooldowns, resource_locks = query_hub_lender_stats_24h(session, now=now)
    return {
        "hub_lender": stats,
        "hub_lender_cooldowns": cooldowns,
        "hub_lender_resource_locks": resource_locks,
        "hub_lender_inflow": query_hub_inflows_48h(session, now=now),
        "station_s11_received_6h": query_station_received_6h(session, now=now),
        "station_s11_peak_48h": query_station_s11_peak_48h(session, now=now),
    }


__all__ = ["query_hub_lender_payloads_24h", "query_hub_lender_stats_24h"]
