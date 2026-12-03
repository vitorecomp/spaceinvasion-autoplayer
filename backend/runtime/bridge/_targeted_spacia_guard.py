"""Targeted Spacia galaxy-view hourly/daily caps, quiet/probation/open-alert guards, and ledger helpers."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
import re
import time
from typing import Protocol

from backend.core.config import StrategyConfig
from backend.core.hostile_alerts import effective_now_ts, is_attack_alert_active, is_hostile_attack_alert
from backend.core.page_purpose import (
    RANK_ACTION,
    note_targeted_spacia_view,
    page_purpose,
    targeted_spacia_views_since,
    targeted_spacia_views_total,
)
from backend.core.quiet_hours import is_quiet_hours_utc
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._gate_probation import get_ctx_gate_probation_status
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_int
from backend.runtime.bridge._helpers_sig import supports_kwarg
from backend.runtime.bridge._lifecycle_gates import get_last_gate_cleared_ts


class _PersistRuntimeProto(Protocol):
    def persist_runtime_state(self) -> None: ...


TARGETED_SPACIA_PAGE_PURPOSE: str = "targeted_spacia"
AUTO_SWEEP_MAX_SYSTEMS_PER_TICK: int = 10
_POST_GATE_COOLDOWN_S: float = 600.0
_GAL_SYS_RE = re.compile(r"(\d{1,2}):(\d{1,3})", re.ASCII)


def galaxy_scan_config_key(cfg: StrategyConfig) -> tuple[object, ...]:
    """Return comparison tuple of galaxy-sweep settings to invalidate sweep summary on config changes."""
    return (
        cfg.allow_galaxy_scan,
        cfg.galaxy_scan_block_other_actions,
        cfg.home_galaxy_sweeps_per_day,
        cfg.home_galaxy_min_page_delay_seconds,
        cfg.home_galaxy_block_size,
        cfg.home_galaxy_block_interval_minutes,
        cfg.strategic_sweep_budget,
        cfg.strategic_sweep_min_interval_minutes,
        cfg.strategic_sweep_min_spacia,
        cfg.targeted_spacia_sweep_max_views_per_hour,
        cfg.targeted_spacia_sweep_max_views_per_day,
        cfg.targeted_spacia_max_galaxy_delta,
        cfg.galaxy_sweep_pages,
        cfg.galaxy_scan_explore_first,
        cfg.galaxy_scan_refresh_pct,
        cfg.galaxy_scan_all_galaxies,
        cfg.galaxy_scan_near_weight,
        cfg.galaxy_scan_attack_weight,
        cfg.full_boost_enabled,
        cfg.full_events_mode,
    )


def resolve_strategic_sweep_budget(
    ctx: BridgeContext,
    *,
    pages: int | None,
    is_manual: bool,
) -> int | None:
    """Cap automatic Strategic sweeps to at most 10 systems per block while keeping manual runs intact."""
    if pages is not None or is_manual:
        return pages
    cfg_budget = max(0, min(400, safe_api_int(ctx.strategy_config.strategic_sweep_budget, 50)))
    if bool(ctx.strategy_config.full_boost_enabled):
        return cfg_budget
    return min(AUTO_SWEEP_MAX_SYSTEMS_PER_TICK, cfg_budget)


def known_spacia_coords_in_galaxy(ctx: BridgeContext, galaxy: int) -> set[tuple[int, int]]:
    """Return `(galaxy, system)` pairs in `galaxy` currently known to host a Spacia slot."""
    eff_gal = int(galaxy)
    out: set[tuple[int, int]] = set()
    sources = [
        *(ctx.last_state.raid_targets if ctx.last_state is not None and ctx.last_state.raid_targets else ()),
        *(ctx.raid_targets or ()),
    ]
    for raw in sources:
        if not isinstance(raw, Mapping) or not bool(raw.get("is_spacia")):
            continue
        if str(raw.get("status_color") or "").strip().lower() == "free":
            continue
        match = _GAL_SYS_RE.search(str(raw.get("coords") or raw.get("target_coords") or ""))
        if match and int(match.group(1)) == eff_gal:
            out.add((eff_gal, int(match.group(2))))
    if ctx.db is not None:
        try:
            intel = ctx.db.get_galaxy_sector_intel(galaxies=[eff_gal], now_ts=time.time())
            sectors = intel.get("sectors") if isinstance(intel, Mapping) else None
            sec_iter = (
                sectors.values()
                if isinstance(sectors, Mapping)
                else (sectors if isinstance(sectors, Sequence) and not isinstance(sectors, (str, bytes)) else ())
            )
            for sec in sec_iter:
                if not isinstance(sec, Mapping):
                    continue
                if not (bool(sec.get("is_spacia")) or safe_api_int(sec.get("spacia_count"), 0) > 0):
                    continue
                sg = safe_api_int(sec.get("galaxy"), 0)
                ss = safe_api_int(sec.get("system"), 0)
                if sg == eff_gal and 1 <= ss <= 400:
                    out.add((eff_gal, ss))
        except BRIDGE_RUNTIME_ERRORS:
            pass
    return out


def resolve_targeted_strategic_budget(
    ctx: BridgeContext,
    budget: int | None,
    *,
    is_manual: bool,
    now_ts: float | None = None,
) -> int | None:
    """Cap automatic `strategic` batch size by remaining hourly/daily targeted Spacia budget."""
    if is_manual:
        return budget
    cfg_cap = max(0, min(400, safe_api_int(ctx.strategy_config.strategic_sweep_budget, 50)))
    base = cfg_cap if budget is None else max(0, int(budget))
    if bool(ctx.strategy_config.full_boost_enabled):
        return base
    rem = targeted_spacia_views_remaining(ctx, now_ts=now_ts)[0]
    return min(base, rem)


def resolve_strategic_query_params(
    cfg: StrategyConfig,
    *,
    budget_override: int | None = None,
    min_interval_minutes_override: int | None = None,
    min_spacia_override: int | None = None,
) -> tuple[int, int, int, int]:
    """Return bounded `(budget, min_interval_minutes, min_spacia, max_galaxy_delta)` for Strategic plan."""
    budget = max(0, min(400, safe_api_int(budget_override, safe_api_int(cfg.strategic_sweep_budget, 50))))
    min_iv_min = max(
        5,
        min(
            1440,
            safe_api_int(min_interval_minutes_override, safe_api_int(cfg.strategic_sweep_min_interval_minutes, 60)),
        ),
    )
    min_spacia = max(1, min(16, safe_api_int(min_spacia_override, safe_api_int(cfg.strategic_sweep_min_spacia, 1))))
    max_delta = max(0, min(13, safe_api_int(cfg.targeted_spacia_max_galaxy_delta, 1)))
    return budget, min_iv_min, min_spacia, max_delta


def extract_targeted_spacia_sectors(
    eff_mode: str,
    targets: Sequence[tuple[int, int]],
    plan_d: Mapping[str, object],
) -> frozenset[tuple[int, int]]:
    """Build normalized `targeted_spacia_sectors` set for a prepared sweep batch."""
    if eff_mode == "strategic":
        return frozenset(targets)
    raw_tsp = plan_d.get("targeted_spacia_sectors")
    if not isinstance(raw_tsp, Sequence) or isinstance(raw_tsp, (str, bytes)):
        return frozenset()
    return frozenset(
        (safe_api_int(pair[0], 0), safe_api_int(pair[1], 0))
        for pair in raw_tsp
        if isinstance(pair, Sequence) and not isinstance(pair, (str, bytes)) and len(pair) == 2
    )


def has_open_hostile_alert_for_ctx(ctx: BridgeContext, *, now_ts: float | None = None) -> tuple[bool, str]:
    """Return `(True, reason)` when any hostile attack alert is currently active on `ctx`."""
    st = ctx.last_state
    if st is None:
        return False, ""
    eff_now = effective_now_ts(st, now_ts=now_ts)
    for fa in st.fleet_alerts or ():
        if is_hostile_attack_alert(fa) and is_attack_alert_active(fa, now_ts=eff_now):
            return True, "open hostile attack alert"
    return False, ""


def targeted_spacia_views_remaining(
    ctx: BridgeContext,
    *,
    now_ts: float | None = None,
) -> tuple[int, int, int, int, int]:
    """Return `(remaining_allowed, used_hour, cap_hour, used_day, cap_day)` for targeted Spacia views."""
    eff_now = float(now_ts) if now_ts is not None else time.time()
    cfg = ctx.strategy_config
    used_h = targeted_spacia_views_since(eff_now - 3600.0, now_ts=eff_now)
    used_d = targeted_spacia_views_since(eff_now - 86400.0, now_ts=eff_now)
    if bool(cfg.full_boost_enabled):
        cap_h = max(400, safe_api_int(cfg.targeted_spacia_sweep_max_views_per_hour, 12))
        cap_d = max(4000, safe_api_int(cfg.targeted_spacia_sweep_max_views_per_day, 120))
        return 400, used_h, cap_h, used_d, cap_d
    cap_h = max(0, min(120, safe_api_int(cfg.targeted_spacia_sweep_max_views_per_hour, 12)))
    cap_d = max(0, min(600, safe_api_int(cfg.targeted_spacia_sweep_max_views_per_day, 120)))
    rem = min(max(0, cap_h - used_h), max(0, cap_d - used_d))
    return rem, used_h, cap_h, used_d, cap_d


def evaluate_targeted_spacia_blocked_locked(
    ctx: BridgeContext,
    *,
    now_ts: float | None = None,
) -> tuple[bool, str, bool]:
    """Enforce zero targeted Spacia views in quiet hours, gate/boot probation, open alert, or cap."""
    eff_now = float(now_ts) if now_ts is not None else time.time()
    has_alert, alert_rsn = has_open_hostile_alert_for_ctx(ctx, now_ts=eff_now)
    if bool(ctx.strategy_config.full_boost_enabled):
        if has_alert:
            return True, f"Blocked targeted Spacia view ({alert_rsn}).", False
        return False, "", False
    prob = get_ctx_gate_probation_status(ctx, now_ts=eff_now)
    if prob.active:
        win_lbl = "post-boot probation" if (prob.boot_active and not prob.gate_active) else "post-gate probation"
        return (
            True,
            f"Blocked targeted Spacia view during {win_lbl} until {prob.until_hhmm_utc} UTC ({prob.remaining_seconds:.0f}s).",
            True,
        )
    cleared_ts = get_last_gate_cleared_ts(ctx)
    if cleared_ts > 0.0 and 0.0 <= (eff_now - cleared_ts) < _POST_GATE_COOLDOWN_S:
        rem_cd = _POST_GATE_COOLDOWN_S - (eff_now - cleared_ts)
        return True, f"Blocked targeted Spacia view ({rem_cd:.0f}s in 10m post-gate cooldown).", True
    if is_quiet_hours_utc(ctx.strategy_config.operator_quiet_hours_utc, now_ts=eff_now):
        return True, "Blocked targeted Spacia view during operator quiet hours (UTC).", False
    if has_alert:
        return True, f"Blocked targeted Spacia view ({alert_rsn}).", False
    rem, used_h, cap_h, used_d, cap_d = targeted_spacia_views_remaining(ctx, now_ts=eff_now)
    if rem <= 0:
        if used_h >= cap_h:
            return True, f"Targeted Spacia hourly cap reached ({used_h}/{cap_h} views/h).", False
        return True, f"Targeted Spacia daily cap reached ({used_d}/{cap_d} views/d).", False
    return False, "", False


def is_targeted_spacia_step(
    sweep_mode: str,
    targeted_sectors: AbstractSet[tuple[int, int]],
    cur_gal: int,
    cur_sys: int,
) -> bool:
    """Return True when this sweep step is a targeted Spacia refresh view."""
    return sweep_mode == "strategic" or (cur_gal, cur_sys) in targeted_sectors


def is_adjacent_home_arrow_hop(
    sweep_mode: str,
    prev_coords: tuple[int, int] | None,
    cur_gal: int,
    cur_sys: int,
    *,
    max_hop: int = 5,
) -> bool:
    """Allow arrows only for `universe` serpentine walks or contiguous short hops in `home`."""
    if sweep_mode == "universe":
        return True
    if prev_coords is None or prev_coords[0] != cur_gal:
        return False
    prev_s = prev_coords[1]
    if not (1 <= prev_s <= 400 and 1 <= cur_sys <= 400):
        return False
    delta = abs(cur_sys - prev_s)
    return min(delta, 400 - delta) <= max(1, int(max_hop))


@contextmanager
def sweep_step_purpose(is_targeted: bool) -> Iterator[None]:
    """Scope `TARGETED_SPACIA_PAGE_PURPOSE` at `RANK_ACTION` when fetching a targeted Spacia system."""
    if not is_targeted:
        yield
        return
    with page_purpose(TARGETED_SPACIA_PAGE_PURPOSE, rank=RANK_ACTION):
        yield


def record_targeted_spacia_view_if_applicable(
    sweep_mode: str,
    targeted_sectors: AbstractSet[tuple[int, int]],
    page_gal: int,
    page_sys: int,
    *,
    now_ts: float | None = None,
) -> None:
    """Record one rolling targeted Spacia view timestamp if `(page_gal, page_sys)` was targeted."""
    if is_targeted_spacia_step(sweep_mode, targeted_sectors, page_gal, page_sys):
        note_targeted_spacia_view(ts=now_ts)


def persist_if_targeted_views_increased(
    ctx: BridgeContext,
    lifecycle: _PersistRuntimeProto,
    views_before: int,
) -> None:
    """Flush runtime state if targeted Spacia view count rose during an aborted/errored sweep step."""
    if targeted_spacia_views_total() > views_before and ctx.db is not None:
        lifecycle.persist_runtime_state()


def build_sweep_fetch_kwargs(
    fetch_page_fn: Callable[..., object],
    step_idx: int,
    cur_gal: int,
    cur_sys: int,
    priority: str,
    pure_arrows: bool,
    on_intermediate: Callable[[str, int, int], None],
    max_arrow_distance: int | None,
    is_targeted: bool,
) -> dict[str, object]:
    """Assemble optional keyword arguments accepted by a sweep page-fetch callable."""
    kwargs: dict[str, object] = {
        "step_idx": step_idx,
        "cur_gal": cur_gal,
        "cur_sys": cur_sys,
        "priority": priority,
        "pure_arrows": pure_arrows,
        "on_intermediate": on_intermediate,
    }
    if max_arrow_distance is not None and supports_kwarg(fetch_page_fn, "max_arrow_distance"):
        kwargs["max_arrow_distance"] = max_arrow_distance
    if supports_kwarg(fetch_page_fn, "is_targeted"):
        kwargs["is_targeted"] = is_targeted
    return kwargs


__all__ = [
    "AUTO_SWEEP_MAX_SYSTEMS_PER_TICK",
    "TARGETED_SPACIA_PAGE_PURPOSE",
    "build_sweep_fetch_kwargs",
    "evaluate_targeted_spacia_blocked_locked",
    "extract_targeted_spacia_sectors",
    "galaxy_scan_config_key",
    "has_open_hostile_alert_for_ctx",
    "is_adjacent_home_arrow_hop",
    "is_targeted_spacia_step",
    "known_spacia_coords_in_galaxy",
    "persist_if_targeted_views_increased",
    "record_targeted_spacia_view_if_applicable",
    "resolve_strategic_query_params",
    "resolve_strategic_sweep_budget",
    "resolve_targeted_strategic_budget",
    "sweep_step_purpose",
    "targeted_spacia_views_remaining",
]
