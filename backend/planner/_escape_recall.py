"""Planner rule emitting P1 `RECALL_FLEET` actions for confirmed recalled-feint P0 escapes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.escape_recall import (
    ESCAPE_RECALL_CONFIRM_HOME_READS,
    PENDING_ESCAPE_RECALLS_META_KEY,
    format_recall_fleet_reason,
)
from backend.core.hostile_alerts import (
    effective_now_ts,
    is_attack_alert_active,
    is_hostile_attack_alert,
    resolve_alert_target_planets,
    resolve_starbase_hub_planet_id,
)
from backend.core.model import GameState, PlannedAction, Resources
from backend.core.standing_save import normalize_escape_ships


def _active_hostile_planet_ids(state: GameState, eff_now: float) -> set[int]:
    """Return planet IDs currently facing an open hostile attack alert (excludes 5m post-impact locks)."""
    hub_id = resolve_starbase_hub_planet_id(state)
    open_pids: set[int] = set()
    for alert in state.fleet_alerts or ():
        if not is_hostile_attack_alert(alert) or not is_attack_alert_active(alert, now_ts=eff_now):
            continue
        open_pids.update(int(p.planet_id) for p in resolve_alert_target_planets(state, alert, hub_planet_id=hub_id))
    return open_pids


def _extract_ready_recalls(state: GameState) -> Sequence[Mapping[str, object]]:
    rs = getattr(state, "raid_stats", None)
    if not isinstance(rs, Mapping):
        return ()
    raw = rs.get(PENDING_ESCAPE_RECALLS_META_KEY)
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return ()
    return [item for item in raw if isinstance(item, Mapping)]


def plan_escape_recall_actions(
    state: GameState,
    cfg: StrategyConfig,
    *,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Emit P1 `RECALL_FLEET` actions for tracked P0 escapes confirmed clear for N=2 valid home reads."""
    entries = _extract_ready_recalls(state)
    if not entries or not state.planets:
        return []
    eff_now = effective_now_ts(state, now_ts=now_ts)
    open_hostile_pids = _active_hostile_planet_ids(state, eff_now)
    by_pid = {int(p.planet_id): p for p in state.planets}
    allow_save = bool(getattr(cfg, "allow_fleetsave", False))
    out: list[PlannedAction] = []
    seen_keys: set[tuple[int, str]] = set()

    for ent in entries:
        if bool(ent.get("recall_attempted", False)):
            continue
        clear_reads = coerce_int(ent.get("clear_valid_home_reads"), 0)
        if clear_reads < ESCAPE_RECALL_CONFIRM_HOME_READS:
            continue
        pid = coerce_int(ent.get("planet_id"), 0)
        if pid <= 0 or pid in open_hostile_pids:
            continue
        resolved_reason = (
            str(ent.get("resolved_reason") or ("recalled" if ent.get("resolved_recalled") else "")).strip().lower()
        )
        arr_ts = coerce_finite_float(ent.get("alert_arrival_ts"), 0.0)
        if resolved_reason != "recalled" and arr_ts > 0.0 and eff_now < arr_ts:
            continue
        planet = by_pid.get(pid)
        if planet is None:
            continue
        flight_id = str(ent.get("flight_id") or "").strip()
        if flight_id and not flight_id.isdigit():
            continue
        origin = normalize_coords(str(ent.get("origin_coords") or planet.coords or ""))
        dest = normalize_coords(str(ent.get("dest_coords") or ""))
        if not origin or not dest:
            continue
        raw_ships = ent.get("ships")
        try:
            ships = normalize_escape_ships(raw_ships)
        except ValueError:
            continue
        # Never recall a starbase-only standing save through the P0 feint auto-recall rule.
        if bool(ent.get("is_standing_save", False)):
            continue
        alert_key = str(ent.get("alert_key") or "").strip()
        launched_ts = coerce_finite_float(ent.get("launched_ts"), 0.0)
        dedup = (pid, flight_id or alert_key)
        if dedup in seen_keys:
            continue
        seen_keys.add(dedup)
        reason = format_recall_fleet_reason(
            flight_id=flight_id,
            origin_coords=origin,
            dest_coords=dest,
            ships=ships,
            alert_key=alert_key,
            launched_ts=launched_ts,
            clear_reads=clear_reads,
            resolved_reason=resolved_reason or "recalled",
        )
        if not allow_save:
            reason = f"{reason} [Hold: allow_fleetsave=false in Config]"
        target_id = int(flight_id) if flight_id.isdigit() else None
        out.append(
            PlannedAction(
                priority="P1",
                kind="RECALL_FLEET",
                planet_id=pid,
                planet_coords=origin,
                target_id=target_id,
                target_level=sum(ships.values()),
                target_name=f"Recall Escape -> {dest}" + (f" (#{flight_id})" if flight_id else ""),
                cost=Resources(),
                missing=Resources(),
                reason=reason,
                executable_now=allow_save,
            )
        )
    return out


__all__ = ["plan_escape_recall_actions"]
