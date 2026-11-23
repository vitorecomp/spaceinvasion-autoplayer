"""Fixed-order daily free Building Upgrade planner helper (`ACTIVATE_BUILDING_UPGRADE`)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone, tzinfo
import math
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend.core.coercion import coerce_int
from backend.core.config import StrategyConfig
from backend.core.model import GameState
from backend.planner.heuristics._common import _safe_strategy_str
from backend.planner.heuristics._types import PlannedAction

BUILDING_UPGRADE_ORDER: tuple[int, ...] = (
    3,
    4,
    3,
    4,
    3,
    4,
    3,
    4,
    3,
    4,
    2,
    2,
    2,
    2,
    2,
    5,
    5,
    5,
    5,
    5,
    1,
    1,
    1,
    1,
    1,
)

BUILDING_UPGRADE_NAMES: dict[int, str] = {
    1: "Pig iron mine",
    2: "Blast furnace",
    3: "Kryptonite mine",
    4: "Spice mine",
    5: "Fusion plant",
}
MAX_BUILDING_UPGRADES_PER_DAY: int = 5


def server_day_key_berlin(ts: float | None = None) -> str:
    """Return the SpaceInvasion server calendar date (``YYYY-MM-DD`` in ``Europe/Berlin``)."""
    eff_ts = float(ts) if (ts is not None and math.isfinite(ts) and ts > 0.0) else time.time()
    tz: tzinfo
    try:
        tz = ZoneInfo("Europe/Berlin")
    except ZoneInfoNotFoundError:
        tz = timezone.utc
    try:
        return datetime.fromtimestamp(eff_ts, tz=tz).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")


BuildingUpgradeMap = Mapping[str, object] | Mapping[int, dict[str, object]]


def lookup_upgrade_entry(buildings: BuildingUpgradeMap, building_id: int) -> Mapping[str, object] | None:
    """Return the upgrade entry mapping for ``building_id`` supporting int or string keys."""
    if building_id in buildings:
        raw = buildings.get(building_id)  # type: ignore[call-overload]
    else:
        raw = buildings.get(str(building_id))  # type: ignore[call-overload]
    return raw if isinstance(raw, Mapping) else None


def select_next_building_upgrade(buildings: BuildingUpgradeMap | None) -> int | None:
    """Select the next building ID from ``BUILDING_UPGRADE_ORDER`` with an available free slot."""
    if not isinstance(buildings, Mapping) or not buildings:
        return None
    counts_seen: dict[int, int] = {}
    for bid in BUILDING_UPGRADE_ORDER:
        req = counts_seen.get(bid, 0) + 1
        counts_seen[bid] = req
        entry = lookup_upgrade_entry(buildings, bid)
        if entry is None:
            continue
        if not bool(entry.get("has_free_link", False)):
            continue
        active_cnt = max(0, coerce_int(entry.get("active"), 0))
        max_cnt = max(0, coerce_int(entry.get("max"), 0))
        if max_cnt > 0 and active_cnt >= max_cnt:
            continue
        if active_cnt < req:
            return bid
    return None


def extract_buildings_upgrade_map(building_upgrades: BuildingUpgradeMap | None) -> BuildingUpgradeMap | None:
    """Extract the per-building status mapping from either a status envelope or direct building map."""
    if not isinstance(building_upgrades, Mapping):
        return None
    str_view: dict[str, object] = {str(k): v for k, v in building_upgrades.items()}
    if "buildings" in str_view:
        inner = str_view.get("buildings")
        return inner if isinstance(inner, Mapping) and inner else None
    return building_upgrades if building_upgrades else None


def plan_building_upgrade_action(
    state: GameState,
    cfg: StrategyConfig,
    building_upgrades: BuildingUpgradeMap | None = None,
    *,
    now_ts: float | None = None,
) -> PlannedAction | None:
    """Emit ``ACTIVATE_BUILDING_UPGRADE`` while free links exist (max 5/day, stops for the day on failure)."""
    if not bool(getattr(cfg, "allow_free_building_upgrades", False)):
        return None
    if state.tutorial is not None and state.tutorial.can_complete:
        return None

    eff_bu: BuildingUpgradeMap | None = building_upgrades if isinstance(building_upgrades, Mapping) else None
    if eff_bu is None:
        state_rs = getattr(state, "raid_stats", None)
        if isinstance(state_rs, Mapping):
            cand_bu = state_rs.get("building_upgrades")
            if isinstance(cand_bu, Mapping):
                eff_bu = cand_bu
    if eff_bu is None:
        return None

    eff_str: dict[str, object] = {str(k): v for k, v in eff_bu.items()}
    today = server_day_key_berlin(now_ts)
    last_failure_day = str(eff_str.get("last_failure_day") or "").strip()
    if last_failure_day == today:
        return None
    if bool(eff_str.get("failed_today")) and str(eff_str.get("today_day_key") or today).strip() == today:
        return None
    act_day = str(eff_str.get("activations_today_day") or eff_str.get("today_day_key") or "").strip()
    if (not act_day or act_day == today) and coerce_int(
        eff_str.get("activations_today"), 0
    ) >= MAX_BUILDING_UPGRADES_PER_DAY:
        return None
    if "due" in eff_str and not bool(eff_str.get("due")):
        return None

    buildings_map = extract_buildings_upgrade_map(eff_bu)
    next_bid = select_next_building_upgrade(buildings_map)
    if next_bid is None or buildings_map is None:
        return None

    entry = lookup_upgrade_entry(buildings_map, next_bid)
    if entry is None or not bool(entry.get("has_free_link", False)):
        return None
    active_cnt = max(0, coerce_int(entry.get("active"), 0))
    max_cnt = max(0, coerce_int(entry.get("max"), 0))
    if max_cnt > 0 and active_cnt >= max_cnt:
        return None

    target_planet = state.active_planet() or (state.planets[0] if state.planets else None)
    if target_planet is None:
        return None

    bname = BUILDING_UPGRADE_NAMES.get(next_bid, f"Building b{next_bid}")
    p_coords = _safe_strategy_str(target_planet.coords)
    slot_txt = f" ({active_cnt}/{max_cnt} -> {active_cnt + 1}/{max_cnt})" if max_cnt > 0 else ""
    return PlannedAction(
        priority="P2",
        kind="ACTIVATE_BUILDING_UPGRADE",
        planet_id=target_planet.planet_id,
        planet_coords=p_coords,
        target_id=next_bid,
        target_name=bname,
        target_level=active_cnt + 1,
        reason=f"Activate free +3% building upgrade for {bname}{slot_txt} (0 Urplasma)",
        executable_now=True,
    )


__all__ = [
    "BUILDING_UPGRADE_NAMES",
    "BUILDING_UPGRADE_ORDER",
    "MAX_BUILDING_UPGRADES_PER_DAY",
    "extract_buildings_upgrade_map",
    "lookup_upgrade_entry",
    "plan_building_upgrade_action",
    "select_next_building_upgrade",
    "server_day_key_berlin",
]
