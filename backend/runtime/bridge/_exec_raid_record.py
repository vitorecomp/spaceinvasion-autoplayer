"""Post-execution raid-history persistence with estimated one-way arrival timestamps."""

from __future__ import annotations

from collections.abc import Mapping
import re
import time

from backend.combat.flight import estimate_attack_arrival_ts
from backend.core import catalog as game_data
from backend.core.coords import normalize_coords
from backend.core.model import GameState
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._exec_preflight_cache import lookup_attack_target_row
from backend.runtime.bridge.state_cache import StateCacheService
from backend.session.executor import ExecutionResult

_COORDS_3_RE = re.compile(r"(\d{1,2}:\d{1,3}:\d{1,2})", re.ASCII)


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
    is_inactive = bool(
        row.get("is_inactive")
        or game_data.safe_key(row.get("status_color") or "").lower() == "yellow"
        or "inactive" in reason_l
        or "yellow" in reason_l
    )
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


__all__ = ["record_executed_attack_raid"]
