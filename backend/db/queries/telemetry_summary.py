"""Detailed raid statistics and full telemetry history summary queries over SQLAlchemy ORM."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import time

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.catalog import cap_json_int
from backend.db.models import ActionHistory, BashBlock, GalaxyScan, RaidHistory, SpyReportRecord
from backend.db.queries._bash_queries import resolve_recent_raid_arrivals_by_id
from backend.db.queries._blocked_targets import query_blocked_targets_map
from backend.db.queries._colony_escape_reserve import query_colony_escape_reserve_payloads
from backend.db.queries._hub_lender import query_hub_lender_payloads_24h
from backend.db.queries._open_price import query_open_price_economics
from backend.db.queries._page_cost import query_page_cost_economics_7d
from backend.db.queries._raid_shortfalls import query_raid_shortfalls_24h
from backend.db.queries._raid_stats_calc import (
    BattleSample,
    LaunchSample,
    aggregate_raid_slice_dict,
    attach_battle_report_origins,
    load_norm_battle_samples,
)
from backend.db.queries._shipyard_ledger import query_shipyard_orders_72h
from backend.db.queries._slot_saturation import query_slot_saturation_48h
from backend.db.queries._slot_yardstick import query_slot_yardstick_history_24h
from backend.db.queries._spy_hygiene import query_spy_hygiene_state
from backend.db.queries._telemetry_summary_parts import (
    summarize_actions,
    summarize_planet_snapshots,
    summarize_rank_snapshots,
    summarize_spy_targets,
)
from backend.db.queries.intel import query_discovery_refusal_state, query_spy_budget_24h
from backend.db.repos._helpers import (
    RESOURCE_KEYS,
    normalize_coords,
    normalize_loot_dict,
    sanitize_text,
    spice_equivalent_from_counts,
    to_float,
    to_int,
)


@dataclass(frozen=True)
class _NormRaidRow:
    row_id: int
    target_coords: str
    attacked_ts: float
    is_exempt: bool
    outcome: str
    loot: dict[str, int]
    loot_spice_eq: float
    won: bool

    def to_launch_sample(self) -> LaunchSample:
        return LaunchSample(
            target_coords=self.target_coords,
            attacked_ts=self.attacked_ts,
            outcome=self.outcome,
        )

    def to_dict(self, *, arrival_ts: float | None = None) -> dict[str, object]:
        row: dict[str, object] = {
            "id": self.row_id,
            "target_coords": self.target_coords,
            "attacked_ts": self.attacked_ts,
            "is_exempt": self.is_exempt,
            "outcome": self.outcome,
            "loot": dict(self.loot),
            "loot_spice_eq": self.loot_spice_eq,
            "won": self.won,
        }
        if arrival_ts is not None and arrival_ts > self.attacked_ts:
            row["arrival_ts"] = arrival_ts
        return row


def _load_norm_raid_rows(
    session: Session,
    *,
    window_seconds: float | None = None,
    now: float | None = None,
) -> list[_NormRaidRow]:
    stmt = select(
        RaidHistory.id,
        RaidHistory.target_coords,
        RaidHistory.attacked_ts,
        RaidHistory.is_exempt,
        RaidHistory.outcome,
        RaidHistory.loot_json,
    )
    win_f = to_float(window_seconds, -1.0) if window_seconds is not None else -1.0
    if win_f >= 0.0:
        ref = to_float(now, -1.0) if now is not None else -1.0
        if ref < 0.0:
            ref = time.time()
        stmt = stmt.where(RaidHistory.attacked_ts >= ref - win_f)
    rows = session.execute(stmt.order_by(RaidHistory.attacked_ts.asc(), RaidHistory.id.asc())).all()
    out: list[_NormRaidRow] = []
    for r in rows:
        loot = normalize_loot_dict(str(r[5] or "{}"))
        sp = round(spice_equivalent_from_counts(loot["pig_iron"], loot["metal"], loot["kryptonite"], loot["spice"]), 3)
        outcome = sanitize_text(r[4] or "")
        out.append(
            _NormRaidRow(
                row_id=cap_json_int(to_int(r[0], 0)),
                target_coords=normalize_coords(str(r[1] or "")),
                attacked_ts=to_float(r[2], 0.0),
                is_exempt=bool(r[3]),
                outcome=outcome,
                loot=loot,
                loot_spice_eq=sp,
                won=False,
            )
        )
    return out


def _last_attack_dict(
    norm_raids: Sequence[_NormRaidRow],
    norm_battles: Sequence[BattleSample],
) -> dict[str, object] | None:
    if norm_raids:
        lr = norm_raids[-1]
        return {
            "target_coords": lr.target_coords,
            "attacked_ts": lr.attacked_ts,
            "outcome": lr.outcome,
            "loot": dict(lr.loot),
            "loot_spice_eq": lr.loot_spice_eq,
        }
    if norm_battles:
        lb = norm_battles[-1]
        return {
            "target_coords": lb.target_coords,
            "attacked_ts": lb.ts,
            "outcome": lb.outcome,
            "loot": dict(lb.loot),
            "loot_spice_eq": lb.loot_spice_eq,
        }
    return None


def query_full_history_summary(session: Session) -> dict[str, object]:
    """Compute the full longitudinal telemetry summary embedded inside `get_raid_stats()`."""
    norm_raids = _load_norm_raid_rows(session)
    norm_battles = load_norm_battle_samples(session)
    launches = [r.to_launch_sample() for r in norm_raids]
    max_ts = max(
        [*(r.attacked_ts for r in norm_raids), *(b.ts for b in norm_battles)],
        default=0.0,
    )
    raid_agg = aggregate_raid_slice_dict(launches, norm_battles, ref_ts=max_ts)
    all_coords = {r.target_coords for r in norm_raids if r.target_coords} | {
        b.target_coords for b in norm_battles if b.target_coords
    }
    raid_summary: dict[str, object] = {
        "count": len(norm_raids),
        **raid_agg,
        "targets_count": len(all_coords),
        "last_attack": _last_attack_dict(norm_raids, norm_battles),
    }
    spy_count, spy_summary = summarize_spy_targets(session)
    gal_scans_cnt = int(session.execute(select(func.count()).select_from(GalaxyScan)).scalar_one() or 0)
    spy_rep_cnt = int(session.execute(select(func.count()).select_from(SpyReportRecord)).scalar_one() or 0)
    p_count, planet_summary = summarize_planet_snapshots(session)
    rk_count, srv_pts_delta, est_delta, latest_pph, pph_delta, rank_summary = summarize_rank_snapshots(session)
    act_total, act_exec, act_sr, action_summary = summarize_actions(session)
    pts_delta = float(srv_pts_delta) if srv_pts_delta != 0 else est_delta
    return {
        "raid_history": raid_summary,
        "spy_targets": spy_summary,
        "planet_snapshots": planet_summary,
        "rank_snapshots": rank_summary,
        "action_history": action_summary,
        "rank_snapshots_count": rk_count,
        "planet_snapshots_count": p_count,
        "action_history_count": act_total,
        "spy_targets_count": spy_count,
        "spy_reports_count": spy_rep_cnt,
        "galaxy_scans_count": gal_scans_cnt,
        "points_delta": round(pts_delta, 3),
        "points_trend": round(pts_delta, 3),
        "pts_per_hr": latest_pph,
        "economy_trend": pph_delta,
        "action_count": act_total,
        "action_successes": act_exec,
        "action_success_rate": act_sr,
    }


def _query_hub_convoy_stats_24h(session: Session, *, now: float) -> dict[str, object]:
    """Summarize executed 24h hub convoy `TRANSPORT` flights and resources from `action_history`."""
    since_ts = max(0.0, float(now) - 86400.0)
    rows = session.execute(
        select(ActionHistory.reason, ActionHistory.details_json).where(
            ActionHistory.kind == "TRANSPORT",
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= since_ts,
        )
    ).all()
    flights = 0
    sent: dict[str, int] = dict.fromkeys(RESOURCE_KEYS, 0)
    for raw_reason, raw_details in rows:
        reason_s = str(raw_reason or "")
        details_obj: Mapping[str, object] = {}
        if isinstance(raw_details, Mapping):
            details_obj = raw_details
        elif isinstance(raw_details, str) and raw_details.strip():
            try:
                parsed = json.loads(raw_details)
                if isinstance(parsed, Mapping):
                    details_obj = parsed
            except (ValueError, TypeError):
                details_obj = {}
        plan_obj = details_obj.get("plan")
        plan_tag = str(plan_obj.get("tag") or "") if isinstance(plan_obj, Mapping) else ""
        plan_reason = str(plan_obj.get("reason") or "") if isinstance(plan_obj, Mapping) else ""
        if not (
            reason_s.startswith("Hub convoy:") or plan_tag == "hub_convoy" or plan_reason.startswith("Hub convoy:")
        ):
            continue
        flights += 1
        cost_obj = details_obj.get("cost")
        if not isinstance(cost_obj, Mapping) and isinstance(plan_obj, Mapping):
            cost_obj = plan_obj.get("cost")
        if isinstance(cost_obj, Mapping):
            for rk in RESOURCE_KEYS:
                sent[rk] += max(0, to_int(cost_obj.get(rk, 0), 0))
    return {"flights_24h": flights, "sent_24h": {k: cap_json_int(v) for k, v in sent.items()}}


def _query_starbase_station_cooldowns(session: Session, *, now: float) -> dict[int, float]:
    """Return latest executed Starbase gather `STATION` timestamp per origin planet within trailing 2 hours."""
    since_ts = max(0.0, float(now) - 7200.0)
    rows = session.execute(
        select(ActionHistory.planet_id, ActionHistory.ts, ActionHistory.reason)
        .where(
            ActionHistory.kind == "STATION",
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
            ActionHistory.ts >= since_ts,
        )
        .order_by(ActionHistory.ts.desc())
    ).all()
    out: dict[int, float] = {}
    for raw_pid, raw_ts, raw_reason in rows:
        pid = to_int(raw_pid, 0)
        ts_val = to_float(raw_ts, 0.0)
        reason_s = str(raw_reason or "")
        if pid <= 0 or ts_val <= 0.0 or not reason_s.startswith("Starbase program:"):
            continue
        if pid not in out or ts_val > out[pid]:
            out[pid] = ts_val
    return out


def _serialize_battle_reports_slice(
    battles: Sequence[BattleSample],
    origins: Sequence[tuple[int | None, str]] | None = None,
) -> list[dict[str, object]]:
    recent = battles[-500:]
    out: list[dict[str, object]] = []
    for idx, b in enumerate(recent):
        row: dict[str, object] = {
            "ts": b.ts,
            "won": b.won,
            "outcome": b.outcome,
            "pig_iron": b.loot["pig_iron"],
            "metal": b.loot["metal"],
            "kryptonite": b.loot["kryptonite"],
            "spice": b.loot["spice"],
            "loot": dict(b.loot),
        }
        if origins is not None and idx < len(origins):
            orig_pid, orig_coords = origins[idx]
            if orig_pid is not None and orig_pid > 0:
                row["origin_planet_id"] = orig_pid
            if orig_coords:
                row["origin_coords"] = orig_coords
        out.append(row)
    return out


def _query_blocked_targets(session: Session, active_now: float) -> dict[str, dict[str, object]]:
    return query_blocked_targets_map(session, now_ts=active_now)


def query_raid_stats_detailed(
    session: Session,
    *,
    window_seconds: float | None = None,
    now: float | None = None,
    include_telemetry_summary: bool = True,
) -> dict[str, object]:
    """Compute the full `get_raid_stats` payload from launch history and battle reports."""
    now_f = to_float(now, -1.0) if now is not None else -1.0
    active_now = now_f if now_f >= 0.0 else time.time()
    norm_rows = _load_norm_raid_rows(session, window_seconds=window_seconds, now=now)
    norm_battles = load_norm_battle_samples(session, window_seconds=window_seconds, now=now)
    launches = [r.to_launch_sample() for r in norm_rows]
    max_row_ts = max([*(r.attacked_ts for r in norm_rows), *(b.ts for b in norm_battles)], default=0.0)
    ref_ts = now_f if now_f > 0.0 else max_row_ts

    overall = aggregate_raid_slice_dict(launches, norm_battles, ref_ts=ref_ts)
    overall["last_attack"] = _last_attack_dict(norm_rows, norm_battles)

    launches_by_coord: dict[str, list[LaunchSample]] = {}
    for l_item in launches:
        if l_item.target_coords:
            launches_by_coord.setdefault(l_item.target_coords, []).append(l_item)
    battles_by_coord: dict[str, list[BattleSample]] = {}
    for b_item in norm_battles:
        if b_item.target_coords:
            battles_by_coord.setdefault(b_item.target_coords, []).append(b_item)

    per_target: dict[str, dict[str, object]] = {}
    for coords in sorted(launches_by_coord.keys() | battles_by_coord.keys()):
        t_launches = launches_by_coord.get(coords, [])
        t_battles = battles_by_coord.get(coords, [])
        t_agg = aggregate_raid_slice_dict(t_launches, t_battles, ref_ts=ref_ts)
        t_agg["last_outcome"] = t_battles[-1].outcome if t_battles else (t_launches[-1].outcome if t_launches else "")
        t_agg["last_attacked_ts"] = (
            t_launches[-1].attacked_ts if t_launches else (t_battles[-1].ts if t_battles else 0.0)
        )
        t_agg["last_loot"] = dict(t_battles[-1].loot) if t_battles else {rk: 0 for rk in RESOURCE_KEYS}
        t_agg["last_loot_spice_eq"] = t_battles[-1].loot_spice_eq if t_battles else 0.0
        per_target[coords] = t_agg

    bash_rows = (
        session.execute(select(BashBlock).order_by(BashBlock.blocked_ts.asc(), BashBlock.id.asc())).scalars().all()
    )
    bash_blocks = [
        {
            "id": cap_json_int(to_int(br.id, 0)),
            "target_coords": normalize_coords(br.target_coords),
            "blocked_ts": to_float(br.blocked_ts, 0.0),
            "blocked_until_ts": to_float(br.blocked_until_ts, 0.0),
            "cooldown_seconds": to_float(br.cooldown_seconds, 0.0),
            "is_bash": bool(br.is_bash),
            "reason": sanitize_text(br.reason),
        }
        for br in bash_rows
    ]
    blocked_targets = query_blocked_targets_map(session, now_ts=active_now)
    recent_battles = norm_battles[-500:]
    battle_origins = attach_battle_report_origins(session, recent_battles)
    arr_by_id = resolve_recent_raid_arrivals_by_id(session, now_ts=ref_ts if ref_ts > 0.0 else active_now)
    ref_state = query_discovery_refusal_state(session, now=active_now)
    summary_payload: dict[str, object] = {
        "overall": overall,
        "per_target": per_target,
        "history": [r.to_dict(arrival_ts=arr_by_id.get(r.row_id)) for r in norm_rows],
        "battle_reports": _serialize_battle_reports_slice(recent_battles, battle_origins),
        "hub_convoy": _query_hub_convoy_stats_24h(session, now=active_now),
        **query_hub_lender_payloads_24h(session, now=active_now),
        **query_colony_escape_reserve_payloads(session, now=active_now),
        "slot_yardstick_history": query_slot_yardstick_history_24h(session, now=active_now),
        "raid_shortfalls": query_raid_shortfalls_24h(session, now=ref_ts if ref_ts > 0.0 else active_now),
        "page_cost_economics": query_page_cost_economics_7d(session, now=active_now),
        "open_price_economics": query_open_price_economics(
            session, now=active_now, preloaded_battles=norm_battles, preloaded_window_seconds=window_seconds
        ),
        "slot_saturation": query_slot_saturation_48h(session, now=active_now),
        "shipyard_orders": query_shipyard_orders_72h(session, now=active_now),
        "spy_budget_24h": query_spy_budget_24h(session, now=active_now),
        "spy_hygiene": query_spy_hygiene_state(session, now=active_now),
        "starbase_station_cooldowns": _query_starbase_station_cooldowns(session, now=active_now),
        "bash_blocks": bash_blocks,
        "telemetry_summary": query_full_history_summary(session) if include_telemetry_summary else {},
        "blocked_targets": blocked_targets,
    }
    if (
        bool(ref_state.get("paused"))
        or bool(ref_state.get("event_recorded"))
        or to_int(ref_state.get("consecutive_refusals"), 0) > 0
    ):
        summary_payload["discovery_refusal_state"] = ref_state
    return summary_payload


__all__ = ["query_full_history_summary", "query_raid_stats_detailed"]
