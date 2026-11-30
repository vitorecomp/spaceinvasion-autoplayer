"""Daily Space Pass status sync, `meta` persistence, notifications, and plan-eval telemetry."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import time
from weakref import WeakKeyDictionary

from selenium.webdriver.common.by import By

from backend.core.catalog import cap_json_int
from backend.core.page_purpose import RANK_PAGE_KIND, page_purpose
from backend.core.redaction import redact_text
from backend.parsing.space_pass import SpacePassData, parse_space_pass, space_pass_task_to_dict
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_gateway_common import _clean_str, server_day_key
from backend.runtime.bridge._db_token_scope import load_meta_json_cached
from backend.runtime.bridge._event_calendar import is_rubble_space_pass_recheck_due, mark_rubble_goal_recheck_done
from backend.runtime.bridge._gate_hygiene import is_post_gate_sync_allowed
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, safe_api_int
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge._space_pass_hold import (
    SPACE_PASS_NOTIF_CATEGORY,
    _opt_nonneg_int,
    _str_list,
    held_space_pass_keys_for_ctx,
    space_pass_notif_dedupe_key,
    space_pass_task_key,
    sync_space_pass_notifications_for_db,
)
from backend.session.auth import AntiBotChallengeError
from backend.session.client import GameBrowserClient, RateLimitError

_LOGGER = logging.getLogger(__name__)

SPACE_PASS_META_KEY = "space_pass_status"
SPACE_PASS_MIN_INTERVAL_SECONDS = 6.0 * 3600.0
_MAX_CLAIMED_KEYS = 200
_LINK_READ_ERRORS: tuple[type[Exception], ...] = (AttributeError, *BRIDGE_RUNTIME_ERRORS)
_SPACE_PASS_MEM: WeakKeyDictionary[BridgeContext, dict[str, object]] = WeakKeyDictionary()


def _normalize_runtime(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, Mapping):
        return None
    raw_txt = raw.get("text")
    txt = redact_text(str(raw_txt).strip()) if isinstance(raw_txt, str) and raw_txt.strip() else None
    secs = _opt_nonneg_int(raw.get("seconds"))
    return None if (txt is None and secs is None) else {"text": txt, "seconds": secs}


def _normalize_control(raw: object, idx: int) -> dict[str, object] | None:
    if not isinstance(raw, Mapping):
        return None
    row_raw = str(raw.get("row") or "unknown").strip().lower()
    row = row_raw if row_raw in ("free", "vip", "booster", "unknown") else "unknown"
    href_raw, onclick_raw = raw.get("href"), raw.get("onclick")
    return {
        "index": cap_json_int(max(0, safe_api_int(raw.get("index"), idx))),
        "tag": _clean_str(raw.get("tag"), 24).strip().lower(),
        "text": _clean_str(raw.get("text"), 240).strip(),
        "href": _clean_str(href_raw, 400) if href_raw is not None else None,
        "onclick": _clean_str(onclick_raw, 400) if onclick_raw is not None else None,
        "row": row,
        "forbidden": bool(raw.get("forbidden", True)),
    }


def _normalize_task(raw: object, idx: int, claimed_keys: set[str]) -> dict[str, object] | None:
    if not isinstance(raw, Mapping):
        return None
    period = _clean_str(raw.get("period"), 120).strip()
    name = _clean_str(raw.get("name"), 120).strip()
    if not name:
        return None
    raw_ctrls = raw.get("controls")
    controls = (
        [c for i, item in enumerate(raw_ctrls) if (c := _normalize_control(item, i)) is not None]
        if isinstance(raw_ctrls, Sequence) and not isinstance(raw_ctrls, (str, bytes))
        else []
    )
    free_collected = (
        bool(raw.get("free_collected", False))
        or bool(raw.get("free_collected_hint", False))
        or (space_pass_task_key(period, name) in claimed_keys)
    )
    return {
        "index": cap_json_int(max(0, safe_api_int(raw.get("index"), idx))),
        "period": period,
        "name": name,
        "description": _clean_str(raw.get("description"), 240).strip(),
        "done": _opt_nonneg_int(raw.get("done")),
        "goal": _opt_nonneg_int(raw.get("goal")),
        "booster_urplasma_price": _opt_nonneg_int(raw.get("booster_urplasma_price")),
        "free_rewards": _str_list(raw.get("free_rewards")),
        "vip_rewards": _str_list(raw.get("vip_rewards")),
        "controls": controls,
        "free_collected": free_collected,
    }


def is_space_pass_status_due(raw: Mapping[str, object], *, enabled: bool, now_ts: float | None = None) -> bool:
    """Return True when enabled, not yet read today (Europe/Berlin), and >= 6 h since last read."""
    if not enabled:
        return False
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    today = server_day_key(eff_now)
    read_ts = safe_api_float(raw.get("read_ts"), 0.0)
    read_day = _clean_str(raw.get("read_day"), 16).strip() or (server_day_key(read_ts) if read_ts > 0.0 else "")
    if read_ts <= 0.0 and not read_day:
        return True
    if read_day == today:
        return False
    return not (read_ts > 0.0 and (eff_now - read_ts) < SPACE_PASS_MIN_INTERVAL_SECONDS)


def _normalize_attempted_claims(raw: object) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        ks = _clean_str(k, 200).strip().lower()
        vs = _clean_str(v, 16).strip()
        if ks and vs:
            out[ks] = vs
    if len(out) > _MAX_CLAIMED_KEYS:
        keep = sorted(out.items(), key=lambda kv: (kv[1], kv[0]))[-_MAX_CLAIMED_KEYS:]
        out = dict(keep)
    return out


def build_space_pass_status(
    raw: Mapping[str, object], *, enabled: bool = True, now_ts: float | None = None
) -> dict[str, object]:
    """Build normalized Space Pass status payload from persisted `meta` or in-memory mirror."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    today = server_day_key(eff_now)
    read_ts = safe_api_float(raw.get("read_ts"), 0.0)
    read_day = _clean_str(raw.get("read_day"), 16).strip() or (server_day_key(read_ts) if read_ts > 0.0 else "")
    claimed_list = sorted(set(_str_list(raw.get("claimed_keys"))))[-_MAX_CLAIMED_KEYS:]
    claimed_set = set(claimed_list)
    attempted_claims = _normalize_attempted_claims(raw.get("attempted_claims"))
    raw_tasks = raw.get("tasks")
    tasks = (
        [t for i, item in enumerate(raw_tasks) if (t := _normalize_task(item, i, claimed_set)) is not None]
        if isinstance(raw_tasks, Sequence) and not isinstance(raw_tasks, (str, bytes))
        else []
    )
    return {
        "enabled": bool(enabled),
        "today_day_key": today,
        "due": is_space_pass_status_due(raw, enabled=enabled, now_ts=eff_now),
        "read_ts": read_ts,
        "read_day": read_day,
        "runtime": _normalize_runtime(raw.get("runtime")),
        "tasks": tasks,
        "claimed_keys": claimed_list,
        "attempted_claims": attempted_claims,
    }


def _load_raw_meta(ctx: BridgeContext) -> Mapping[str, object]:
    if ctx.db is not None:
        raw = load_meta_json_cached(ctx, SPACE_PASS_META_KEY)
        if isinstance(raw, Mapping):
            _SPACE_PASS_MEM[ctx] = dict(raw)
            return raw
        return {}
    return _SPACE_PASS_MEM.get(ctx, {})


def has_space_pass_mem_status(ctx: BridgeContext) -> bool:
    """Return True once Space Pass status has been observed/hydrated into `ctx`'s memory mirror."""
    return ctx in _SPACE_PASS_MEM


def get_space_pass_mem_status(ctx: BridgeContext) -> dict[str, object]:
    """Return lock-free Space Pass status from the in-memory mirror without touching DB."""
    return build_space_pass_status(
        _SPACE_PASS_MEM.get(ctx, {}), enabled=bool(ctx.strategy_config.space_pass_status_enabled)
    )


def get_space_pass_status(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return normalized Space Pass status for `/dashboard`, `/bot_status`, and due checks."""
    return build_space_pass_status(
        _load_raw_meta(ctx), enabled=bool(ctx.strategy_config.space_pass_status_enabled), now_ts=now_ts
    )


def record_space_pass_observed(
    ctx: BridgeContext,
    parsed: SpacePassData | Mapping[str, object] | None,
    *,
    claimed_period: str = "",
    claimed_name: str = "",
    attempted_period: str = "",
    attempted_name: str = "",
    ts: float | None = None,
) -> dict[str, object]:
    """Persist observed Space Pass data into `meta['space_pass_status']` and sync notifications."""
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    today = server_day_key(eff_now)
    enabled = bool(ctx.strategy_config.space_pass_status_enabled)
    prev = build_space_pass_status(_load_raw_meta(ctx), enabled=enabled, now_ts=eff_now)
    claimed_set = set(_str_list(prev.get("claimed_keys")))
    if claimed_name.strip():
        claimed_set.add(space_pass_task_key(claimed_period, claimed_name))
    attempts = _normalize_attempted_claims(prev.get("attempted_claims"))
    if attempted_name.strip():
        attempts[space_pass_task_key(attempted_period, attempted_name)] = today

    runtime_obj: dict[str, object] | None = None
    tasks_list: list[dict[str, object]] = []
    if isinstance(parsed, SpacePassData):
        if parsed.runtime_text is not None or parsed.runtime_seconds is not None:
            runtime_obj = {"text": parsed.runtime_text, "seconds": parsed.runtime_seconds}
        for t in parsed.tasks:
            tkey = space_pass_task_key(t.period, t.name)
            tasks_list.append(
                space_pass_task_to_dict(t, free_collected=bool(t.free_collected_hint or tkey in claimed_set))
            )
    elif isinstance(parsed, Mapping):
        runtime_obj = _normalize_runtime(parsed.get("runtime"))
        raw_t = parsed.get("tasks")
        if isinstance(raw_t, Sequence) and not isinstance(raw_t, (str, bytes)):
            tasks_list = [n for i, item in enumerate(raw_t) if (n := _normalize_task(item, i, claimed_set)) is not None]
    else:
        raw_prev_rt = prev.get("runtime")
        runtime_obj = dict(raw_prev_rt) if isinstance(raw_prev_rt, Mapping) else None
        raw_prev_t = prev.get("tasks")
        if isinstance(raw_prev_t, Sequence) and not isinstance(raw_prev_t, (str, bytes)):
            tasks_list = [
                n for i, item in enumerate(raw_prev_t) if (n := _normalize_task(item, i, claimed_set)) is not None
            ]

    stored: dict[str, object] = {
        "read_ts": eff_now if parsed is not None else safe_api_float(prev.get("read_ts"), eff_now),
        "read_day": today if parsed is not None else (str(prev.get("read_day") or "") or today),
        "runtime": runtime_obj,
        "tasks": tasks_list,
        "claimed_keys": sorted(claimed_set)[-_MAX_CLAIMED_KEYS:],
        "attempted_claims": _normalize_attempted_claims(attempts),
    }
    if ctx.db is not None:
        ctx.db.save_meta_json(SPACE_PASS_META_KEY, stored, ts=eff_now)
    _SPACE_PASS_MEM[ctx] = dict(stored)
    status = build_space_pass_status(stored, enabled=enabled, now_ts=eff_now)
    held_keys = held_space_pass_keys_for_ctx(ctx, status, now_ts=eff_now)
    sync_space_pass_notifications_for_db(ctx.db, status, now_ts=eff_now, held_task_keys=held_keys)
    ctx.invalidate_dashboard_cache()
    return status


def build_space_pass_eval_tasks(ctx: BridgeContext) -> list[dict[str, object]]:
    """Return compact `[{name, done, goal}, ...]` list for `plan_eval_samples.empire_json`."""
    raw_tasks = get_space_pass_status(ctx).get("tasks")
    if not isinstance(raw_tasks, Sequence) or isinstance(raw_tasks, (str, bytes)):
        return []
    return [
        {"name": name, "done": item.get("done"), "goal": item.get("goal")}
        for item in raw_tasks
        if isinstance(item, Mapping) and (name := str(item.get("name") or "").strip())
    ]


def _menu_has_space_pass_link(client: GameBrowserClient) -> bool:
    """Return False if `F_Navi` is readable and lacks `internalSpacePass`; True otherwise."""
    try:
        drv = client.driver
        if drv is None:
            return True
        with client._driver_lock:
            client._switch_frame("F_Navi")
            return bool(drv.find_elements(By.CSS_SELECTOR, 'a[href*="action=internalSpacePass"]'))
    except (RateLimitError, AntiBotChallengeError):
        raise
    except _LINK_READ_ERRORS:
        return True


def sync_space_pass_if_due(
    ctx: BridgeContext,
    client: GameBrowserClient,
    *,
    priority: str = "normal",
    now_ts: float | None = None,
) -> bool:
    """Visit `internalSpacePass` at most once per Berlin day (and >= 6 h) under purpose `space_pass`."""
    if not ctx.strategy_config.space_pass_status_enabled or ctx.rate_limit_remaining() > 0.0:
        return False
    if not is_post_gate_sync_allowed("space_pass"):
        return False
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    raw_meta = _load_raw_meta(ctx)
    rubble_due, goal_key = is_rubble_space_pass_recheck_due(ctx, raw_meta, now_ts=eff_now)
    if (not is_space_pass_status_due(raw_meta, enabled=True, now_ts=eff_now) and not rubble_due) or (
        not _menu_has_space_pass_link(client)
    ):
        return False
    try:
        with page_purpose("space_pass", rank=RANK_PAGE_KIND):
            raw_html = call_with_optional_priority(client.navigate_menu, "internalSpacePass", priority=priority)
        html = raw_html if isinstance(raw_html, str) else ""
    except (RateLimitError, AntiBotChallengeError):
        raise
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Periodic internalSpacePass status read failed", exc_info=True)
        return False
    record_space_pass_observed(ctx, parse_space_pass(html), ts=eff_now)
    if goal_key:
        mark_rubble_goal_recheck_done(ctx, goal_key, ts=eff_now)
    from backend.runtime.bridge.merchant_status import recheck_merchant_after_space_pass_read

    recheck_merchant_after_space_pass_read(ctx, client, priority=priority, now_ts=eff_now)
    return True


__all__ = [
    "SPACE_PASS_META_KEY",
    "SPACE_PASS_MIN_INTERVAL_SECONDS",
    "SPACE_PASS_NOTIF_CATEGORY",
    "build_space_pass_eval_tasks",
    "build_space_pass_status",
    "get_space_pass_mem_status",
    "get_space_pass_status",
    "has_space_pass_mem_status",
    "is_space_pass_status_due",
    "record_space_pass_observed",
    "space_pass_notif_dedupe_key",
    "space_pass_task_key",
    "sync_space_pass_if_due",
    "sync_space_pass_notifications_for_db",
]
