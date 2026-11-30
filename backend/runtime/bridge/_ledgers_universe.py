"""Universe planet-limit status, daily `internalUniverse` sync, and effective limit helper."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import time
import weakref

from backend.core.config import StrategyConfig
from backend.core.model import GameState
from backend.core.page_purpose import RANK_PAGE_KIND, page_purpose
from backend.core.planet_limit import PROGRAM_PHASE_LATCH_META_KEY, resolve_effective_max_planets
from backend.parsing import parse_universe_events, parse_universe_planet_limit, parse_universe_research_records
from backend.planner import research_program, starbase_program
from backend.runtime.bridge._colony_refusal import get_colony_refusal_state
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_gateway_common import server_day_key
from backend.runtime.bridge._db_token_scope import load_meta_json_cached
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, safe_api_int
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge._intel_messages import is_real_client_method
from backend.runtime.bridge._planet_switch_hold import is_planet_switch_hold_active
from backend.runtime.bridge.operator_alerts import notify_special_event_alerts
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError

_LOGGER = logging.getLogger(__name__)
_META_UNIVERSE_STATUS = "universe_status"
_PROGRAM_PHASE_LATCH_CACHE: weakref.WeakKeyDictionary[object, bool] = weakref.WeakKeyDictionary()


def default_universe_status() -> dict[str, object]:
    """Return empty persisted `universe_status` shape."""
    return {
        "day": "",
        "planet_limit": None,
        "shop_extra": None,
        "read_ts": 0.0,
        "event_calendar": {},
    }


def _normalize_universe_status(raw: object) -> dict[str, object]:
    out = default_universe_status()
    if not isinstance(raw, Mapping):
        return out
    day = str(raw.get("day") or "").strip()
    lim_raw = raw.get("planet_limit")
    lim_val = (
        safe_api_int(lim_raw, 0)
        if lim_raw is not None and not isinstance(lim_raw, bool) and safe_api_int(lim_raw, 0) >= 1
        else None
    )
    extra_raw = raw.get("shop_extra")
    extra_val = (
        safe_api_int(extra_raw, 0)
        if extra_raw is not None and not isinstance(extra_raw, bool) and safe_api_int(extra_raw, -1) >= 0
        else None
    )
    read_ts = max(0.0, safe_api_float(raw.get("read_ts"), 0.0))
    ev_cal = raw.get("event_calendar")
    return {
        "day": day,
        "planet_limit": lim_val,
        "shop_extra": extra_val,
        "read_ts": round(read_ts, 3) if read_ts > 0.0 else 0.0,
        "event_calendar": dict(ev_cal) if isinstance(ev_cal, Mapping) else {},
    }


def get_universe_status(ctx: BridgeContext) -> dict[str, object]:
    """Return persisted `universe_status` {day, planet_limit, shop_extra, read_ts}."""
    raw: object = ctx.universe_status
    if ctx.db is not None:
        try:
            loaded = load_meta_json_cached(ctx, _META_UNIVERSE_STATUS)
            if isinstance(loaded, Mapping) and loaded:
                raw = loaded
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to load universe_status from meta", exc_info=True)
    norm = _normalize_universe_status(raw)
    ctx.universe_status = dict(norm)
    return norm


def record_universe_status(
    ctx: BridgeContext,
    *,
    planet_limit: int | None,
    shop_extra: int | None,
    event_calendar: Mapping[str, object] | None = None,
    ts: float | None = None,
) -> dict[str, object]:
    """Persist today's parsed universe planet-limit status and invalidate dashboard cache."""
    eff_now = float(ts) if ts is not None else time.time()
    prev = _normalize_universe_status(ctx.universe_status)
    eff_cal = dict(event_calendar) if isinstance(event_calendar, Mapping) else prev.get("event_calendar", {})
    payload = _normalize_universe_status(
        {
            "day": server_day_key(eff_now),
            "planet_limit": planet_limit,
            "shop_extra": shop_extra,
            "read_ts": round(eff_now, 3),
            "event_calendar": eff_cal,
        }
    )
    ctx.universe_status = dict(payload)
    if ctx.db is not None:
        try:
            ctx.db.save_meta_json(_META_UNIVERSE_STATUS, payload, ts=eff_now)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to persist universe_status", exc_info=True)
    ctx.invalidate_dashboard_cache()
    return payload


def ingest_universe_page_for_ctx(
    ctx: BridgeContext,
    html: str,
    *,
    state: GameState | None = None,
    source: str = "universe_sync",
    ts: float | None = None,
) -> dict[str, object] | None:
    """Parse both research records and planet limit from one `internalUniverse` HTML payload."""
    if not isinstance(html, str) or not html.strip():
        return None
    eff_now = float(ts) if ts is not None else time.time()
    if ctx.db is not None:
        srv_recs = parse_universe_research_records(html)
        if srv_recs:
            st_ref = state or ctx.last_state
            ctx.db.refresh_universe_research_max(
                own_researches=(st_ref.researches if st_ref is not None else None),
                own_nick=(st_ref.nickname if st_ref is not None else ""),
                server_records=srv_recs,
                source=source,
                ts=eff_now,
            )
    planet_limit, shop_extra = parse_universe_planet_limit(html)
    event_calendar = (
        parse_universe_events(html, ref_ts=eff_now) if bool(ctx.strategy_config.event_calendar_enabled) else {}
    )
    unknown_rows = event_calendar.get("unknown_rows") if isinstance(event_calendar, Mapping) else None
    if isinstance(unknown_rows, list) and unknown_rows and ctx.db is not None:
        try:
            ctx.db.create_or_bump_notification(
                title="Unknown event row on internalUniverse",
                message=f"Unknown event row parsed on internalUniverse: {'; '.join(str(r) for r in unknown_rows[:3])}",
                severity="warning",
                category="event_calendar",
                action_kind="UNIVERSE_EVENTS",
                target_name="internalUniverse",
                dedupe_key=f"event_calendar:unknown:{server_day_key(eff_now)}",
                details={"unknown_rows": [str(r) for r in unknown_rows[:10]]},
                ts=eff_now,
            )
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to record unknown event row notification", exc_info=True)
    recorded = record_universe_status(
        ctx, planet_limit=planet_limit, shop_extra=shop_extra, event_calendar=event_calendar, ts=eff_now
    )
    if bool(ctx.strategy_config.event_calendar_enabled) and event_calendar:
        notify_special_event_alerts(ctx, event_calendar=event_calendar, now_ts=eff_now)
    return recorded


def sync_universe_status_if_due(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    state: GameState | None,
    *,
    priority: str = "normal",
    now_ts: float | None = None,
) -> bool:
    """Visit `internalUniverse` once per Europe/Berlin day on normal-priority live snapshots."""
    if not bool(ctx.strategy_config.planet_limit_from_universe):
        return False
    if priority != "normal":
        return False
    if ctx.bot_control.get("captcha_blocked") or ctx.rate_limit_remaining() > 0.0 or is_planet_switch_hold_active(ctx):
        return False
    eff_now = float(now_ts) if now_ts is not None else time.time()
    cur = get_universe_status(ctx)
    if str(cur.get("day") or "") == server_day_key(eff_now):
        return False
    if client is None or not is_real_client_method(client, "navigate_menu"):
        return False
    try:
        with page_purpose("universe_status", rank=RANK_PAGE_KIND):
            raw_html = call_with_optional_priority(client.navigate_menu, "internalUniverse", priority=priority)
    except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
        raise
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Daily internalUniverse visit failed", exc_info=True)
        return False
    if not isinstance(raw_html, str) or not raw_html.strip():
        return False
    ingest_universe_page_for_ctx(ctx, raw_html, state=state, source="daily:internalUniverse", ts=eff_now)
    return True


def effective_max_planets(
    ctx: BridgeContext,
    *,
    cfg: StrategyConfig | None = None,
    now_ts: float | None = None,
) -> int:
    """Resolve effective max normal planets for `ctx` via the single core helper."""
    eff_cfg = cfg or ctx.strategy_config
    if not bool(eff_cfg.planet_limit_from_universe):
        return resolve_effective_max_planets(eff_cfg, now_ts=now_ts)
    uni = get_universe_status(ctx)
    cap = get_colony_refusal_state(ctx, now_ts=now_ts)
    return resolve_effective_max_planets(eff_cfg, universe_status=uni, refusal_cap=cap, now_ts=now_ts)


def _decode_latch_flag(raw: object) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, Mapping):
        return bool(raw.get("latched"))
    return False


def get_program_phase_latched(ctx: BridgeContext) -> bool:
    """Return True if research/starbase programs were previously activated in this database."""
    cached = _PROGRAM_PHASE_LATCH_CACHE.get(ctx)
    if isinstance(cached, bool):
        return cached
    if ctx.db is not None:
        try:
            loaded = ctx.db.load_meta_json(PROGRAM_PHASE_LATCH_META_KEY)
            val = _decode_latch_flag(loaded)
            if val:
                _PROGRAM_PHASE_LATCH_CACHE[ctx] = True
                return True
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to load %s from meta", PROGRAM_PHASE_LATCH_META_KEY, exc_info=True)
    return False


def sync_program_phase_latch(
    ctx: BridgeContext,
    state: GameState | None,
    cfg: StrategyConfig | None = None,
    *,
    ts: float | None = None,
) -> bool:
    """Return latched state, latching in DB `meta` on the first evaluation where either program is active."""
    if get_program_phase_latched(ctx):
        return True
    if state is None:
        return False
    eff_cfg = cfg or ctx.strategy_config
    if not (
        research_program.program_phase_active(state, eff_cfg) or starbase_program.program_unlock_active(state, eff_cfg)
    ):
        return False
    _PROGRAM_PHASE_LATCH_CACHE[ctx] = True
    if ctx.db is not None:
        eff_now = float(ts) if ts is not None else time.time()
        try:
            ctx.db.save_meta_json(PROGRAM_PHASE_LATCH_META_KEY, True, ts=eff_now)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to persist %s to meta", PROGRAM_PHASE_LATCH_META_KEY, exc_info=True)
    return True


def run_post_snapshot_panel_syncs(
    ctx: BridgeContext,
    client: GameBrowserClient,
    raw_snap: GameState,
    *,
    priority: str,
) -> None:
    """Dispatch budgeted normal-priority universe, alien, merchant, teleporter, and rank_watch syncs."""
    from backend.core.hostile_fast import has_active_hostile_attack
    from backend.runtime.bridge._alien_status import sync_alien_status_if_due
    from backend.runtime.bridge._boot_probation import is_boot_probation_active
    from backend.runtime.bridge._gate_hygiene import is_post_gate_sync_allowed
    from backend.runtime.bridge._lifecycle_gates import is_post_gate_fast_resume
    from backend.runtime.bridge._planet_switch_hold import is_planet_switch_hold_active
    from backend.runtime.bridge._tick_sync_budget import active_or_new_tick_sync_budget
    from backend.runtime.bridge.merchant_status import sync_merchant_status_if_due
    from backend.runtime.bridge.rank_watch import sync_rank_watch_if_due
    from backend.runtime.bridge.teleporter_status import sync_teleporter_status_if_due

    if is_post_gate_fast_resume(ctx) or is_planet_switch_hold_active(ctx):
        return
    budget = active_or_new_tick_sync_budget()
    if has_active_hostile_attack(raw_snap):
        budget.mark_hostile()
        return
    run = budget.run_panel
    run(ctx, raw_snap, lambda: sync_universe_status_if_due(ctx, client, raw_snap, priority=priority))
    run(ctx, raw_snap, lambda: sync_alien_status_if_due(ctx, client, raw_snap, priority=priority))
    if is_post_gate_sync_allowed("merchant"):
        cap_on = is_boot_probation_active(ctx)
        run(
            ctx,
            raw_snap,
            lambda: sync_merchant_status_if_due(ctx, client, raw_snap, priority=priority),
            counts_toward_panel_cap=cap_on,
        )
    if is_post_gate_sync_allowed("teleporter") and (
        not is_boot_probation_active(ctx) or budget.can_run_panel(raw_snap)
    ):
        run(ctx, raw_snap, lambda: sync_teleporter_status_if_due(ctx, client, raw_snap, priority=priority))
    run(ctx, raw_snap, lambda: sync_rank_watch_if_due(ctx, client, raw_snap, priority=priority))
