"""Post-execution raid-history persistence with estimated one-way arrival timestamps."""

from __future__ import annotations

from collections.abc import Mapping
import re
import time

from backend.combat.flight import estimate_attack_arrival_ts
from backend.core import catalog as game_data
from backend.core.coords import normalize_coords
from backend.core.model import GameState
from backend.core.target_blocks import cant_be_attacked_block_seconds
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._exec_preflight_cache import lookup_attack_target_row
from backend.runtime.bridge._helpers import bounded_api_str, safe_api_float
from backend.runtime.bridge.state_cache import StateCacheService
from backend.session.executor import ExecutionResult

_COORDS_3_RE = re.compile(r"(\d{1,2}:\d{1,3}:\d{1,2})", re.ASCII)


def _is_yellow_inactive_row(row: Mapping[str, object], text_lower: str) -> bool:
    is_spacia = bool(row.get("is_spacia")) or "spacia" in text_lower
    if is_spacia:
        return False
    return bool(
        row.get("is_inactive")
        or game_data.safe_key(row.get("status_color") or "").lower() == "yellow"
        or "inactive" in text_lower
        or "yellow" in text_lower
    )


def sync_target_block_and_debris(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    state: GameState,
    res: ExecutionResult,
) -> None:
    """Persist server-side target cooldown blocks and debris clears observed after fleet execution."""
    tname_f = game_data.safe_key(res.action.target_name) if res.action.target_name is not None else ""
    m_fcoords = _COORDS_3_RE.search(tname_f)
    f_coords = normalize_coords(m_fcoords.group(1)) if m_fcoords else ""
    if f_coords and res.target_cooldown_seconds is not None:
        cd_s = safe_api_float(res.target_cooldown_seconds, 0.0)
        b_reason = bounded_api_str(
            res.target_block_reason or res.message, default="Mission blocked by server protection"
        )
        if cd_s > 0.0:
            if not res.target_is_bash_block:
                t_row = lookup_attack_target_row(ctx, f_coords)
                reason_txt = f"{tname_f} {game_data.safe_key(res.action.reason)}".lower()
                is_yellow = _is_yellow_inactive_row(t_row, reason_txt)
                cd_s = max(cd_s, cant_be_attacked_block_seconds(b_reason, default_seconds=cd_s, is_yellow=is_yellow))
            now_wall = time.time()
            until_ts = round(now_wall + cd_s, 3)
            ctx.target_blocks[f_coords] = (until_ts, b_reason)
            if ctx.db is not None:
                ctx.db.record_target_block(
                    f_coords,
                    blocked_until_ts=until_ts,
                    reason=b_reason,
                    is_bash=bool(res.target_is_bash_block),
                    ts=now_wall,
                )
                state_cache.refresh_raid_targets_locked(limit=100, state_override=state)
            else:
                ctx.raid_targets = state_cache.enrich_raid_targets(ctx.raid_targets)
    if f_coords and res.clear_target_debris:
        ctx.galaxy_debris_amounts.pop(f_coords, None)
        from backend.runtime.bridge._event_planets import clear_special_rubble_for_ctx

        clear_special_rubble_for_ctx(ctx, f_coords)
        if ctx.db is not None:
            ctx.db.set_target_debris(f_coords, False)
            state_cache.refresh_raid_targets_locked(limit=100, state_override=state)
        else:
            updated_rt: list[dict[str, object]] = []
            for r_item in ctx.raid_targets:
                c_item = dict(r_item)
                if normalize_coords(str(c_item.get("coords") or c_item.get("target_coords") or "")) == f_coords:
                    c_item["has_debris"] = False
                updated_rt.append(c_item)
            ctx.raid_targets = tuple(updated_rt)


def record_executed_attack_raid(
    ctx: BridgeContext,
    state_cache: StateCacheService,
    state: GameState,
    res: ExecutionResult,
) -> None:
    """Persist an executed `ATTACK` in `raid_history` with its estimated arrival timestamp."""
    if not (res.executed and res.action.kind == "ATTACK" and ctx.db is not None):
        return
    tname_s = game_data.safe_key(res.action.target_name) if res.action.target_name is not None else ""
    reason_s = game_data.safe_key(res.action.reason) if res.action.reason is not None else ""
    m_coords = _COORDS_3_RE.search(tname_s)
    t_coords = normalize_coords(m_coords.group(1) if m_coords else tname_s)
    reason_l = f"{tname_s} {reason_s}".lower()
    row: Mapping[str, object] = lookup_attack_target_row(ctx, t_coords)
    is_spacia = bool(row.get("is_spacia")) or "spacia" in reason_l
    is_inactive = _is_yellow_inactive_row(row, reason_l)
    orig_atk = normalize_coords(str(res.action.planet_coords or ""))
    if not orig_atk:
        orig_p = next((p for p in state.planets if p.planet_id == res.action.planet_id), None)
        orig_atk = normalize_coords(orig_p.coords or "") if orig_p is not None else ""
    now_atk = time.time()
    est_arr = estimate_attack_arrival_ts(
        orig_atk,
        t_coords,
        f"{res.message} {reason_s}",
        researches=state.researches,
        launch_ts=now_atk,
    )
    # A raid on a Spacia counts toward its 24-hour arrival-indexed limit; one on an inactive player does not.
    ctx.db.record_raid(
        t_coords,
        attacked_ts=now_atk,
        arrival_ts=est_arr,
        is_exempt=is_inactive and not is_spacia,
        outcome=res.message,
    )
    state_cache.refresh_raid_targets_locked(limit=100, state_override=state)


__all__ = ["record_executed_attack_raid", "sync_target_block_and_debris"]
