"""P0-escape auto-recall state machine, N=2 clear-home confirmation, and `escape_recalled` event."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from backend.core.coords import normalize_coords
from backend.core.escape_recall import (
    ESCAPE_RECALL_CONFIRM_HOME_READS,
    ESCAPE_RECALL_CONFIRM_MIN_GAP_SECONDS,
)
from backend.core.hostile_alerts import (
    alert_remaining_seconds,
    alert_watch_key,
    is_attack_alert_active,
    is_hostile_attack_alert,
    resolve_alert_target_planets,
    resolve_starbase_hub_planet_id,
)
from backend.core.model import GameState
from backend.core.standing_save import is_standing_save_reason, normalize_escape_ships, parse_escape_ships_note
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._escape_recall_io import (
    ER_LOCK,
    ESCAPE_RECALL_LEDGER_META_KEY,
    TrackedP0Escape,
    entry_to_dict,
    er_rt,
    hydrate_escape_recall_payload,
    mark_escape_attack_landed,
    persist_escape_ledger,
    prune_entries_locked,
    record_escape_recall_outcome,
    serialize_escape_recall_payload,
)
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge._helpers_queue import extract_coords_from_text
from backend.runtime.bridge._hostile_lifecycle import (
    HL_LOCK,
    HostileLifecycleState,
    hl_rt,
    resolve_bridge_now_wall,
)
from backend.session.executor import ExecutionResult

_IMPACT_EDGE_SKEW_S: float = 15.0


def _find_matching_active_attack(
    ctx: BridgeContext,
    state: GameState,
    planet_id: int,
    eff_now: float,
) -> tuple[str, float] | None:
    hl = hl_rt(ctx)
    best: tuple[float, str, float] | None = None
    with HL_LOCK:
        for rec in hl.active_attacks.values():
            if not is_attack_alert_active(rec.alert, now_ts=eff_now):
                continue
            if rec.target_pids and planet_id not in rec.target_pids:
                continue
            arr = rec.arrival_ts if rec.arrival_ts > 0.0 else float("inf")
            cand = (arr, rec.key, rec.arrival_ts)
            if best is None or cand[0] < best[0]:
                best = cand
    if best is not None:
        return best[1], best[2]

    hub_id = resolve_starbase_hub_planet_id(state)
    for alert in state.fleet_alerts or ():
        if not is_hostile_attack_alert(alert) or not is_attack_alert_active(alert, now_ts=eff_now):
            continue
        targets = resolve_alert_target_planets(state, alert, hub_planet_id=hub_id)
        if targets and not any(int(p.planet_id) == planet_id for p in targets):
            continue
        wkey = alert_watch_key(alert)
        arr = safe_api_float(alert.arrival_ts, 0.0)
        if arr <= 0.0:
            rem_s = alert_remaining_seconds(alert, now_ts=eff_now)
            if rem_s is not None and math.isfinite(rem_s) and rem_s > 0.0:
                arr = round(eff_now + rem_s, 3)
        cand = (arr if arr > 0.0 else float("inf"), wkey, arr)
        if best is None or cand[0] < best[0]:
            best = cand
    return (best[1], best[2]) if best is not None else None


def record_p0_escape_launched(
    ctx: BridgeContext,
    state: GameState,
    res: ExecutionResult,
    *,
    now_ts: float | None = None,
) -> TrackedP0Escape | None:
    """Track a live P0 hostile-escape launch so it can be auto-recalled if its alert is recalled."""
    if not (res.executed and not res.dry_run and res.action.kind == "ESCAPE_FLIGHT"):
        return None
    rsn = str(res.action.reason or "")
    if is_standing_save_reason(rsn):
        return None
    if rsn.strip().lower().startswith("api escape_flight command") and res.action.priority != "P0":
        return None
    pid = safe_api_int(res.action.planet_id, 0)
    if pid <= 0:
        return None
    eff_now = resolve_bridge_now_wall(ctx, state, now_ts)
    matched_atk = _find_matching_active_attack(ctx, state, pid, eff_now)
    if matched_atk is None:
        return None
    alert_key, alert_arrival_ts = matched_atk

    det = res.details if isinstance(res.details, Mapping) else {}
    orig = normalize_coords(str(det.get("origin_coords") or res.action.planet_coords or ""))
    dest = normalize_coords(str(det.get("dest_coords") or extract_coords_from_text(res.action.target_name or "") or ""))
    fid = str(det.get("flight_id") or "").strip()
    if fid and not fid.isdigit():
        fid = ""
    raw_ships = det.get("ships") if isinstance(det.get("ships"), Mapping) else parse_escape_ships_note(rsn)
    try:
        ships = normalize_escape_ships(raw_ships)
    except ValueError:
        return None
    if not orig or not dest or not ships:
        return None

    ek = f"{pid}:{fid or alert_key}"
    entry = TrackedP0Escape(
        entry_key=ek,
        alert_key=alert_key,
        alert_arrival_ts=round(float(alert_arrival_ts), 3),
        planet_id=pid,
        origin_coords=orig,
        dest_coords=dest,
        ships=ships,
        flight_id=fid,
        launched_ts=round(eff_now, 3),
    )
    rt = er_rt(ctx)
    with ER_LOCK:
        prune_entries_locked(rt.entries, eff_now)
        rt.entries[ek] = entry
        rt.updated_ts = round(eff_now, 3)
    persist_escape_ledger(ctx, eff_now)
    return entry


def _planet_attack_flags(
    hl: HostileLifecycleState,
    state: GameState,
    planet_id: int,
    eff_now: float,
) -> tuple[bool, str, float]:
    """Return ``(has_active_attack, latest_active_key, max_active_arrival_ts)`` for `planet_id`."""
    has_active = False
    best_key = ""
    max_arr = 0.0
    for rec in hl.active_attacks.values():
        if is_attack_alert_active(rec.alert, now_ts=eff_now) and (not rec.target_pids or planet_id in rec.target_pids):
            if not has_active or rec.arrival_ts >= max_arr:
                best_key = rec.key
                max_arr = max(max_arr, rec.arrival_ts)
            has_active = True
    hub_id = resolve_starbase_hub_planet_id(state)
    for alert in state.fleet_alerts or ():
        if not is_hostile_attack_alert(alert) or not is_attack_alert_active(alert, now_ts=eff_now):
            continue
        targets = resolve_alert_target_planets(state, alert, hub_planet_id=hub_id)
        if not targets or any(int(p.planet_id) == planet_id for p in targets):
            arr = safe_api_float(alert.arrival_ts, 0.0)
            if not has_active or arr >= max_arr:
                best_key = alert_watch_key(alert)
                max_arr = max(max_arr, arr)
            has_active = True
    return has_active, best_key, max_arr


def _advance_entry_on_home_locked(
    ent: TrackedP0Escape,
    *,
    hl: HostileLifecycleState,
    state: GameState,
    fetched_home: bool,
    rec_set: set[str],
    eff_now: float,
) -> tuple[bool, bool]:
    """Return ``(should_drop, changed)`` for one tracked P0 escape entry."""
    has_active, act_key, act_arr = _planet_attack_flags(hl, state, ent.planet_id, eff_now)
    changed = False
    if has_active:
        if ent.clear_valid_home_reads != 0 or ent.last_clear_home_ts != 0.0:
            ent.clear_valid_home_reads = 0
            ent.first_clear_home_ts = 0.0
            ent.last_clear_home_ts = 0.0
            changed = True
        if ent.resolved_reason or ent.resolved_recalled:
            ent.resolved_reason = ""
            ent.resolved_recalled = False
            changed = True
        if act_key and (act_key != ent.alert_key or act_arr > ent.alert_arrival_ts):
            ent.alert_key = act_key
            ent.alert_arrival_ts = round(act_arr, 3)
            changed = True
        return False, changed
    if not fetched_home:
        return False, changed

    impact_window = ent.alert_arrival_ts > 0.0 and eff_now >= (ent.alert_arrival_ts - _IMPACT_EDGE_SKEW_S)
    arrival_passed = ent.alert_arrival_ts > 0.0 and eff_now >= ent.alert_arrival_ts
    if not ent.resolved_reason:
        if ent.alert_key in rec_set and not impact_window:
            ent.resolved_reason = "recalled"
            ent.resolved_recalled = True
            changed = True
        elif arrival_passed:
            ent.resolved_reason = (
                "landed"
                if (ent.alert_key in hl.pending_battle_checks or ent.planet_id in hl.impact_cooldown_until_by_pid)
                else "expired"
            )
            changed = True
        elif ent.alert_arrival_ts <= 0.0 and ent.alert_key in hl.expired_unseen_keys:
            ent.resolved_reason = "expired"
            changed = True
        else:
            return False, changed
    if ent.resolved_reason != "recalled" and ent.alert_arrival_ts > 0.0 and eff_now < ent.alert_arrival_ts:
        return False, changed

    if ent.clear_valid_home_reads == 0:
        ent.clear_valid_home_reads = 1
        ent.first_clear_home_ts = round(eff_now, 3)
        ent.last_clear_home_ts = round(eff_now, 3)
        return False, True
    if (eff_now - ent.last_clear_home_ts) >= ESCAPE_RECALL_CONFIRM_MIN_GAP_SECONDS:
        ent.clear_valid_home_reads += 1
        ent.last_clear_home_ts = round(eff_now, 3)
        return False, True
    return False, changed


def sync_escape_recall_on_home_record(
    ctx: BridgeContext,
    state: GameState,
    *,
    fetched_home: bool,
    recalled_alert_keys: Sequence[str] | set[str] | frozenset[str] = (),
    now_ts: float | None = None,
) -> bool:
    """Advance N=2 consecutive valid home-read confirmation for recalled P0 escapes; drop on impact."""
    eff_now = resolve_bridge_now_wall(ctx, state, now_ts)
    rt = er_rt(ctx)
    hl = hl_rt(ctx)
    rec_set = set(recalled_alert_keys)
    changed = False
    with ER_LOCK:
        if prune_entries_locked(rt.entries, eff_now):
            changed = True
        if not rt.entries:
            return changed
        with HL_LOCK:
            to_drop: list[str] = []
            for ek, ent in rt.entries.items():
                drop_it, ent_ch = _advance_entry_on_home_locked(
                    ent, hl=hl, state=state, fetched_home=fetched_home, rec_set=rec_set, eff_now=eff_now
                )
                if ent_ch:
                    changed = True
                if drop_it:
                    to_drop.append(ek)
            for ek in to_drop:
                rt.entries.pop(ek, None)
        if changed:
            rt.updated_ts = round(eff_now, 3)
    if changed:
        persist_escape_ledger(ctx, eff_now)
    return changed


def has_pending_escape_recall_confirmation(
    ctx: BridgeContext,
    state: GameState | None = None,
    *,
    now_wall: float | None = None,
) -> bool:
    """Return True when a resolved P0 escape is awaiting its 2nd valid `internalHome` confirmation read."""
    eff_now = resolve_bridge_now_wall(ctx, state or ctx.last_state, now_wall)
    rt = er_rt(ctx)
    with ER_LOCK:
        prune_entries_locked(rt.entries, eff_now)
        return any(
            bool(ent.resolved_reason)
            and 0 < ent.clear_valid_home_reads < ESCAPE_RECALL_CONFIRM_HOME_READS
            and (ent.resolved_reason == "recalled" or ent.alert_arrival_ts <= 0.0 or eff_now >= ent.alert_arrival_ts)
            for ent in rt.entries.values()
        )


def get_ready_escape_recalls(
    ctx: BridgeContext,
    state: GameState | None = None,
    *,
    now_ts: float | None = None,
) -> list[dict[str, object]]:
    """Return tracked P0 escapes that passed N=2 clear home reads and are safe to recall."""
    eff_st = state or ctx.last_state
    eff_now = resolve_bridge_now_wall(ctx, eff_st, now_ts)
    rt = er_rt(ctx)
    hl = hl_rt(ctx)
    ready: list[dict[str, object]] = []
    with ER_LOCK:
        prune_entries_locked(rt.entries, eff_now)
        with HL_LOCK:
            for ent in rt.entries.values():
                if not ent.resolved_reason or ent.clear_valid_home_reads < ESCAPE_RECALL_CONFIRM_HOME_READS:
                    continue
                if ent.resolved_reason != "recalled" and ent.alert_arrival_ts > 0.0 and eff_now < ent.alert_arrival_ts:
                    continue
                if eff_st is not None:
                    has_active, _, _ = _planet_attack_flags(hl, eff_st, ent.planet_id, eff_now)
                    if has_active:
                        continue
                ready.append(entry_to_dict(ent))
    ready.sort(key=lambda d: (safe_api_float(d.get("launched_ts"), 0.0), str(d.get("entry_key") or "")))
    return ready


__all__ = [
    "ESCAPE_RECALL_LEDGER_META_KEY",
    "TrackedP0Escape",
    "get_ready_escape_recalls",
    "has_pending_escape_recall_confirmation",
    "hydrate_escape_recall_payload",
    "mark_escape_attack_landed",
    "record_escape_recall_outcome",
    "record_p0_escape_launched",
    "serialize_escape_recall_payload",
    "sync_escape_recall_on_home_record",
]
