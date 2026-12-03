"""Origin ship/fleet-slot preflight checks and live `SPY` launch timestamp ledger."""

from __future__ import annotations

from collections.abc import Mapping
import time
from weakref import WeakKeyDictionary

from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.hostile_alerts import (
    effective_non_escape_slots,
    escape_hold_target_label,
    escape_reserved_slots_for_planet,
)
from backend.core.model import GameState, PlannedAction
from backend.core.spy_hygiene import SPY_PENDING_HORIZON_SECONDS
from backend.core.standing_save import allow_escape_last_slot, is_standing_save_action
from backend.core.standing_save_slots import (
    format_standing_save_relaunch_abort_msg,
    resolve_standing_save_bridge_now_ts,
    standing_save_relaunch_reserved_slots,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge._helpers_sig import is_commander_automation_request
from backend.runtime.bridge._ledgers_fleet import effective_used_fleet_slots, max_fleet_slots_for_planet

_ATTACK_SHIP_KEYS: tuple[str, ...] = ("s1", "s2", "s3", "s4", "s5", "s6", "s7", "s12", "s13")
_SHIP_MISSING_LABELS: dict[str, str] = {"s8": "Colony ship (s8)", "s10": "spy probes (s10)", "s11": "recyclers (s11)"}
_SPY_LAUNCHES_BY_CTX: WeakKeyDictionary[BridgeContext, dict[str, float]] = WeakKeyDictionary()


def get_live_spy_launch_map(ctx: BridgeContext) -> dict[str, float]:
    """Return per-`BridgeContext` `{norm_coords: last_live_spy_launch_ts}` tracking map."""
    ledger = _SPY_LAUNCHES_BY_CTX.get(ctx)
    if ledger is None:
        ledger = {}
        _SPY_LAUNCHES_BY_CTX[ctx] = ledger
    return ledger


def note_live_spy_dispatch(
    ctx: BridgeContext,
    action: PlannedAction | None = None,
    *,
    now_mono: float | None = None,
    now_ts: float | None = None,
) -> None:
    """Mark pending `spio` inbox sync and record live per-target `SPY` launch timestamp."""
    ctx.pending_spy_sync = True
    ctx.last_spy_dispatched_at = float(now_mono) if now_mono is not None else time.monotonic()
    if action is None:
        return
    coords = normalize_coords(extract_coords_from_text(action.target_name)) or normalize_coords(
        extract_coords_from_text(action.reason)
    )
    if not coords:
        return
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    ledger = get_live_spy_launch_map(ctx)
    if eff_now > ledger.get(coords, 0.0):
        ledger[coords] = eff_now
    if len(ledger) > 512:
        cutoff = eff_now - SPY_PENDING_HORIZON_SECONDS
        for k in [c for c, ts in ledger.items() if ts < cutoff]:
            ledger.pop(k, None)


def merge_spy_hygiene_raid_stats(ctx: BridgeContext, base_rs: dict[str, object]) -> None:
    """Merge in-memory live `SPY` launch timestamps into `base_rs['spy_hygiene']`."""
    ledger = _SPY_LAUNCHES_BY_CTX.get(ctx)
    if not ledger:
        return
    raw_hyg = base_rs.get("spy_hygiene")
    hyg: dict[str, object] = dict(raw_hyg) if isinstance(raw_hyg, Mapping) else {}
    raw_map = hyg.get("recent_spy_launches")
    merged: dict[str, float] = {}
    if isinstance(raw_map, Mapping):
        for k, v in raw_map.items():
            nc = normalize_coords(str(k or ""))
            ts_f = safe_api_float(v, 0.0)
            if nc and ts_f > merged.get(nc, 0.0):
                merged[nc] = ts_f
    for nc, ts_f in ledger.items():
        if nc and ts_f > merged.get(nc, 0.0):
            merged[nc] = float(ts_f)
    hyg["recent_spy_launches"] = merged
    base_rs["spy_hygiene"] = hyg


def check_origin_ships_and_slots(
    ctx: BridgeContext, state: GameState, planned: PlannedAction, *, ship_key: str | None = None
) -> str | None:
    """Verify origin has required stationed ship(s) and free non-reserved fleet slot(s)."""
    origin = next((p for p in (state.planets or ()) if p.planet_id == planned.planet_id), None) or state.active_planet()
    if origin is None:
        return None
    if ship_key in _SHIP_MISSING_LABELS and safe_api_int(origin.ships.get(ship_key, 0), 0) <= 0:
        return f"Aborted: no {_SHIP_MISSING_LABELS[ship_key]} stationed on [{origin.coords}]."
    if ship_key == "attack" and sum(max(0, safe_api_int(origin.ships.get(k, 0), 0)) for k in _ATTACK_SHIP_KEYS) <= 0:
        return f"Aborted: no stationed combat or transport ships on [{origin.coords}]."
    pid_i = int(origin.planet_id)
    use_phys = allow_escape_last_slot(state, origin, planned)
    cd_rem = float(ctx.fleet_slot_cooldown_until.get(pid_i, 0.0)) - time.monotonic()
    if cd_rem > 0.0 and not use_phys:
        phys_sl = max_fleet_slots_for_planet(ctx, origin)
        used_sl = effective_used_fleet_slots(ctx, state, origin)
        return f"Aborted: no free fleet slot on [{origin.coords}] ({used_sl}/{phys_sl} in flight)."
    slots_known = (
        bool(origin.buildings)
        or pid_i in ctx.observed_fleet_slots_by_pid
        or pid_i in ctx.observed_fleet_slots_filled_by_pid
    )
    if not slots_known:
        return None
    phys_sl = max_fleet_slots_for_planet(ctx, origin)
    col_res = max(0, safe_api_int(ctx.strategy_config.colony_escape_reserved_slots, 1))
    non_esc_sl = effective_non_escape_slots(phys_sl, origin, state=state, colony_reserved=col_res)
    max_sl = phys_sl if use_phys else non_esc_sl
    used_sl = effective_used_fleet_slots(ctx, state, origin)
    if used_sl >= max_sl:
        if used_sl < phys_sl and max_sl < phys_sl:
            lbl = escape_hold_target_label(origin, state=state, physical_slots=phys_sl)
            return f"Aborted: fleet slot reserved for {lbl} on [{origin.coords}] ({used_sl}/{phys_sl} in flight)."
        return f"Aborted: no free fleet slot on [{origin.coords}] ({used_sl}/{phys_sl} in flight)."
    if not use_phys and not is_standing_save_action(planned):
        save_res = standing_save_relaunch_reserved_slots(
            state,
            origin,
            ctx.strategy_config,
            now_ts=resolve_standing_save_bridge_now_ts(state),
            physical_slots=phys_sl,
            colony_reserved=col_res,
        )
        if save_res > 0 and used_sl >= max(0, non_esc_sl - save_res):
            return format_standing_save_relaunch_abort_msg(origin.coords, used_sl, phys_sl)
    return None


def check_fleet_origin_slots_abort_msg(
    ctx: BridgeContext,
    cmd: str,
    state: GameState,
    planned: PlannedAction,
) -> str | None:
    """Return abort reason if origin fleet-slot or ship-presence guard blocks `planned`."""
    cfg = ctx.strategy_config
    if planned.kind == "ATTACK" and not bool(cfg.allow_raids) and not bool(ctx.live_executor.allow_raids):
        return None
    is_tr = planned.kind in ("TRANSPORT", "STATION") and cfg.allow_transport
    is_col = planned.kind == "COLONIZE" and cfg.allow_colonize
    is_automated = is_commander_automation_request() or cmd not in ("attack", "spy")
    origin = next((p for p in (state.planets or ()) if p.planet_id == planned.planet_id), None) or state.active_planet()
    phys_o = max_fleet_slots_for_planet(ctx, origin)
    col_res = max(0, safe_api_int(cfg.colony_escape_reserved_slots, 1))
    save_res = standing_save_relaunch_reserved_slots(
        state,
        origin,
        cfg,
        now_ts=resolve_standing_save_bridge_now_ts(state),
        physical_slots=phys_o,
        colony_reserved=col_res,
    )
    has_res = (
        escape_reserved_slots_for_planet(origin, state=state, physical_slots=phys_o, colony_reserved=col_res) > 0
        or save_res > 0
    )
    starbase_other = (
        (planned.kind in ("SPY", "ATTACK", "EVENT_FLIGHT") and (has_res or is_automated))
        or (planned.kind in ("RECYCLE", "ALIEN_ATTACK") and has_res)
        or is_standing_save_action(planned)
    )
    if not (is_tr or is_col or starbase_other):
        return None
    ship_key = (
        "s8"
        if is_col
        else (
            "s10"
            if (planned.kind in ("SPY", "EVENT_FLIGHT") and is_automated)
            else ("attack" if (planned.kind == "ATTACK" and is_automated) else None)
        )
    )
    return check_origin_ships_and_slots(ctx, state, planned, ship_key=ship_key)


__all__ = [
    "check_fleet_origin_slots_abort_msg",
    "check_origin_ships_and_slots",
    "get_live_spy_launch_map",
    "merge_spy_hygiene_raid_stats",
    "note_live_spy_dispatch",
]
