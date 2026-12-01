"""Guarded dry-run inspection and live free Gift-O-Mat executor for `run_gift_o_mat`."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging

from selenium.common.exceptions import WebDriverException

from backend.core.christmas_event import (
    GIFT_COLORS,
    GIFT_O_MAT_ERROR_COOLDOWN_SECONDS,
    GIFT_O_MAT_EVENT_KIND,
    format_gift_balances_summary,
    normalize_gift_o_mat_hours,
)
from backend.core.model import GameState
from backend.core.page_purpose import command_context
from backend.core.redaction import redact_text
from backend.parsing.christmas_event import (
    extract_gift_o_mat_reward_text,
    is_confirmed_event_shop_html,
    parse_gift_o_mat_card,
    parse_header_gift_counters,
)
from backend.runtime.bridge._advent_ops import check_advent_preconditions
from backend.runtime.bridge._advent_state import get_advent_calendar_status
from backend.runtime.bridge._christmas_state import (
    get_christmas_event_status,
    load_christmas_event_meta,
    observe_event_shop_html,
    observe_event_shop_with_auto_credit,
    save_christmas_event_meta,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, sanitize_json_dict
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge._ledgers_plan_eval import record_runtime_event
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError, is_server_rate_limit_html
from backend.session.executor._christmas import execute_gift_o_mat_on_event_shop_impl

_LOGGER = logging.getLogger(__name__)
CHRISTMAS_NOTIF_CATEGORY: str = "christmas_event"


def _deferred_gift_o_mat_response(
    ctx: BridgeContext,
    *,
    reason: str,
    dry_run: bool,
    eff_now: float,
) -> dict[str, object]:
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "run_gift_o_mat",
            "dry_run": bool(dry_run),
            "deferred": True,
            "executed": False,
            "reason": reason,
            "status": get_christmas_event_status(ctx, now_ts=eff_now),
        }
    )


def _fail_closed_gift_o_mat(
    ctx: BridgeContext,
    meta: Mapping[str, object],
    msg: str,
    *,
    eff_now: float,
) -> dict[str, object]:
    clean_err = redact_text(msg)[:240]
    save_christmas_event_meta(
        ctx,
        {**meta, "last_error": clean_err, "last_error_ts": round(float(eff_now), 3)},
        ts=eff_now,
    )
    return sanitize_json_dict(
        {
            "ok": False,
            "command": "run_gift_o_mat",
            "dry_run": False,
            "executed": False,
            "error": clean_err,
            "status": get_christmas_event_status(ctx, now_ts=eff_now),
        }
    )


def _emit_haul_notification(ctx: BridgeContext, *, reward_text: str, ts: float) -> bool:
    if ctx.db is None or is_universe_mismatch_blocked(ctx):
        return False
    clean_msg = redact_text(reward_text)[:280] or "Gift-O-Mat haul collected."
    try:
        ctx.db.create_or_bump_notification(
            title="Gift-O-Mat Haul Collected",
            message=clean_msg,
            help_prompt=f"Christmas Event Gift-O-Mat collected free gifts ({clean_msg}).",
            severity="info",
            category=CHRISTMAS_NOTIF_CATEGORY,
            target_name="Gift-O-Mat",
            dedupe_key=f"gift_o_mat_{int(ts)}",
            requires_action=False,
            details={"reward_text": clean_msg},
        )
        return True
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed emitting Gift-O-Mat notification", exc_info=True)
        return False


def _gift_delta_text(before_html: str, after_html: str) -> str:
    b_gifts = parse_header_gift_counters(before_html)
    a_gifts = parse_header_gift_counters(after_html)
    if b_gifts and a_gifts:
        diffs = {c: max(0, int(a_gifts.get(c, 0)) - int(b_gifts.get(c, 0))) for c in GIFT_COLORS}
        if any(diffs.values()):
            parts = [f"+{diffs[c]} {c.title()}" for c in GIFT_COLORS if diffs[c] > 0]
            return f"{', '.join(parts)} ({format_gift_balances_summary(a_gifts)})"
    return extract_gift_o_mat_reward_text(before_html, after_html) or "Gift-O-Mat haul collected."


def _check_gift_o_mat_guards(
    ctx: BridgeContext,
    eff_state: GameState | None,
    meta: Mapping[str, object],
    *,
    dry_run: bool,
    auto: bool,
    eff_now: float,
) -> str | None:
    defer_reason = check_advent_preconditions(
        ctx,
        eff_state,
        dry_run=dry_run,
        auto=auto,
        eff_now=eff_now,
        feature_enabled=bool(ctx.strategy_config.christmas_gift_o_mat_auto),
    )
    if defer_reason is not None:
        return defer_reason
    adv_st = get_advent_calendar_status(ctx, now_ts=eff_now)
    if bool(adv_st.get("daily_login_bonus_present")) and bool(ctx.bot_control.get("daily_login_bonus_present", True)):
        return "daily_login_bonus_pending"
    err_ts = safe_api_float(meta.get("last_error_ts"), 0.0)
    if auto and err_ts > 0.0 and (eff_now - err_ts) < GIFT_O_MAT_ERROR_COOLDOWN_SECONDS:
        return "error_cooldown"
    if auto and not dry_run:
        st_now = get_christmas_event_status(ctx, now_ts=eff_now)
        if not bool(st_now.get("due")):
            raw_gom = meta.get("gift_o_mat")
            gom_state = str(raw_gom.get("state") or "") if isinstance(raw_gom, Mapping) else ""
            return "gift_o_mat_running" if gom_state == "running" else "gift_o_mat_not_due"
    return None


def _record_auto_credit_telemetry(ctx: BridgeContext, *, reward_txt: str, eff_now: float) -> bool:
    notif_ok = _emit_haul_notification(ctx, reward_text=reward_txt, ts=eff_now)
    record_runtime_event(
        ctx,
        GIFT_O_MAT_EVENT_KIND,
        message=f"Gift-O-Mat auto-credited: {reward_txt}"[:240],
        details={"reward_text": reward_txt, "auto_credit": True},
        ts=eff_now,
    )
    return notif_ok


def _record_gift_o_mat_collected(
    ctx: BridgeContext,
    eff_state: GameState | None,
    *,
    before_html: str,
    check_html: str,
    alert_txt: str,
    eff_now: float,
) -> dict[str, object]:
    reward_txt = redact_text(alert_txt or _gift_delta_text(before_html, check_html))[:240]
    observe_event_shop_html(
        ctx, check_html, state=eff_state, now_ts=eff_now, collected_now=True, reward_text=reward_txt
    )
    notif_ok = _emit_haul_notification(ctx, reward_text=reward_txt, ts=eff_now)
    record_runtime_event(
        ctx,
        GIFT_O_MAT_EVENT_KIND,
        message=f"Gift-O-Mat collected: {reward_txt}"[:240],
        details={"reward_text": reward_txt},
        ts=eff_now,
    )
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "run_gift_o_mat",
            "dry_run": False,
            "executed": True,
            "outcome": "collected",
            "collected": True,
            "started": False,
            "reward_text": reward_txt,
            "notification_emitted": notif_ok,
            "status": get_christmas_event_status(ctx, now_ts=eff_now),
        }
    )


def _execute_live_gift_o_mat(
    ctx: BridgeContext,
    client: GameBrowserClient,
    eff_state: GameState | None,
    meta: Mapping[str, object],
    *,
    eff_hours: int,
    eff_now: float,
) -> dict[str, object]:
    with command_context("run_gift_o_mat", overwrite=False):
        try:
            before_html, after_html, outcome, alert_txt = execute_gift_o_mat_on_event_shop_impl(
                ctx.live_executor._ctx,
                client,
                hours=eff_hours,
                inspect_only=False,
            )
        except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
            raise
        except (LookupError, RuntimeError, AttributeError, WebDriverException) as exc:
            return _fail_closed_gift_o_mat(ctx, meta, str(exc), eff_now=eff_now)

    check_html = after_html or before_html
    if is_server_rate_limit_html(check_html):
        raise RateLimitError("Rate limit page returned during Gift-O-Mat run.", retry_after=30.0)
    if not is_confirmed_event_shop_html(check_html):
        return _fail_closed_gift_o_mat(
            ctx, meta, "Unexpected non-event-shop HTML after Gift-O-Mat action.", eff_now=eff_now
        )

    if outcome == "collected":
        post_gom = parse_gift_o_mat_card(check_html)
        before_gifts = parse_header_gift_counters(before_html) or {}
        after_gifts = parse_header_gift_counters(check_html) or {}
        gifts_increased = any(int(after_gifts.get(c, 0)) > int(before_gifts.get(c, 0)) for c in GIFT_COLORS)
        if post_gom.state == "ready" and not gifts_increased:
            return _fail_closed_gift_o_mat(
                ctx,
                meta,
                "Gift-O-Mat collect click left #robot ready without increasing gift balances.",
                eff_now=eff_now,
            )
        return _record_gift_o_mat_collected(
            ctx, eff_state, before_html=before_html, check_html=check_html, alert_txt=alert_txt, eff_now=eff_now
        )

    if outcome == "started":
        _, auto_reward_txt = observe_event_shop_with_auto_credit(ctx, before_html, state=eff_state, now_ts=eff_now)
        auto_notif_ok = False
        if auto_reward_txt is not None:
            auto_notif_ok = _record_auto_credit_telemetry(ctx, reward_txt=auto_reward_txt, eff_now=eff_now)
            meta = load_christmas_event_meta(ctx, now_ts=eff_now)
        post_gom = parse_gift_o_mat_card(check_html)
        if post_gom.state == "idle":
            return _fail_closed_gift_o_mat(
                ctx, meta, "Gift-O-Mat Start click left hrobot idle without starting timer.", eff_now=eff_now
            )
        observe_event_shop_html(
            ctx, check_html, state=eff_state, now_ts=eff_now, selected_hours=eff_hours, started_now=True
        )
        record_runtime_event(
            ctx,
            "gift_o_mat_started",
            message=f"Gift-O-Mat started ({eff_hours}h)",
            details={"hours": eff_hours, "state": post_gom.state},
            ts=eff_now,
        )
        out: dict[str, object] = {
            "ok": True,
            "command": "run_gift_o_mat",
            "dry_run": False,
            "executed": True,
            "outcome": "started",
            "collected": False,
            "started": True,
            "hours": eff_hours,
            "auto_collected": auto_reward_txt is not None,
            "status": get_christmas_event_status(ctx, now_ts=eff_now),
        }
        if auto_reward_txt is not None:
            out["auto_reward_text"] = auto_reward_txt
            out["notification_emitted"] = auto_notif_ok
        return sanitize_json_dict(out)

    _, auto_reward_txt = observe_event_shop_with_auto_credit(ctx, check_html, state=eff_state, now_ts=eff_now)
    if auto_reward_txt is not None:
        _record_auto_credit_telemetry(ctx, reward_txt=auto_reward_txt, eff_now=eff_now)
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "run_gift_o_mat",
            "dry_run": False,
            "executed": False,
            "outcome": outcome,
            "collected": False,
            "started": False,
            "status": get_christmas_event_status(ctx, now_ts=eff_now),
        }
    )


def run_gift_o_mat_locked(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    state: GameState | None,
    *,
    client_provider: Callable[[], GameBrowserClient] | None = None,
    hours: int | None = None,
    dry_run: bool = True,
    auto: bool = False,
    refresh: bool = False,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Inspect (`dry_run=True`) or collect/start one free Gift-O-Mat cycle (`dry_run=False`)."""
    eff_state = state if state is not None else ctx.last_state
    eff_now = resolve_bridge_now_wall(ctx, eff_state, now_ts)
    eff_hours = normalize_gift_o_mat_hours(
        hours if hours is not None else ctx.strategy_config.christmas_gift_o_mat_hours
    )
    meta = load_christmas_event_meta(ctx, now_ts=eff_now)
    if (
        defer_reason := _check_gift_o_mat_guards(ctx, eff_state, meta, dry_run=dry_run, auto=auto, eff_now=eff_now)
    ) is not None:
        return _deferred_gift_o_mat_response(ctx, reason=defer_reason, dry_run=dry_run, eff_now=eff_now)

    if dry_run:
        if refresh and not auto:
            eff_cli = client if client is not None else (client_provider() if client_provider is not None else None)
            if eff_cli is not None:
                with command_context("run_gift_o_mat", overwrite=False):
                    try:
                        b_html, _, _, _ = execute_gift_o_mat_on_event_shop_impl(
                            ctx.live_executor._ctx, eff_cli, hours=eff_hours, inspect_only=True
                        )
                        _, auto_txt = observe_event_shop_with_auto_credit(ctx, b_html, state=eff_state, now_ts=eff_now)
                        if auto_txt is not None:
                            _record_auto_credit_telemetry(ctx, reward_txt=auto_txt, eff_now=eff_now)
                    except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
                        raise
                    except (LookupError, RuntimeError, AttributeError, WebDriverException) as exc:
                        return _deferred_gift_o_mat_response(
                            ctx, reason=redact_text(str(exc))[:160], dry_run=True, eff_now=eff_now
                        )
        st_out = get_christmas_event_status(ctx, now_ts=eff_now)
        return sanitize_json_dict(
            {
                "ok": True,
                "command": "run_gift_o_mat",
                "dry_run": True,
                "executed": False,
                "hours": eff_hours,
                "would_run": bool(st_out.get("due")),
                "status": st_out,
            }
        )

    eff_client = client if client is not None else (client_provider() if client_provider is not None else None)
    if eff_client is None:
        return sanitize_json_dict(
            {
                "ok": False,
                "command": "run_gift_o_mat",
                "dry_run": False,
                "executed": False,
                "error": "No browser client.",
            }
        )
    return _execute_live_gift_o_mat(ctx, eff_client, eff_state, meta, eff_hours=eff_hours, eff_now=eff_now)


__all__ = ["CHRISTMAS_NOTIF_CATEGORY", "run_gift_o_mat_locked"]
