"""Stock a raid target is left with after the player's own raids since its last spy report."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re

from backend.combat.flight import normalize_coords
from backend.combat.simulator import CombatReport, simulate_raid_outcome
from backend.combat.specs import BASE_PLUNDER_PERCENT
from backend.core.model import Resources
from backend.planner.heuristics._common import _resources_from_dict, _safe_strategy_float, _safe_strategy_str

_HULL_TOKEN_RE = re.compile(r"\b(\d{1,9})x (s\d{1,3})\b", re.ASCII)


@dataclass(frozen=True)
class _OwnRaid:
    launched_ts: float
    loot: Resources
    hulls: dict[str, int]


def own_raids_by_target(stats_sources: Sequence[Mapping[str, object]]) -> dict[str, list[_OwnRaid]]:
    """Group the raid history of `stats_sources` by target, oldest raid first.

    A history row carries the launch time, the loot once a battle report was matched to it, and the
    hulls sent in its outcome text ("Dispatched attack (24x s2, 2x s3) to ...").
    """
    grouped: dict[str, dict[float, _OwnRaid]] = {}
    for source in stats_sources:
        history = source.get("history")
        if not isinstance(history, Sequence) or isinstance(history, (str, bytes)):
            continue
        for row in history:
            if not isinstance(row, Mapping):
                continue
            target = normalize_coords(_safe_strategy_str(row.get("target_coords") or row.get("coords")))
            launched_ts = _safe_strategy_float(row.get("attacked_ts"), 0.0)
            if not target or launched_ts <= 0.0:
                continue
            loot = row.get("loot")
            hulls = {key: int(count) for count, key in _HULL_TOKEN_RE.findall(_safe_strategy_str(row.get("outcome")))}
            raid = _OwnRaid(launched_ts, _resources_from_dict(loot if isinstance(loot, Mapping) else {}), hulls)
            grouped.setdefault(target, {})[round(launched_ts, 3)] = raid
    return {target: [raids[ts] for ts in sorted(raids)] for target, raids in grouped.items()}


def stock_after_own_raids(
    stock: Resources,
    target: str,
    spied_ts: float,
    raids: Sequence[_OwnRaid],
    *,
    plunder_percent: int = BASE_PLUNDER_PERCENT,
) -> Resources:
    """Return what `target` is left with after the player's own raids since its last spy report.

    A spy report can be a day old, and every raid takes up to `plunder_percent`% of the stock.
    A raid whose battle report gave the loot takes that loot. A raid still in flight, or one no
    report was matched to, takes what its hulls can carry. Until 2026-11-21 the planner priced the
    second and third raid of a day on stock the first had already carried off.
    """
    if spied_ts <= 0.0 or stock.is_zero():
        return stock
    left = stock
    for raid in raids:
        if raid.launched_ts <= spied_ts:
            continue
        loot = raid.loot
        if loot.is_zero() and raid.hulls:
            loot = simulate_raid_outcome(
                raid.hulls,
                CombatReport(target_coords=target, resources=left),
                plunder_percent=plunder_percent,
            ).expected_loot
        left = Resources(
            pig_iron=max(0, left.pig_iron - loot.pig_iron),
            metal=max(0, left.metal - loot.metal),
            kryptonite=max(0, left.kryptonite - loot.kryptonite),
            spice=max(0, left.spice - loot.spice),
        )
    return left
