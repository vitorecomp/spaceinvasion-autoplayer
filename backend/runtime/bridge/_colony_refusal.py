"""Colonization refusal tracking (`>= max_planets` setting) and 7-day refusal cap."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import re
import time

from backend.core.coords import normalize_coords
from backend.core.model import (
    GameState,
    is_in_flight_fleet_job,
    is_in_flight_raid_colonize_job,
    normalize_planet_type,
)
from backend.core.planet_limit import (
    COLONY_REFUSAL_CAP_TTL_S,
    COLONY_REFUSAL_GRACE_S,
    active_refusal_cap,
    count_normal_planets_owned,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_token_scope import load_meta_json_cached
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, safe_api_int

_LOGGER = logging.getLogger(__name__)
_META_COLONY_REFUSALS = "colony_refusal_state"
_COORDS_RE = re.compile(r"(\d{1,2}:\d{1,3}:\d{1,2})", re.ASCII)


def default_colony_refusal_state() -> dict[str, object]:
    """Return empty persisted colonization refusal tracker state."""
    return {
        "consecutive_refusals": 0,
        "cap_planets": None,
        "cap_set_ts": 0.0,
        "cap_expires_ts": 0.0,
        "pending_flights": [],
    }


def _normalize_pending_flights(raw: object) -> list[dict[str, object]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, object]] = []
    seen_tc: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        tc = normalize_coords(str(item.get("target_coords") or ""))
        if not tc or tc in seen_tc:
            continue
        seen_tc.add(tc)
        arr_raw = item.get("arrival_ts")
        arr_val = safe_api_float(arr_raw, 0.0) if arr_raw is not None and not isinstance(arr_raw, bool) else 0.0
        out.append(
            {
                "target_coords": tc,
                "origin_coords": normalize_coords(str(item.get("origin_coords") or "")),
                "dispatch_ts": max(0.0, safe_api_float(item.get("dispatch_ts"), 0.0)),
                "baseline_normal_count": max(0, safe_api_int(item.get("baseline_normal_count"), 0)),
                "arrival_ts": round(arr_val, 3) if arr_val > 0.0 else None,
                "seen_outbound": bool(item.get("seen_outbound", False)),
            }
        )
    return out


def _load_raw_refusal_state(ctx: BridgeContext) -> dict[str, object]:
    raw: object = ctx.colony_refusal_state
    if ctx.db is not None:
        try:
            loaded = load_meta_json_cached(ctx, _META_COLONY_REFUSALS)
            if isinstance(loaded, Mapping) and loaded:
                raw = loaded
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to load colony_refusal_state from meta", exc_info=True)
    out = default_colony_refusal_state()
    if isinstance(raw, Mapping):
        cap_raw = raw.get("cap_planets")
        cap_val = (
            safe_api_int(cap_raw, 0)
            if cap_raw is not None and not isinstance(cap_raw, bool) and safe_api_int(cap_raw, 0) >= 1
            else None
        )
        out = {
            "consecutive_refusals": max(0, safe_api_int(raw.get("consecutive_refusals"), 0)),
            "cap_planets": cap_val,
            "cap_set_ts": max(0.0, safe_api_float(raw.get("cap_set_ts"), 0.0)),
            "cap_expires_ts": max(0.0, safe_api_float(raw.get("cap_expires_ts"), 0.0)),
            "pending_flights": _normalize_pending_flights(raw.get("pending_flights")),
        }
    return out


def _save_refusal_state(ctx: BridgeContext, state_dict: dict[str, object], *, ts: float) -> None:
    ctx.colony_refusal_state = dict(state_dict)
    if ctx.db is not None:
        try:
            ctx.db.save_meta_json(_META_COLONY_REFUSALS, state_dict, ts=ts)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to persist colony_refusal_state", exc_info=True)


def get_colony_refusal_state(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return persisted colonization refusal state with active (unexpired) cap fields."""
    eff_now = float(now_ts) if now_ts is not None else time.time()
    st = _load_raw_refusal_state(ctx)
    if st.get("cap_planets") is not None and active_refusal_cap(st, now_ts=eff_now) is None:
        st["cap_planets"] = None
        st["cap_set_ts"] = 0.0
        st["cap_expires_ts"] = 0.0
        st["consecutive_refusals"] = 0
        _save_refusal_state(ctx, st, ts=eff_now)
    ctx.colony_refusal_state = dict(st)
    return st


def _extract_outbound_colonize_jobs(state: GameState) -> dict[str, tuple[float, str]]:
    """Return `{target_coords: (arrival_ts, origin_coords)}` for outbound normal Colonize flights."""
    out: dict[str, tuple[float, str]] = {}
    for job in state.active_queues or ():
        if not is_in_flight_fleet_job(job) or is_in_flight_raid_colonize_job(job):
            continue
        name = str(job.name or "").strip()
        detail = str(job.detail or "").strip()
        if "coloniz" not in name.lower():
            continue
        if detail.lower().startswith("returning") or "↩" in name:
            continue
        match = _COORDS_RE.search(name) or _COORDS_RE.search(detail)
        if not match:
            continue
        tc = normalize_coords(match.group(1))
        if not tc:
            continue
        fin = max(0.0, safe_api_float(job.finish_ts, 0.0))
        orig = normalize_coords(str(job.origin_coords or ""))
        prev = out.get(tc)
        if prev is None or fin > prev[0]:
            out[tc] = (fin, orig)
    return out


def track_colony_dispatch_for_refusal_ctx(
    ctx: BridgeContext,
    state: GameState,
    *,
    target_coords: str,
    origin_coords: str = "",
    now_ts: float | None = None,
) -> None:
    """Start tracking a dispatched `COLONIZE` flight when at/above `max_planets` setting."""
    nc = normalize_coords(target_coords)
    if not nc:
        return
    setting_max = max(1, safe_api_int(ctx.strategy_config.max_planets, 11))
    normal_owned = count_normal_planets_owned(state)
    if normal_owned < setting_max:
        return
    wall_now = float(now_ts) if now_ts is not None else time.time()
    st = get_colony_refusal_state(ctx, now_ts=wall_now)
    outbound = _extract_outbound_colonize_jobs(state)
    fin_ts, job_orig = outbound.get(nc, (0.0, ""))
    pending = [f for f in _normalize_pending_flights(st.get("pending_flights")) if f["target_coords"] != nc]
    pending.append(
        {
            "target_coords": nc,
            "origin_coords": normalize_coords(origin_coords or job_orig),
            "dispatch_ts": round(wall_now, 3),
            "baseline_normal_count": normal_owned,
            "arrival_ts": round(fin_ts, 3) if fin_ts > 0.0 else None,
            "seen_outbound": nc in outbound,
        }
    )
    st["pending_flights"] = pending
    _save_refusal_state(ctx, st, ts=wall_now)


def clear_colony_refusals_on_new_planet_for_ctx(
    ctx: BridgeContext,
    new_state: GameState,
    *,
    settled_coords: set[str] | None = None,
    now_ts: float | None = None,
) -> None:
    """Clear consecutive refusal count and settled pending flights when a new colony appears."""
    wall_now = float(now_ts) if now_ts is not None else time.time()
    st = get_colony_refusal_state(ctx, now_ts=wall_now)
    cur_normal = count_normal_planets_owned(new_state)
    cur_coords = {
        nc
        for p in new_state.planets
        if normalize_planet_type(p) == "normal" and (nc := normalize_coords(str(p.coords or "")))
    }
    settled_all = set(settled_coords or ()) | cur_coords
    prev_pending = _normalize_pending_flights(st.get("pending_flights"))
    pending = [
        f
        for f in prev_pending
        if str(f["target_coords"]) not in settled_all and cur_normal <= safe_api_int(f.get("baseline_normal_count"), 0)
    ]
    changed = safe_api_int(st.get("consecutive_refusals"), 0) != 0 or len(pending) != len(prev_pending)
    st["consecutive_refusals"] = 0
    st["pending_flights"] = pending
    cap_p = st.get("cap_planets")
    if cap_p is not None and not isinstance(cap_p, bool) and cur_normal > safe_api_int(cap_p, 0):
        st["cap_planets"] = None
        st["cap_set_ts"] = 0.0
        st["cap_expires_ts"] = 0.0
        changed = True
    if changed:
        _save_refusal_state(ctx, st, ts=wall_now)


def _select_arrival_clock(arr_ts: float, wall_now: float, state: GameState, explicit_now: float | None) -> float:
    if explicit_now is not None:
        return explicit_now
    st_ts = safe_api_float(state.timestamp, 0.0)
    if st_ts > 0.0 and abs(arr_ts - st_ts) < 30.0 * 86400.0 and abs(wall_now - st_ts) > 86400.0:
        return st_ts
    return wall_now


def _record_single_refusal(
    ctx: BridgeContext,
    st: dict[str, object],
    *,
    tc: str,
    origin_coords: str,
    arr_ts: float,
    cur_normal: int,
    min_fields: int,
    wall_now: float,
) -> None:
    consec = safe_api_int(st.get("consecutive_refusals"), 0) + 1
    st["consecutive_refusals"] = consec
    if ctx.db is not None:
        try:
            ctx.db.record_colony_attempt(
                target_coords=tc,
                event_type="refused",
                origin_coords=origin_coords,
                min_fields_target=min_fields,
                status_message=f"Colonization refused at planet limit ({cur_normal} normal planets owned)",
                details={
                    "source": "refusal_tracker",
                    "consecutive_refusals": consec,
                    "normal_owned": cur_normal,
                    "arrival_ts": arr_ts,
                },
            )
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to record colony refusal for %s", tc, exc_info=True)
    if consec < 2:
        return
    was_capped = active_refusal_cap(st, now_ts=wall_now) == cur_normal
    st["cap_planets"] = cur_normal
    st["cap_set_ts"] = round(wall_now, 3)
    st["cap_expires_ts"] = round(wall_now + COLONY_REFUSAL_CAP_TTL_S, 3)
    if ctx.db is not None and not was_capped:
        try:
            ctx.db.create_or_bump_notification(
                title=f"Colonization capped at {cur_normal} planets (7 days)",
                message=(
                    f"Two consecutive colonization flights ended with no new planet while owning "
                    f"{cur_normal} normal planets. Effective max_planets is capped at {cur_normal} for 7 days."
                ),
                help_prompt=(
                    "Wait for more planet slots or raise/check universe planet capacity before colonizing again."
                ),
                severity="warning",
                category="planet_limit",
                action_kind="COLONIZE",
                planet_coords=tc,
                dedupe_key="planet_limit:refusal_cap",
                details={"cap_planets": cur_normal, "consecutive_refusals": consec, "expires_ts": st["cap_expires_ts"]},
                ts=wall_now,
            )
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to raise planet_limit refusal notification", exc_info=True)


def evaluate_colony_refusals_for_ctx(
    ctx: BridgeContext,
    state: GameState,
    *,
    now_ts: float | None = None,
) -> int:
    """Update outbound colonize tracking and detect refused colonization flights."""
    wall_now = float(now_ts) if now_ts is not None else time.time()
    st = get_colony_refusal_state(ctx, now_ts=wall_now)
    setting_max = max(1, safe_api_int(ctx.strategy_config.max_planets, 11))
    min_fields = max(50, safe_api_int(ctx.strategy_config.min_colony_fields, 300))
    cur_normal = count_normal_planets_owned(state)
    cur_coords = {
        nc
        for p in state.planets
        if normalize_planet_type(p) == "normal" and (nc := normalize_coords(str(p.coords or "")))
    }
    outbound = _extract_outbound_colonize_jobs(state)
    pending = _normalize_pending_flights(st.get("pending_flights"))
    known_tc = {str(f["target_coords"]) for f in pending}
    dirty = False

    if cur_normal >= setting_max:
        for tc, (fin_ts, orig_c) in sorted(outbound.items()):
            if tc in known_tc:
                continue
            pending.append(
                {
                    "target_coords": tc,
                    "origin_coords": orig_c,
                    "dispatch_ts": round(wall_now, 3),
                    "baseline_normal_count": cur_normal,
                    "arrival_ts": round(fin_ts, 3) if fin_ts > 0.0 else None,
                    "seen_outbound": True,
                }
            )
            known_tc.add(tc)
            dirty = True

    refusals_added = 0
    kept_pending: list[dict[str, object]] = []
    for flight in sorted(pending, key=lambda x: safe_api_float(x.get("arrival_ts"), 0.0)):
        tc = str(flight["target_coords"])
        base_n = safe_api_int(flight.get("baseline_normal_count"), cur_normal)
        if tc in outbound:
            fin_ts, orig_c = outbound[tc]
            if fin_ts > 0.0 and flight.get("arrival_ts") != round(fin_ts, 3):
                flight["arrival_ts"] = round(fin_ts, 3)
                dirty = True
            if orig_c and not flight.get("origin_coords"):
                flight["origin_coords"] = orig_c
                dirty = True
            if not flight.get("seen_outbound"):
                flight["seen_outbound"] = True
                dirty = True
            kept_pending.append(flight)
            continue

        if tc in cur_coords or cur_normal > base_n:
            if safe_api_int(st.get("consecutive_refusals"), 0) != 0:
                st["consecutive_refusals"] = 0
            dirty = True
            continue

        arr_raw = flight.get("arrival_ts")
        arr_ts = safe_api_float(arr_raw, 0.0) if arr_raw is not None and not isinstance(arr_raw, bool) else 0.0
        if arr_ts <= 0.0:
            disp_ts = safe_api_float(flight.get("dispatch_ts"), 0.0)
            if disp_ts <= 0.0 or (wall_now - disp_ts) <= 86400.0:
                kept_pending.append(flight)
            else:
                dirty = True
            continue

        eval_now = _select_arrival_clock(arr_ts, wall_now, state, now_ts)
        if eval_now <= arr_ts + COLONY_REFUSAL_GRACE_S:
            kept_pending.append(flight)
            continue

        dirty = True
        refusals_added += 1
        _record_single_refusal(
            ctx,
            st,
            tc=tc,
            origin_coords=str(flight.get("origin_coords") or ""),
            arr_ts=arr_ts,
            cur_normal=cur_normal,
            min_fields=min_fields,
            wall_now=wall_now,
        )

    st["pending_flights"] = kept_pending
    if dirty:
        _save_refusal_state(ctx, st, ts=wall_now)
        if refusals_added > 0:
            ctx.invalidate_dashboard_cache()
    return refusals_added
