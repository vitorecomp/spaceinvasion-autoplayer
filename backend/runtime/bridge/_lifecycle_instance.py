"""Instance-aware login gate pause helper for `BridgeLifecycleService`."""

from __future__ import annotations

from collections.abc import Callable

from backend.core.instances import resolve_novnc_port
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._lifecycle_gates import record_gate_pause, resolve_login_gate_message
from backend.runtime.bridge.universe_guard import UniverseMismatchError, is_universe_mismatch_blocked


def record_login_pause_for_ctx(
    ctx: BridgeContext,
    persist_runtime_fn: Callable[[], None],
    exc: BaseException | str,
    *,
    account: str | None = None,
) -> None:
    """Auto-pause automation when manual browser login / universe selection is required."""
    if isinstance(exc, UniverseMismatchError) or is_universe_mismatch_blocked(ctx):
        return
    if account is not None and str(account).strip():
        ctx.account = str(account).strip()
    msg = resolve_login_gate_message(ctx, exc)
    novnc_port = resolve_novnc_port(ctx.novnc_url)
    record_gate_pause(
        ctx,
        persist_runtime_fn,
        flag_key="login_blocked",
        msg_key="login_message",
        message=msg,
        title="Login / Universe Selection Required",
        help_prompt=(
            "Page refreshes and automation are paused while awaiting manual sign-in. "
            f"Log in and join the target universe in Chrome (noVNC :{novnc_port}), then click Resume."
        ),
        severity="error",
        category="login_gate",
        action_kind="LOGIN_REQUIRED",
        dedupe_key="login:gate",
    )


__all__ = ["record_login_pause_for_ctx"]
