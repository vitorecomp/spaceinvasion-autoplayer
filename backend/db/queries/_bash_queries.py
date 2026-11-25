"""Single-statement SQLAlchemy queries reconciling `raid_history` launches with `battle_reports` arrival timestamps."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import CompoundSelect, cast, literal, or_, select, union_all
from sqlalchemy.orm import Session
from sqlalchemy.types import Float, Integer, Text

from backend.core.bash_arrivals import (
    BASH_LAUNCH_SKEW_SECONDS,
    BASH_LOOKBACK_SECONDS,
    BashRaidInput,
    ResolvedBashAttack,
    extract_raid_arrival_ts,
    infer_battle_tz_offset_seconds,
    reconcile_bash_arrivals,
    resolve_battle_impact_ts,
)
from backend.db.models import BattleReport, RaidHistory, SpyTarget
from backend.db.repos._helpers import normalize_coords, to_float, to_int

_TZ_INFERENCE_LIMIT: int = 50


def _build_bash_snapshot_union(
    *,
    ref: float,
    cutoff: float,
    skew_max: float,
    include_blocks: bool,
) -> CompoundSelect[int, int, str, float, int, str, float]:
    raids_q = (
        select(
            literal(0).label("kind"),
            cast(RaidHistory.id, Integer).label("row_id"),
            cast(RaidHistory.target_coords, Text).label("coords"),
            cast(RaidHistory.attacked_ts, Float).label("ts1"),
            cast(RaidHistory.is_exempt, Integer).label("int1"),
            cast(RaidHistory.loot_json, Text).label("txt1"),
            cast(SpyTarget.is_spacia, Float).label("num2"),
        )
        .outerjoin(SpyTarget, SpyTarget.coords == RaidHistory.target_coords)
        .where(RaidHistory.attacked_ts >= cutoff)
    )
    battles_q = select(
        literal(1).label("kind"),
        cast(BattleReport.id, Integer).label("row_id"),
        cast(BattleReport.target_coords, Text).label("coords"),
        cast(BattleReport.ts, Float).label("ts1"),
        literal(0).label("int1"),
        cast(BattleReport.msg_date_text, Text).label("txt1"),
        literal(0.0).label("num2"),
    ).where(BattleReport.ts >= cutoff)
    tz_subq = (
        select(BattleReport.id, BattleReport.ts, BattleReport.msg_date_text)
        .where(BattleReport.msg_date_text != "", BattleReport.ts > 0.0)
        .order_by(BattleReport.id.desc())
        .limit(_TZ_INFERENCE_LIMIT)
        .subquery("bash_tz_samples")
    )
    tz_q = select(
        literal(2).label("kind"),
        cast(tz_subq.c.id, Integer).label("row_id"),
        literal("").label("coords"),
        cast(tz_subq.c.ts, Float).label("ts1"),
        literal(0).label("int1"),
        cast(tz_subq.c.msg_date_text, Text).label("txt1"),
        literal(0.0).label("num2"),
    )
    parts = [raids_q, battles_q, tz_q]
    if include_blocks:
        blocks_q = select(
            literal(3).label("kind"),
            literal(0).label("row_id"),
            cast(SpyTarget.coords, Text).label("coords"),
            cast(SpyTarget.blocked_until_ts, Float).label("ts1"),
            cast(SpyTarget.bash_hits, Integer).label("int1"),
            cast(SpyTarget.block_reason, Text).label("txt1"),
            cast(SpyTarget.last_blocked_ts, Float).label("num2"),
        ).where(
            SpyTarget.blocked_until_ts > ref,
            or_(SpyTarget.last_blocked_ts <= 0.0, SpyTarget.last_blocked_ts <= skew_max),
        )
        parts.append(blocks_q)
    return union_all(*parts)


def query_reconciled_bash_snapshot(
    session: Session,
    *,
    now_ts: float,
    lookback_seconds: float = BASH_LOOKBACK_SECONDS,
    outbound_finishes: Sequence[tuple[str, float]] = (),
    include_blocks: bool = False,
) -> tuple[tuple[ResolvedBashAttack, ...], tuple[tuple[str, float, str, int, float], ...]]:
    """Load 48h arrival-reconciled raids and optional active server blocks in 1 SQL `UNION ALL`."""
    ref = to_float(now_ts, 0.0)
    eff_lookback = max(BASH_LOOKBACK_SECONDS, float(lookback_seconds))
    stmt = _build_bash_snapshot_union(
        ref=ref,
        cutoff=ref - eff_lookback,
        skew_max=ref + BASH_LAUNCH_SKEW_SECONDS,
        include_blocks=include_blocks,
    )
    rows = session.execute(stmt).all()

    raids: list[BashRaidInput] = []
    raw_battles: list[tuple[str, str, float]] = []
    tz_samples: list[tuple[str, float]] = []
    blocks: list[tuple[str, float, str, int, float]] = []

    for kind, row_id, raw_c, ts1, int1, txt1, num2 in rows:
        k_i = int(kind)
        if k_i == 0:
            coords = normalize_coords(str(raw_c or ""))
            launch_ts = to_float(ts1, 0.0)
            if not coords or launch_ts <= 0.0:
                continue
            # A raid on a Spacia is never exempt, even when historical rows marked it exempt.
            is_exempt = bool(int1) and not bool(num2)
            raids.append(
                BashRaidInput(
                    target_coords=coords,
                    launch_ts=launch_ts,
                    is_exempt=is_exempt,
                    stored_arrival_ts=extract_raid_arrival_ts(txt1, launch_ts),
                    row_index=to_int(row_id, 0),
                )
            )
        elif k_i == 1:
            coords = normalize_coords(str(raw_c or ""))
            if coords:
                raw_battles.append((coords, str(txt1 or ""), to_float(ts1, 0.0)))
        elif k_i == 2:
            tz_samples.append((str(txt1 or ""), to_float(ts1, 0.0)))
        elif k_i == 3:
            coords = normalize_coords(str(raw_c or ""))
            if coords:
                blocks.append(
                    (coords, to_float(ts1, 0.0), str(txt1 or ""), max(0, to_int(int1, 0)), to_float(num2, 0.0))
                )

    tz_offset = infer_battle_tz_offset_seconds(tz_samples)
    battles = [
        (coords, impact)
        for coords, dt_txt, read_ts in raw_battles
        if (impact := resolve_battle_impact_ts(dt_txt, read_ts, tz_offset)) > 0.0
    ]
    resolved = reconcile_bash_arrivals(
        raids,
        battles,
        outbound_finishes=outbound_finishes,
        ref_now=ref,
        include_unmatched_outbound=bool(outbound_finishes),
    )
    return tuple(resolved), tuple(blocks)


def query_reconciled_raids_for_bash(
    session: Session,
    *,
    now_ts: float,
    lookback_seconds: float = BASH_LOOKBACK_SECONDS,
    outbound_finishes: Sequence[tuple[str, float]] = (),
) -> tuple[ResolvedBashAttack, ...]:
    """Load 48h `raid_history` launches reconciled with battle impact times and live outbound queues."""
    resolved, _ = query_reconciled_bash_snapshot(
        session,
        now_ts=now_ts,
        lookback_seconds=lookback_seconds,
        outbound_finishes=outbound_finishes,
        include_blocks=False,
    )
    return resolved


def resolve_recent_raid_arrivals_by_id(
    session: Session,
    *,
    now_ts: float,
    lookback_seconds: float = BASH_LOOKBACK_SECONDS,
) -> dict[int, float]:
    """Return `{raid_history.id: arrival_ts}` for recent raids whose arrival exceeds launch time."""
    resolved = query_reconciled_raids_for_bash(session, now_ts=now_ts, lookback_seconds=lookback_seconds)
    return {
        item.row_index: item.arrival_ts for item in resolved if item.row_index > 0 and item.arrival_ts > item.launch_ts
    }


__all__ = [
    "query_reconciled_bash_snapshot",
    "query_reconciled_raids_for_bash",
    "resolve_recent_raid_arrivals_by_id",
]
