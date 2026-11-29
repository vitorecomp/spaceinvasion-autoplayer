"""24h raid shortfall row normalization and cold-start stock lookup helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math

from backend.combat._loot_split import RESOURCE_KEYS as _RES_KEYS
from backend.combat._loot_split import available_loot_tuple
from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import normalize_coords
from backend.core.model import GameState
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_int

_HULL_FILL_NUM: int = 98
_HULL_FILL_DEN: int = 100


@dataclass(frozen=True)
class ShortfallTrip:
    """Single 24h hull-limited raid shortfall event or cold-start target excess."""

    shortfall: int
    rt_hours: float
    available: tuple[int, int, int, int] | None = None
    base_cap: int = 0
    ts: float = 0.0


def target_stock_map(state: GameState) -> dict[str, Mapping[str, object]]:
    """Index raw target resource mappings by normalized coordinates."""
    out: dict[str, Mapping[str, object]] = {}
    for row in getattr(state, "raid_targets", ()) or ():
        if isinstance(row, Mapping) and isinstance((res := row.get("resources")), Mapping):
            coords = normalize_coords(str(row.get("coords") or row.get("target_coords") or ""))
            if coords and coords not in out:
                out[coords] = res
    return out


def parse_int_map(raw: object) -> dict[str, int]:
    """Extract positive integer counts from a mapping."""
    return (
        {str(k): val for k, v in raw.items() if (val := _safe_strategy_int(v, 0)) > 0}
        if isinstance(raw, Mapping)
        else {}
    )


def extract_row_won_total(row: Mapping[str, object]) -> int | None:
    """Extract total loot won from a matched 24h shortfall row."""
    if "won_total" in row:
        return max(0, _safe_strategy_int(row.get("won_total"), 0))
    won_loot = row.get("won_loot")
    if isinstance(won_loot, Mapping):
        return sum(max(0, _safe_strategy_int(won_loot.get(k), 0)) for k in _RES_KEYS)
    return max(0, _safe_strategy_int(won_loot, 0)) if "won_loot" in row else None


def shortfall_trip_from_row(
    row: Mapping[str, object],
    *,
    ref_now: float,
    miner_spec: int,
    plunder_pct: int,
) -> ShortfallTrip | None:
    """Build a `ShortfallTrip` from a single 24h shortfall row when hull-limited."""
    ts = _safe_strategy_float(row.get("ts"), 0.0)
    if ts > 0.0 and (ts < ref_now - 86_400.0 or ts > ref_now + 60.0):
        return None
    rt_hours = _safe_strategy_float(row.get("rt_hours"), 0.0)
    if rt_hours <= 0.0:
        rt_hours = _safe_strategy_float(row.get("rt_s"), 0.0) / 3600.0
    if rt_hours <= 0.0 or not math.isfinite(rt_hours):
        return None

    ships = parse_int_map(row.get("ships"))
    cargo_sent = (
        fleet_cargo_capacity(ships, miner_spec_level=miner_spec)
        if ships
        else max(0, _safe_strategy_int(row.get("cargo_sent"), 0))
    )
    stock_raw = row.get("remaining_stock")
    avail: tuple[int, int, int, int] | None = None
    if isinstance(stock_raw, Mapping):
        avail = available_loot_tuple(stock_raw, plunder_percent=plunder_pct)
        shortfall = max(0, sum(avail) - cargo_sent)
    elif "lootable_share" in row:
        shortfall = max(0, _safe_strategy_int(row.get("lootable_share"), 0) - cargo_sent)
    else:
        shortfall = max(0, _safe_strategy_int(row.get("shortfall"), 0))

    if shortfall <= 0:
        return None
    won_total = extract_row_won_total(row)
    if won_total is not None and cargo_sent > 0 and (won_total * _HULL_FILL_DEN) < (_HULL_FILL_NUM * cargo_sent):
        return None
    return ShortfallTrip(shortfall=shortfall, rt_hours=rt_hours, available=avail, base_cap=cargo_sent, ts=ts)
