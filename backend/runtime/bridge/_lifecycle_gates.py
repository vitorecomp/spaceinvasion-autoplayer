"""Shared manual gate pause, post-gate resume feedback, fast-resume, and cause ledger helpers."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import logging
import threading
import time
from weakref import WeakKeyDictionary

from backend.core.page_purpose import current_command_kind, current_requested_page
from backend.core.redaction import redact_text
from backend.runtime.bridge._boot_probation import count_spy_opens_last_60m, resolve_boot_elapsed_seconds
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway
from backend.runtime.bridge._gate_hygiene import (
    arm_post_gate_hygiene,
    clear_post_gate_deferred_syncs,
    compute_galaxy_views_since_gate,
    compute_pages_last_hour,
    compute_pages_since_previous_gate,
)
from backend.runtime.bridge._gate_hygiene import format_gate_ledger_entry as _format_gate_ledger_entry
from backend.runtime.bridge._gate_hygiene import normalize_recent_action_kinds as _normalize_recent_action_kinds
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_float, safe_api_int
from backend.runtime.bridge._ledgers_plan_eval import EVENT_GATE_CLEARED, EVENT_GATE_DETECTED, record_runtime_event
from backend.runtime.bridge._planet_switch_hold import reset_planet_switch_hold_baseline
from backend.runtime.bridge._snapshot_rebuilder import mark_snapshot_dirty_for
from backend.runtime.bridge.operator_alerts import evaluate_operator_alerts
from backend.runtime.postgres_ctl import get_process_env

_LOGGER = logging.getLogger(__name__)

GATE_RESUMING_TIMEOUT_SECONDS: float = 300.0
POST_GATE_FAST_RESUME_MAX_SECONDS: float = 120.0
GATE_RESUMING_MESSAGE: str = "Resuming — the bot first reads the game again; the first action follows in about a minute"


@dataclass
class _GateResumeRuntime:
    post_gate_fast_resume: bool = False
    fast_resume_started_ts: float = 0.0
    last_gate_cleared_ts: float = 0.0
    recent_action_kinds: deque[str] = field(default_factory=lambda: deque(maxlen=5))
    latest_gate_cache: dict[str, object] | None = None
    latest_gate_loaded: bool = False


_GATE_RT_LOCK = threading.Lock()
_GATE_RT_BY_CTX: WeakKeyDictionary[BridgeContext, _GateResumeRuntime] = WeakKeyDictionary()


def _gate_rt(ctx: BridgeContext) -> _GateResumeRuntime:
    with _GATE_RT_LOCK:
        rt = _GATE_RT_BY_CTX.get(ctx)
        if rt is None:
            rt = _GateResumeRuntime()
            _GATE_RT_BY_CTX[ctx] = rt
        return rt


def _copy_gate_entry(entry: Mapping[str, object] | None) -> dict[str, object] | None:
    if entry is None:
        return None
    copied = dict(entry)
    raw_kinds = copied.get("last_executed_action_kinds")
    copied["last_executed_action_kinds"] = list(raw_kinds) if isinstance(raw_kinds, list) else []
    return copied


def get_last_gate_cleared_ts(ctx: BridgeContext) -> float:
    """Return the persisted wall-clock timestamp when the previous gate was cleared."""
    with _GATE_RT_LOCK:
        rt = _GATE_RT_BY_CTX.get(ctx)
        return round(float(rt.last_gate_cleared_ts), 3) if (rt is not None and rt.last_gate_cleared_ts > 0.0) else 0.0


def set_last_gate_cleared_ts(ctx: BridgeContext, ts_val: float) -> None:
    """Restore the persisted wall-clock timestamp when the previous gate was cleared."""
    rt = _gate_rt(ctx)
    cleaned = round(max(0.0, safe_api_float(ts_val, 0.0)), 3)
    with _GATE_RT_LOCK:
        rt.last_gate_cleared_ts = cleaned


def _is_paused_or_gated(ctx: BridgeContext) -> bool:
    bc = ctx.bot_control
    return bool(bc.get("paused") or bc.get("captcha_blocked") or bc.get("login_blocked"))


def mark_gate_resuming(ctx: BridgeContext, *, now_ts: float | None = None) -> None:
    """Enter the post-gate resuming window until first fresh live state, executed action, or 300s timeout."""
    started = round(max(0.0, time.time() if now_ts is None else float(now_ts)), 3)
    until = round(started + GATE_RESUMING_TIMEOUT_SECONDS, 3)
    ctx.bot_control.update({"resuming_from_gate": True, "resuming_started_ts": started, "resuming_until_ts": until})
    ctx.bot_control.pop("post_gate_fast_resume_done", None)
    rt = _gate_rt(ctx)
    with _GATE_RT_LOCK:
        rt.post_gate_fast_resume = True
        rt.fast_resume_started_ts = started
        rt.last_gate_cleared_ts = started
    arm_post_gate_hygiene(ctx, cleared_ts=started)
    reset_planet_switch_hold_baseline(ctx, clear_blocked_hold=True)


def clear_gate_resuming(
    ctx: BridgeContext,
    *,
    clear_fast_resume: bool = False,
    clear_deferred_syncs: bool = False,
) -> bool:
    """Clear post-gate resuming flags on `ctx.bot_control`; return True if previously active."""
    was = bool(ctx.bot_control.get("resuming_from_gate"))
    for k in ("resuming_from_gate", "resuming_started_ts", "resuming_until_ts", "post_gate_fast_resume_done"):
        ctx.bot_control.pop(k, None)
    if clear_fast_resume:
        rt = _gate_rt(ctx)
        with _GATE_RT_LOCK:
            rt.post_gate_fast_resume = False
            rt.fast_resume_started_ts = 0.0
    if clear_deferred_syncs:
        clear_post_gate_deferred_syncs(ctx)
    if was:
        ctx.snapshot_dirty = True
        mark_snapshot_dirty_for(ctx)
    return was


def sync_gate_resuming_state(ctx: BridgeContext, *, now_ts: float | None = None) -> bool:
    """Expire or clear `resuming_from_gate` if paused, gated, or past its 5-minute deadline."""
    if _is_paused_or_gated(ctx):
        return clear_gate_resuming(ctx, clear_fast_resume=True)
    if not ctx.bot_control.get("resuming_from_gate"):
        return False
    until = safe_api_float(ctx.bot_control.get("resuming_until_ts"), 0.0)
    now = time.time() if now_ts is None else float(now_ts)
    if until <= 0.0 or now >= until:
        return clear_gate_resuming(ctx, clear_fast_resume=True)
    return False


def note_live_state_for_gate_resume(ctx: BridgeContext, *, now_ts: float | None = None) -> bool:
    """Clear `resuming_from_gate` on first fresh live browser state after `resuming_started_ts`."""
    if not ctx.bot_control.get("resuming_from_gate") or _is_paused_or_gated(ctx):
        return False
    now = time.time() if now_ts is None else float(now_ts)
    started = safe_api_float(ctx.bot_control.get("resuming_started_ts"), 0.0)
    if started > 0.0 and now < started:
        return False
    return clear_gate_resuming(ctx, clear_fast_resume=False)


def hydrate_gate_resume_state(
    ctx: BridgeContext, rt_data: Mapping[str, object], *, now_ts: float | None = None
) -> None:
    """Restore gate-clear timestamp and unexpired `resuming_from_gate` window from DB state."""
    cleared_ts = safe_api_float(rt_data.get("last_gate_cleared_ts"), 0.0)
    if cleared_ts > 0.0:
        set_last_gate_cleared_ts(ctx, cleared_ts)
    bc = rt_data.get("bot_control")
    if isinstance(bc, Mapping) and bool(bc.get("resuming_from_gate")):
        started = safe_api_float(bc.get("resuming_started_ts"), 0.0)
        until = safe_api_float(bc.get("resuming_until_ts"), 0.0)
        now = time.time() if now_ts is None else float(now_ts)
        if not _is_paused_or_gated(ctx) and until > now:
            ctx.bot_control["resuming_from_gate"] = True
            if started > 0.0:
                ctx.bot_control["resuming_started_ts"] = round(started, 3)
            ctx.bot_control["resuming_until_ts"] = round(until, 3)
            fast_done = bool(bc.get("post_gate_fast_resume_done"))
            if fast_done:
                ctx.bot_control["post_gate_fast_resume_done"] = True
            rt = _gate_rt(ctx)
            with _GATE_RT_LOCK:
                rt.post_gate_fast_resume = not fast_done
                rt.fast_resume_started_ts = round(started, 3) if (not fast_done and started > 0.0) else 0.0
            return
    clear_gate_resuming(ctx, clear_fast_resume=True)


def can_use_fast_resume_planets_only(ctx: BridgeContext) -> bool:
    """Return True when cached planets/queues exist, home is inside cooldown, and no queues matured."""
    st = ctx.last_state
    if st is None or not st.planets or st.active_planet_id is None or st.active_planet_id <= 0:
        return False
    if st.active_planet() is None or any(a.hostile for a in (st.fleet_alerts or ())):
        return False
    from backend.runtime.bridge._resume_safe import is_fast_resume_planets_only_allowed

    return is_fast_resume_planets_only_allowed(ctx)


def is_post_gate_fast_resume(ctx: BridgeContext, *, now_ts: float | None = None) -> bool:
    """Return True after clearing a gate until the first action executes or 120s elapses."""
    now = time.time() if now_ts is None else float(now_ts)
    sync_gate_resuming_state(ctx, now_ts=now)
    rt = _gate_rt(ctx)
    with _GATE_RT_LOCK:
        if not rt.post_gate_fast_resume:
            return False
        started = safe_api_float(ctx.bot_control.get("resuming_started_ts"), 0.0) or rt.fast_resume_started_ts
        if started > 0.0 and (now - started) >= POST_GATE_FAST_RESUME_MAX_SECONDS:
            rt.post_gate_fast_resume = False
            rt.fast_resume_started_ts = 0.0
            if ctx.bot_control.get("resuming_from_gate"):
                ctx.bot_control["post_gate_fast_resume_done"] = True
            return False
        return True


def consume_post_gate_fast_resume(ctx: BridgeContext) -> bool:
    """Consume and clear the one-shot post-gate fast-resume flag after state capture succeeds."""
    if ctx.bot_control.get("resuming_from_gate"):
        ctx.bot_control["post_gate_fast_resume_done"] = True
    rt = _gate_rt(ctx)
    with _GATE_RT_LOCK:
        was = bool(rt.post_gate_fast_resume)
        rt.post_gate_fast_resume = False
        rt.fast_resume_started_ts = 0.0
        return was


def note_executed_action_for_gate_ledger(ctx: BridgeContext, action_kind: object) -> bool:
    """Track recent executed action kinds and end any active gate-resuming state."""
    kind_clean = bounded_api_str(action_kind, default="").strip().upper()[:64]
    rt = _gate_rt(ctx)
    with _GATE_RT_LOCK:
        if kind_clean:
            rt.recent_action_kinds.append(kind_clean)
    return clear_gate_resuming(ctx, clear_fast_resume=True)


def build_gate_detected_details(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Assemble structured cause-analysis fields captured when a gate stops automation."""
    now = time.time() if now_ts is None else float(now_ts)
    cmd_kind = bounded_api_str(current_command_kind(), default="").strip() or None
    req_page = redact_text(bounded_api_str(current_requested_page(), default="").strip()) or None

    rt = _gate_rt(ctx)
    with _GATE_RT_LOCK:
        prev_cleared = float(rt.last_gate_cleared_ts)
        mem_recent = list(reversed(rt.recent_action_kinds))

    if prev_cleared <= 0.0 and ctx.db is not None:
        try:
            prev_ev = ctx.db.get_latest_runtime_event(kinds=(EVENT_GATE_CLEARED,))
            if isinstance(prev_ev, Mapping):
                ev_ts = safe_api_float(prev_ev.get("ts"), 0.0)
                if ev_ts > 0.0:
                    prev_cleared = ev_ts
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to query previous gate_cleared event", exc_info=True)

    since_cleared = round(max(0.0, now - prev_cleared), 3) if prev_cleared > 0.0 else None
    since_boot = resolve_boot_elapsed_seconds(ctx, now_ts=now)
    spy_opens_60m = count_spy_opens_last_60m(ctx, now_ts=now)
    pv_60 = max(0, safe_api_int(ctx.page_limiter.views_last_60s(), 0))
    pv_hour = compute_pages_last_hour(ctx)
    pages_since_prev = compute_pages_since_previous_gate(ctx, prev_cleared_ts=prev_cleared)
    gal_views_since_prev = compute_galaxy_views_since_gate(ctx, prev_cleared_ts=prev_cleared)

    recent_kinds: list[str] = []
    if ctx.db is not None:
        try:
            recent_kinds = _normalize_recent_action_kinds(ctx.db.get_recent_executed_action_kinds(limit=5))
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to query recent executed action kinds", exc_info=True)
    if not recent_kinds and mem_recent:
        recent_kinds = _normalize_recent_action_kinds(mem_recent)

    return {
        "command_kind": cmd_kind,
        "requested_page": req_page,
        "seconds_since_previous_gate_cleared": since_cleared,
        "seconds_since_api_boot": since_boot,
        "spy_opens_last_60m": spy_opens_60m,
        "page_views_last_60s": pv_60,
        "pages_last_hour": pv_hour,
        "pages_since_previous_gate": pages_since_prev,
        "galaxy_views_since_gate": gal_views_since_prev,
        "last_executed_action_kinds": recent_kinds[:5],
    }


def get_latest_gate_event(ctx: BridgeContext) -> dict[str, object] | None:
    """Return the latest persisted `gate_detected` entry flattened for the dashboard, or None."""
    rt = _gate_rt(ctx)
    with _GATE_RT_LOCK:
        if rt.latest_gate_loaded:
            return _copy_gate_entry(rt.latest_gate_cache)

    entry: dict[str, object] | None = None
    if ctx.db is not None:
        try:
            raw = ctx.db.get_latest_runtime_event(kinds=(EVENT_GATE_DETECTED,))
            if isinstance(raw, Mapping):
                raw_det = raw.get("details")
                entry = _format_gate_ledger_entry(
                    ts=safe_api_float(raw.get("ts"), 0.0),
                    kind=bounded_api_str(raw.get("kind"), default=EVENT_GATE_DETECTED),
                    source=bounded_api_str(raw.get("source"), default="bridge"),
                    message=bounded_api_str(raw.get("message"), default=""),
                    details=raw_det if isinstance(raw_det, Mapping) else None,
                )
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to load latest gate_detected event", exc_info=True)

    with _GATE_RT_LOCK:
        rt.latest_gate_cache = _copy_gate_entry(entry)
        rt.latest_gate_loaded = True
    return _copy_gate_entry(entry)


def resolve_login_gate_message(ctx: BridgeContext, exc: BaseException | str) -> str:
    """Build a concise, redacted operator prompt asking them to log in / join universe and Resume."""
    env_uni = str(get_process_env().get("SPACEINVASION_UNIVERSE", "") or "").strip()
    acct = str(ctx.account or "").strip()
    target = env_uni or (acct if acct and acct.lower() != "default" else "")
    prefix = (
        f"Log in / join universe {redact_text(target)} in the browser, then Resume."
        if target
        else "Log in / join universe in the browser, then Resume."
    )
    detail = redact_text(bounded_api_str(exc, default="")).strip()
    if detail and "log in" not in detail.lower() and "join universe" not in detail.lower():
        return bounded_api_str(f"{prefix} ({detail})", default=prefix)
    return prefix


def record_gate_pause(
    ctx: BridgeContext,
    persist_fn: Callable[[], None],
    *,
    flag_key: str,
    msg_key: str,
    message: str,
    title: str,
    help_prompt: str,
    severity: str,
    category: str,
    action_kind: str,
    dedupe_key: str,
) -> None:
    """Set paused + gate flag in `bot_control`, persist runtime state, and emit one UI notification."""
    already_blocked = bool(ctx.bot_control.get(flag_key))
    ctx.bot_control["paused"] = True
    ctx.bot_control[flag_key] = True
    ctx.bot_control[msg_key] = message
    db = ctx.db
    if not already_blocked and db is not None:
        try:
            db.create_or_bump_notification(
                title=title,
                message=message,
                help_prompt=help_prompt,
                severity=severity,
                category=category,
                action_kind=action_kind,
                dedupe_key=dedupe_key,
            )
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.warning("Failed to persist %s notification", category, exc_info=True)
    if not already_blocked:
        now_ts = time.time()
        clear_gate_resuming(ctx, clear_fast_resume=True, clear_deferred_syncs=True)
        details = build_gate_detected_details(ctx, now_ts=now_ts)
        record_runtime_event(ctx, EVENT_GATE_DETECTED, message=message, details=details)
        entry = _format_gate_ledger_entry(
            ts=now_ts, kind=EVENT_GATE_DETECTED, source="bridge", message=message, details=details
        )
        rt = _gate_rt(ctx)
        with _GATE_RT_LOCK:
            rt.latest_gate_cache = _copy_gate_entry(entry)
            rt.latest_gate_loaded = True
        persist_fn()
    ctx.snapshot_dirty = True
    mark_snapshot_dirty_for(ctx)
    evaluate_operator_alerts(ctx)


def ack_gate_notifications_locked(
    db: RuntimeDatabaseGateway | None,
    *,
    dedupe_keys: tuple[str, ...],
    categories: tuple[str, ...],
    who: str = "bot:gate_resume",
    why: str = "Gate cleared and bot resumed",
    now_ts: float | None = None,
) -> int:
    """Soft-delete active gate notifications matching any of `dedupe_keys` or `categories`."""
    from backend.runtime.bridge._notif_autoclose import ack_gate_notifications_with_resolution_locked

    return ack_gate_notifications_with_resolution_locked(
        db, dedupe_keys=dedupe_keys, categories=categories, who=who, why=why, now_ts=now_ts
    )
