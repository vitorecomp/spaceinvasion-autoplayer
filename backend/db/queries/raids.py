"""Set-based SQLAlchemy read queries for 3/24h Bash tracking and raid performance stats."""

from __future__ import annotations

from sqlalchemy import func, literal, select, union_all
from sqlalchemy.orm import Session

from backend.core.bash_arrivals import BASH_LAUNCH_SKEW_SECONDS, BASH_LOOKBACK_SECONDS
from backend.core.battle_loot_fallback import has_unsplit_battle_loot, select_target_reference_counts
from backend.db.dto import ActiveTargetBlock, BashWindowEntry, RaidStatsSummary
from backend.db.models import BashBlock, BattleReport, RaidHistory, SpyTarget
from backend.db.queries._bash_queries import query_reconciled_bash_snapshot
from backend.db.queries._raid_stats_calc import (
    BattleSample,
    LaunchSample,
    aggregate_raid_slice_dto,
    normalize_battle_sample,
)
from backend.db.repos._battle_loot import load_target_reference_loot_history
from backend.db.repos._helpers import normalize_coords, round_ts, sanitize_text, to_float, to_int


def query_bash_window(
    session: Session,
    *,
    now_ts: float | None = None,
    window_seconds: float = 86400.0,
    max_hits: int = 3,
) -> tuple[BashWindowEntry, ...]:
    """Compute per-target arrival-indexed 24h Bash tracker status and active server blocks."""
    ref = round_ts(now_ts)
    eff_win = max(1.0, float(window_seconds))
    cutoff = ref - eff_win
    skew_max = ref + BASH_LAUNCH_SKEW_SECONDS
    cap_hits = max(1, int(max_hits))

    resolved, active_blocks = query_reconciled_bash_snapshot(
        session,
        now_ts=ref,
        lookback_seconds=max(eff_win * 2.0, BASH_LOOKBACK_SECONDS),
        include_blocks=True,
    )
    arrivals_by_coord: dict[str, list[float]] = {}
    for item in resolved:
        if not item.is_exempt and item.launch_ts <= skew_max and item.arrival_ts >= cutoff:
            arrivals_by_coord.setdefault(item.target_coords, []).append(item.arrival_ts)

    blocks_by_coord: dict[str, tuple[float, str]] = {
        coords: (until_val, reason) for coords, until_val, reason, _hits, _last_ts in active_blocks
    }

    entries: list[BashWindowEntry] = []
    for coords in arrivals_by_coord.keys() | blocks_by_coord.keys():
        arrs = sorted(arrivals_by_coord.get(coords, ()))
        hits = len(arrs)
        first_ts = arrs[0] if arrs else None
        last_ts = arrs[-1] if arrs else None
        b_until, b_reason = blocks_by_coord.get(coords, (0.0, ""))
        rem = max(0, cap_hits - hits)
        blocked_by_hits = hits >= cap_hits
        is_blocked = blocked_by_hits or b_until > ref
        next_open: float | None = None
        if is_blocked:
            candidates: list[float] = []
            if blocked_by_hits and arrs:
                exp_idx = max(0, hits - cap_hits)
                candidates.append(round(arrs[exp_idx] + eff_win, 3))
            if b_until > ref:
                candidates.append(round(b_until, 3))
            if candidates:
                next_open = max(candidates)
        entries.append(
            BashWindowEntry(
                target_coords=coords,
                hits_in_window=hits,
                remaining_attacks=0 if is_blocked else rem,
                is_bash_blocked=is_blocked,
                first_hit_ts=first_ts,
                last_hit_ts=last_ts,
                blocked_until_ts=b_until,
                block_reason=b_reason,
                next_slot_opens_ts=next_open,
            )
        )
    entries.sort(
        key=lambda e: (
            -e.hits_in_window,
            -e.blocked_until_ts,
            -(e.last_hit_ts if e.last_hit_ts is not None else -1.0),
            e.target_coords,
        )
    )
    return tuple(entries)


def _load_launches_and_battles(
    session: Session,
    *,
    window_seconds: float | None,
    active_now: float,
) -> tuple[
    list[LaunchSample],
    list[BattleSample],
    dict[str, list[LaunchSample]],
    dict[str, list[BattleSample]],
]:
    launch_stmt = select(
        literal(0).label("is_battle"),
        RaidHistory.id.label("row_id"),
        RaidHistory.target_coords.label("coords"),
        RaidHistory.attacked_ts.label("ts"),
        RaidHistory.outcome.label("outcome"),
        literal(0).label("pig_iron"),
        literal(0).label("metal"),
        literal(0).label("kryptonite"),
        literal(0).label("spice"),
        literal(0.0).label("loot_spice_eq"),
        literal(0).label("rounds"),
    )
    battle_stmt = select(
        literal(1).label("is_battle"),
        BattleReport.id.label("row_id"),
        BattleReport.target_coords.label("coords"),
        BattleReport.ts.label("ts"),
        BattleReport.outcome.label("outcome"),
        BattleReport.pig_iron.label("pig_iron"),
        BattleReport.metal.label("metal"),
        BattleReport.kryptonite.label("kryptonite"),
        BattleReport.spice.label("spice"),
        BattleReport.loot_spice_eq.label("loot_spice_eq"),
        BattleReport.rounds.label("rounds"),
    )
    if window_seconds is not None:
        cutoff = active_now - max(0.0, float(window_seconds))
        launch_stmt = launch_stmt.where(RaidHistory.attacked_ts >= cutoff)
        battle_stmt = battle_stmt.where(BattleReport.ts >= cutoff)
    events_sq = union_all(launch_stmt, battle_stmt).subquery("raid_and_battle_events")
    raw_events = session.execute(
        select(events_sq).order_by(events_sq.c.is_battle.asc(), events_sq.c.ts.asc(), events_sq.c.row_id.asc())
    ).all()

    stub_coords = {
        str(ev[2] or "")
        for ev in raw_events
        if int(ev[0]) == 1
        and has_unsplit_battle_loot(
            rounds=to_int(ev[10], 0),
            pig_iron=to_int(ev[5], 0),
            metal=to_int(ev[6], 0),
            kryptonite=to_int(ev[7], 0),
            spice=to_int(ev[8], 0),
            loot_spice_eq=to_float(ev[9], 0.0),
        )
    }
    hist_map = load_target_reference_loot_history(session, target_coords=stub_coords) if stub_coords else {}

    launches_all: list[LaunchSample] = []
    battles_all: list[BattleSample] = []
    launches_by_coord: dict[str, list[LaunchSample]] = {}
    battles_by_coord: dict[str, list[BattleSample]] = {}
    for ev in raw_events:
        if int(ev[0]) == 0:
            item_l = LaunchSample(
                target_coords=normalize_coords(str(ev[2] or "")),
                attacked_ts=to_float(ev[3], 0.0),
                outcome=sanitize_text(ev[4] or ""),
            )
            launches_all.append(item_l)
            if item_l.target_coords:
                launches_by_coord.setdefault(item_l.target_coords, []).append(item_l)
        else:
            nc_b = normalize_coords(str(ev[2] or ""))
            ref_counts = (
                select_target_reference_counts(hist_map.get(nc_b, ()), before_ts=to_float(ev[3], 0.0))
                if nc_b and nc_b in hist_map
                else None
            )
            item_b = normalize_battle_sample(
                ev[2],
                ev[3],
                ev[4],
                ev[5],
                ev[6],
                ev[7],
                ev[8],
                ev[9],
                rounds=ev[10],
                reference_counts=ref_counts,
            )
            battles_all.append(item_b)
            if item_b.target_coords:
                battles_by_coord.setdefault(item_b.target_coords, []).append(item_b)
    return launches_all, battles_all, launches_by_coord, battles_by_coord


def query_raid_stats(
    session: Session,
    *,
    window_seconds: float | None = None,
    now_ts: float | None = None,
) -> RaidStatsSummary:
    """Compute overall and per-target raid statistics from launches and battle reports in 3 SQL queries."""
    active_now = round_ts(now_ts)
    launches_all, battles_all, launches_by_coord, battles_by_coord = _load_launches_and_battles(
        session, window_seconds=window_seconds, active_now=active_now
    )

    max_row_ts = max(
        [*(x.attacked_ts for x in launches_all), *(b.ts for b in battles_all)],
        default=0.0,
    )
    ref_ts = active_now if (now_ts is not None and active_now > 0.0) else max_row_ts
    overall = aggregate_raid_slice_dto("*", launches_all, battles_all, ref_ts=ref_ts)
    all_coords = sorted(launches_by_coord.keys() | battles_by_coord.keys())
    per_target = tuple(
        aggregate_raid_slice_dto(
            coords,
            launches_by_coord.get(coords, ()),
            battles_by_coord.get(coords, ()),
            ref_ts=ref_ts,
        )
        for coords in all_coords
    )

    block_rows = session.execute(
        select(
            SpyTarget.coords,
            SpyTarget.blocked_until_ts,
            SpyTarget.block_reason,
            SpyTarget.bash_hits,
            SpyTarget.last_blocked_ts,
        )
        .where(SpyTarget.blocked_until_ts > active_now)
        .order_by(SpyTarget.blocked_until_ts.desc(), SpyTarget.coords.asc())
    ).all()
    active_blocks = tuple(
        ActiveTargetBlock(
            target_coords=normalize_coords(str(br[0] or "")),
            blocked_until_ts=float(br[1] or 0.0),
            remaining_seconds=round(max(0.0, float(br[1] or 0.0) - active_now), 1),
            reason=str(br[2] or ""),
            bash_hits=max(0, int(br[3] or 0)),
            last_blocked_ts=float(br[4] or 0.0),
        )
        for br in block_rows
        if normalize_coords(str(br[0] or ""))
    )
    bash_blocks_count = int(session.execute(select(func.count()).select_from(BashBlock)).scalar_one() or 0)
    return RaidStatsSummary(
        overall=overall,
        per_target=per_target,
        active_blocks=active_blocks,
        bash_blocks_count=bash_blocks_count,
    )


__all__ = ["query_bash_window", "query_raid_stats"]
