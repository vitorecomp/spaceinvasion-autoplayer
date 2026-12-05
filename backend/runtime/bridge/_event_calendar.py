"""Runtime bridge support for event calendar, Rubblefields recycle progress, and bounded Space Pass re-checks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import logging
import time
from weakref import WeakKeyDictionary
from zoneinfo import ZoneInfo

from backend.combat.slot_yardstick import summarize_slot_yardstick
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.config import StrategyConfig
from backend.core.event_rules import (
    DEFAULT_RUBBLE_EVENT_GOAL,
    EVENT_RUBBLEFIELDS,
    active_event_from_calendar,
    find_rubble_space_pass_task,
    resolve_rubblefields_event_state,
    summarize_event_rubble,
)
from backend.core.model import GameState, PlannedAction
from backend.core.open_price import default_open_price_economics
from backend.core.page_cost import default_page_cost_economics
from backend.db.queries._rubble_event import query_rubble_event_clears_since
from backend.planner.heuristics import summarize_hub_convoy, summarize_hub_lender, summarize_raid_cargo
from backend.runtime.bridge._advent_state import get_advent_calendar_status
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._gold_shop_state import get_gold_shop_status
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS
from backend.runtime.bridge._shop_purchase_counts import enrich_gold_shop_offers_with_purchases

_LOGGER = logging.getLogger(__name__)
_BERLIN_TZ = ZoneInfo("Europe/Berlin")
RUBBLE_EVENT_SPACE_PASS_RECHECK_SECONDS: float = 3.0 * 3600.0
RUBBLE_EVENT_GOAL_RECHECK_META_KEY: str = "rubble_event_goal_recheck"
_GOAL_RECHECK_MEM: WeakKeyDictionary[BridgeContext, str] = WeakKeyDictionary()


def _date_iso_to_epoch(raw_iso: object) -> float | None:
    s = str(raw_iso or "").strip()
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s).date()
        return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=_BERLIN_TZ).astimezone(timezone.utc).timestamp()
    except ValueError:
        return None


def _compute_rubble_progress(
    ctx: BridgeContext,
    event_calendar: object,
    sp_status: object,
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    eff_now = float(now_ts) if now_ts is not None and now_ts > 0.0 else time.time()
    cal = active_event_from_calendar(event_calendar, now_ts=eff_now)
    if cal.get("slug") != EVENT_RUBBLEFIELDS:
        return {"clears_since_space_pass_read": 0, "clears_in_window": 0}
    win_start = _date_iso_to_epoch(cal.get("start_date")) or max(0.0, eff_now - 7.0 * 86400.0)
    sp_read_ts = coerce_finite_float(sp_status.get("read_ts"), 0.0) if isinstance(sp_status, Mapping) else 0.0
    since_sp = max(win_start, sp_read_ts) if sp_read_ts > 0.0 else win_start

    clears_since_sp = 0
    clears_win = 0
    if ctx.db is not None:
        try:
            with ctx.db._store.repositories() as repos:  # noqa: SLF001
                clears_since_sp = query_rubble_event_clears_since(repos.session, since_ts=since_sp, now=eff_now)
                if since_sp > win_start + 1.0:
                    clears_win = query_rubble_event_clears_since(repos.session, since_ts=win_start, now=eff_now)
                else:
                    clears_win = clears_since_sp
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to query rubble_event clears", exc_info=True)
    return {
        "clears_since_space_pass_read": max(0, clears_since_sp),
        "clears_in_window": max(0, clears_win),
    }


def _get_goal_recheck_period(ctx: BridgeContext) -> str:
    if ctx.db is not None:
        try:
            raw = ctx.db.load_meta_json(RUBBLE_EVENT_GOAL_RECHECK_META_KEY)
            if isinstance(raw, Mapping):
                return str(raw.get("period") or "")
        except BRIDGE_RUNTIME_ERRORS:
            pass
    return _GOAL_RECHECK_MEM.get(ctx, "")


def mark_rubble_goal_recheck_done(ctx: BridgeContext, period_key: str, *, ts: float | None = None) -> None:
    """Record that the one-time goal-reached Space Pass re-read has already fired for `period_key`."""
    _GOAL_RECHECK_MEM[ctx] = period_key
    if ctx.db is not None:
        try:
            eff_now = float(ts) if ts is not None and ts > 0.0 else time.time()
            ctx.db.save_meta_json(RUBBLE_EVENT_GOAL_RECHECK_META_KEY, {"period": period_key}, ts=eff_now)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to persist rubble goal recheck mark", exc_info=True)


def is_rubble_space_pass_recheck_due(
    ctx: BridgeContext,
    sp_raw: Mapping[str, object],
    *,
    now_ts: float | None = None,
) -> tuple[bool, str | None]:
    """Return `(due, goal_period_key_if_triggered)` for bounded 3h / goal-reached Space Pass refreshes."""
    cfg = ctx.strategy_config
    if not bool(cfg.event_calendar_enabled) or not bool(cfg.rubble_event_enabled):
        return False, None
    eff_now = float(now_ts) if now_ts is not None and now_ts > 0.0 else time.time()
    from backend.runtime.bridge._ledgers_universe import get_universe_status

    uni = get_universe_status(ctx)
    ev_cal = uni.get("event_calendar")
    cal = active_event_from_calendar(ev_cal, now_ts=eff_now)
    if cal.get("slug") != EVENT_RUBBLEFIELDS:
        return False, None
    sp_task = find_rubble_space_pass_task(sp_raw)
    if sp_task is not None and bool(sp_task.get("free_collected", False)):
        return False, None
    sp_done = max(0, coerce_int(sp_task.get("done"), 0)) if sp_task else 0
    goal = max(1, coerce_int(sp_task.get("goal"), DEFAULT_RUBBLE_EVENT_GOAL)) if sp_task else DEFAULT_RUBBLE_EVENT_GOAL
    if sp_done >= goal:
        return False, None

    prog = _compute_rubble_progress(ctx, ev_cal, sp_raw, now_ts=eff_now)
    sp_read_ts = coerce_finite_float(sp_raw.get("read_ts"), 0.0)
    clears_since_sp = max(0, coerce_int(prog.get("clears_since_space_pass_read"), 0))
    effective_done = sp_done + clears_since_sp if sp_read_ts > 0.0 else max(sp_done, clears_since_sp)
    period_key = f"{cal.get('start_date') or ''}:{cal.get('end_date') or ''}:{goal}"
    if effective_done >= goal and _get_goal_recheck_period(ctx) != period_key:
        return True, period_key
    if sp_read_ts <= 0.0 or (eff_now - sp_read_ts) >= RUBBLE_EVENT_SPACE_PASS_RECHECK_SECONDS:
        return True, None
    return False, None


def attach_event_rubble_stats(
    ctx: BridgeContext,
    base_rs: dict[str, object],
    *,
    space_pass_status: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> None:
    """Attach `event_calendar`, `space_pass_status`, and `rubble_event_progress` to `base_rs`."""
    uni = base_rs.get("universe_status")
    ev_cal = uni.get("event_calendar") if isinstance(uni, Mapping) else {}
    base_rs["event_calendar"] = dict(ev_cal) if isinstance(ev_cal, Mapping) else {}
    sp_obj = space_pass_status if isinstance(space_pass_status, Mapping) else {}
    if sp_obj:
        base_rs["space_pass_status"] = dict(sp_obj)
    prog = _compute_rubble_progress(ctx, base_rs["event_calendar"], sp_obj, now_ts=now_ts)
    base_rs["rubble_event_progress"] = prog
    base_rs["rubble_event"] = resolve_rubblefields_event_state(base_rs, ctx.strategy_config, now_ts=now_ts)
    from backend.runtime.bridge._christmas_state import load_christmas_event_meta

    xmas = load_christmas_event_meta(ctx, now_ts=now_ts)
    raw_gom = xmas.get("gift_o_mat")
    gom: Mapping[str, object] = raw_gom if isinstance(raw_gom, Mapping) else {}
    raw_th = xmas.get("treasure_hunt")
    th: Mapping[str, object] = raw_th if isinstance(raw_th, Mapping) else {}
    xmas_has_signal = bool(
        coerce_finite_float(xmas.get("gifts_seen_ts"), 0.0) > 0.0
        or coerce_finite_float(xmas.get("shop_last_seen_ts"), 0.0) > 0.0
        or coerce_int(th.get("weekly_max"), 0) > 0
        or str(gom.get("state") or "").strip().lower() in ("running", "ready", "idle")
    )
    if xmas_has_signal:
        base_rs["christmas_event"] = {
            "gifts_seen_ts": xmas.get("gifts_seen_ts", 0.0),
            "shop_last_seen_ts": xmas.get("shop_last_seen_ts", 0.0),
            "gift_o_mat": {"state": gom.get("state", "unknown")},
            "treasure_hunt": {
                "weekly_max": th.get("weekly_max", 0),
                "weekly_collected": th.get("weekly_collected", 0),
            },
        }
    if "page_cost_economics" not in base_rs:
        base_rs["page_cost_economics"] = default_page_cost_economics()
    if "open_price_economics" not in base_rs:
        base_rs["open_price_economics"] = default_open_price_economics()
    from backend.runtime.bridge._event_planets import summarize_event_planets_for_ctx

    if (ev_sum := summarize_event_planets_for_ctx(ctx, now_ts=now_ts))["entries"]:
        base_rs["event_planets"] = ev_sum


def attach_combat_planner_summaries(
    combat: dict[str, object],
    state: GameState,
    cfg: StrategyConfig,
    *,
    actions: Sequence[PlannedAction] = (),
    include_raid_cargo: bool = True,
    now_ts: float | None = None,
) -> None:
    """Populate planner combat summary blocks (`raid_cargo`, `hub_convoy`, `hub_lender`, `slot_yardstick`, `event_rubble`)."""
    eff_now = time.time() if now_ts is None else now_ts
    if include_raid_cargo:
        combat["raid_cargo"] = summarize_raid_cargo(state, cfg, now_ts=eff_now)
    combat["hub_convoy"] = summarize_hub_convoy(state, cfg, actions=actions, now_ts=eff_now)
    combat["hub_lender"] = summarize_hub_lender(state, cfg, actions=actions, now_ts=eff_now)
    combat["slot_yardstick"] = summarize_slot_yardstick(state, cfg).to_dict()
    combat["event_rubble"] = summarize_event_rubble(state, cfg, now_ts=eff_now)


def assemble_dashboard_event_statuses(ctx: BridgeContext) -> dict[str, object]:
    """Return read-only Advent Calendar and Gold Shop status payloads for `/dashboard`."""
    return {
        "advent_calendar": get_advent_calendar_status(ctx),
        "gold_shop": enrich_gold_shop_offers_with_purchases(ctx, get_gold_shop_status(ctx)),
    }


__all__ = [
    "RUBBLE_EVENT_SPACE_PASS_RECHECK_SECONDS",
    "assemble_dashboard_event_statuses",
    "attach_combat_planner_summaries",
    "attach_event_rubble_stats",
    "is_rubble_space_pass_recheck_due",
    "mark_rubble_goal_recheck_done",
]
