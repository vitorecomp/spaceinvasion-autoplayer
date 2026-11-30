"""Normalized raid-launch rows and fast per-target raid statistics queries."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.catalog import cap_json_int
from backend.db.models import RaidHistory
from backend.db.queries._raid_stats_calc import (
    BattleSample,
    LaunchSample,
    aggregate_raid_slice_dict,
    load_norm_battle_samples,
)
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
class NormRaidRow:
    """Normalized `raid_history` row used by raid telemetry queries."""

    row_id: int
    target_coords: str
    attacked_ts: float
    is_exempt: bool
    outcome: str
    loot: dict[str, int]
    loot_spice_eq: float
    won: bool

    def to_launch_sample(self) -> LaunchSample:
        """Convert this row to a `LaunchSample`."""
        return LaunchSample(
            target_coords=self.target_coords,
            attacked_ts=self.attacked_ts,
            outcome=self.outcome,
        )

    def to_dict(self, *, arrival_ts: float | None = None) -> dict[str, object]:
        """Serialize this row for `raid_stats['history']`."""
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


def load_norm_raid_rows(
    session: Session,
    *,
    window_seconds: float | None = None,
    now: float | None = None,
) -> list[NormRaidRow]:
    """Load and normalize `raid_history` rows in optional trailing `window_seconds`."""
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
    out: list[NormRaidRow] = []
    for r in rows:
        loot = normalize_loot_dict(str(r[5] or "{}"))
        sp = round(spice_equivalent_from_counts(loot["pig_iron"], loot["metal"], loot["kryptonite"], loot["spice"]), 3)
        outcome = sanitize_text(r[4] or "")
        out.append(
            NormRaidRow(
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


def compute_per_target_raid_stats(
    launches: Sequence[LaunchSample],
    norm_battles: Sequence[BattleSample],
    *,
    ref_ts: float,
) -> dict[str, dict[str, object]]:
    """Aggregate per-target raid statistics from normalized launch and battle samples."""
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
    return per_target


def query_per_target_raid_stats(
    session: Session,
    *,
    window_seconds: float | None = None,
    now: float | None = None,
) -> dict[str, dict[str, object]]:
    """Compute per-target raid statistics directly from `raid_history` and `battle_reports`."""
    now_f = to_float(now, -1.0) if now is not None else -1.0
    norm_rows = load_norm_raid_rows(session, window_seconds=window_seconds, now=now)
    norm_battles = load_norm_battle_samples(session, window_seconds=window_seconds, now=now)
    launches = [r.to_launch_sample() for r in norm_rows]
    max_row_ts = max([*(r.attacked_ts for r in norm_rows), *(b.ts for b in norm_battles)], default=0.0)
    ref_ts = now_f if now_f > 0.0 else max_row_ts
    return compute_per_target_raid_stats(launches, norm_battles, ref_ts=ref_ts)


__all__ = ["NormRaidRow", "compute_per_target_raid_stats", "load_norm_raid_rows", "query_per_target_raid_stats"]
