"""ORM queries for active blocked targets including scan-gated `"can't be attacked"` blocks."""

from __future__ import annotations

import math

from sqlalchemy import not_, or_, select
from sqlalchemy.orm import Session

from backend.core.catalog import cap_json_int
from backend.core.target_blocks import (
    CANT_BE_ATTACKED_BLOCK_SECONDS,
    is_cant_be_attacked_reason,
    is_target_cant_attack_blocked,
)
from backend.db.models import SpyTarget
from backend.db.repos._helpers import normalize_coords, sanitize_text, to_float, to_int
from backend.db.repos._target_block_sql import attackable_slot_sql, cant_attack_reason_sql


def _load_active_blocked_target_entries(
    session: Session,
    *,
    now_ts: float,
) -> list[tuple[str, float, str, int, float, float]]:
    now_f = float(now_ts)
    cant_atk_active = cant_attack_reason_sql(SpyTarget.block_reason) & or_(
        SpyTarget.last_blocked_ts >= SpyTarget.last_scanned_ts,
        not_(
            attackable_slot_sql(
                status_col=SpyTarget.status_color,
                owner_col=SpyTarget.owner,
                is_spacia_col=SpyTarget.is_spacia,
            )
        ),
    )
    rows = session.execute(
        select(
            SpyTarget.coords,
            SpyTarget.blocked_until_ts,
            SpyTarget.block_reason,
            SpyTarget.bash_hits,
            SpyTarget.last_blocked_ts,
            SpyTarget.last_scanned_ts,
            SpyTarget.status_color,
            SpyTarget.owner,
            SpyTarget.is_spacia,
        )
        .where(or_(SpyTarget.blocked_until_ts > now_f, cant_atk_active))
        .order_by(SpyTarget.blocked_until_ts.desc(), SpyTarget.coords.asc())
    ).all()
    out: list[tuple[str, float, str, int, float, float]] = []
    for r in rows:
        bc = normalize_coords(str(r[0] or ""))
        if not bc:
            continue
        b_until = to_float(r[1], 0.0)
        b_rsn = sanitize_text(r[2] or "")
        last_blk = to_float(r[4], 0.0)
        last_scan = to_float(r[5], 0.0)
        if not is_target_cant_attack_blocked(
            blocked_until_ts=b_until,
            block_reason=b_rsn,
            last_blocked_ts=last_blk,
            last_scanned_ts=last_scan,
            status_color=r[6],
            owner=r[7],
            is_spacia=r[8],
            now_ts=now_f,
        ):
            continue
        if is_cant_be_attacked_reason(b_rsn):
            if b_until >= now_f + 86_400.0:
                eff_until = b_until
            else:
                day_anchor = math.ceil(now_f / 86_400.0) * 86_400.0
                eff_until = max(b_until, round(day_anchor + CANT_BE_ATTACKED_BLOCK_SECONDS, 3))
        else:
            eff_until = b_until
        out.append((bc, eff_until, b_rsn, cap_json_int(max(0, to_int(r[3], 0))), last_blk, last_scan))
    return out


def query_active_blocked_targets(
    session: Session,
    *,
    now_ts: float,
) -> tuple[tuple[str, float, str, int, float], ...]:
    """Return `(coords, blocked_until_ts, block_reason, bash_hits, last_blocked_ts)` where active."""
    entries = _load_active_blocked_target_entries(session, now_ts=now_ts)
    return tuple((c, u, r, h, lb) for c, u, r, h, lb, _ in entries)


def query_blocked_targets_map(
    session: Session,
    *,
    now_ts: float,
) -> dict[str, dict[str, object]]:
    """Return `{coords: metadata}` for active target blocks including scan-gated refusals."""
    now_f = float(now_ts)
    return {
        bc: {
            "blocked_until_ts": eff_until,
            "remaining_seconds": round(max(0.0, eff_until - now_f), 1),
            "reason": b_rsn,
            "bash_hits": hits,
            "last_blocked_ts": last_blk,
            "last_scanned_ts": last_scan,
        }
        for bc, eff_until, b_rsn, hits, last_blk, last_scan in _load_active_blocked_target_entries(
            session, now_ts=now_f
        )
    }


__all__ = ["query_active_blocked_targets", "query_blocked_targets_map"]
