"""Bridge telemetry, hostile-wave history, and starbase escape abort notifications."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import threading
from weakref import WeakKeyDictionary

from backend.combat.cargo import EscapeFlightPlan, plan_escape_flight
from backend.combat.fuel import (
    ESCAPE_FUEL_LOOKAHEAD_META_KEY,
    ESCAPE_FUEL_PAD_FLOOR_META_KEY,
    compute_planet_escape_fuel_floor,
    estimate_escape_fuel_spice,
)
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import extract_escape_resource_weights, resolve_hostile_locked_planet_ids
from backend.core.model import GameState, PlanetState, PlannedAction
from backend.core.standing_save import is_standing_save_reason, parse_escape_ships_note
from backend.core.wave_predict import RECENT_HOSTILE_ALERT_EVENTS_META_KEY
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_int
from backend.runtime.bridge._hostile_lifecycle import HL_LOCK, hl_rt

_LOGGER = logging.getLogger(__name__)
_HIST_LOCK = threading.Lock()
_ALERT_HIST_CACHE: WeakKeyDictionary[BridgeContext, tuple[float, list[dict[str, object]]]] = WeakKeyDictionary()
_HIST_TTL_S: float = 60.0
_HIST_WINDOW_S: float = 7.0 * 86_400.0
_MAX_HIST_EVENTS: int = 60


def invalidate_recent_hostile_alert_cache(ctx: BridgeContext) -> None:
    """Clear the cached hostile-alert cadence history when a new alert arrives."""
    with _HIST_LOCK:
        _ALERT_HIST_CACHE.pop(ctx, None)


def _normalize_db_alert_events(rows: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for row in rows:
        raw_det = row.get("details")
        det: Mapping[str, object] = raw_det if isinstance(raw_det, Mapping) else {}
        ts_val = coerce_finite_float(
            det.get("first_seen_ts") if det.get("first_seen_ts") is not None else row.get("ts"), 0.0
        )
        if ts_val <= 0.0:
            continue
        p_coords = normalize_coords(str(det.get("target_coords") or ""))
        raw_pids = det.get("target_pids")
        pids = (
            [safe_api_int(p, 0) for p in raw_pids]
            if isinstance(raw_pids, Sequence) and not isinstance(raw_pids, (str, bytes))
            else []
        )
        pids = [p for p in pids if p > 0]
        if pids:
            for pid in pids:
                out.append(
                    {
                        "ts": round(ts_val, 3),
                        "first_seen_ts": round(ts_val, 3),
                        "planet_id": pid,
                        "planet_coords": p_coords,
                        "target_coords": p_coords,
                    }
                )
        else:
            out.append(
                {
                    "ts": round(ts_val, 3),
                    "first_seen_ts": round(ts_val, 3),
                    "planet_id": 0,
                    "planet_coords": p_coords,
                    "target_coords": p_coords,
                }
            )
    return out


def collect_recent_hostile_alert_events(
    ctx: BridgeContext,
    *,
    now_ts: float,
) -> list[dict[str, object]]:
    """Collect up to 60 recent hostile alert start timestamps per planet for wave-cadence prediction."""
    eff_now = coerce_finite_float(now_ts, 0.0)
    db_rows: list[dict[str, object]] = []
    with _HIST_LOCK:
        cached = _ALERT_HIST_CACHE.get(ctx)
        cache_fresh = cached is not None and abs(eff_now - cached[0]) <= _HIST_TTL_S
        if cache_fresh and cached is not None:
            db_rows = list(cached[1])
    if not cache_fresh and ctx.db is not None and eff_now > 0.0:
        try:
            raw_ev = ctx.db.get_runtime_events(
                since_ts=max(0.0, eff_now - _HIST_WINDOW_S),
                until_ts=eff_now + 60.0,
                kinds=("hostile_alert_detected",),
                limit=_MAX_HIST_EVENTS,
            )
            db_rows = _normalize_db_alert_events(raw_ev)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to query hostile_alert_detected runtime events", exc_info=True)
            db_rows = []
        with _HIST_LOCK:
            _ALERT_HIST_CACHE[ctx] = (eff_now, list(db_rows))

    merged: list[dict[str, object]] = list(db_rows)
    hl = hl_rt(ctx)
    with HL_LOCK:
        recs = list(hl.active_attacks.values()) + list(hl.pending_battle_checks.values())
    for rec in recs:
        fs = coerce_finite_float(rec.first_seen_ts, 0.0)
        if fs <= 0.0:
            continue
        coords = normalize_coords(str(rec.target_coords or ""))
        if rec.target_pids:
            for pid in rec.target_pids:
                merged.append(
                    {
                        "ts": round(fs, 3),
                        "first_seen_ts": round(fs, 3),
                        "planet_id": int(pid),
                        "planet_coords": coords,
                        "target_coords": coords,
                    }
                )
        else:
            merged.append(
                {
                    "ts": round(fs, 3),
                    "first_seen_ts": round(fs, 3),
                    "planet_id": 0,
                    "planet_coords": coords,
                    "target_coords": coords,
                }
            )

    dedup: dict[tuple[int, int, str], dict[str, object]] = {}
    for ev in merged:
        ts_v = coerce_finite_float(ev.get("ts"), 0.0)
        pid_i = coerce_int(ev.get("planet_id"), 0)
        c_s = str(ev.get("target_coords") or "")
        if ts_v > 0.0:
            dedup[(int(round(ts_v)), pid_i, c_s)] = ev
    ordered = sorted(dedup.values(), key=lambda x: coerce_finite_float(x.get("ts"), 0.0))
    return ordered[-_MAX_HIST_EVENTS:]


def attach_escape_fuel_raid_stats(
    ctx: BridgeContext,
    base_rs: dict[str, object],
    *,
    now_ts: float,
) -> None:
    """Attach escape-fuel config floors, hold reserve, and recent wave anchors to `state.raid_stats`."""
    cfg = ctx.strategy_config
    base_rs[ESCAPE_FUEL_PAD_FLOOR_META_KEY] = max(0, int(cfg.escape_fuel_pad_floor_spice))
    base_rs[ESCAPE_FUEL_LOOKAHEAD_META_KEY] = max(0, min(720, int(cfg.escape_fuel_lookahead_minutes)))
    base_rs["fleet_save_fuel_reserve_spice"] = max(0, int(cfg.fleet_save_fuel_reserve_spice))
    events = collect_recent_hostile_alert_events(ctx, now_ts=now_ts)
    if events:
        base_rs[RECENT_HOSTILE_ALERT_EVENTS_META_KEY] = events
    else:
        base_rs.pop(RECENT_HOSTILE_ALERT_EVENTS_META_KEY, None)


def plan_hostile_escape_preview(
    state: GameState,
    planet: PlanetState,
    cfg: StrategyConfig,
    *,
    now_ts: float,
    dest_coords: str | None = None,
) -> EscapeFlightPlan:
    """Compute a fuel-aware Escape flight preview using real catalog fuel and dynamic pad floor."""
    eff_dest = dest_coords or pick_safe_preview_dest(state, planet, now_ts=now_ts)
    docked_mobile = {
        str(k).strip().lower(): max(0, coerce_int(v, 0))
        for k, v in (planet.ships or {}).items()
        if str(k).strip().lower() != "s9" and coerce_int(v, 0) > 0
    }
    est_fuel = estimate_escape_fuel_spice(
        docked_mobile, origin_coords=planet.coords, dest_coords=eff_dest, researches=state.researches
    )
    pad_floor = compute_planet_escape_fuel_floor(
        state,
        planet,
        cfg,
        now_ts=now_ts,
        dest_coords=eff_dest,
        exclude_ships=docked_mobile,
    ).floor_spice
    hold_resv = max(0, int(cfg.fleet_save_fuel_reserve_spice))
    has_s16 = docked_mobile.get("s16", 0) > 0
    min_launch = est_fuel if has_s16 else None
    return plan_escape_flight(
        planet,
        target_coords=eff_dest,
        fuel_reserve_spice=max(hold_resv, est_fuel),
        pad_fuel_floor_spice=pad_floor,
        researches=state.researches,
        min_launch_fuel_spice=min_launch,
        resource_weights=extract_escape_resource_weights(state),
    )


def pick_safe_preview_dest(state: GameState, planet: PlanetState, *, now_ts: float) -> str:
    from backend.core.hostile_alerts import pick_escape_destination

    locked = resolve_hostile_locked_planet_ids(state, now_ts=now_ts)
    return pick_escape_destination(state, planet, exclude_pids=locked)


def _resolve_escape_origin_ships(
    action: PlannedAction,
    details: Mapping[str, object] | None,
    state: GameState | None,
) -> dict[str, int]:
    raw_det_ships = details.get("ships") if isinstance(details, Mapping) else None
    if isinstance(raw_det_ships, Mapping):
        parsed = {
            str(k).strip().lower(): max(0, coerce_int(v, 0)) for k, v in raw_det_ships.items() if coerce_int(v, 0) > 0
        }
        if parsed:
            return parsed
    if state is not None:
        p_norm = normalize_coords(str(action.planet_coords or ""))
        for planet in state.planets or ():
            if (int(planet.planet_id) == int(action.planet_id) and int(action.planet_id) > 0) or (
                p_norm and normalize_coords(str(planet.coords or "")) == p_norm
            ):
                return {
                    str(k).strip().lower(): max(0, coerce_int(v, 0))
                    for k, v in (planet.ships or {}).items()
                    if coerce_int(v, 0) > 0
                }
    if is_standing_save_reason(action.reason):
        return parse_escape_ships_note(action.reason)
    return {}


def _classify_escape_refusal_bucket(msg_l: str, details: Mapping[str, object] | None) -> str:
    if isinstance(details, Mapping) and isinstance(details.get("fuel_shortfall"), Mapping):
        return "fuel"
    if any(tok in msg_l for tok in ("fuel", "spice", "deuterium", "treibstoff", "missing ")):
        return "fuel"
    if any(tok in msg_l for tok in ("slot", "too many fleets", "nofleet", "fleet slots")):
        return "slots"
    return "abort"


def record_starbase_escape_abort_notification(
    ctx: BridgeContext,
    *,
    cmd: str,
    action: PlannedAction,
    message: str,
    validation_error: str = "",
    executed: bool = False,
    validated: bool = False,
    dry_run: bool = False,
    details: Mapping[str, object] | None = None,
    state: GameState | None = None,
) -> dict[str, object] | None:
    """Emit a deduplicated `error` console notification (never webhook) if starbase escape/save is refused."""
    db = ctx.db
    if db is None or dry_run or executed:
        return None
    kind_s = bounded_api_str(action.kind or cmd, default=cmd).upper()
    if kind_s != "ESCAPE_FLIGHT":
        return None
    eff_state = state if state is not None else ctx.last_state
    ships_map = _resolve_escape_origin_ships(action, details, eff_state)
    s16_cnt = max(0, coerce_int(ships_map.get("s16"), 0))
    if s16_cnt <= 0:
        return None

    msg_s = bounded_api_str(message, default="")
    val_err = bounded_api_str(validation_error, default="")
    pcoords_s = bounded_api_str(action.planet_coords or "", default="")
    tname_s = bounded_api_str(action.target_name or kind_s, default=kind_s)
    bucket = _classify_escape_refusal_bucket(f"{msg_s.lower()} {val_err.lower()}", details)
    loc_key = normalize_coords(pcoords_s) or str(int(action.planet_id))
    is_standing = bool(is_standing_save_reason(action.reason))
    dkey = f"starbase_escape_refused:{loc_key}:{bucket}{':standing' if is_standing else ''}"
    mode_lbl = "standing save" if is_standing else "escape flight"
    title = f"Starbase {mode_lbl} refused at [{pcoords_s or '?'}] ({s16_cnt}x s16)"
    help_prompt = (
        f"{msg_s or val_err} {s16_cnt}x Imperial starbase (s16) remained docked and exposed at "
        f"[{pcoords_s or 'origin'}]. No phone webhook was sent; check fuel/slots in Chrome (:9222)."
    )
    notif_details: dict[str, object] = {
        "command": cmd,
        "executed": executed,
        "validated": validated,
        "validation_error": val_err or None,
        "s16_docked": s16_cnt,
        "bucket": bucket,
        "planet_id": safe_api_int(action.planet_id, 0),
        "standing_save": is_standing,
    }
    sf_raw = details.get("fuel_shortfall") if isinstance(details, Mapping) else None
    if isinstance(sf_raw, Mapping):
        notif_details["fuel_shortfall"] = dict(sf_raw)
    try:
        created = db.create_or_bump_notification(
            title=title,
            message=msg_s or val_err or f"Refused {mode_lbl} while {s16_cnt}x s16 docked.",
            help_prompt=help_prompt,
            severity="error",
            category="escape_starbase_refused",
            action_kind=kind_s,
            planet_coords=pcoords_s,
            target_name=tname_s,
            dedupe_key=dkey,
            details=notif_details,
        )
        return dict(created) if isinstance(created, Mapping) else None
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record starbase escape error notification", exc_info=True)
        return None
