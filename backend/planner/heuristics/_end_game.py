"""End-game flight horizon cutoffs and hub convoy last-mile policy helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from typing import Protocol

from backend.core.account_end import resolve_ref_now_ts, resolve_remaining_end_hours
from backend.core.config import StrategyConfig
from backend.core.model import GameState, PlanetState, PlannedAction
from backend.core.ship_timing import ship_unit_build_seconds
from backend.core.starbase_value import STARBASE_RECIPE_COST
from backend.planner._starbase_counts import STARBASE_SHIP_ID
from backend.planner._starbase_horizon import estimate_queued_starbases_before_end
from backend.planner._starbase_value_state import hub_convoy_starbase_policy
from backend.planner.heuristics._common import _safe_strategy_int
from backend.planner.heuristics._types import WEAPONS_FACTORY

END_GAME_FLIGHT_MARGIN_HOURS: float = 1.0
CONVOY_POST_ARRIVAL_BUFFER_HOURS: float = 5.0 / 60.0


def round_trip_clears_end_margin(
    flight_s: float,
    rem_end_h: float | None,
    *,
    margin_hours: float = END_GAME_FLIGHT_MARGIN_HOURS,
) -> bool:
    """Return True when round-trip flight returns with at least ``margin_hours`` before ``T_end``."""
    if rem_end_h is None:
        return True
    if rem_end_h <= margin_hours:
        return False
    return (max(0.0, float(flight_s)) / 3600.0) <= (rem_end_h - margin_hours) + 1e-6


def convoy_end_game_policy(
    state: GameState,
    cfg: StrategyConfig,
    hub_id: int,
    *,
    rem_end_h: float | None,
    now_ts: float | None = None,
) -> tuple[bool, float | None]:
    """Return ``(metal_only, one_starbase_build_h)`` for Hub convoys when ``account_end_utc`` is active."""
    if rem_end_h is None:
        return False, None
    hub: PlanetState | None = next((p for p in (state.planets or ()) if p.planet_id == hub_id), None)
    if hub is None:
        return False, float("inf")
    ref_now = resolve_ref_now_ts(state, now_ts)
    min_wf = max(1, _safe_strategy_int(cfg.starbase_min_weapons_factory_level, 13))
    hub_b9 = max(0, hub.building_level(WEAPONS_FACTORY))
    hub_b17 = max(0, hub.building_level(17))
    speedup = max(1.0, float(state.speedup_factor or 1.0))
    unit_s = (
        ship_unit_build_seconds(STARBASE_SHIP_ID, wf_level=hub_b9, micro_level=hub_b17, speedup=speedup)
        if hub_b9 > 0
        else None
    )
    sb_build_h = (unit_s / 3600.0) if (unit_s is not None and unit_s > 0.0) else float("inf")
    _q_done, cap_rem = estimate_queued_starbases_before_end(state, rem_end_h=rem_end_h, min_wf=min_wf, ref_now=ref_now)
    need_k = max(0, cap_rem) * int(STARBASE_RECIPE_COST["kryptonite"])
    need_s = max(0, cap_rem) * int(STARBASE_RECIPE_COST["spice"])
    return (max(0, hub.resources.kryptonite) >= need_k and max(0, hub.resources.spice) >= need_s), sb_build_h


def convoy_fits_end_game(
    flight_s: float,
    rem_end_h: float | None,
    starbase_build_h: float | None,
) -> bool:
    """Return True when Hub convoy satisfies ``max(RT, one_way + 1x s16 build + 5m) <= rem_end_h``."""
    if rem_end_h is None:
        return True
    if rem_end_h <= 0.0 or starbase_build_h is None or not math.isfinite(starbase_build_h):
        return False
    round_trip_h = max(0.0, float(flight_s)) / 3600.0
    one_way_h = 0.5 * round_trip_h
    return max(round_trip_h, one_way_h + starbase_build_h + CONVOY_POST_ARRIVAL_BUFFER_HOURS) <= rem_end_h + 1e-6


class _PlanetIdProto(Protocol):
    @property
    def planet_id(self) -> int: ...


@dataclass(frozen=True)
class ConvoyPolicy:
    """Combined Starbase-value and end-game dispatch bounds for Hub surplus convoys."""

    skip_spice: bool = False
    metal_only: bool = False
    weights: Mapping[str, float] | None = None
    rem_end_h: float | None = None
    starbase_build_h: float | None = None


DEFAULT_CONVOY_POLICY = ConvoyPolicy()


def convoy_effective_surplus(
    surp_m: int,
    surp_k: int,
    surp_s: int,
    policy: ConvoyPolicy,
) -> tuple[int, int, int]:
    """Return masked ``(metal, kryptonite, spice)`` surplus respecting Hub full-spice and Metal-only end policy."""
    eff_k = 0 if policy.metal_only else surp_k
    eff_s = 0 if (policy.skip_spice or policy.metal_only) else surp_s
    return surp_m, eff_k, eff_s


def resolve_convoy_policy(
    state: GameState,
    cfg: StrategyConfig,
    hub: _PlanetIdProto,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> ConvoyPolicy:
    """Return `ConvoyPolicy` combining starbase weights and end-game bounds for Hub convoys."""
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=now_ts)
    skip_spice, pack_weights = hub_convoy_starbase_policy(state, cfg, hub, existing_plan=existing_plan, now_ts=now_ts)
    metal_only, sb_build_h = convoy_end_game_policy(state, cfg, int(hub.planet_id), rem_end_h=rem_end_h, now_ts=now_ts)
    return ConvoyPolicy(
        skip_spice=skip_spice,
        metal_only=metal_only,
        weights=pack_weights,
        rem_end_h=rem_end_h,
        starbase_build_h=sb_build_h,
    )


def convoy_24h_totals(state: GameState | None, resource_keys: Sequence[str]) -> tuple[int, dict[str, int]]:
    """Extract executed 24h convoy flight count and shipped per-resource totals from `state.raid_stats`."""
    sent = dict.fromkeys(resource_keys, 0)
    flights_24h = 0
    rs = getattr(state, "raid_stats", None) if state is not None else None
    raw_hc = rs.get("hub_convoy") if isinstance(rs, Mapping) else None
    if isinstance(raw_hc, Mapping):
        flights_24h = max(0, _safe_strategy_int(raw_hc.get("flights_24h"), 0))
        if isinstance(raw_sent := raw_hc.get("sent_24h"), Mapping):
            for rk in resource_keys:
                sent[rk] = max(0, _safe_strategy_int(raw_sent.get(rk), 0))
    return flights_24h, sent
