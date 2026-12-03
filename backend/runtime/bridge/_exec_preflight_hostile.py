"""Cached-intel lookup and live galaxy hostile-slot validation for preflight guards."""

from __future__ import annotations

from collections.abc import Mapping

from backend.core import catalog as game_data
from backend.core.coords import normalize_coords
from backend.core.model import GameState, PlannedAction
from backend.core.page_cost import enforcement_view_price_res, should_hold_yellow_raid_by_view_price
from backend.parsing import GalaxySlot
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_int
from backend.runtime.bridge._helpers_sig import is_commander_automation_request

_PROTECTED_COLORS: frozenset[str] = frozenset({"blue", "green", "white", "purple", "dark_red"})


def lookup_cached_target_expectation(
    ctx: BridgeContext,
    planned: PlannedAction,
    t_gal: int,
    t_sys: int,
    norm_target: str,
) -> tuple[bool, str, bool]:
    """Return `(expected_spacia, expected_owner, was_known_occupied)` from cached intel."""
    tname = game_data.safe_key(planned.target_name) if planned.target_name is not None else ""
    reason = game_data.safe_key(planned.reason) if planned.reason is not None else ""
    text_spacia = "spacia" in tname.lower() or "spacia" in reason.lower()
    rows_to_check: list[Mapping[str, object]] = [
        rt_row
        for rt_row in ctx.raid_targets or ()
        if normalize_coords(str(rt_row.get("coords") or rt_row.get("target_coords") or "")) == norm_target
    ]
    if ctx.db is not None:
        st_row = ctx.db.get_spy_target_by_coords(norm_target)
        if isinstance(st_row, Mapping):
            rows_to_check.append(st_row)
        for gs_row in ctx.db.get_galaxy_slots(galaxy=t_gal, system=t_sys, limit=20):
            if normalize_coords(str(gs_row.get("coords") or "")) == norm_target:
                rows_to_check.append(gs_row)
    for row in rows_to_check:
        owner = str(row.get("owner") or "").strip()
        col = str(row.get("status_color") or "").strip().lower()
        is_sp = bool(row.get("is_spacia")) or owner.lower() == "spacia"
        if is_sp or text_spacia:
            return True, "Spacia", True
        if owner or (col and col != "free"):
            return False, owner, True
    return text_spacia, ("Spacia" if text_spacia else ""), text_spacia


def validate_live_hostile_slot(
    ctx: BridgeContext,
    cmd: str,
    planned: PlannedAction,
    norm_target: str,
    live_slot: GalaxySlot | None,
    *,
    has_live_slots: bool,
    expected_spacia: bool,
    expected_owner: str,
    was_known_occupied: bool,
    is_automated: bool | None = None,
) -> str | None:
    """Validate one live `GalaxySlot` before `SPY`/`ATTACK` dispatch; return abort reason or None."""
    kind_low = planned.kind.lower()
    eff_auto = (
        is_commander_automation_request() or cmd not in ("attack", "spy")
        if is_automated is None
        else bool(is_automated)
    )
    if live_slot is None:
        if not expected_spacia and not has_live_slots and not eff_auto:
            return None
        label = "Spacia" if expected_spacia else "target"
        return f"Aborted: live galaxy view could not confirm {label} at [{norm_target}] before {kind_low} dispatch."
    live_col = str(live_slot.status_color or "").strip().lower()
    live_own = str(live_slot.owner or "").strip()
    if expected_spacia and not live_slot.is_spacia:
        if live_col == "free" and not live_own:
            return (
                f"Aborted: live galaxy check confirmed [{norm_target}] is now uninhabited "
                "(Spacia despawned); cleared stale Spacia target."
            )
        return (
            f"Aborted: live galaxy check confirmed [{norm_target}] is no longer Spacia "
            f"(now {live_own or 'occupied'} [{live_col or 'unknown'}]); updated galaxy intel."
        )
    if live_col == "free" and not live_own and not live_slot.is_spacia:
        if planned.kind == "ATTACK" or eff_auto or was_known_occupied:
            return f"Aborted: live galaxy check confirmed [{norm_target}] is now uninhabited; updated system intel."
        return None
    if planned.kind == "ATTACK" and expected_owner and live_own and live_own.lower() != expected_owner.lower():
        return (
            f"Aborted: live galaxy check detected owner change at [{norm_target}] "
            f"({expected_owner} -> {live_own}); refreshed system intel."
        )
    if live_col in _PROTECTED_COLORS and (planned.kind == "ATTACK" or eff_auto):
        return f"Aborted: live galaxy check confirmed [{norm_target}] is protected ({live_col}); updated system intel."
    if planned.kind == "ATTACK" and eff_auto and not live_slot.is_spacia and live_col != "yellow":
        return (
            f"Aborted: live galaxy check confirmed [{norm_target}] is not yellow "
            f"({live_col or 'occupied'}); automated non-Spacia attacks require yellow inactive slots."
        )
    return None


def resolve_view_price_state_source(ctx: BridgeContext, state: GameState) -> object:
    """Return state (when carrying `raid_stats`) or cached `raid_stats_cache` for view-price evaluation."""
    if isinstance(state.raid_stats, Mapping) and state.raid_stats:
        return state
    if isinstance(ctx.raid_stats_cache, Mapping) and ctx.raid_stats_cache:
        return ctx.raid_stats_cache
    return state


def check_yellow_attack_view_price_abort_msg(
    ctx: BridgeContext,
    state: GameState,
    planned: PlannedAction,
    norm_target: str,
    *,
    now_ts: float,
) -> str | None:
    """Return a hold message when a yellow player 1-hit ATTACK falls below `view_price_res(h)`."""
    if bool(ctx.strategy_config.full_boost_enabled):
        return None
    is_yellow, exp_loot = lookup_yellow_target_expected_loot(ctx, state, planned, norm_target)
    if not is_yellow:
        return None
    vp_price, _ = enforcement_view_price_res(
        resolve_view_price_state_source(ctx, state), cfg=ctx.strategy_config, now_ts=now_ts
    )
    if should_hold_yellow_raid_by_view_price(
        expected_loot=exp_loot,
        view_price_res=vp_price,
        is_spacia=False,
        status_color="yellow",
        has_known_stock=(exp_loot > 0),
    ):
        return f"Held: yellow ATTACK [{norm_target}] skipped by view-price gate ({exp_loot:,} < {vp_price:,} res)."
    return None


def lookup_yellow_target_expected_loot(
    ctx: BridgeContext,
    state: GameState,
    planned: PlannedAction,
    norm_target: str,
) -> tuple[bool, int]:
    """Return `(is_yellow, expected_loot_res)` from cached intel or DB spy target."""
    del planned
    is_yellow = False
    best_loot = 0
    for row in (*tuple(state.raid_targets or ()), *tuple(ctx.raid_targets or ())):
        if not isinstance(row, Mapping):
            continue
        if normalize_coords(str(row.get("coords") or row.get("target_coords") or "")) != norm_target:
            continue
        if bool(row.get("is_spacia")):
            return False, best_loot
        col = str(row.get("status_color") or "").strip().lower()
        if col == "yellow":
            is_yellow = True
        elif col and col != "yellow":
            return False, best_loot
        res_map = row.get("resources")
        if isinstance(res_map, Mapping):
            raw_res = sum(max(0, safe_api_int(res_map.get(k), 0)) for k in ("pig_iron", "metal", "kryptonite", "spice"))
            if raw_res > 0:
                best_loot = max(best_loot, raw_res)
    if (not is_yellow or best_loot <= 0) and ctx.db is not None:
        st_row = ctx.db.get_spy_target_by_coords(norm_target)
        if isinstance(st_row, Mapping) and not bool(st_row.get("is_spacia")):
            col = str(st_row.get("status_color") or "").strip().lower()
            if col == "yellow":
                is_yellow = True
            res_map = st_row.get("resources")
            if isinstance(res_map, Mapping):
                raw_res = sum(
                    max(0, safe_api_int(res_map.get(k), 0)) for k in ("pig_iron", "metal", "kryptonite", "spice")
                )
                if raw_res > 0:
                    best_loot = max(best_loot, raw_res)
    return is_yellow, best_loot
