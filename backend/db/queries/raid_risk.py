"""Read query for the two facts that tell a raid target destroys fleets (see `backend.combat.raid_risk`)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.db.models import BattleReport, GalaxyScan, GalaxySlot, SpyReportRecord, SpyTarget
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


def _latest_spy_rows(session: Session) -> list[tuple[str, float, bool, str]]:
    """Return `(target_coords, ts, defence_hidden, buildings_json)` for each target's latest spy report."""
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
            SpyReportRecord.buildings_json,
        )
        .join(ranked, ranked.c.id == SpyReportRecord.id)
        .where(ranked.c.spy_rank == 1)
    ).all()
    return [(str(r[0] or ""), to_float(r[1]), bool(r[2]), str(r[3] or "")) for r in rows]


def _last_spy_reports(session: Session) -> dict[str, tuple[float, bool]]:
    """Map each target to when its last spy report was stored and whether that report hides fleet or defence."""
    last: dict[str, tuple[float, bool]] = {}
    for coords_raw, ts, hidden, _buildings_json in _latest_spy_rows(session):
        coords = normalize_coords(coords_raw)
        if coords and (coords not in last or ts > last[coords][0]):
            last[coords] = (ts, hidden)
    return last


def _buildings_has_known_mines(raw_buildings: str) -> bool:
    txt = str(raw_buildings or "").strip()
    if not txt or txt == "{}":
        return False
    try:
        parsed = json.loads(txt)
    except (ValueError, TypeError):
        return False
    if not isinstance(parsed, Mapping):
        return False
    for bkey in ("b1", "b2", "b3", "b4"):
        raw_val = parsed.get(bkey)
        lvl = to_int(raw_val.get("level", 0), 0) if isinstance(raw_val, Mapping) else to_int(raw_val, 0)
        if lvl > 0:
            return True
    return False


def query_target_spy_intel_flags(session: Session) -> dict[str, tuple[bool, bool, float]]:
    """Map each spied coordinate to ``(defence_hidden, has_known_mines, last_spy_ts)`` from its latest report."""
    out: dict[str, tuple[bool, bool, float]] = {}
    for coords_raw, ts, hidden, buildings_raw in _latest_spy_rows(session):
        coords = normalize_coords(coords_raw)
        if not coords:
            continue
        prev = out.get(coords)
        if prev is None or ts > prev[2]:
            out[coords] = (hidden, _buildings_has_known_mines(buildings_raw), ts)
    return out


def _record_stage0_bucket(
    by_sys: dict[int, dict[str, object]],
    *,
    eff_gal: int,
    sys_num: int,
    coords: str,
    scan_ts: float,
    spied_ts: float,
    owner: str,
    count_target: bool,
) -> None:
    bucket = by_sys.get(sys_num)
    if bucket is None:
        owners_set: set[str] = {owner} if owner else set()
        by_sys[sys_num] = {
            "galaxy": eff_gal,
            "system": sys_num,
            "sector": f"{eff_gal:02d}:{sys_num:03d}",
            "last_scanned_ts": scan_ts,
            "inactive_count": 1,
            "spied_count": 1 if spied_ts > 0.0 else 0,
            "owners": owners_set,
            "target_coords": [coords],
        }
        return
    bucket["last_scanned_ts"] = max(float(bucket["last_scanned_ts"]), scan_ts)  # type: ignore[arg-type]
    if not count_target:
        return
    bucket["inactive_count"] = int(bucket["inactive_count"]) + 1  # type: ignore[call-overload]
    if spied_ts > 0.0:
        bucket["spied_count"] = int(bucket["spied_count"]) + 1  # type: ignore[call-overload]
    if owner and isinstance(owners_s := bucket["owners"], set):
        owners_s.add(owner)
    if isinstance(tcoords := bucket["target_coords"], list):
        tcoords.append(coords)


def query_stage0_inactive_systems(session: Session, *, home_galaxy: int) -> list[dict[str, object]]:
    """Return sorted Stage-0 target systems in ``home_galaxy`` (yellow non-Spacia non-own inactive planets)."""
    eff_gal = max(1, int(home_galaxy))
    scan_ts_by_sys: dict[int, float] = {
        to_int(s, 0): to_float(ts_v, 0.0)
        for s, ts_v in session.execute(
            select(GalaxyScan.system, GalaxyScan.last_scanned_ts).where(GalaxyScan.galaxy == eff_gal)
        ).all()
        if 1 <= to_int(s, 0) <= 400
    }
    by_sys: dict[int, dict[str, object]] = {}
    rows = session.execute(
        select(
            SpyTarget.coords,
            SpyTarget.owner,
            SpyTarget.last_scanned_ts,
            SpyTarget.last_spied_ts,
        ).where(
            SpyTarget.merged_into == "",
            SpyTarget.is_own_planet == 0,
            SpyTarget.is_spacia == 0,
            SpyTarget.is_inactive == 1,
            SpyTarget.status_color == "yellow",
        )
    ).all()
    for raw_c, raw_own, scanned_ts_v, spied_ts_v in rows:
        nc = normalize_coords(str(raw_c or ""))
        parts = nc.split(":")
        if len(parts) != 3 or not (parts[0].isdigit() and parts[1].isdigit()):
            continue
        g_i, s_i = int(parts[0]), int(parts[1])
        if g_i != eff_gal or not (1 <= s_i <= 400):
            continue
        _record_stage0_bucket(
            by_sys,
            eff_gal=eff_gal,
            sys_num=s_i,
            coords=nc,
            scan_ts=max(to_float(scanned_ts_v, 0.0), scan_ts_by_sys.get(s_i, 0.0)),
            spied_ts=to_float(spied_ts_v, 0.0),
            owner=str(raw_own or "").strip(),
            count_target=True,
        )
    slot_rows = session.execute(
        select(GalaxySlot.system, GalaxySlot.coords, GalaxySlot.owner, GalaxySlot.last_scanned_ts).where(
            GalaxySlot.galaxy == eff_gal,
            GalaxySlot.is_spacia == 0,
            GalaxySlot.is_inactive == 1,
            GalaxySlot.status_color == "yellow",
        )
    ).all()
    for s_i_v, raw_sc, raw_own_s, sl_scan in slot_rows:
        s_i = to_int(s_i_v, 0)
        nc = normalize_coords(str(raw_sc or ""))
        if not (1 <= s_i <= 400 and nc):
            continue
        _record_stage0_bucket(
            by_sys,
            eff_gal=eff_gal,
            sys_num=s_i,
            coords=nc,
            scan_ts=max(to_float(sl_scan, 0.0), scan_ts_by_sys.get(s_i, 0.0)),
            spied_ts=0.0,
            owner=str(raw_own_s or "").strip(),
            count_target=False,
        )
    out: list[dict[str, object]] = []
    for sys_num in sorted(by_sys.keys()):
        b = by_sys[sys_num]
        owners_val = b["owners"]
        tcoords_val = b["target_coords"]
        out.append(
            {
                "galaxy": b["galaxy"],
                "system": b["system"],
                "sector": b["sector"],
                "last_scanned_ts": b["last_scanned_ts"],
                "inactive_count": b["inactive_count"],
                "spied_count": b["spied_count"],
                "owners": sorted(owners_val) if isinstance(owners_val, set) else [],
                "target_coords": sorted(tcoords_val) if isinstance(tcoords_val, list) else [],
            }
        )
    return out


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


__all__ = [
    "HIDDEN_DEFENCE_PATTERN",
    "TargetRaidRisk",
    "query_stage0_inactive_systems",
    "query_target_raid_risks",
    "query_target_spy_intel_flags",
]
