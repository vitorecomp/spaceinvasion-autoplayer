"""Need-based automatic galaxy sweep selection, 10-system/block cap, and own-battle-debris skip."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
import time

from backend.combat.scanner import build_home_galaxy_sweep_targets, resolve_home_galaxy
from backend.combat.sweep_value import (
    RUBBLE_OFF_MIN_AGE_MINUTES,
    colony_systems_for_galaxy,
    select_nearest_stale_systems,
    select_stale_spacia_home_systems,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._event_planet_hunt import (
    EVENT_PLANET_HUNT_HOME_MAX_AGE_MINUTES,
    is_event_planet_hunt_debris_bypass,
)
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, safe_api_int
from backend.runtime.bridge._intel_sectors import (
    get_scanned_systems_for_ctx,
    max_galaxies_for_ctx,
    owned_sweep_galaxies_for_ctx,
)
from backend.runtime.bridge._sweep_dry_run import is_system_stale, scanned_ts_for_system
from backend.runtime.bridge._sweep_format import scaled_sweep_max_age_seconds
from backend.runtime.bridge._sweep_guards import (
    check_sweep_start_preconditions_impl,
    classify_ready_sweep_blocker_for_ctx,
    evaluate_auto_sweep_blocked_locked,
    has_ready_p0_or_p1_action_for_ctx,
    home_block_interval_seconds,
    is_post_gate_sweep_hold_active,
)
from backend.runtime.bridge._targeted_spacia_guard import (
    AUTO_SWEEP_MAX_SYSTEMS_PER_TICK,
    known_spacia_coords_in_galaxy,
    resolve_strategic_sweep_budget,
    targeted_spacia_views_remaining,
)

AUTO_SWEEP_OVERDUE_MULTIPLIER: float = 1.5
AUTO_SWEEP_FILLER_FLOOR_MULTIPLIER: float = 1.5
DEFAULT_GALAXY_BLOCK_MAX_AGE_MINUTES: int = RUBBLE_OFF_MIN_AGE_MINUTES


def galaxy_block_max_age_seconds(ctx: BridgeContext, *, now_ts: float | None = None) -> float:
    """Return effective minimum staleness age (`>=72h` RubbleOFF, `>=12h` RubbleON, `<=6h` Event Hunt)."""
    base_s = scaled_sweep_max_age_seconds(ctx, default_minutes=DEFAULT_GALAXY_BLOCK_MAX_AGE_MINUTES, now_ts=now_ts)
    if is_event_planet_hunt_debris_bypass(ctx, now_ts=now_ts):
        return min(base_s, float(EVENT_PLANET_HUNT_HOME_MAX_AGE_MINUTES * 60))
    return base_s


def _home_galaxy_for_need(ctx: BridgeContext) -> int:
    max_g = max_galaxies_for_ctx(ctx)
    owned = owned_sweep_galaxies_for_ctx(ctx)
    return resolve_home_galaxy(ctx.last_state, max_galaxies=max_g, default_galaxy=owned[0] if owned else 1)


def _resolve_own_battle_debris_systems(
    ctx: BridgeContext,
    *,
    now_ts: float,
    override: Collection[tuple[int, int]] | None,
) -> set[tuple[int, int]]:
    if override is not None:
        return {(int(g), int(s)) for g, s in override}
    if ctx.db is None:
        return set()
    since_ts = now_ts - galaxy_block_max_age_seconds(ctx, now_ts=now_ts)
    try:
        raw_sys = ctx.db.get_recent_own_battle_debris_systems(since_ts=since_ts)
        return {(int(g), int(s)) for g, s in raw_sys}
    except BRIDGE_RUNTIME_ERRORS:
        return set()


def _known_stale_spacia_home_systems(
    ctx: BridgeContext,
    *,
    galaxy: int,
    scanned: Mapping[str, float],
    own_br_sys: Collection[tuple[int, int]],
    now_ts: float,
    require_previously_scanned: bool = False,
) -> list[int]:
    raw_raids = (
        ctx.last_state.raid_targets
        if (ctx.last_state is not None and ctx.last_state.raid_targets)
        else ctx.raid_targets
    )
    raids: list[Mapping[str, object]] = [r for r in (raw_raids or ()) if isinstance(r, Mapping)]
    known_pairs = known_spacia_coords_in_galaxy(ctx, galaxy)
    if known_pairs:
        existing = {
            (galaxy, safe_api_int(str(r.get("coords") or "").split(":")[1], 0))
            for r in raids
            if bool(r.get("is_spacia")) and ":" in str(r.get("coords") or "")
        }
        for g_num, s_num in sorted(known_pairs):
            if g_num == galaxy and (g_num, s_num) not in existing:
                raids.append({"coords": f"{g_num:02d}:{s_num:03d}:01", "is_spacia": True})
    return select_stale_spacia_home_systems(
        state=ctx.last_state,
        raid_targets=raids,
        galaxy=galaxy,
        scanned_systems=scanned,
        own_battle_debris_systems=own_br_sys,
        discovery_max_age_hours=safe_api_int(ctx.strategy_config.discovery_max_scan_age_hours, 24),
        now_ts=now_ts,
        require_previously_scanned=require_previously_scanned,
    )


def select_stale_home_systems_locked(
    ctx: BridgeContext,
    *,
    galaxy: int,
    start_system: int = 1,
    max_count: int,
    now_ts: float,
    age_multiplier: float = 1.0,
    require_previously_scanned: bool = False,
    scanned_systems_override: Mapping[str, float] | None = None,
    own_battle_debris_systems: Collection[tuple[int, int]] | None = None,
) -> list[tuple[int, int]]:
    """Select up to `max_count` stale systems in `galaxy`, prioritizing stale known Spacia first."""
    _ = start_system
    limit = max(0, min(400, int(max_count)))
    if limit <= 0:
        return []
    scanned = scanned_systems_override if scanned_systems_override is not None else get_scanned_systems_for_ctx(ctx)
    own_br_sys = _resolve_own_battle_debris_systems(ctx, now_ts=now_ts, override=own_battle_debris_systems)
    rem_targeted = targeted_spacia_views_remaining(ctx, now_ts=now_ts)[0]
    spacia_limit = min(limit, rem_targeted) if rem_targeted > 0 else 0
    spacia_picks = (
        _known_stale_spacia_home_systems(
            ctx,
            galaxy=galaxy,
            scanned=scanned,
            own_br_sys=own_br_sys,
            now_ts=now_ts,
            require_previously_scanned=require_previously_scanned,
        )[:spacia_limit]
        if spacia_limit > 0
        else []
    )
    chosen = [(galaxy, s) for s in spacia_picks]
    if len(chosen) >= limit:
        return chosen
    spacia_set = (
        set(spacia_picks)
        if rem_targeted > 0
        else {s for g, s in known_spacia_coords_in_galaxy(ctx, galaxy) if g == galaxy}
    )
    cutoff_ts = now_ts - (galaxy_block_max_age_seconds(ctx, now_ts=now_ts) * max(1.0, float(age_multiplier)))
    colony_systems = colony_systems_for_galaxy(ctx.last_state, galaxy)

    def _eligible(sys_num: int) -> bool:
        if sys_num in spacia_set:
            return False
        prev_ts = scanned_ts_for_system(scanned, galaxy, sys_num)
        if prev_ts > 0.0 and (galaxy, sys_num) in own_br_sys:
            return False
        return is_system_stale(
            scanned,
            galaxy,
            sys_num,
            cutoff_ts=cutoff_ts,
            require_previously_scanned=require_previously_scanned,
        )

    rest = select_nearest_stale_systems(
        galaxy=galaxy,
        max_count=limit - len(chosen),
        colony_systems=colony_systems,
        is_eligible_fn=_eligible,
    )
    return [*chosen, *rest]


def has_overdue_home_spacia_systems_locked(
    ctx: BridgeContext,
    *,
    galaxy: int,
    now_ts: float,
    scanned_systems_override: Mapping[str, float] | None = None,
    own_battle_debris_systems: Collection[tuple[int, int]] | None = None,
) -> bool:
    """Return True when previously scanned known Spacia systems in `galaxy` exceed discovery freshness."""
    scanned = scanned_systems_override if scanned_systems_override is not None else get_scanned_systems_for_ctx(ctx)
    own_br_sys = _resolve_own_battle_debris_systems(ctx, now_ts=now_ts, override=own_battle_debris_systems)
    return bool(
        _known_stale_spacia_home_systems(
            ctx,
            galaxy=galaxy,
            scanned=scanned,
            own_br_sys=own_br_sys,
            now_ts=now_ts,
            require_previously_scanned=True,
        )
    )


def has_stale_home_systems_locked(
    ctx: BridgeContext,
    *,
    galaxy: int,
    now_ts: float,
    overdue_only: bool = False,
    scanned_systems_override: Mapping[str, float] | None = None,
    own_battle_debris_systems: Collection[tuple[int, int]] | None = None,
) -> bool:
    """Return True iff at least one system in `galaxy` is stale (or >=1.5x overdue when `overdue_only`)."""
    return bool(
        select_stale_home_systems_locked(
            ctx,
            galaxy=galaxy,
            start_system=1,
            max_count=1,
            now_ts=now_ts,
            age_multiplier=AUTO_SWEEP_FILLER_FLOOR_MULTIPLIER if overdue_only else 1.0,
            require_previously_scanned=overdue_only,
            scanned_systems_override=scanned_systems_override,
            own_battle_debris_systems=own_battle_debris_systems,
        )
    )


def has_overdue_strategic_sweep_locked(
    ctx: BridgeContext,
    sw_state: Mapping[str, object] | None,
    *,
    now_ts: float,
) -> bool:
    """Return True when Strategic sweep is enabled and its last run is >=1.5x max age old."""
    cfg = ctx.strategy_config
    if safe_api_int(cfg.strategic_sweep_budget, 50) <= 0:
        return False
    st: Mapping[str, object] = (
        sw_state
        if sw_state is not None
        else (ctx.db.get_galaxy_sweep_state(now_ts=now_ts) if ctx.db is not None else ctx.galaxy_sweep_mem)
    )
    last_strat_ts = safe_api_float(st.get("last_strategic_sweep_ts"), 0.0)
    if last_strat_ts <= 0.0:
        return False
    strat_iv_s = max(300.0, float(safe_api_int(cfg.strategic_sweep_min_interval_minutes, 60)) * 60.0)
    overdue_s = max(galaxy_block_max_age_seconds(ctx, now_ts=now_ts), strat_iv_s) * AUTO_SWEEP_FILLER_FLOOR_MULTIPLIER
    return (now_ts - last_strat_ts) >= overdue_s


def has_overdue_auto_sweep_locked(
    ctx: BridgeContext,
    *,
    now_ts: float,
    sweep_mode: str | None = None,
    sw_state: Mapping[str, object] | None = None,
) -> bool:
    """Return True when a previously scanned block is >=1.5x the effective `sweep-value` floor old."""
    eff_mode = (sweep_mode or "").strip().lower()
    home_gal = _home_galaxy_for_need(ctx)
    if eff_mode == "inactive_stage0":
        return False
    if eff_mode == "home":
        return has_stale_home_systems_locked(ctx, galaxy=home_gal, now_ts=now_ts, overdue_only=True)
    if eff_mode == "strategic":
        return has_overdue_strategic_sweep_locked(ctx, sw_state, now_ts=now_ts)
    return has_stale_home_systems_locked(
        ctx, galaxy=home_gal, now_ts=now_ts, overdue_only=True
    ) or has_overdue_strategic_sweep_locked(ctx, sw_state, now_ts=now_ts)


def check_auto_sweep_blocked_locked(
    ctx: BridgeContext,
    *,
    is_manual: bool,
    now_ts: float | None = None,
    has_p0_p1_ready_fn: Callable[[], tuple[bool, str]] | None = None,
    sweep_mode: str | None = None,
    sw_state: Mapping[str, object] | None = None,
) -> tuple[bool, str, bool]:
    """Enforce post-gate hold, quiet hours, P0/P1/raid protection, 1.5x filler floor, and anti-chaining."""
    eff_now = float(now_ts) if now_ts is not None else time.time()
    return evaluate_auto_sweep_blocked_locked(
        ctx,
        is_manual=is_manual,
        now_ts=eff_now,
        has_p0_p1_ready_fn=has_p0_p1_ready_fn,
        has_overdue_fn=lambda ts_v: has_overdue_auto_sweep_locked(
            ctx, now_ts=ts_v, sweep_mode=sweep_mode, sw_state=sw_state
        ),
        has_overdue_spacia_fn=lambda ts_v: has_overdue_home_spacia_systems_locked(
            ctx, galaxy=_home_galaxy_for_need(ctx), now_ts=ts_v
        ),
        default_max_age_minutes=DEFAULT_GALAXY_BLOCK_MAX_AGE_MINUTES,
        sweep_mode=sweep_mode,
    )


def resolve_home_sweep_targets_locked(
    ctx: BridgeContext,
    *,
    eff_gal: int,
    eff_start: int,
    pages: int | None,
    is_manual: bool,
    now_ts: float,
    overdue_only: bool = False,
) -> list[tuple[int, int]]:
    """Build manual sequential targets or automatic need-based stale targets (<= 10 systems/block)."""
    block_sz = max(1, min(400, safe_api_int(ctx.strategy_config.home_galaxy_block_size, 50)))
    if not is_manual and pages is None:
        max_take = min(AUTO_SWEEP_MAX_SYSTEMS_PER_TICK, block_sz)
        return select_stale_home_systems_locked(
            ctx,
            galaxy=eff_gal,
            start_system=eff_start,
            max_count=max_take,
            now_ts=now_ts,
            age_multiplier=AUTO_SWEEP_FILLER_FLOOR_MULTIPLIER if overdue_only else 1.0,
            require_previously_scanned=overdue_only,
        )
    rem_in_gal = max(1, 400 - eff_start + 1)
    take_home = max(1, min(400, int(pages))) if pages is not None else min(block_sz, rem_in_gal)
    return build_home_galaxy_sweep_targets(eff_gal, start_system=eff_start, max_galaxies=max_galaxies_for_ctx(ctx))[
        :take_home
    ]


def apply_auto_home_completion_updates(
    ctx: BridgeContext,
    updates: dict[str, object],
    *,
    next_cursor_sys: int,
    pages_scanned: int,
    now_done: float,
    aborted_reason: str | None,
) -> None:
    """Persist cursor and `home_galaxy_block_interval_minutes` pacing after an auto home sweep block."""
    block_iv = home_block_interval_seconds(ctx)
    cooldown_s = max(120.0, block_iv) if aborted_reason else (max(60.0, block_iv) if block_iv > 0.0 else 0.0)
    updates["home_cursor_system"] = 1 if next_cursor_sys > 400 else max(1, int(next_cursor_sys))
    updates["home_pages_done"] = 0
    updates["home_manual_active"] = False
    if pages_scanned > 0:
        updates["last_home_sweep_ts"] = now_done
    updates["next_home_sweep_due_ts"] = round(now_done + cooldown_s, 3)


def check_sweep_start_preconditions(
    ctx: BridgeContext,
    *,
    dry_run: bool,
    is_manual: bool,
    sweep_mode: str | None = None,
    get_state_fn: Callable[..., dict[str, object]],
    has_p0_escape_fn: Callable[[], tuple[bool, str]],
    has_p0_p1_ready_fn: Callable[[], tuple[bool, str]] | None,
) -> dict[str, object] | None:
    """Return early skip payload if CAPTCHA, P0 escape, post-gate hold, quiet hours, or work blocks sweep."""
    return check_sweep_start_preconditions_impl(
        ctx,
        dry_run=dry_run,
        is_manual=is_manual,
        get_state_fn=get_state_fn,
        has_p0_escape_fn=has_p0_escape_fn,
        check_blocked_fn=lambda: check_auto_sweep_blocked_locked(
            ctx,
            is_manual=is_manual,
            has_p0_p1_ready_fn=has_p0_p1_ready_fn,
            sweep_mode=sweep_mode,
        ),
    )


__all__ = [
    "AUTO_SWEEP_FILLER_FLOOR_MULTIPLIER",
    "AUTO_SWEEP_MAX_SYSTEMS_PER_TICK",
    "AUTO_SWEEP_OVERDUE_MULTIPLIER",
    "DEFAULT_GALAXY_BLOCK_MAX_AGE_MINUTES",
    "apply_auto_home_completion_updates",
    "check_auto_sweep_blocked_locked",
    "check_sweep_start_preconditions",
    "classify_ready_sweep_blocker_for_ctx",
    "galaxy_block_max_age_seconds",
    "has_overdue_auto_sweep_locked",
    "has_overdue_home_spacia_systems_locked",
    "has_overdue_strategic_sweep_locked",
    "has_ready_p0_or_p1_action_for_ctx",
    "has_stale_home_systems_locked",
    "home_block_interval_seconds",
    "is_post_gate_sweep_hold_active",
    "resolve_home_sweep_targets_locked",
    "resolve_strategic_sweep_budget",
    "select_stale_home_systems_locked",
]
