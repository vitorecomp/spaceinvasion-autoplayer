"""Yard eligibility and formatting helpers for raid-cargo Transmitter (`s3`) ordering."""

from __future__ import annotations

import math

from backend.core import catalog
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState
from backend.core.shipyard_ledger import simulate_planet_shipyard_queue
from backend.planner import starbase_program
from backend.planner.heuristics._common import _norm_planet_type
from backend.planner.heuristics._types import WEAPONS_FACTORY

_S3_MIN_WF, _MICRO_SYSTEM_ID = 8, 17
_S3_SLUG = "transmitter"


def _fmt_compact_amount(value: int | float) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        v_i = max(0, value)
        if v_i.bit_length() > 1000:
            exp10 = (v_i.bit_length() * 30103) // 100000
            return f"~1e{exp10}"
        if v_i >= 10**18:
            return f"{v_i // 1_000_000_000}B"
        val = float(v_i)
    else:
        raw_f = float(value)
        if not math.isfinite(raw_f):
            return "0"
        val = max(0.0, raw_f)
        if val >= 1e18:
            return f"{val:.2e}"
    if val >= 1_000_000_000.0:
        return f"{val / 1_000_000_000.0:.1f}B"
    if val >= 1_000_000.0:
        return f"{val / 1_000_000.0:.1f}M"
    if val >= 1_000.0:
        return f"{val / 1_000.0:.1f}k"
    return str(int(round(val)))


def _eligible_cargo_yards(
    state: GameState, cfg: StrategyConfig, *, now_ts: float
) -> tuple[list[tuple[PlanetState, bool]], bool]:
    active = state.active_planet()
    hub = starbase_program.select_hub_planet(state)
    hub_pid = hub.planet_id if hub is not None else None
    qualified: list[tuple[PlanetState, bool, bool]] = []
    for planet in getattr(state, "planets", ()) or ():
        if not isinstance(planet, PlanetState):
            continue
        if not (cfg.allow_multi_planet or (active is not None and planet.planet_id == active.planet_id)):
            continue
        if _norm_planet_type(planet) in ("raid", "asteroid") or planet.building_level(WEAPONS_FACTORY) < _S3_MIN_WF:
            continue
        if catalog.missing_prerequisites("ships", _S3_SLUG, buildings=planet.buildings, researches=state.researches):
            continue
        model = simulate_planet_shipyard_queue(state, planet, now_ts=now_ts)
        is_hub = hub_pid is not None and planet.planet_id == hub_pid
        qualified.append((planet, bool(model.is_busy), is_hub))

    any_qualified = bool(qualified)
    all_busy = any_qualified and all(busy for _p, busy, _h in qualified)
    idle_yards = [(p, is_hub) for p, busy, is_hub in qualified if not busy]
    idle_yards.sort(
        key=lambda item: (
            1 if item[1] else 0,
            -item[0].building_level(WEAPONS_FACTORY),
            -item[0].building_level(_MICRO_SYSTEM_ID),
            item[0].planet_id,
        )
    )
    return idle_yards, all_busy


__all__ = ["_eligible_cargo_yards", "_fmt_compact_amount"]
