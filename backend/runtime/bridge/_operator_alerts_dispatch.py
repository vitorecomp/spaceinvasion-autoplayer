"""Async/sync webhook message dispatch helper for operator alerts."""

from __future__ import annotations

from collections.abc import Callable
import inspect
import logging
import threading
from typing import Protocol, TypeGuard, runtime_checkable

from backend.core.instances import (
    format_instance_alert_title,
    resolve_instance_name,
    resolve_universe_hint,
)
from backend.core.redaction import redact_text
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import bounded_api_str
from backend.runtime.bridge._operator_alerts_text import (
    AlertRuntimeState,
    OperatorAlertSenderFn,
    build_operator_alert_test_response,
)
from backend.runtime.webhook_sender import WEBHOOK_SEND_ERRORS, load_alert_webhook_config, send_webhook_sync

_LOGGER = logging.getLogger(__name__)
_VALID_WEBHOOK_PRIORITIES: frozenset[str] = frozenset({"min", "low", "default", "high", "urgent", "max"})


class _PriorityAlertSenderFn(Protocol):
    def __call__(
        self,
        *,
        url: str,
        fmt: str,
        message: str,
        title: str,
        timeout: float = 5.0,
        priority: str = "urgent",
    ) -> tuple[bool, str | None]: ...


def _sender_accepts_priority(sender: OperatorAlertSenderFn) -> TypeGuard[_PriorityAlertSenderFn]:
    try:
        params = inspect.signature(sender).parameters
    except (ValueError, TypeError):
        return False
    return "priority" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


@runtime_checkable
class _HasAlertsEnabledProto(Protocol):
    operator_alerts_enabled: object


def is_operator_alerts_enabled(ctx: BridgeContext) -> bool:
    """Return True iff `StrategyConfig.operator_alerts_enabled` allows outbound alert webhooks."""
    cfg = ctx.strategy_config
    if isinstance(cfg, _HasAlertsEnabledProto):
        return bool(cfg.operator_alerts_enabled)
    return True


def dispatch_operator_alert_message(
    ctx: BridgeContext,
    rt: AlertRuntimeState,
    *,
    now_ts_fn: Callable[[AlertRuntimeState], float],
    url: str,
    fmt: str,
    title: str,
    message: str,
    priority: str = "urgent",
    sync_override: bool = False,
) -> tuple[bool, str | None]:
    """Send one alert synchronously or on a tracked daemon thread and update delivery status."""
    if not is_operator_alerts_enabled(ctx):
        return False, "Disabled"
    raw_title = bounded_api_str(title, default="SpaceInvasion bot alert")
    inst_name = resolve_instance_name()
    if inst_name:
        _, uni_label = resolve_universe_hint()
        raw_title = format_instance_alert_title(raw_title, instance=inst_name, universe_label=uni_label)
    clean_title = redact_text(raw_title)[:120]
    clean_msg = redact_text(bounded_api_str(message, default=""))[:1000]
    raw_prio = str(priority or "urgent").strip().lower()
    eff_priority = raw_prio if raw_prio in _VALID_WEBHOOK_PRIORITIES else "urgent"
    sender = rt.sender

    def _run_delivery() -> tuple[bool, str | None]:
        ok = False
        err_cls: str | None = None
        try:
            if sender is not None:
                if _sender_accepts_priority(sender):
                    res = sender(
                        url=url,
                        fmt=fmt,
                        message=clean_msg,
                        title=clean_title,
                        priority=eff_priority,
                        timeout=5.0,
                    )
                else:
                    res = sender(url=url, fmt=fmt, message=clean_msg, title=clean_title, timeout=5.0)
                ok = bool(res[0])
                raw_err = res[1]
                err_cls = str(raw_err).strip()[:64] if (not ok and raw_err) else (None if ok else "WebhookError")
            else:
                ok, err_cls = send_webhook_sync(
                    url=url,
                    fmt=fmt,
                    message=clean_msg,
                    title=clean_title,
                    priority=eff_priority,
                    timeout=5.0,
                )
        except WEBHOOK_SEND_ERRORS as exc:
            ok = False
            err_cls = type(exc).__name__
        done_ts = round(now_ts_fn(rt), 3)
        with rt.lock:
            if ok:
                rt.last_sent_ts = done_ts
                rt.last_error = None
            else:
                rt.last_error = err_cls or "WebhookError"
                _LOGGER.warning("Operator webhook delivery failed (%s)", rt.last_error)
        ctx.invalidate_dashboard_cache()
        return ok, (None if ok else (err_cls or "WebhookError"))

    if sync_override or rt.sync_dispatch:
        return _run_delivery()

    thread = threading.Thread(target=_run_delivery, name="si-operator-alert", daemon=True)
    with rt.lock:
        rt.inflight = [t for t in rt.inflight if t.is_alive()]
        rt.inflight.append(thread)
    thread.start()
    return True, None


def send_operator_alert_test_impl(
    ctx: BridgeContext,
    rt: AlertRuntimeState,
    *,
    now_ts_fn: Callable[[AlertRuntimeState], float],
    get_status_fn: Callable[[BridgeContext], dict[str, object]],
) -> dict[str, object]:
    """Send `"test alert from the SpaceInvasion bot"` synchronously and return status + error class."""
    url, fmt = load_alert_webhook_config()
    enabled = is_operator_alerts_enabled(ctx)
    if not enabled or not url:
        msg_txt = (
            "Operator alert webhooks are disabled in config (outbound POSTs stopped)."
            if not enabled
            else "Operator alert webhook is not configured (set SPACEINVASION_ALERT_WEBHOOK_URL)."
        )
        return build_operator_alert_test_response(
            configured=bool(url),
            fmt=fmt,
            sent=False,
            error=None,
            status=get_status_fn(ctx),
            message=msg_txt,
        )
    ok, err_cls = dispatch_operator_alert_message(
        ctx,
        rt,
        now_ts_fn=now_ts_fn,
        url=url,
        fmt=fmt,
        title="SpaceInvasion bot test alert",
        message="test alert from the SpaceInvasion bot",
        sync_override=True,
    )
    msg_txt = f"Test alert sent via {fmt} webhook." if ok else f"Test alert failed ({err_cls or 'WebhookError'})."
    return build_operator_alert_test_response(
        configured=True,
        fmt=fmt,
        sent=bool(ok),
        error=err_cls,
        status=get_status_fn(ctx),
        message=msg_txt,
    )
