"""Read query for the two facts that tell a raid target destroys fleets (see `backend.combat.raid_risk`)."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.db.models import BattleReport, SpyReportRecord
from backend.db.repos._helpers import normalize_coords, to_float, to_int

# The JSON inside a spy report gives `false` for a section the probe did not read, and a list or an
# object for a section it read. PostgreSQL regular expression, matched against the stored report text.
HIDDEN_DEFENCE_PATTERN: str = r'"(ships|fleet|defense|defenses)"\s*:\s*false'


@dataclass(frozen=True)
class TargetRaidRisk:
    """What the last battle at a target and its last spy report say about raiding it."""

    target_coords: str
    last_battle_ts: float = 0.0
    last_battle_date: str = ""
    last_battle_lost: bool = False
    last_battle_met_defence: bool = False
    last_spy_ts: float = 0.0
    defence_hidden: bool = False


def _last_battles(session: Session) -> dict[str, tuple[float, str, bool, bool]]:
    """Map each target to its last battle: when it was stored, its server time, lost, met a defence.

    A battle is lost when its outcome is not a win or the attacker lost ships, and it met a defence
    when the defender lost units. Battles are ordered by the server time in the message, because one
    inbox scan stores several battles in the same second.
    """
    rank = (
        func.row_number()
        .over(
            partition_by=BattleReport.target_coords,
            order_by=(BattleReport.msg_date_text.desc(), BattleReport.ts.desc(), BattleReport.id.desc()),
        )
        .label("battle_rank")
    )
    ranked = (
        select(
            BattleReport.target_coords,
            BattleReport.ts,
            BattleReport.msg_date_text,
            BattleReport.outcome,
            BattleReport.attacker_lost_spice,
            BattleReport.defender_lost_spice,
            rank,
        )
        .where(BattleReport.target_coords != "")
        .subquery()
    )
    rows = session.execute(
        select(
            ranked.c.target_coords,
            ranked.c.ts,
            ranked.c.msg_date_text,
            ranked.c.outcome,
            ranked.c.attacker_lost_spice,
            ranked.c.defender_lost_spice,
        ).where(ranked.c.battle_rank == 1)
    ).all()
    last: dict[str, tuple[float, str, bool, bool]] = {}
    for coords_raw, ts, date_text, outcome, own_loss, their_loss in rows:
        coords = normalize_coords(str(coords_raw or ""))
        lost = str(outcome or "") != "win" or to_int(own_loss) > 0
        fact = (to_float(ts), str(date_text or ""), lost, to_int(their_loss) > 0)
        if coords and (coords not in last or (fact[1], fact[0]) > (last[coords][1], last[coords][0])):
            last[coords] = fact
    return last


def _last_spy_reports(session: Session) -> dict[str, tuple[float, bool]]:
    """Map each target to when its last spy report was stored and whether that report hides fleet or defence."""
    rank = (
        func.row_number()
        .over(
            partition_by=SpyReportRecord.target_coords,
            order_by=(SpyReportRecord.ts.desc(), SpyReportRecord.id.desc()),
        )
        .label("spy_rank")
    )
    ranked = select(SpyReportRecord.id, rank).where(SpyReportRecord.target_coords != "").subquery()
    # The report text is read, and the pattern matched, for the last report of each target only.
    rows = session.execute(
        select(
            SpyReportRecord.target_coords,
            SpyReportRecord.ts,
            SpyReportRecord.raw_text.op("~", is_comparison=True)(HIDDEN_DEFENCE_PATTERN),
        )
        .join(ranked, ranked.c.id == SpyReportRecord.id)
        .where(ranked.c.spy_rank == 1)
    ).all()
    last: dict[str, tuple[float, bool]] = {}
    for coords_raw, ts, hidden in rows:
        coords = normalize_coords(str(coords_raw or ""))
        if coords and (coords not in last or to_float(ts) > last[coords][0]):
            last[coords] = (to_float(ts), bool(hidden))
    return last


def query_target_raid_risks(session: Session) -> tuple[TargetRaidRisk, ...]:
    """Return every target whose last battle was lost or whose last spy report hides fleet or defence."""
    battle_of = _last_battles(session)
    spy_of = _last_spy_reports(session)
    risks: list[TargetRaidRisk] = []
    for coords in sorted(battle_of.keys() | spy_of.keys()):
        battle_ts, battle_date, lost, met_defence = battle_of.get(coords, (0.0, "", False, False))
        spy_ts, hidden = spy_of.get(coords, (0.0, False))
        if lost or hidden:
            risks.append(TargetRaidRisk(coords, battle_ts, battle_date, lost, met_defence, spy_ts, hidden))
    return tuple(risks)


__all__ = ["HIDDEN_DEFENCE_PATTERN", "TargetRaidRisk", "query_target_raid_risks"]
