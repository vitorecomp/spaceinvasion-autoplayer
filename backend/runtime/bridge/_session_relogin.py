"""Mid-session relogin event bookkeeping, 12-hour bell watchdog, and login-age hydration."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
import os
from pathlib import Path
import time
from typing import Protocol

from backend.core.browser_restart import (
    EVENT_SESSION_RELOGIN,
    RESULT_FAILED,
    RESULT_RELAUNCHED_OLD_ENTRYPOINT,
    RESULT_RESTARTED,
    SESSION_RELOGIN_NOTIFY_THRESHOLD,
    SESSION_RELOGIN_NOTIFY_WINDOW_SECONDS,
    fresh_login_flag_path,
)
from backend.core.redaction import redact_text
from backend.runtime.bridge._browser_ensure import capture_browser_login_outcome, consume_last_browser_login_outcome
from backend.runtime.bridge._browser_restart_status import ledger_total_pages
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._driver_pool import invalidate_bridge_client
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_float
from backend.runtime.bridge._ledgers_plan_eval import EVENT_BROWSER_RESTART, record_runtime_event
from backend.runtime.bridge._runtime_stats_flush import record_first_browser_call_for_ctx
from backend.runtime.bridge._session_loss_breadcrumb import (
    apply_session_loss_breadcrumb_details,
    build_session_loss_breadcrumb,
    clear_session_loss_breadcrumb_state,
    consume_pending_session_loss_breadcrumb,
)
from backend.runtime.bridge.universe_guard import UniverseMismatchError
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError, delete_saved_session_cookies
from backend.session.client import RateLimitError

_LOGGER = logging.getLogger(__name__)
_ENSURE_SESSION_FAILURE_ERRORS: tuple[type[BaseException], ...] = (
    AntiBotChallengeError,
    SpaceInvasionAuthError,
    UniverseMismatchError,
    *BRIDGE_RUNTIME_ERRORS,
)


class _SessionLifecycle(Protocol):
    def persist_runtime_state(self) -> None: ...


class _SessionFailureLifecycle(Protocol):
    def persist_runtime_state(self) -> None: ...
    def record_antibot_pause(self, exc: BaseException) -> None: ...
    def record_login_pause(self, exc: BaseException) -> None: ...


def sync_fresh_login_disk_state(
    sessions_dir: Path,
    account: object,
    *,
    enabled: bool,
    force_delete_cookies: bool = False,
) -> bool:
    """Create/remove `.browser_fresh_login_<acct>` flag and unlink saved cookie jar when armed."""
    flag_path = fresh_login_flag_path(sessions_dir, account)
    if not enabled:
        try:
            flag_path.unlink(missing_ok=True)
        except OSError:
            _LOGGER.debug("Failed to unlink fresh-login flag %s", redact_text(str(flag_path)), exc_info=True)
        return False

    was_absent = not flag_path.exists()
    sessions_dir.mkdir(parents=True, exist_ok=True)
    if was_absent:
        tmp = sessions_dir / f".tmp_{flag_path.name}.{os.getpid()}"
        tmp.write_text("1\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o644)
        except OSError:
            pass
        os.replace(tmp, flag_path)
    if force_delete_cookies or was_absent:
        delete_saved_session_cookies(sessions_dir, account)
    return True


def hydrate_login_history_from_events(ctx: BridgeContext) -> None:
    """Backfill `last_login_ts` from PostgreSQL `runtime_events` when unset in `runtime_state`."""
    if ctx.db is None:
        return
    br = ctx.browser_restart
    if br.last_login_ts <= 0.0:
        try:
            ev_rows = ctx.db.get_runtime_events(kinds=(EVENT_SESSION_RELOGIN, EVENT_BROWSER_RESTART), limit=20)
        except BRIDGE_RUNTIME_ERRORS:
            ev_rows = []
        for ev_login in ev_rows:
            if not isinstance(ev_login, Mapping):
                continue
            ev_ts = safe_api_float(ev_login.get("ts"), 0.0)
            det = ev_login.get("details")
            res = str(det.get("result") or "") if isinstance(det, Mapping) else ""
            is_ok = (ev_login.get("kind") == EVENT_SESSION_RELOGIN and res != RESULT_FAILED) or res in (
                RESULT_RESTARTED,
                RESULT_RELAUNCHED_OLD_ENTRYPOINT,
            )
            if ev_ts > 0.0 and is_ok:
                br.last_login_ts = max(br.last_login_ts, ev_ts)


def extract_login_flags(login_meta: Mapping[str, object]) -> tuple[bool | None, bool | None]:
    """Return `(form_submitted, portal_session_reused)` from tracked `BrowserLoginResult` metadata."""
    raw = login_meta.get("already_logged_in")
    if isinstance(raw, bool):
        return (not raw), raw
    return None, None


def record_startup_browser_login(ctx: BridgeContext, lifecycle: _SessionLifecycle) -> bool:
    """Persist `last_login_ts`, and reset the scheduled restart anchor on cold container fresh login."""
    meta = consume_last_browser_login_outcome()
    if not isinstance(meta, Mapping) or not bool(meta.get("performed")):
        return False
    br = ctx.browser_restart
    login_ts = safe_api_float(meta.get("ts"), 0.0) or time.time()
    cur_boot = str(br.last_known_boot_id or "").strip()
    cold_container_fresh = bool(
        cur_boot and cur_boot != str(br.hydrated_boot_id or "").strip() and meta.get("already_logged_in") is False
    )
    changed = False
    if login_ts > br.last_login_ts:
        br.last_login_ts = login_ts
        changed = True
    if cold_container_fresh:
        br.failed_fresh_login_boot_id = ""
        if login_ts > br.timer_anchor_ts:
            br.timer_anchor_ts = login_ts
            changed = True
    if changed:
        lifecycle.persist_runtime_state()
    return changed


def record_session_relogin_outcome(
    ctx: BridgeContext,
    lifecycle: _SessionLifecycle,
    *,
    attempt_ts: float,
    elapsed_s: float,
    pages_loaded: int,
    login_seconds: float | None,
    form_submitted: bool | None,
    portal_session_reused: bool | None,
    breadcrumb: Mapping[str, object] | None = None,
) -> None:
    """Record `session_relogin` without touching restart timers; emit bell alert from 3rd loss in 12h."""
    br = ctx.browser_restart
    prev_login = br.last_login_ts
    age_s = round(max(0.0, attempt_ts - prev_login), 3) if prev_login > 0.0 and attempt_ts >= prev_login else None
    br.last_login_ts = attempt_ts
    eff_login_s = round(max(0.0, float(login_seconds)), 3) if login_seconds is not None else None
    method_str = (
        "portal_reused"
        if portal_session_reused is True
        else ("form_submitted" if form_submitted is True else "unknown")
    )
    age_txt = f", session age {age_s:.0f}s" if age_s is not None else ""
    msg = (
        f"Recovered expired game session ({method_str}, {max(0, pages_loaded)} page(s), "
        f"{max(0.0, elapsed_s):.1f}s{age_txt}); restart schedule unchanged."
    )
    details: dict[str, object] = {
        "fresh_login": True,
        "boot_id_unchanged": True,
        "seconds_since_prev_login": age_s,
        "pages_loaded": max(0, int(pages_loaded)),
        "login_seconds": eff_login_s,
        "elapsed_seconds": round(max(0.0, elapsed_s), 2),
        "form_submitted": form_submitted,
        "portal_session_reused": portal_session_reused,
        "login_method": method_str,
    }
    apply_session_loss_breadcrumb_details(details, breadcrumb)
    record_runtime_event(
        ctx,
        EVENT_SESSION_RELOGIN,
        source="session_loss",
        message=redact_text(msg),
        details=details,
        ts=attempt_ts,
    )
    clear_session_loss_breadcrumb_state(ctx)
    if ctx.db is not None:
        try:
            recent = ctx.db.get_runtime_events(
                kinds=(EVENT_SESSION_RELOGIN,),
                since_ts=attempt_ts - SESSION_RELOGIN_NOTIFY_WINDOW_SECONDS,
                limit=50,
            )
            cnt_12h = 0
            for row in recent:
                row_det = row.get("details") if isinstance(row, Mapping) else None
                if isinstance(row_det, Mapping) and row_det.get("result") == RESULT_FAILED:
                    continue
                cnt_12h += 1
            if cnt_12h >= SESSION_RELOGIN_NOTIFY_THRESHOLD:
                bucket = max(0, int(attempt_ts // SESSION_RELOGIN_NOTIFY_WINDOW_SECONDS))
                ctx.db.create_or_bump_notification(
                    title=f"Frequent session relogins ({cnt_12h} in 12h)",
                    message=(
                        f"Game session dropped and relogged {cnt_12h} times in the last 12 hours "
                        f"(latest: {method_str}{age_txt})."
                    ),
                    help_prompt="Check whether BitMeUp session expiry shortened or another browser opened the account.",
                    severity="warning",
                    category="session_relogin",
                    action_kind="ENSURE_SESSION",
                    target_name="Browser Session",
                    dedupe_key=f"session_relogin_12h:{bucket}",
                    details={
                        "requires_action": False,
                        "count_12h": cnt_12h,
                        "window_hours": 12,
                        "seconds_since_prev_login": age_s,
                        "form_submitted": form_submitted,
                        "portal_session_reused": portal_session_reused,
                    },
                    requires_action=False,
                    ts=attempt_ts,
                )
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed checking/emitting session_relogin bell notification", exc_info=True)
    lifecycle.persist_runtime_state()
    ctx.invalidate_dashboard_cache()


def record_session_relogin_failure(
    ctx: BridgeContext,
    lifecycle: _SessionFailureLifecycle,
    *,
    exc: BaseException,
    elapsed_s: float,
    pages_loaded: int,
    now_ts: float,
    breadcrumb: Mapping[str, object] | None = None,
) -> None:
    """Record a failed unchanged-boot relogin without mutating restart schedule timers."""
    err_clean = bounded_api_str(redact_text(str(exc)), default="session relogin failed")
    ctx.browser_restart.last_error = err_clean[:256]
    details: dict[str, object] = {
        "fresh_login": True,
        "boot_id_unchanged": True,
        "result": RESULT_FAILED,
        "elapsed_seconds": round(max(0.0, elapsed_s), 2),
        "pages_loaded": max(0, int(pages_loaded)),
        "error": redact_text(err_clean)[:256],
    }
    apply_session_loss_breadcrumb_details(details, breadcrumb)
    record_runtime_event(
        ctx,
        EVENT_SESSION_RELOGIN,
        source="session_loss",
        message=redact_text(f"Session relogin failed: {err_clean}"),
        details=details,
        ts=now_ts,
    )
    clear_session_loss_breadcrumb_state(ctx)
    if isinstance(exc, AntiBotChallengeError):
        lifecycle.record_antibot_pause(exc)
    elif not isinstance(exc, UniverseMismatchError):
        lifecycle.record_login_pause(exc)
    lifecycle.persist_runtime_state()
    ctx.invalidate_dashboard_cache()


def run_ensure_session_with_tracking(
    ctx: BridgeContext,
    lifecycle: _SessionFailureLifecycle,
    *,
    fresh_mode: bool,
    clear_latch_fn: Callable[[BridgeContext], None],
) -> None:
    """Invoke `ensure_session_fn()` while tracking relogin telemetry (successes and failures)."""
    before_pages = ledger_total_pages()
    start_m = time.monotonic()
    attempt_ts = time.time()
    pending_bc = consume_pending_session_loss_breadcrumb(ctx)
    breadcrumb = (
        pending_bc if pending_bc is not None else build_session_loss_breadcrumb(ctx, command_kind="ensure_session")
    )
    try:
        invalidate_bridge_client(ctx)
        record_first_browser_call_for_ctx(ctx, command_fallback="ensure_session")
        with capture_browser_login_outcome() as login_meta:
            ctx.ensure_session_fn()
    except RateLimitError:
        raise
    except _ENSURE_SESSION_FAILURE_ERRORS as exc:
        if fresh_mode:
            elapsed_s = max(0.0, time.monotonic() - start_m)
            pages_loaded = max(0, ledger_total_pages() - before_pages)
            record_session_relogin_failure(
                ctx,
                lifecycle,
                exc=exc,
                elapsed_s=elapsed_s,
                pages_loaded=pages_loaded,
                now_ts=attempt_ts + elapsed_s,
                breadcrumb=breadcrumb,
            )
        else:
            clear_session_loss_breadcrumb_state(ctx)
        raise
    if fresh_mode:
        clear_latch_fn(ctx)
    if bool(login_meta.get("performed")):
        elapsed_s = max(0.0, time.monotonic() - start_m)
        pages_loaded = max(0, ledger_total_pages() - before_pages)
        form_sub, portal_reused = extract_login_flags(login_meta)
        if fresh_mode:
            record_session_relogin_outcome(
                ctx,
                lifecycle,
                attempt_ts=attempt_ts + elapsed_s,
                elapsed_s=elapsed_s,
                pages_loaded=pages_loaded,
                login_seconds=round(elapsed_s, 3),
                form_submitted=form_sub,
                portal_session_reused=portal_reused,
                breadcrumb=breadcrumb,
            )
        else:
            clear_session_loss_breadcrumb_state(ctx)
            ctx.browser_restart.last_login_ts = attempt_ts + elapsed_s
            lifecycle.persist_runtime_state()
    else:
        clear_session_loss_breadcrumb_state(ctx)


__all__ = [
    "extract_login_flags",
    "hydrate_login_history_from_events",
    "record_session_relogin_failure",
    "record_session_relogin_outcome",
    "record_startup_browser_login",
    "run_ensure_session_with_tracking",
    "sync_fresh_login_disk_state",
]
