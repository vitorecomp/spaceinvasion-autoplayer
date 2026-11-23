"""Hold back raid targets that would cost a fleet: a lost battle, or a spy report that hides the defence."""

from __future__ import annotations

from collections.abc import Mapping
import time

from backend.combat.raid_risk import RAID_RISK_BLOCK_SECONDS, raid_risk_reason
from backend.core.coords import normalize_coords
from backend.db.queries import TargetRaidRisk
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int


def _names_units(raw: object) -> bool:
    return isinstance(raw, Mapping) and any(safe_api_int(count, 0) > 0 for count in raw.values())


def apply_raid_risk_blocks(ctx: BridgeContext, rows: list[dict[str, object]], *, now: float | None = None) -> None:
    """Set `blocked_until_ts` and `block_reason` on every inhabited row that `raid_risk_reason` holds back.

    The planner, the `attack` and `spy` handlers and the console all read these two fields of a raid
    target row, so a planet blocked here is neither raided nor probed and the console shows why.
    Nothing is stored: the rows are built again whenever the database changes, and the block is gone
    with the first battle won there or the first report that reads the fleet and the defence.
    """
    if not rows or ctx.db is None:
        return
    risks: object = ctx.db.get_target_raid_risks()
    if not isinstance(risks, Mapping) or not risks:
        return
    until = round((time.time() if now is None else now) + RAID_RISK_BLOCK_SECONDS, 3)
    for row in rows:
        coords = normalize_coords(str(row.get("coords") or row.get("target_coords") or ""))
        risk = risks.get(coords) if coords else None
        if not isinstance(risk, TargetRaidRisk) or str(row.get("status_color") or "").strip().lower() == "free":
            continue
        reason = raid_risk_reason(
            last_battle_lost=risk.last_battle_lost,
            last_battle_ts=risk.last_battle_ts,
            last_battle_date=risk.last_battle_date,
            last_battle_met_defence=risk.last_battle_met_defence,
            defence_hidden=risk.defence_hidden,
            last_spy_ts=risk.last_spy_ts,
            shows_defence=_names_units(row.get("fleet")) or _names_units(row.get("defense")),
        )
        if reason and until > safe_api_float(row.get("blocked_until_ts", 0.0)):
            row["blocked_until_ts"] = until
            row["block_reason"] = reason


__all__ = ["apply_raid_risk_blocks"]
