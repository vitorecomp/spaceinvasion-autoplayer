"""Pre-dispatch live galaxy validation & 16-slot refresh for SPY, ATTACK, and RECYCLE."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
import logging
import math
import re
import time

from backend.combat.cargo import fleet_cargo_capacity
from backend.core import catalog as game_data
from backend.core.coords import normalize_coords
from backend.core.model import (
    GameState,
    PlanetState,
    PlannedAction,
    count_in_flight_fleets_for_planet,
    count_in_flight_spy_fleets_for_planet,
    extract_in_flight_recycle_coords,
    is_in_flight_fleet_job,
)
from backend.core.redaction import redact_text
from backend.parsing import GalaxySlot, parse_galaxy_system_html
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._context_init import BridgeConstants
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_int, sanitize_json_dict
from backend.runtime.bridge._intel_messages import is_real_client_method
from backend.runtime.bridge.intel_sync import IntelSyncService
from backend.runtime.bridge.state_cache import StateCacheService
from backend.session.auth import AntiBotChallengeError
from backend.session.client import GameBrowserClient, RateLimitError

_LOGGER = logging.getLogger(__name__)
_COORDS_3_RE = re.compile(r"(\d{1,2}):(\d{1,3}):(\d{1,2})", re.ASCII)
_PROTECTED_COLORS: frozenset[str] = frozenset({"blue", "green", "white", "purple", "dark_red"})
_ATTACK_SHIP_KEYS: tuple[str, ...] = ("s1", "s2", "s3", "s4", "s5", "s6", "s7", "s12", "s13")

SerializeActionFn = Callable[[PlannedAction, GameState | None], dict[str, object]]


def max_fleet_slots_for_planet(ctx: BridgeContext, planet: PlanetState | None) -> int:
    """Return max concurrent fleet slots for `planet` using observed offsets when available."""
    if planet is None:
        return 1
    b10_lvl = max(0, planet.building_level(10))
    obs_pair = ctx.observed_fleet_slots_by_pid.get(int(planet.planet_id))
    if obs_pair is not None and obs_pair[0] == b10_lvl:
        return max(0, int(obs_pair[1]))
    if ctx.observed_fleet_slot_base_offset is not None:
        return max(0, b10_lvl + int(ctx.observed_fleet_slot_base_offset))
    return 1 + b10_lvl


def compute_fleet_slot_busy_cooldown_s(ctx: BridgeContext, state: GameState, planet: PlanetState | None) -> float:
    """Compute cooldown seconds until the earliest in-flight fleet from `planet` frees a slot."""
    if planet is None:
        return BridgeConstants.FLEET_SLOT_COOLDOWN_S
    norm_p = normalize_coords(planet.coords or "")
    earliest_rem: float | None = None
    for job in state.active_queues or ():
        if not is_in_flight_fleet_job(job):
            continue
        q_orig = normalize_coords(job.origin_coords or "")
        if q_orig and norm_p and q_orig != norm_p:
            continue
        rem_s = job.remaining_seconds
        if isinstance(rem_s, (int, float)) and not isinstance(rem_s, bool) and math.isfinite(rem_s) and rem_s > 0.0:
            if earliest_rem is None or float(rem_s) < earliest_rem:
                earliest_rem = float(rem_s)
    if earliest_rem is not None:
        return max(30.0, min(earliest_rem + 2.0, 1800.0))
    return BridgeConstants.FLEET_SLOT_COOLDOWN_S


def build_abort_response(
    ctx: BridgeContext,
    cmd: str,
    planned: PlannedAction,
    state: GameState,
    abort_msg: str,
    *,
    serialize_action_fn: SerializeActionFn,
    source: str = "api",
) -> dict[str, object]:
    """Record a pre-dispatch abort and return the canonical API response dict."""
    aborted_act = replace(planned, executable_now=False)
    if ctx.db is not None:
        ctx.db.record_action(
            source=source,
            command=cmd,
            action=aborted_act,
            executed=False,
            dry_run=False,
            message=abort_msg,
        )
    return sanitize_json_dict(
        {
            "ok": True,
            "command": cmd,
            "executed": False,
            "validated": True,
            "dry_run": False,
            "message": abort_msg,
            "action": serialize_action_fn(aborted_act, state),
            "next_action": None,
        }
    )


def check_spy_reserved_slots_preflight(
    ctx: BridgeContext,
    cmd: str,
    state: GameState,
    planned: PlannedAction,
    *,
    serialize_action_fn: SerializeActionFn,
) -> dict[str, object] | None:
    """Enforce `spy_reserved_slots_only` cap before dispatching any live SPY probe."""
    if planned.kind != "SPY" or not bool(ctx.strategy_config.spy_reserved_slots_only):
        return None
    spy_planet = (
        next((p for p in (state.planets or ()) if p.planet_id == planned.planet_id), None) or state.active_planet()
    )
    if spy_planet is None:
        return None
    max_spy_sl = max_fleet_slots_for_planet(ctx, spy_planet)
    spy_cap = min(max_spy_sl, max(0, safe_api_int(ctx.strategy_config.reserved_spy_slots, 1)))
    spy_used = count_in_flight_spy_fleets_for_planet(state, spy_planet)
    if spy_used < spy_cap:
        return None
    abort_msg = (
        f"Aborted: Spy restricted to reserved slot(s) ({spy_used}/{spy_cap} spy slots in use on [{spy_planet.coords}])."
    )
    return build_abort_response(ctx, cmd, planned, state, abort_msg, serialize_action_fn=serialize_action_fn)


def _lookup_cached_target_expectation(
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
    rows_to_check: list[Mapping[str, object]] = []
    for rt_row in ctx.raid_targets or ():
        if normalize_coords(str(rt_row.get("coords") or rt_row.get("target_coords") or "")) == norm_target:
            rows_to_check.append(rt_row)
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


def _open_galaxy_live_safe(client: GameBrowserClient, galaxy: int, system: int) -> str:
    try:
        return StateCacheService.open_galaxy(client, galaxy=galaxy, system=system, priority="interactive")
    except (RateLimitError, AntiBotChallengeError):
        raise
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Live galaxy preflight read failed for %02d:%03d", galaxy, system, exc_info=True)
        return ""


def _check_origin_ships_and_slots(
    ctx: BridgeContext, state: GameState, planned: PlannedAction, *, ship_key: str | None = None
) -> str | None:
    origin = next((p for p in (state.planets or ()) if p.planet_id == planned.planet_id), None) or state.active_planet()
    if origin is None:
        return None
    if ship_key == "s8" and safe_api_int(origin.ships.get("s8", 0), 0) <= 0:
        return f"Aborted: no Colony ship (s8) stationed on [{origin.coords}]."
    if ship_key == "s10" and safe_api_int(origin.ships.get("s10", 0), 0) <= 0:
        return f"Aborted: no spy probes (s10) stationed on [{origin.coords}]."
    if ship_key == "s11" and safe_api_int(origin.ships.get("s11", 0), 0) <= 0:
        return f"Aborted: no recyclers (s11) stationed on [{origin.coords}]."
    if ship_key == "attack" and sum(max(0, safe_api_int(origin.ships.get(k, 0), 0)) for k in _ATTACK_SHIP_KEYS) <= 0:
        return f"Aborted: no stationed combat or transport ships on [{origin.coords}]."
    max_sl = max_fleet_slots_for_planet(ctx, origin)
    used_sl = count_in_flight_fleets_for_planet(state, origin)
    cd_rem = float(ctx.fleet_slot_cooldown_until.get(int(origin.planet_id), 0.0)) - time.monotonic()
    if used_sl >= max_sl or cd_rem > 0.0:
        return f"Aborted: no free fleet slot on [{origin.coords}] ({used_sl}/{max_sl} in flight)."
    return None


def check_fleet_origin_slots_preflight(
    ctx: BridgeContext,
    cmd: str,
    state: GameState,
    planned: PlannedAction,
    *,
    serialize_action_fn: SerializeActionFn,
) -> dict[str, object] | None:
    """Verify origin ship & fleet-slot capacity before internalFleet for COLONIZE/TRANSPORT/STATION."""
    cfg = ctx.strategy_config
    is_tr = planned.kind in ("TRANSPORT", "STATION") and cfg.allow_transport
    if not (is_tr or (planned.kind == "COLONIZE" and cfg.allow_colonize)):
        return None
    err = _check_origin_ships_and_slots(ctx, state, planned, ship_key="s8" if planned.kind == "COLONIZE" else None)
    if err is not None:
        return build_abort_response(ctx, cmd, planned, state, err, serialize_action_fn=serialize_action_fn)
    return None


def _validate_live_hostile_slot(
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
) -> str | None:
    kind_low = planned.kind.lower()
    if live_slot is None:
        if not expected_spacia and not has_live_slots:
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
        if planned.kind == "ATTACK" or cmd != "spy" or was_known_occupied:
            return f"Aborted: live galaxy check confirmed [{norm_target}] is now uninhabited; updated system intel."
        return None
    if planned.kind == "ATTACK" and expected_owner and live_own and live_own.lower() != expected_owner.lower():
        return (
            f"Aborted: live galaxy check detected owner change at [{norm_target}] "
            f"({expected_owner} -> {live_own}); refreshed system intel."
        )
    if live_col in _PROTECTED_COLORS and (planned.kind == "ATTACK" or cmd != "spy"):
        return f"Aborted: live galaxy check confirmed [{norm_target}] is protected ({live_col}); updated system intel."
    if (
        planned.kind == "ATTACK"
        and cmd != "attack"
        and not bool(ctx.strategy_config.allow_pvp_in_az)
        and not live_slot.is_spacia
        and live_col != "yellow"
    ):
        return (
            f"Aborted: live galaxy check confirmed [{norm_target}] is now active ({live_col or 'occupied'}) "
            "while allow_pvp_in_az is disabled."
        )
    return None


def check_hostile_live_galaxy_preflight(
    ctx: BridgeContext,
    intel_sync: IntelSyncService,
    client: GameBrowserClient | None,
    cmd: str,
    state: GameState,
    planned: PlannedAction,
    *,
    serialize_action_fn: SerializeActionFn,
) -> dict[str, object] | None:
    """Refresh all 16 system slots in live `internalGalaxy` and validate SPY/ATTACK target state."""
    if planned.kind not in ("SPY", "ATTACK") or client is None:
        return None
    tname = game_data.safe_key(planned.target_name) if planned.target_name is not None else ""
    reason = game_data.safe_key(planned.reason) if planned.reason is not None else ""
    if "free slot" in tname.lower() or "free slot" in reason.lower():
        return None
    match = _COORDS_3_RE.search(tname)
    if not match:
        return None
    t_gal, t_sys, t_pos = int(match.group(1)), int(match.group(2)), int(match.group(3))
    norm_target = f"{t_gal:02d}:{t_sys:03d}:{t_pos:02d}"
    if not is_real_client_method(client, "open_galaxy"):
        return None
    exp_spacia, exp_owner, known_occ = _lookup_cached_target_expectation(ctx, planned, t_gal, t_sys, norm_target)
    if cmd in ("attack", "spy") and not exp_spacia:
        return None
    origin_err = _check_origin_ships_and_slots(
        ctx, state, planned, ship_key="s10" if planned.kind == "SPY" else "attack"
    )
    if origin_err is not None:
        return build_abort_response(ctx, cmd, planned, state, origin_err, serialize_action_fn=serialize_action_fn)

    gal_html = _open_galaxy_live_safe(client, t_gal, t_sys)
    live_slots = parse_galaxy_system_html(gal_html, galaxy=t_gal, system=t_sys) if gal_html.strip() else ()
    live_slot = None
    if live_slots:
        intel_sync.persist_galaxy_scan(t_gal, t_sys, live_slots)
        intel_sync.persist_galaxy_slots(live_slots, refresh_targets=True)
        live_slot = next((s for s in live_slots if normalize_coords(s.coords) == norm_target), None)
    abort_msg = _validate_live_hostile_slot(
        ctx,
        cmd,
        planned,
        norm_target,
        live_slot,
        has_live_slots=bool(live_slots),
        expected_spacia=exp_spacia,
        expected_owner=exp_owner,
        was_known_occupied=known_occ,
    )
    if abort_msg is not None:
        ctx.dash_ag_cache_json = None
        _LOGGER.info("%s", redact_text(f"[API] {abort_msg}"))
        return build_abort_response(ctx, cmd, planned, state, abort_msg, serialize_action_fn=serialize_action_fn)
    return None


check_spacia_live_galaxy_preflight = check_hostile_live_galaxy_preflight


def check_recycle_live_galaxy_preflight(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    intel_sync: IntelSyncService,
    client: GameBrowserClient | None,
    cmd: str,
    state: GameState,
    planned: PlannedAction,
    *,
    serialize_action_fn: SerializeActionFn,
) -> tuple[PlannedAction, dict[str, object] | None]:
    """Verify recycler availability, no duplicate wave, live debris presence, and refresh all 16 slots."""
    if planned.kind != "RECYCLE" or client is None:
        return planned, None
    rec_err = _check_origin_ships_and_slots(ctx, state, planned, ship_key="s11")
    if rec_err is not None:
        return planned, build_abort_response(ctx, cmd, planned, state, rec_err, serialize_action_fn=serialize_action_fn)
    tname_pre = game_data.safe_key(planned.target_name) if planned.target_name is not None else ""
    match = _COORDS_3_RE.search(tname_pre)
    if not match:
        return planned, None
    t_gal, t_sys, t_pos = int(match.group(1)), int(match.group(2)), int(match.group(3))
    norm_target = f"{t_gal:02d}:{t_sys:03d}:{t_pos:02d}"
    if cmd != "recycle" and norm_target in extract_in_flight_recycle_coords(state):
        msg = f"Aborted: Recyclers are already in transit to [{norm_target}]."
        return planned, build_abort_response(ctx, cmd, planned, state, msg, serialize_action_fn=serialize_action_fn)
    if not is_real_client_method(client, "open_galaxy"):
        return planned, None
    gal_html = _open_galaxy_live_safe(client, t_gal, t_sys)
    live_slots = parse_galaxy_system_html(gal_html, galaxy=t_gal, system=t_sys) if gal_html.strip() else ()
    live_slot = None
    if live_slots:
        intel_sync.persist_galaxy_scan(t_gal, t_sys, live_slots)
        intel_sync.persist_galaxy_slots(live_slots, refresh_targets=True)
        live_slot = next((s for s in live_slots if normalize_coords(s.coords) == norm_target), None)
    if live_slot is None:
        msg = f"Aborted: live galaxy view could not confirm debris at [{norm_target}] before dispatch."
        return planned, build_abort_response(ctx, cmd, planned, state, msg, serialize_action_fn=serialize_action_fn)
    if not live_slot.has_debris:
        if ctx.db is not None:
            ctx.db.set_target_debris(norm_target, False)
        ctx.galaxy_debris_amounts.pop(norm_target, None)
        state_cache.refresh_raid_targets_locked(limit=100, state_override=state)
        ctx.dash_ag_cache_json = None
        msg = f"Aborted: live galaxy check confirmed [{norm_target}] is clean (no debris field); cleared stale debris flag."
        return planned, build_abort_response(ctx, cmd, planned, state, msg, serialize_action_fn=serialize_action_fn)
    if cmd != "recycle":
        live_tot = (
            max(0, safe_api_int(live_slot.debris_pig_iron, 0))
            + max(0, safe_api_int(live_slot.debris_metal, 0))
            + max(0, safe_api_int(live_slot.debris_kryptonite, 0))
            + max(0, safe_api_int(live_slot.debris_spice, 0))
        )
        if live_tot > 0:
            miner_lvl = safe_api_int((state.specs or {}).get("miner", 0), 0)
            per_rec_cap = max(1, fleet_cargo_capacity({"s11": 1}, miner_spec_level=miner_lvl))
            needed_rec = max(1, math.ceil(live_tot / per_rec_cap))
            if safe_api_int(planned.target_level, 0) > needed_rec:
                planned = replace(planned, target_level=needed_rec)
    return planned, None
