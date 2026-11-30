"""Preflight hygiene checks (AZ, newbie, fleet slots, bash, un-ingested/60m SPY cooldown)."""

from __future__ import annotations

from collections.abc import Mapping
import time

from backend.combat.raid_risk import is_raid_risk_reason
from backend.combat.specs import BASE_ACTIVE_ATTACKS_24H, spacia_attack_limit_for_specs
from backend.core import catalog as game_data
from backend.core.coords import normalize_coords
from backend.core.model import GameState, PlannedAction, extract_in_flight_spy_coords
from backend.core.spy_hygiene import (
    check_hostile_target_precheck,
    check_spy_probe_hygiene,
)
from backend.core.target_blocks import is_attack_zone_reason, is_cant_be_attacked_reason, is_target_cant_attack_blocked
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._exec_preflight_cache import (
    extract_target_coords,
    lookup_attack_target_row,
)
from backend.runtime.bridge._exec_preflight_hostile import lookup_cached_target_expectation
from backend.runtime.bridge._exec_preflight_slots import get_live_spy_launch_map
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge._raid_risk import resolve_effective_target_block


def _resolve_target_meta(
    target_row: Mapping[str, object] | None,
    eff_slot: Mapping[str, object] | None,
    *,
    default_is_spacia: bool = False,
) -> tuple[Mapping[str, object], Mapping[str, object], bool, bool, str, int | None, str, str]:
    row = target_row or {}
    slot = eff_slot if eff_slot is not None else row
    is_spacia = bool(slot.get("is_spacia", row.get("is_spacia", default_is_spacia)))
    status_color = game_data.safe_key(slot.get("status_color") or row.get("status_color") or "").strip().lower()
    is_inactive = bool(slot.get("is_inactive", row.get("is_inactive", False)) or status_color == "yellow")
    raw_pts = slot.get("points") if slot.get("points") is not None else row.get("points")
    tgt_pts = safe_api_int(raw_pts, -1) if raw_pts is not None else None
    if tgt_pts is not None and tgt_pts < 0:
        tgt_pts = None
    owner = game_data.safe_key(slot.get("owner") or row.get("owner") or "").strip()
    pname = game_data.safe_key(slot.get("planet_name") or slot.get("name") or row.get("planet_name") or "").strip()
    return row, slot, is_inactive, is_spacia, status_color, tgt_pts, owner, pname


def check_target_points_and_az_abort_msg(
    state: GameState,
    *,
    kind: str,
    norm_target: str,
    target_row: Mapping[str, object] | None,
    eff_slot: Mapping[str, object] | None,
    default_is_spacia: bool = False,
    known_slot: bool = False,
) -> str | None:
    """Return a pre-dispatch abort message if protected status color, newbie shield, or AZ range fails."""
    _row, _slot, is_inactive, is_spacia, status_color, tgt_pts, owner, pname = _resolve_target_meta(
        target_row, eff_slot, default_is_spacia=default_is_spacia
    )
    own_pts = int(state.account_points) if state.account_points is not None and state.account_points >= 0 else None
    reason = check_hostile_target_precheck(
        kind=kind,
        target_coords=norm_target,
        own_newbie_protection=bool(state.newbie_protection),
        own_points=own_pts,
        target_status_color=status_color,
        target_is_inactive=is_inactive,
        target_is_spacia=is_spacia,
        target_points=tgt_pts,
        target_owner=owner,
        target_planet_name=pname,
        known_slot=known_slot,
    )
    if reason is not None:
        return f"Aborted before internalFleet: {reason}."
    return None


def _lookup_freshest_slot_and_row(
    ctx: BridgeContext,
    state: GameState,
    t_gal: int,
    t_sys: int,
    norm_target: str,
) -> tuple[Mapping[str, object] | None, Mapping[str, object] | None, bool]:
    state_row: Mapping[str, object] | None = next(
        (
            r
            for r in (state.raid_targets or ())
            if isinstance(r, Mapping)
            and normalize_coords(str(r.get("coords") or r.get("target_coords") or "")) == norm_target
        ),
        None,
    )
    target_row: Mapping[str, object] | None = state_row or lookup_attack_target_row(ctx, norm_target) or None
    gs_slot: Mapping[str, object] | None = None
    if ctx.db is not None:
        sys_slots = ctx.db.get_galaxy_slots(galaxy=t_gal, system=t_sys, limit=20)
        gs_slot = next(
            (
                s
                for s in sys_slots
                if isinstance(s, Mapping) and normalize_coords(str(s.get("coords") or "")) == norm_target
            ),
            None,
        )
    if gs_slot is None:
        entry = ctx.preflight_galaxy_system_cache.get((int(t_gal), int(t_sys)))
        if entry is not None:
            scan_ts, slots = entry
            matched = next((s for s in slots if normalize_coords(s.coords) == norm_target), None)
            if matched is not None:
                gs_slot = {
                    "coords": norm_target,
                    "planet_name": matched.name,
                    "owner": matched.owner,
                    "status_color": matched.status_color,
                    "is_spacia": bool(matched.is_spacia),
                    "is_inactive": matched.status_color == "yellow",
                    "last_scanned_ts": float(scan_ts),
                }
    known_slot = gs_slot is not None
    eff_slot = (
        gs_slot
        if (
            gs_slot is not None
            and safe_api_float(gs_slot.get("last_scanned_ts", 0.0))
            >= safe_api_float((target_row or {}).get("last_scanned_ts", 0.0))
        )
        else target_row
    )
    return target_row, eff_slot, known_slot


def _check_block_or_bash_abort_msg(
    ctx: BridgeContext,
    state: GameState,
    *,
    kind: str,
    norm_target: str,
    target_row: Mapping[str, object] | None,
    eff_slot: Mapping[str, object] | None,
    is_inactive: bool,
    is_spacia: bool,
    is_free_target: bool,
    now_ts: float,
) -> str | None:
    row = target_row or {}
    slot = eff_slot if eff_slot is not None else row
    blocked_until, block_reason = resolve_effective_target_block(
        ctx, kind=kind, norm_target=norm_target, target_row=target_row
    )
    last_blocked_ts = safe_api_float(row.get("last_blocked_ts", 0.0))
    eff_scan_ts = max(safe_api_float(row.get("last_scanned_ts", 0.0)), safe_api_float(slot.get("last_scanned_ts", 0.0)))
    ignore_cant_attack = kind == "SPY" and is_free_target and is_cant_be_attacked_reason(block_reason)
    if not ignore_cant_attack and is_target_cant_attack_blocked(
        blocked_until_ts=blocked_until,
        block_reason=block_reason,
        last_blocked_ts=last_blocked_ts,
        last_scanned_ts=eff_scan_ts,
        status_color=slot.get("status_color", ""),
        owner=slot.get("owner", ""),
        is_spacia=slot.get("is_spacia", is_spacia),
        now_ts=now_ts,
    ):
        if is_raid_risk_reason(block_reason):
            return f"Aborted before internalFleet: target {norm_target} held by raid risk ({block_reason})."
        if is_cant_be_attacked_reason(block_reason):
            return (
                f"Aborted before internalFleet: target {norm_target} is blocked ('can't be attacked'; protected) "
                "until a newer galaxy scan shows an attackable owner."
            )
        rem_cd = max(0.0, blocked_until - now_ts)
        if is_attack_zone_reason(block_reason):
            return f"Aborted before internalFleet: target {norm_target} outside attack zone ({rem_cd:.0f}s cooldown remaining)."
        if "bash" in block_reason.lower():
            return f"Aborted before internalFleet: target {norm_target} is bashed ({rem_cd:.0f}s cooldown remaining)."
        return f"Aborted before internalFleet: target {norm_target} is protected on cooldown ({rem_cd:.0f}s remaining)."
    if is_free_target:
        return None
    spacia_limit = spacia_attack_limit_for_specs(state.specs)
    limit_24h = spacia_limit if is_spacia else BASE_ACTIVE_ATTACKS_24H
    if ctx.db is None:
        return None
    own_coords = {normalize_coords(p.coords) for p in state.planets if p.coords}
    try:
        bash = ctx.db.load_bash_tracker(
            spacia_max_24h=spacia_limit,
            active_queues=state.active_queues,
            own_coords=own_coords,
        )
    except AttributeError:
        return None
    if not bash.can_attack(norm_target, is_inactive=is_inactive, is_spacia=is_spacia, timestamp=now_ts):
        until_cd = bash.next_slot_opens_ts(norm_target, is_inactive=is_inactive, is_spacia=is_spacia, timestamp=now_ts)
        rem_cd = max(0.0, until_cd - now_ts) if until_cd > 0.0 else 0.0
        cd_note = f" ({rem_cd:.0f}s cooldown remaining)" if rem_cd > 0.0 else ""
        return (
            f"Aborted before internalFleet: BashTracker {limit_24h}/24h limit reached "
            f"for {norm_target} (bashed{cd_note})."
        )
    return None


def _last_spy_launch_ts_for_target(ctx: BridgeContext, state: GameState, norm_target: str, *, now_ts: float) -> float:
    best = float(get_live_spy_launch_map(ctx).get(norm_target, 0.0))
    rs = state.raid_stats if isinstance(state.raid_stats, Mapping) else {}
    hyg = rs.get("spy_hygiene")
    if isinstance(hyg, Mapping) and isinstance(rmap := hyg.get("recent_spy_launches"), Mapping):
        best = max(best, safe_api_float(rmap.get(norm_target, 0.0)))
    if ctx.db is not None:
        try:
            db_map = ctx.db.get_recent_spy_launches(now_ts=now_ts)
        except AttributeError:
            db_map = None
        if isinstance(db_map, Mapping):
            best = max(best, safe_api_float(db_map.get(norm_target, 0.0)))
    return best


def check_hostile_preflight_abort_msg(
    ctx: BridgeContext,
    cmd: str,
    state: GameState,
    planned: PlannedAction,
    *,
    now_ts: float | None = None,
    check_probe_hygiene: bool = True,
) -> str | None:
    """Return a preflight abort reason before `internalGalaxy`/`internalFleet` for `SPY` and `ATTACK`."""
    del cmd
    if planned.kind not in ("SPY", "ATTACK"):
        return None
    coords_tuple = extract_target_coords(planned)
    if coords_tuple is None:
        return None
    t_gal, t_sys, _t_pos, norm_target = coords_tuple
    tname = game_data.safe_key(planned.target_name) if planned.target_name is not None else ""
    reason = game_data.safe_key(planned.reason) if planned.reason is not None else ""
    is_free_hint = "free slot" in tname.lower() or "free slot" in reason.lower()
    exp_spacia, _exp_owner, _known_occ = lookup_cached_target_expectation(ctx, planned, t_gal, t_sys, norm_target)
    target_row, eff_slot, known_slot = _lookup_freshest_slot_and_row(ctx, state, t_gal, t_sys, norm_target)
    row, slot, is_inactive, is_spacia, status_color, _tgt_pts, owner, pname = _resolve_target_meta(
        target_row, eff_slot, default_is_spacia=exp_spacia
    )
    is_free_target = is_free_hint or (
        not is_spacia and ((status_color == "free") or (known_slot and not owner and not pname))
    )
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()

    blk_abort = _check_block_or_bash_abort_msg(
        ctx,
        state,
        kind=planned.kind,
        norm_target=norm_target,
        target_row=target_row,
        eff_slot=eff_slot,
        is_inactive=is_inactive,
        is_spacia=is_spacia,
        is_free_target=is_free_target,
        now_ts=eff_now,
    )
    if blk_abort is not None:
        return blk_abort

    if not (planned.kind == "SPY" and is_free_hint):
        az_abort = check_target_points_and_az_abort_msg(
            state,
            kind=planned.kind,
            norm_target=norm_target,
            target_row=target_row,
            eff_slot=eff_slot,
            default_is_spacia=is_spacia,
            known_slot=known_slot,
        )
        if az_abort is not None:
            return az_abort

    if planned.kind == "SPY" and check_probe_hygiene:
        last_spied = max(
            safe_api_float(row.get("last_spied_ts", 0.0)),
            safe_api_float(slot.get("last_spied_ts", 0.0)),
        )
        last_launch = _last_spy_launch_ts_for_target(ctx, state, norm_target, now_ts=eff_now)
        in_flight = norm_target in extract_in_flight_spy_coords(state)
        probe_err = check_spy_probe_hygiene(
            coords=norm_target,
            in_flight=in_flight,
            last_spied_ts=last_spied,
            last_spy_launch_ts=last_launch,
            now_ts=eff_now,
        )
        if probe_err is not None:
            return f"Aborted before internalFleet: {probe_err}."
    return None


__all__ = [
    "check_hostile_preflight_abort_msg",
    "check_target_points_and_az_abort_msg",
]
