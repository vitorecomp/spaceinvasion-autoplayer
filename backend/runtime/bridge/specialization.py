"""Specialization (`internalSpecs`) env check, periodic sync, and `meta` state persistence."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import math
import time
from weakref import WeakKeyDictionary

from selenium.webdriver.common.by import By

from backend.core.model import GameState
from backend.core.page_purpose import RANK_PAGE_KIND, page_purpose
from backend.core.redaction import redact_text
from backend.core.specialization import (
    SPECIALIZATION_MAX_TIER,
    VALID_SPECIALIZATION_PATHS,
    SpecializationEnvConfig,
    SpecializationPageData,
    crossed_specialization_milestones,
    empty_specialization_tiers,
    load_specialization_env,
)
from backend.parsing.specialization import parse_specialization_page
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_gateway_common import _clean_str, server_day_key
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, safe_api_int
from backend.runtime.bridge._helpers_sig import call_with_optional_priority
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError

_LOGGER = logging.getLogger(__name__)

SPECIALIZATION_META_KEY: str = "specialization_state"
SPECIALIZATION_MIN_DAILY_INTERVAL_SECONDS: float = 6.0 * 3600.0
SPECIALIZATION_NOTIF_CATEGORY: str = "specialization"
_SPEC_MEM: WeakKeyDictionary[BridgeContext, dict[str, object]] = WeakKeyDictionary()


def _opt_nonneg_int(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return max(0, raw)
    if isinstance(raw, float) and math.isfinite(raw):
        return max(0, int(raw))
    if isinstance(raw, str) and raw.strip().isdigit():
        return max(0, int(raw.strip()))
    return None


def _opt_pos_float(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    val = safe_api_float(raw, 0.0)
    return round(val, 3) if (math.isfinite(val) and val > 0.0) else None


def _normalize_tiers(raw: object) -> dict[str, int]:
    out = empty_specialization_tiers()
    if isinstance(raw, Mapping):
        for path in VALID_SPECIALIZATION_PATHS:
            out[path] = max(0, min(SPECIALIZATION_MAX_TIER, safe_api_int(raw.get(path, 0), 0)))
    return out


def _normalize_stored(raw: Mapping[str, object]) -> dict[str, object]:
    last_read_ts = _opt_pos_float(raw.get("last_read_ts"))
    raw_day = _clean_str(raw.get("last_read_day"), 16).strip()
    last_read_day = raw_day or (server_day_key(last_read_ts) if last_read_ts is not None else "")
    raw_res = raw.get("last_result")
    last_result = (
        redact_text(_clean_str(raw_res, 240).strip()) if isinstance(raw_res, str) and raw_res.strip() else None
    )
    raw_pending = raw.get("pending_read_reason")
    pending = _clean_str(raw_pending, 64).strip() if isinstance(raw_pending, str) and raw_pending.strip() else None
    return {
        "tiers": _normalize_tiers(raw.get("tiers")),
        "free_points": max(0, safe_api_int(raw.get("free_points", 0), 0)),
        "last_read_ts": last_read_ts,
        "last_read_day": last_read_day,
        "last_read_account_points": _opt_nonneg_int(raw.get("last_read_account_points")),
        "pending_read_reason": pending,
        "last_result": last_result,
        "failure_pause_until": _opt_pos_float(raw.get("failure_pause_until")) or 0.0,
    }


def load_specialization_meta(ctx: BridgeContext) -> dict[str, object]:
    """Load and normalize persisted `specialization_state` from DB `meta` or memory mirror."""
    if ctx.db is not None:
        raw = ctx.db.load_meta_json(SPECIALIZATION_META_KEY)
        if isinstance(raw, Mapping):
            norm = _normalize_stored(raw)
            _SPEC_MEM[ctx] = dict(norm)
            return norm
    mem = _SPEC_MEM.get(ctx)
    return _normalize_stored(mem) if isinstance(mem, Mapping) else _normalize_stored({})


def _save_meta(ctx: BridgeContext, stored: dict[str, object], *, ts: float) -> None:
    _SPEC_MEM[ctx] = dict(stored)
    if ctx.db is not None and not is_universe_mismatch_blocked(ctx):
        ctx.db.save_meta_json(SPECIALIZATION_META_KEY, stored, ts=ts)
    ctx.invalidate_dashboard_cache()


def check_specialization_env_on_startup(
    ctx: BridgeContext,
    *,
    now_ts: float | None = None,
) -> SpecializationEnvConfig:
    """Validate `SPACEINVASION_SPECIALIZATION` at startup; log warning + console notice on unknown paths."""
    env_cfg = load_specialization_env()
    if not env_cfg.invalid_tokens:
        return env_cfg
    bad_list = ", ".join(redact_text(tok) for tok in env_cfg.invalid_tokens)
    valid_list = ", ".join(VALID_SPECIALIZATION_PATHS)
    msg = (
        f"Ignoring SPACEINVASION_SPECIALIZATION because it contains unknown path name(s): {bad_list}. "
        f"Valid names: {valid_list}. Automatic specialization spending is OFF."
    )
    _LOGGER.warning("%s", msg)
    if ctx.db is not None and not is_universe_mismatch_blocked(ctx):
        eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
        try:
            ctx.db.create_or_bump_notification(
                title="Invalid SPACEINVASION_SPECIALIZATION configuration",
                message=msg,
                help_prompt=(
                    f"Set SPACEINVASION_SPECIALIZATION in .env to a comma-separated list from {{{valid_list}}} "
                    "(or leave it unset to disable), then recreate game_api."
                ),
                severity="warning",
                category=SPECIALIZATION_NOTIF_CATEGORY,
                action_kind="SPECIALIZATION_SPEND",
                target_name="SPACEINVASION_SPECIALIZATION",
                dedupe_key="specialization:invalid_env",
                details={
                    "invalid_tokens": list(env_cfg.invalid_tokens),
                    "valid_paths": list(VALID_SPECIALIZATION_PATHS),
                },
                ts=eff_now,
            )
            ctx.invalidate_dashboard_cache()
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to record invalid SPACEINVASION_SPECIALIZATION notification", exc_info=True)
    return env_cfg


def get_specialization_dashboard_status(ctx: BridgeContext) -> dict[str, object]:
    """Return the exact `/dashboard` `specialization` status dictionary."""
    env_cfg = load_specialization_env()
    stored = load_specialization_meta(ctx)
    return {
        "configured": list(env_cfg.configured),
        "tiers": _normalize_tiers(stored.get("tiers")),
        "free_points": max(0, safe_api_int(stored.get("free_points", 0), 0)),
        "last_read_ts": _opt_pos_float(stored.get("last_read_ts")),
        "last_result": stored.get("last_result"),
    }


def get_specialization_planner_status(
    ctx: BridgeContext,
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Return specialization status with `enabled` and `failure_pause_until` for planners and `/bot_status`."""
    _ = now_ts
    env_cfg = load_specialization_env()
    stored = load_specialization_meta(ctx)
    return {
        "enabled": env_cfg.enabled,
        "configured": list(env_cfg.configured),
        "tiers": _normalize_tiers(stored.get("tiers")),
        "free_points": max(0, safe_api_int(stored.get("free_points", 0), 0)),
        "last_read_ts": _opt_pos_float(stored.get("last_read_ts")),
        "last_result": stored.get("last_result"),
        "failure_pause_until": _opt_pos_float(stored.get("failure_pause_until")),
    }


def get_specialization_mem_status(ctx: BridgeContext) -> dict[str, object]:
    """Return lock-free specialization status from in-memory mirror (never touches DB)."""
    env_cfg = load_specialization_env()
    raw = _SPEC_MEM.get(ctx)
    stored = _normalize_stored(raw) if isinstance(raw, Mapping) else _normalize_stored({})
    return {
        "enabled": env_cfg.enabled,
        "configured": list(env_cfg.configured),
        "tiers": _normalize_tiers(stored.get("tiers")),
        "free_points": max(0, safe_api_int(stored.get("free_points", 0), 0)),
        "last_read_ts": _opt_pos_float(stored.get("last_read_ts")),
        "last_result": stored.get("last_result"),
        "failure_pause_until": _opt_pos_float(stored.get("failure_pause_until")),
    }


def is_specialization_read_due(
    raw: Mapping[str, object],
    *,
    env_cfg: SpecializationEnvConfig,
    account_points: int | None = None,
    now_ts: float | None = None,
) -> tuple[bool, str | None]:
    """Return `(True, reason)` when `internalSpecs` should be read (daily Berlin OR tutorial/milestone trigger)."""
    if not env_cfg.enabled:
        return False, None
    stored = _normalize_stored(raw)
    pending = stored.get("pending_read_reason")
    if isinstance(pending, str) and pending:
        return True, pending
    prev_pts = _opt_nonneg_int(stored.get("last_read_account_points"))
    crossed = crossed_specialization_milestones(prev_pts, account_points)
    if crossed:
        return True, f"milestone:{crossed[-1]}"
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    last_read_ts = _opt_pos_float(stored.get("last_read_ts"))
    last_read_day = str(stored.get("last_read_day") or "")
    if last_read_ts is None and not last_read_day:
        return True, "initial"
    today = server_day_key(eff_now)
    if last_read_day == today:
        return False, None
    if last_read_ts is not None and (eff_now - last_read_ts) < SPECIALIZATION_MIN_DAILY_INTERVAL_SECONDS:
        return False, None
    return True, "daily"


def resolve_state_account_points(ctx: BridgeContext, state: GameState | None) -> int | None:
    """Resolve current known server account points from `state` or latest `ctx.rank_samples`."""
    if state is not None:
        pts = _opt_nonneg_int(state.account_points)
        if pts is not None and pts > 0:
            return pts
    for sample in reversed(ctx.rank_samples):
        if isinstance(sample, Mapping):
            pts = _opt_nonneg_int(sample.get("server_points"))
            if pts is not None and pts > 0:
                return pts
    return None


def note_specialization_tutorial_completed(
    ctx: BridgeContext,
    *,
    now_ts: float | None = None,
) -> bool:
    """Schedule one extra `internalSpecs` read when tutorial finishes (no-op if env disabled)."""
    if not load_specialization_env().enabled:
        return False
    eff_now = round(safe_api_float(now_ts, time.time()) if now_ts is not None else time.time(), 3)
    stored = load_specialization_meta(ctx)
    if stored.get("pending_read_reason") == "tutorial_completed":
        return False
    stored["pending_read_reason"] = "tutorial_completed"
    _save_meta(ctx, stored, ts=eff_now)
    return True


def record_specialization_observed(
    ctx: BridgeContext,
    parsed: SpecializationPageData | Mapping[str, object] | None,
    *,
    account_points: int | None = None,
    last_result: str | None = None,
    clear_pending: bool = True,
    failure_pause_until: float | None = None,
    clear_failure_pause: bool = False,
    ts: float | None = None,
) -> dict[str, object]:
    """Persist observed `internalSpecs` tiers/free_points and optional outcome into `meta`."""
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    stored = load_specialization_meta(ctx)
    if isinstance(parsed, SpecializationPageData):
        stored["tiers"] = _normalize_tiers(parsed.tiers)
        stored["free_points"] = max(0, int(parsed.free_points))
        stored["last_read_ts"] = eff_now
        stored["last_read_day"] = server_day_key(eff_now)
    elif isinstance(parsed, Mapping):
        stored["tiers"] = _normalize_tiers(parsed.get("tiers"))
        stored["free_points"] = max(0, safe_api_int(parsed.get("free_points", 0), 0))
        stored["last_read_ts"] = eff_now
        stored["last_read_day"] = server_day_key(eff_now)
    if account_points is not None and account_points > 0:
        stored["last_read_account_points"] = int(account_points)
    if clear_pending:
        stored["pending_read_reason"] = None
    if last_result is not None:
        stored["last_result"] = redact_text(_clean_str(last_result, 240).strip()) or None
    if clear_failure_pause:
        stored["failure_pause_until"] = 0.0
    elif failure_pause_until is not None:
        stored["failure_pause_until"] = round(max(0.0, float(failure_pause_until)), 3)
    _save_meta(ctx, stored, ts=eff_now)
    return get_specialization_dashboard_status(ctx)


def _menu_has_specialization_link(client: GameBrowserClient) -> bool:
    try:
        drv = client.driver
    except AttributeError:
        return True
    if drv is None:
        return True
    try:
        with client._driver_lock:
            client._switch_frame("F_Navi")
            return bool(drv.find_elements(By.CSS_SELECTOR, 'a[href*="action=internalSpecs"]'))
    except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
        raise
    except AttributeError:
        return True
    except BRIDGE_RUNTIME_ERRORS:
        return True


def sync_specialization_if_due(
    ctx: BridgeContext,
    client: GameBrowserClient,
    state: GameState | None = None,
    *,
    priority: str = "normal",
    now_ts: float | None = None,
) -> bool:
    """Read `internalSpecs` when enabled and due (daily Europe/Berlin, tutorial completion, or milestone crossing)."""
    env_cfg = load_specialization_env()
    if not env_cfg.enabled or ctx.rate_limit_remaining() > 0.0:
        return False
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    cur_points = resolve_state_account_points(ctx, state)
    due, _reason = is_specialization_read_due(
        load_specialization_meta(ctx),
        env_cfg=env_cfg,
        account_points=cur_points,
        now_ts=eff_now,
    )
    if not due or not _menu_has_specialization_link(client):
        return False
    try:
        with page_purpose("specialization", rank=RANK_PAGE_KIND):
            raw_html = call_with_optional_priority(client.navigate_menu, "internalSpecs", priority=priority)
        html = raw_html if isinstance(raw_html, str) else ""
    except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
        raise
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Periodic internalSpecs status read failed", exc_info=True)
        return False
    parsed = parse_specialization_page(html)
    if parsed is None:
        return False
    record_specialization_observed(ctx, parsed, account_points=cur_points, clear_pending=True, ts=eff_now)
    return True


def observe_specialization_html(ctx: BridgeContext, html: str) -> bool:
    """Passively parse and persist `internalSpecs` HTML after operator `navigate`."""
    parsed = parse_specialization_page(html)
    if parsed is None:
        return False
    record_specialization_observed(
        ctx, parsed, account_points=resolve_state_account_points(ctx, ctx.last_state), clear_pending=True
    )
    return True


__all__ = [
    "SPECIALIZATION_META_KEY",
    "SPECIALIZATION_MIN_DAILY_INTERVAL_SECONDS",
    "SPECIALIZATION_NOTIF_CATEGORY",
    "check_specialization_env_on_startup",
    "get_specialization_dashboard_status",
    "get_specialization_mem_status",
    "get_specialization_planner_status",
    "is_specialization_read_due",
    "load_specialization_meta",
    "note_specialization_tutorial_completed",
    "observe_specialization_html",
    "record_specialization_observed",
    "resolve_state_account_points",
    "sync_specialization_if_due",
]
