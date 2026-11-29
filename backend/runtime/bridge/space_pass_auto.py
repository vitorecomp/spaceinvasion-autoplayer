"""Post-execution Space Pass claim tracking (1/task/day) and one-shot post-claim `menu_refresh`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import time

from backend.core.economy_stacking import parse_multi_production_win_text
from backend.core.merchant_status import parse_assistant_duration_seconds, shortest_duration_for_source
from backend.parsing import extract_menu_action_links
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float
from backend.runtime.bridge._space_pass import get_space_pass_status, record_space_pass_observed
from backend.runtime.bridge._stacking_check import note_multi_production_detected
from backend.runtime.bridge.merchant_status import record_merchant_activation, record_merchant_menu_refresh
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient, RateLimitError
from backend.session.executor import ExecutionResult

_LOGGER = logging.getLogger(__name__)


def _resolve_task_period_and_name(
    ctx: BridgeContext,
    res: ExecutionResult,
    details: Mapping[str, object],
) -> tuple[str, str]:
    raw_task = details.get("task")
    if isinstance(raw_task, Mapping):
        tname = str(raw_task.get("name") or "").strip()
        tperiod = str(raw_task.get("period") or "").strip()
        if tname:
            return tperiod, tname
    target_name = str(res.action.target_name or "").strip()
    if target_name:
        raw_tasks = get_space_pass_status(ctx).get("tasks")
        if isinstance(raw_tasks, Sequence) and not isinstance(raw_tasks, (str, bytes)):
            low = target_name.lower()
            for item in raw_tasks:
                if isinstance(item, Mapping) and str(item.get("name") or "").strip().lower() == low:
                    return str(item.get("period") or "").strip(), str(item.get("name") or "").strip()
    return "", target_name


def _maybe_record_assistant_claim_activation(
    ctx: BridgeContext,
    res: ExecutionResult,
    details: Mapping[str, object],
    *,
    eff_now: float,
) -> None:
    containers: list[Mapping[str, object]] = [details]
    for k in ("task", "after_task"):
        sub = details.get(k)
        if isinstance(sub, Mapping):
            containers.append(sub)
    for c in containers:
        raw_rews = c.get("free_rewards") or c.get("rewards")
        rew_list = raw_rews if isinstance(raw_rews, Sequence) and not isinstance(raw_rews, (str, bytes)) else [raw_rews]
        for item in rew_list:
            if not isinstance(item, str):
                continue
            low = item.lower()
            if "assistant pack" in low or "merchant" in low:
                dur = parse_assistant_duration_seconds(item) or shortest_duration_for_source("space_pass")
                record_merchant_activation(
                    ctx, source="space_pass", now_ts=eff_now, started_ts=eff_now, duration_seconds=dur
                )
                return
    msg = str(res.message or "")
    if "assistant pack" in msg.lower():
        dur = parse_assistant_duration_seconds(msg) or shortest_duration_for_source("space_pass")
        record_merchant_activation(ctx, source="space_pass", now_ts=eff_now, started_ts=eff_now, duration_seconds=dur)


def _maybe_record_multi_prod_claim_detection(
    ctx: BridgeContext,
    res: ExecutionResult,
    details: Mapping[str, object],
    *,
    eff_now: float,
) -> None:
    texts: list[str] = []
    for c in (details, details.get("task"), details.get("after_task")):
        if not isinstance(c, Mapping):
            continue
        raw_rews = c.get("free_rewards") or c.get("rewards")
        rew_list = raw_rews if isinstance(raw_rews, Sequence) and not isinstance(raw_rews, (str, bytes)) else [raw_rews]
        for item in rew_list:
            if isinstance(item, str) and item.strip():
                texts.append(item.strip())
    if res.message:
        texts.append(str(res.message))
    for txt in texts:
        matched, fac, hrs = parse_multi_production_win_text(txt)
        if matched:
            note_multi_production_detected(
                ctx,
                source="space_pass",
                reward_text=txt,
                factor=fac,
                duration_hours=hrs,
                started_ts=eff_now,
                ts=eff_now,
            )
            return


def record_space_pass_claim_outcome(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    res: ExecutionResult,
    *,
    dry_run: bool,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Persist Space Pass status/attempt after `SPACE_PASS_CLAIM` and run `menu_refresh` once on live claim."""
    if res.action.kind != "SPACE_PASS_CLAIM":
        return None
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    details: Mapping[str, object] = res.details if isinstance(res.details, Mapping) else {}
    raw_parsed = details.get("parsed_space_pass")
    parsed_page = raw_parsed if isinstance(raw_parsed, Mapping) else None

    claimed_period = ""
    claimed_name = ""
    attempted_period = ""
    attempted_name = ""
    if not dry_run:
        attempted_period, attempted_name = _resolve_task_period_and_name(ctx, res, details)
        if bool(res.executed) and details.get("control_disappeared") is True:
            claimed_period = str(details.get("claimed_period") or attempted_period)
            claimed_name = str(details.get("claimed_name") or attempted_name)

    status: dict[str, object] | None = None
    if parsed_page is not None or attempted_name:
        status = record_space_pass_observed(
            ctx,
            parsed_page,
            claimed_period=claimed_period,
            claimed_name=claimed_name,
            attempted_period=attempted_period,
            attempted_name=attempted_name,
            ts=eff_now,
        )

    if not dry_run and bool(res.executed):
        _maybe_record_assistant_claim_activation(ctx, res, details, eff_now=eff_now)
        _maybe_record_multi_prod_claim_detection(ctx, res, details, eff_now=eff_now)
    if not dry_run and bool(res.executed) and client is not None:
        from backend.runtime.bridge._intel_messages import is_real_client_method

        if is_real_client_method(client, "refresh_menu_frame"):
            try:
                snap = client.refresh_menu_frame(priority="interactive")
                has_trade = any(link.action == "internalTrade" for link in extract_menu_action_links(snap.after_html))
                record_merchant_menu_refresh(ctx, navi_has_merchant=has_trade, now_ts=eff_now)
            except (RateLimitError, AntiBotChallengeError, SpaceInvasionAuthError):
                raise
            except BRIDGE_RUNTIME_ERRORS:
                _LOGGER.debug("Post-claim menu_refresh failed", exc_info=True)
    return status


__all__ = ["record_space_pass_claim_outcome"]
