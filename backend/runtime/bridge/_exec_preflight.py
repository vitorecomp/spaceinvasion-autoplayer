"""Pre-dispatch live galaxy validation & 16-slot refresh for SPY, ATTACK, and RECYCLE."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import logging
import math
import time

from backend.core import catalog as game_data
from backend.core.coords import normalize_coords
from backend.core.galaxy_budget import (
    ATTACK_PREFLIGHT_CACHE_SECONDS,
    RECYCLE_PREFLIGHT_CACHE_SECONDS,
    SPACIA_FRESH_SPY_SKIP_SECONDS,
)
from backend.core.hostile_alerts import (
    effective_non_escape_slots,
    escape_hold_target_label,
    escape_reserved_slots_for_planet,
)
from backend.core.model import (
    GameState,
    PlanetState,
    PlannedAction,
    count_in_flight_spy_fleets_for_planet,
    extract_in_flight_recycle_coords,
    is_in_flight_fleet_job,
)
from backend.core.redaction import redact_text
from backend.core.standing_save import allow_escape_last_slot, is_standing_save_action
from backend.parsing import GalaxySlot, parse_galaxy_system_html
from backend.runtime.bridge import _exec_preflight_cache as _preflight_cache
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._context_init import BridgeConstants
from backend.runtime.bridge._escape_fuel_runtime import record_starbase_escape_abort_notification
from backend.runtime.bridge._exec_preflight_hostile import (
    check_yellow_attack_view_price_abort_msg as _check_yellow_attack_view_price_abort_msg,
)
from backend.runtime.bridge._exec_preflight_hostile import (
    lookup_cached_target_expectation as _lookup_cached_target_expectation,
)
from backend.runtime.bridge._exec_preflight_hostile import (
    validate_live_hostile_slot as _validate_live_hostile_slot,
)
from backend.runtime.bridge._gate_page_floor import is_quiet_hours_optional_galaxy_hit_blocked
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_int, sanitize_json_dict
from backend.runtime.bridge._hostile_slot_events import record_p0_escape_abort_if_slot_busy
from backend.runtime.bridge._intel_messages import is_real_client_method
from backend.runtime.bridge._ledgers_fleet import (
    effective_used_fleet_slots,
)
from backend.runtime.bridge._ledgers_fleet import (
    max_fleet_slots_for_planet as max_fleet_slots_for_planet,
)
from backend.runtime.bridge._lifecycle_gates import get_last_gate_cleared_ts
from backend.runtime.bridge.intel_sync import IntelSyncService
from backend.runtime.bridge.state_cache import StateCacheService
from backend.session.auth import AntiBotChallengeError
from backend.session.client import GameBrowserClient, RateLimitError
from backend.session.client._protocols import SELENIUM_NAV_ERRORS
from backend.session.executor._missions_quick_spy import ensure_planet_for_spy_preflight

_LOGGER = logging.getLogger(__name__)
_ATTACK_SHIP_KEYS: tuple[str, ...] = ("s1", "s2", "s3", "s4", "s5", "s6", "s7", "s12", "s13")
_SHIP_MISSING_LABELS: dict[str, str] = {"s8": "Colony ship (s8)", "s10": "spy probes (s10)", "s11": "recyclers (s11)"}
_PREFLIGHT_SWITCH_ERRORS: tuple[type[BaseException], ...] = SELENIUM_NAV_ERRORS + (AttributeError,)

SerializeActionFn = Callable[[PlannedAction, GameState | None], dict[str, object]]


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
            source=source, command=cmd, action=aborted_act, executed=False, dry_run=False, message=abort_msg
        )
        ori = next((p for p in (state.planets or ()) if p.planet_id == aborted_act.planet_id), None)
        if ori is not None:
            record_p0_escape_abort_if_slot_busy(
                ctx,
                state,
                aborted_act,
                abort_msg,
                used_slots=effective_used_fleet_slots(ctx, state, ori),
                phys_slots=max_fleet_slots_for_planet(ctx, ori),
                busy_markers=BridgeConstants.FLEET_SLOT_BUSY_MARKERS,
                stage="preflight",
            )
        record_starbase_escape_abort_notification(ctx, cmd=cmd, action=aborted_act, message=abort_msg, state=state)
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
    col_res = max(0, safe_api_int(ctx.strategy_config.colony_escape_reserved_slots, 1))
    max_spy_sl = effective_non_escape_slots(
        max_fleet_slots_for_planet(ctx, spy_planet), spy_planet, state=state, colony_reserved=col_res
    )
    spy_cap = min(max_spy_sl, max(0, safe_api_int(ctx.strategy_config.reserved_spy_slots, 1)))
    spy_used = count_in_flight_spy_fleets_for_planet(state, spy_planet)
    if spy_used < spy_cap:
        return None
    abort_msg = (
        f"Aborted: Spy restricted to reserved slot(s) ({spy_used}/{spy_cap} spy slots in use on [{spy_planet.coords}])."
    )
    return build_abort_response(ctx, cmd, planned, state, abort_msg, serialize_action_fn=serialize_action_fn)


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
    if ship_key in _SHIP_MISSING_LABELS and safe_api_int(origin.ships.get(ship_key, 0), 0) <= 0:
        return f"Aborted: no {_SHIP_MISSING_LABELS[ship_key]} stationed on [{origin.coords}]."
    if ship_key == "attack" and sum(max(0, safe_api_int(origin.ships.get(k, 0), 0)) for k in _ATTACK_SHIP_KEYS) <= 0:
        return f"Aborted: no stationed combat or transport ships on [{origin.coords}]."
    phys_sl = max_fleet_slots_for_planet(ctx, origin)
    col_res = max(0, safe_api_int(ctx.strategy_config.colony_escape_reserved_slots, 1))
    use_phys = allow_escape_last_slot(state, origin, planned)
    max_sl = phys_sl if use_phys else effective_non_escape_slots(phys_sl, origin, state=state, colony_reserved=col_res)
    used_sl = effective_used_fleet_slots(ctx, state, origin)
    cd_rem = float(ctx.fleet_slot_cooldown_until.get(int(origin.planet_id), 0.0)) - time.monotonic()
    if used_sl >= max_sl or (cd_rem > 0.0 and not use_phys):
        if used_sl < phys_sl and max_sl < phys_sl and cd_rem <= 0.0:
            lbl = escape_hold_target_label(origin, state=state, physical_slots=phys_sl)
            return f"Aborted: fleet slot reserved for {lbl} on [{origin.coords}] ({used_sl}/{phys_sl} in flight)."
        return f"Aborted: no free fleet slot on [{origin.coords}] ({used_sl}/{phys_sl} in flight)."
    return None


def _fetch_live_galaxy_slot(
    intel_sync: IntelSyncService, client: GameBrowserClient, t_gal: int, t_sys: int, norm_target: str
) -> tuple[bool, GalaxySlot | None]:
    gal_html = _open_galaxy_live_safe(client, t_gal, t_sys)
    live_slots = parse_galaxy_system_html(gal_html, galaxy=t_gal, system=t_sys) if gal_html.strip() else ()
    if not live_slots:
        return False, None
    intel_sync.persist_galaxy_scan(t_gal, t_sys, live_slots)
    intel_sync.persist_galaxy_slots(live_slots, refresh_targets=True)
    return True, next((s for s in live_slots if normalize_coords(s.coords) == norm_target), None)


def check_fleet_origin_slots_preflight(
    ctx: BridgeContext,
    cmd: str,
    state: GameState,
    planned: PlannedAction,
    *,
    serialize_action_fn: SerializeActionFn,
) -> dict[str, object] | None:
    """Verify origin ship & fleet-slot capacity (plus starbase escape slot guard) before dispatch."""
    cfg = ctx.strategy_config
    is_tr = planned.kind in ("TRANSPORT", "STATION") and cfg.allow_transport
    is_col = planned.kind == "COLONIZE" and cfg.allow_colonize
    origin = next((p for p in (state.planets or ()) if p.planet_id == planned.planet_id), None) or state.active_planet()
    phys_o = max_fleet_slots_for_planet(ctx, origin)
    col_res = max(0, safe_api_int(cfg.colony_escape_reserved_slots, 1))
    has_res = escape_reserved_slots_for_planet(origin, state=state, physical_slots=phys_o, colony_reserved=col_res) > 0
    starbase_other = (
        planned.kind in ("SPY", "ATTACK", "RECYCLE", "ALIEN_ATTACK") and has_res
    ) or is_standing_save_action(planned)
    if not (is_tr or is_col or starbase_other):
        return None
    err = _check_origin_ships_and_slots(ctx, state, planned, ship_key="s8" if is_col else None)
    if err is None:
        return None
    return build_abort_response(ctx, cmd, planned, state, err, serialize_action_fn=serialize_action_fn)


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
    """Refresh/reuse 16 system slots in `internalGalaxy` when needed and validate SPY/ATTACK target state."""
    if planned.kind not in ("SPY", "ATTACK") or client is None:
        return None
    tname = game_data.safe_key(planned.target_name) if planned.target_name is not None else ""
    reason = game_data.safe_key(planned.reason) if planned.reason is not None else ""
    coords_tuple = _preflight_cache.extract_target_coords(planned)
    if coords_tuple is None or "free slot" in tname.lower() or "free slot" in reason.lower():
        return None
    t_gal, t_sys, _t_pos, norm_target = coords_tuple
    exp_spacia, exp_owner, known_occ = _lookup_cached_target_expectation(ctx, planned, t_gal, t_sys, norm_target)
    if cmd in ("attack", "spy") and not exp_spacia:
        return None
    origin_err = _check_origin_ships_and_slots(
        ctx, state, planned, ship_key="s10" if planned.kind == "SPY" else "attack"
    )
    if origin_err is not None:
        return build_abort_response(ctx, cmd, planned, state, origin_err, serialize_action_fn=serialize_action_fn)
    now_ts = time.time()
    if planned.kind == "ATTACK" and not exp_spacia and cmd != "attack":
        vp_abort = _check_yellow_attack_view_price_abort_msg(ctx, state, planned, norm_target, now_ts=now_ts)
        if vp_abort is not None:
            return build_abort_response(ctx, cmd, planned, state, vp_abort, serialize_action_fn=serialize_action_fn)
    if planned.kind == "SPY" and not bool(ctx.strategy_config.spy_via_galaxy_bar):
        return None
    if not is_real_client_method(client, "open_galaxy"):
        return None
    if planned.kind == "ATTACK" and exp_spacia:
        latest_spy_ts = _preflight_cache.lookup_spacia_latest_spy_ts(ctx, state, norm_target)
        if latest_spy_ts > 0.0 and 0.0 <= (now_ts - latest_spy_ts) <= SPACIA_FRESH_SPY_SKIP_SECONDS:
            return None

    if planned.kind == "SPY" and (
        len(state.planets) > 1 or not ctx.active_planet_confirmed or state.active_planet_id != planned.planet_id
    ):
        try:
            exec_ctx = ctx.live_executor._ctx
            if ensure_planet_for_spy_preflight(
                exec_ctx, client, state, planned, active_planet_confirmed=ctx.active_planet_confirmed
            ):
                ctx.active_planet_confirmed = True
        except _PREFLIGHT_SWITCH_ERRORS:
            pass

    if planned.kind == "ATTACK":
        cached_hit, cached_slot = _preflight_cache.lookup_cached_system_slot(
            ctx,
            t_gal,
            t_sys,
            norm_target,
            max_age_seconds=ATTACK_PREFLIGHT_CACHE_SECONDS,
            now_ts=now_ts,
        )
        if cached_hit:
            has_live_slots, live_slot = True, cached_slot
        else:
            has_live_slots, live_slot = _fetch_live_galaxy_slot(intel_sync, client, t_gal, t_sys, norm_target)
    else:
        has_live_slots, live_slot = _fetch_live_galaxy_slot(intel_sync, client, t_gal, t_sys, norm_target)

    abort_msg = _validate_live_hostile_slot(
        ctx,
        cmd,
        planned,
        norm_target,
        live_slot,
        has_live_slots=has_live_slots,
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
    """Verify recycler availability, hit-price gate, 30m system reuse, live debris presence, and trim count."""
    if planned.kind != "RECYCLE" or client is None:
        return planned, None
    rec_err = _check_origin_ships_and_slots(ctx, state, planned, ship_key="s11")
    if rec_err is not None:
        return planned, build_abort_response(ctx, cmd, planned, state, rec_err, serialize_action_fn=serialize_action_fn)
    coords_tuple = _preflight_cache.extract_target_coords(planned)
    if coords_tuple is None:
        return planned, None
    t_gal, t_sys, _t_pos, norm_target = coords_tuple
    if cmd != "recycle" and norm_target in extract_in_flight_recycle_coords(state):
        msg = f"Aborted: Recyclers are already in transit to [{norm_target}]."
        return planned, build_abort_response(ctx, cmd, planned, state, msg, serialize_action_fn=serialize_action_fn)
    now_ts = time.time()
    hit_abort = _preflight_cache.check_recycle_hit_price_abort_msg(
        ctx, state, planned, norm_target, t_gal, t_sys, now_ts=now_ts
    )
    if hit_abort is not None:
        return planned, build_abort_response(
            ctx, cmd, planned, state, hit_abort, serialize_action_fn=serialize_action_fn
        )
    if not is_real_client_method(client, "open_galaxy"):
        return planned, None
    cached_hit, cached_slot = _preflight_cache.lookup_cached_system_slot(
        ctx,
        t_gal,
        t_sys,
        norm_target,
        max_age_seconds=RECYCLE_PREFLIGHT_CACHE_SECONDS,
        now_ts=now_ts,
    )
    if cached_hit:
        live_slot = cached_slot
    else:
        qh_blocked, qh_msg = is_quiet_hours_optional_galaxy_hit_blocked(
            ctx, prev_cleared_ts=get_last_gate_cleared_ts(ctx), now_ts=now_ts
        )
        if qh_blocked:
            _LOGGER.info("%s", redact_text(f"[API] {qh_msg}"))
            return planned, build_abort_response(
                ctx, cmd, planned, state, qh_msg, serialize_action_fn=serialize_action_fn
            )
        _, live_slot = _fetch_live_galaxy_slot(intel_sync, client, t_gal, t_sys, norm_target)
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
        planned = _preflight_cache.trim_recycle_action_for_live_debris(state, planned, live_slot)
    return planned, None
