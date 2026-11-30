"""Per-planet 10-minute page freshness and home-page refresh throttling for state reads."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import math
import threading
import time
from weakref import WeakKeyDictionary

from backend.core.hostile_alerts import (
    empire_has_starbases,
    is_attack_alert_active,
    is_enemy_spy_alert,
    is_hostile_attack_alert,
)
from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.model import GameState
from backend.core.research_queue_state import (
    has_active_research_jobs,
    is_queue_job_finished,
)
from backend.core.research_queue_state import (
    has_matured_research_queue as has_matured_research_queue_state,
)
from backend.core.standing_save_priority import (
    extract_standing_save_queue_eta,
    has_matured_non_standing_fleet_queue,
    standing_save_enabled_in_config,
)
from backend.planner import research_program
from backend.planner._spy_safety_research import spy_safety_research_needed
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._escape_recall import has_pending_escape_recall_confirmation
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge._hostile_battle_events import has_due_hostile_battle_sync
from backend.runtime.bridge._hostile_lifecycle import is_enemy_spy_watch_active, resolve_bridge_now_wall

PLANET_REFRESH_COOLDOWN_SECONDS: float = 600.0
HOME_REFRESH_COOLDOWN_SECONDS: float = 600.0
HOME_STARBASE_REFRESH_COOLDOWN_SECONDS: float = 300.0
HOME_SPY_WATCH_REFRESH_SECONDS: float = 60.0
HOME_ALERT_REFRESH_SECONDS: float = 30.0


def home_refresh_cooldown_seconds(state: GameState | None, *, spy_watch_active: bool = False) -> float:
    """Return ``internalHome`` cooldown (30s attack, 60s enemy SPY 2h watch, 5m starbases, 10m normal)."""
    if state is not None and any(is_hostile_attack_alert(fa) for fa in (state.fleet_alerts or ())):
        return HOME_ALERT_REFRESH_SECONDS
    if spy_watch_active or (state is not None and any(is_enemy_spy_alert(fa) for fa in (state.fleet_alerts or ()))):
        return HOME_SPY_WATCH_REFRESH_SECONDS
    if empire_has_starbases(state):
        return HOME_STARBASE_REFRESH_COOLDOWN_SECONDS
    return HOME_REFRESH_COOLDOWN_SECONDS


@dataclass
class _StateFreshnessRuntime:
    planet_last_page_at: dict[int, float] = field(default_factory=dict)


_FRESH_LOCK = threading.Lock()
_FRESH_BY_CTX: WeakKeyDictionary[BridgeContext, _StateFreshnessRuntime] = WeakKeyDictionary()


def _fresh_rt(ctx: BridgeContext) -> _StateFreshnessRuntime:
    with _FRESH_LOCK:
        rt = _FRESH_BY_CTX.get(ctx)
        if rt is None:
            rt = _StateFreshnessRuntime()
            _FRESH_BY_CTX[ctx] = rt
        return rt


def note_planet_page_seen(
    ctx: BridgeContext,
    planet_id: int | None,
    *,
    now_mono: float | None = None,
) -> None:
    """Stamp monotonic time when `planet_id` had any live page loaded or action executed."""
    pid = safe_api_int(planet_id, 0)
    if pid <= 0:
        return
    now = time.monotonic() if now_mono is None else float(now_mono)
    rt = _fresh_rt(ctx)
    with _FRESH_LOCK:
        rt.planet_last_page_at[pid] = now


def clear_planet_page_freshness(ctx: BridgeContext, planet_id: int | None = None) -> None:
    """Clear per-planet freshness stamps (single planet or all planets)."""
    rt = _fresh_rt(ctx)
    with _FRESH_LOCK:
        if planet_id is None:
            rt.planet_last_page_at.clear()
        else:
            rt.planet_last_page_at.pop(safe_api_int(planet_id, 0), None)


def planet_last_page_at(ctx: BridgeContext, planet_id: int | None) -> float:
    """Return last monotonic page timestamp for `planet_id`, or 0.0 if unseen."""
    pid = safe_api_int(planet_id, 0)
    if pid <= 0:
        return 0.0
    rt = _fresh_rt(ctx)
    with _FRESH_LOCK:
        return float(rt.planet_last_page_at.get(pid, 0.0))


def is_planet_page_fresh(
    ctx: BridgeContext,
    planet_id: int | None,
    *,
    now_mono: float | None = None,
    max_age_seconds: float = PLANET_REFRESH_COOLDOWN_SECONDS,
) -> bool:
    """Return True if `planet_id` had any live page within the last `max_age_seconds` (default 10 min)."""
    last_ts = planet_last_page_at(ctx, planet_id)
    if last_ts <= 0.0:
        return False
    now = time.monotonic() if now_mono is None else float(now_mono)
    return (now - last_ts) < max_age_seconds


def should_fetch_planet_buildings(
    ctx: BridgeContext,
    *,
    include_buildings: bool,
    now_mono: float,
) -> bool:
    """Return False when `include_buildings=False` or active planet had any page in the last 10 minutes."""
    if not include_buildings:
        return False
    st = ctx.last_state
    if st is None or ctx.last_snapshot_at < 0.0:
        return True
    active = st.active_planet()
    if active is None or not active.building_offers:
        return True
    return not is_planet_page_fresh(ctx, active.planet_id, now_mono=now_mono)


def has_matured_fleet_queue(state: GameState | None, *, now_wall: float) -> bool:
    """Return True when any in-flight `fleet` queue job on `state` has reached its arrival time."""
    if state is None or now_wall <= 0.0:
        return False
    for job in state.active_queues or ():
        if str(job.category or "").strip().lower() != "fleet":
            continue
        fin = job.finish_ts
        if isinstance(fin, (int, float)) and not isinstance(fin, bool) and fin > 0.0 and fin <= now_wall:
            return True
    return False


def should_fetch_home_page(
    ctx: BridgeContext,
    *,
    now_mono: float,
    now_wall: float | None = None,
) -> bool:
    """Return False when cached `internalHome` is fresh (30s alert, 5m starbases, 10m normal)."""
    st = ctx.last_state
    if st is None or ctx.last_snapshot_at < 0.0 or not ctx.last_home_fetched or ctx.last_home_at is None:
        return True
    age = now_mono - ctx.last_home_at
    wall = resolve_bridge_now_wall(ctx, st, now_wall)
    use_hub_standing = standing_save_enabled_in_config(ctx.strategy_config) and not has_active_hostile_attack(st)
    matured_fleet = (
        has_matured_non_standing_fleet_queue(st, now_wall=wall)
        if use_hub_standing
        else has_matured_fleet_queue(st, now_wall=wall)
    )
    if has_due_hostile_battle_sync(ctx, now_wall=wall) or matured_fleet:
        return True
    if any(is_hostile_attack_alert(fa) for fa in (st.fleet_alerts or ())):
        if any(
            is_hostile_attack_alert(fa) and not is_attack_alert_active(fa, now_ts=wall)
            for fa in (st.fleet_alerts or ())
        ):
            return True
        return age > HOME_ALERT_REFRESH_SECONDS
    if has_pending_escape_recall_confirmation(ctx, st, now_wall=wall):
        return age >= HOME_ALERT_REFRESH_SECONDS
    if is_enemy_spy_watch_active(ctx, st, now_ts=wall):
        return age >= HOME_SPY_WATCH_REFRESH_SECONDS
    for job in st.active_queues or ():
        if use_hub_standing and extract_standing_save_queue_eta(job)[0]:
            continue
        fin = job.finish_ts
        if isinstance(fin, (int, float)) and not isinstance(fin, bool) and fin > 0.0 and fin <= wall:
            return True
    cooldown = HOME_STARBASE_REFRESH_COOLDOWN_SECONDS if empire_has_starbases(st) else HOME_REFRESH_COOLDOWN_SECONDS
    return age >= cooldown


def has_matured_research_queue(state: GameState | None, *, now_wall: float) -> bool:
    """Return True when any in-flight `research` queue job on `state` has reached its finish time."""
    if state is None or now_wall <= 0.0:
        return False
    return has_matured_research_queue_state(state, now_ts=now_wall)


def has_matured_building_queue(state: GameState | None, *, now_wall: float) -> bool:
    """Return True when any active `building` queue entry on `state` has reached completion."""
    if state is None or now_wall <= 0.0:
        return False
    return any(
        str(q.category or "").strip().lower() == "building" and is_queue_job_finished(q, now_wall)
        for q in (state.active_queues or ())
    )


def has_matured_any_queue(state: GameState | None, *, now_wall: float) -> bool:
    """Return True when any fleet, research, or building queue job has finished at `now_wall`."""
    return (
        has_matured_fleet_queue(state, now_wall=now_wall)
        or has_matured_research_queue(state, now_wall=now_wall)
        or has_matured_building_queue(state, now_wall=now_wall)
    )


def should_fetch_expired_research(
    ctx: BridgeContext,
    *,
    now_mono: float,
    now_wall: float | None = None,
) -> int | None:
    """Return lab `planet_id` when a cached research job has matured and offers/levels need re-read."""
    st = ctx.last_state
    if st is None or not ctx.strategy_config.allow_research:
        return None
    wall = resolve_bridge_now_wall(ctx, st, now_wall)
    if not has_matured_research_queue(st, now_wall=wall):
        return None
    lab = research_program.select_lab_planet(st)
    if lab is None or lab.building_level(8) < 1:
        return None
    if ctx.last_research_sync_at > 0.0 and (now_mono - ctx.last_research_sync_at) < 10.0:
        return None
    return int(lab.planet_id)


def should_fetch_safety_research(ctx: BridgeContext, *, now_mono: float) -> int | None:
    """Return lab `planet_id` when idle lab needs `internalResearch` for Spy safety research (<=1/10m)."""
    st = ctx.last_state
    if st is None or not ctx.strategy_config.allow_research or st.research_offers:
        return None
    wall = resolve_bridge_now_wall(ctx, st)
    if has_active_research_jobs(st.active_queues, ref_ts=wall):
        return None
    if not spy_safety_research_needed(st):
        return None
    lab = research_program.select_lab_planet(st)
    if lab is None or lab.building_level(8) < 3:
        return None
    if ctx.last_research_sync_at > 0.0 and (now_mono - ctx.last_research_sync_at) < PLANET_REFRESH_COOLDOWN_SECONDS:
        return None
    return int(lab.planet_id)


def serialize_state_freshness(
    ctx: BridgeContext,
    *,
    now_wall: float,
    now_mono: float,
) -> dict[str, object]:
    """Serialize per-planet page timestamps to wall-clock seconds for DB persistence."""
    rt = _fresh_rt(ctx)
    out: dict[str, float] = {}
    with _FRESH_LOCK:
        for pid, m_ts in rt.planet_last_page_at.items():
            if pid > 0 and math.isfinite(m_ts) and m_ts > 0.0:
                age = max(0.0, now_mono - m_ts)
                if age <= 86400.0:
                    out[str(int(pid))] = round(now_wall - age, 3)
    return {"planet_last_page_wall": out}


def hydrate_state_freshness(
    ctx: BridgeContext,
    rt_data: Mapping[str, object],
    *,
    now_wall: float,
    now_mono: float,
) -> None:
    """Restore persisted per-planet page freshness timestamps across restarts."""
    raw = rt_data.get("planet_last_page_wall")
    if not isinstance(raw, Mapping):
        return
    loaded: dict[int, float] = {}
    for raw_pid, raw_ts in raw.items():
        pid = safe_api_int(raw_pid, 0)
        wv = safe_api_float(raw_ts, 0.0)
        age = now_wall - wv
        if pid > 0 and wv > 0.0 and 0.0 <= age <= 86400.0:
            loaded[pid] = max(0.001, now_mono - age)
    if loaded:
        rt = _fresh_rt(ctx)
        with _FRESH_LOCK:
            rt.planet_last_page_at.update(loaded)


__all__ = [
    "HOME_ALERT_REFRESH_SECONDS",
    "HOME_REFRESH_COOLDOWN_SECONDS",
    "HOME_STARBASE_REFRESH_COOLDOWN_SECONDS",
    "PLANET_REFRESH_COOLDOWN_SECONDS",
    "clear_planet_page_freshness",
    "has_matured_any_queue",
    "has_matured_building_queue",
    "has_matured_research_queue",
    "home_refresh_cooldown_seconds",
    "hydrate_state_freshness",
    "is_planet_page_fresh",
    "note_planet_page_seen",
    "planet_last_page_at",
    "serialize_state_freshness",
    "should_fetch_expired_research",
    "should_fetch_home_page",
    "should_fetch_planet_buildings",
    "should_fetch_safety_research",
]
