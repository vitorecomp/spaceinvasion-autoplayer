"""Post-execution outcome recording, 24h failure pause, and deduped console alerts for Specialization."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import time

from backend.core.model import GameState
from backend.core.redaction import redact_text
from backend.core.specialization import SPECIALIZATION_FAILURE_PAUSE_SECONDS
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_gateway_common import _clean_str
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, safe_api_int
from backend.runtime.bridge.specialization import (
    SPECIALIZATION_NOTIF_CATEGORY,
    get_specialization_dashboard_status,
    record_specialization_observed,
    resolve_state_account_points,
)
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked
from backend.session.executor import ExecutionResult

_LOGGER = logging.getLogger(__name__)


def format_specialization_candidates_summary(candidates: Sequence[object]) -> str:
    """Format a compact redacted candidate summary string for operator console alerts."""
    lines: list[str] = []
    for item in candidates:
        if not isinstance(item, Mapping):
            continue
        idx = safe_api_int(item.get("index"), 0)
        tag = _clean_str(item.get("tag"), 24)
        txt = redact_text(_clean_str(item.get("text"), 80))
        href = redact_text(_clean_str(item.get("href"), 120)) if item.get("href") else ""
        onclick = redact_text(_clean_str(item.get("onclick"), 120)) if item.get("onclick") else ""
        parts = [f"#{idx} <{tag}>"]
        if txt:
            parts.append(f"text={txt!r}")
        if href:
            parts.append(f"href={href!r}")
        if onclick:
            parts.append(f"onclick={onclick!r}")
        lines.append(" ".join(parts))
    return "; ".join(lines) if lines else "none"


def _raise_specialization_alert(
    ctx: BridgeContext,
    *,
    title: str,
    message: str,
    help_prompt: str,
    severity: str,
    target_path: str,
    dedupe_key: str,
    details: dict[str, object],
    ts: float,
) -> None:
    if ctx.db is None or is_universe_mismatch_blocked(ctx):
        return
    try:
        ctx.db.create_or_bump_notification(
            title=redact_text(title)[:180],
            message=redact_text(message)[:1000],
            help_prompt=redact_text(help_prompt)[:600],
            severity=severity,
            category=SPECIALIZATION_NOTIF_CATEGORY,
            action_kind="SPECIALIZATION_SPEND",
            target_name=target_path or "specialization",
            dedupe_key=dedupe_key[:180],
            details=details,
            ts=ts,
        )
        ctx.invalidate_dashboard_cache()
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to raise specialization operator alert", exc_info=True)


def _record_verification_failure(
    ctx: BridgeContext,
    res: ExecutionResult,
    details: Mapping[str, object],
    parsed_map: Mapping[str, object] | None,
    *,
    target_path: str,
    cur_points: int | None,
    eff_now: float,
) -> dict[str, object]:
    pause_until = eff_now + SPECIALIZATION_FAILURE_PAUSE_SECONDS
    status = record_specialization_observed(
        ctx,
        parsed_map,
        account_points=cur_points,
        last_result=f"verification_failed:{target_path}",
        clear_pending=True,
        failure_pause_until=pause_until,
        ts=eff_now,
    )
    _raise_specialization_alert(
        ctx,
        title=f"Specialization spend verification failed ({target_path or 'unknown'})",
        message=str(res.validation_error or res.message or "Post-click verification failed."),
        help_prompt=(
            "Automatic specialization spending is paused for 24 hours. Inspect internalSpecs in Chrome "
            "or run `specialization_status` / `specialization_spend` with `dry_run: true`."
        ),
        severity="error",
        target_path=target_path,
        dedupe_key=f"specialization:verify_failed:{target_path or 'any'}",
        details={
            "target_path": target_path,
            "before_tier": details.get("before_tier"),
            "after_tier": details.get("after_tier"),
            "before_free_points": details.get("before_free_points"),
            "after_free_points": details.get("after_free_points"),
            "pause_until": pause_until,
        },
        ts=eff_now,
    )
    return status


def _record_candidate_ambiguity(
    ctx: BridgeContext,
    res: ExecutionResult,
    cand_seq: list[object],
    parsed_map: Mapping[str, object] | None,
    *,
    alert_reason: str,
    target_path: str,
    cur_points: int | None,
    eff_now: float,
) -> dict[str, object]:
    pause_until = eff_now + SPECIALIZATION_FAILURE_PAUSE_SECONDS
    cand_summary = format_specialization_candidates_summary(cand_seq)
    status = record_specialization_observed(
        ctx,
        parsed_map,
        account_points=cur_points,
        last_result=f"{alert_reason}:{target_path}",
        clear_pending=True,
        failure_pause_until=pause_until,
        ts=eff_now,
    )
    title = (
        f"Specialization spend paused: no safe control found for {target_path}"
        if alert_reason == "zero_candidates"
        else f"Specialization spend paused: {len(cand_seq)} candidates for {target_path}"
    )
    _raise_specialization_alert(
        ctx,
        title=title,
        message=f"{res.message} Candidates: {cand_summary}",
        help_prompt=(
            "No click was performed. Inspect the candidates with `specialization_spend` (`dry_run: true`) "
            "and pass `candidate_index` with `dry_run: false` to pick explicitly."
        ),
        severity="warning",
        target_path=target_path,
        dedupe_key=f"specialization:{alert_reason}:{target_path or 'any'}",
        details={"target_path": target_path, "alert_reason": alert_reason, "candidates": cand_seq},
        ts=eff_now,
    )
    return status


def record_specialization_outcome(
    ctx: BridgeContext,
    res: ExecutionResult,
    *,
    dry_run: bool,
    state: GameState | None = None,
    now_ts: float | None = None,
) -> dict[str, object] | None:
    """Persist observed `internalSpecs` state and raise single deduped alerts / 24h pause on failure."""
    if res.action.kind != "SPECIALIZATION_SPEND":
        return None
    eff_now = round(safe_api_float(now_ts, time.time()) if now_ts is not None else time.time(), 3)
    details: Mapping[str, object] = res.details if isinstance(res.details, Mapping) else {}
    raw_parsed = details.get("parsed_specialization")
    parsed_map = raw_parsed if isinstance(raw_parsed, Mapping) else None
    cur_points = resolve_state_account_points(ctx, state)
    target_path = _clean_str(details.get("target_path") or res.action.target_name, 32).strip().lower()

    if dry_run:
        if parsed_map is not None:
            return record_specialization_observed(
                ctx, parsed_map, account_points=cur_points, clear_pending=False, ts=eff_now
            )
        return get_specialization_dashboard_status(ctx)

    if res.executed and res.validated:
        after_tier = safe_api_int(details.get("after_tier"), 0)
        return record_specialization_observed(
            ctx,
            parsed_map,
            account_points=cur_points,
            last_result=f"ok:{target_path}:tier_{after_tier}",
            clear_pending=True,
            clear_failure_pause=True,
            ts=eff_now,
        )

    if bool(details.get("verification_failed")) or (res.executed and not res.validated):
        return _record_verification_failure(
            ctx, res, details, parsed_map, target_path=target_path, cur_points=cur_points, eff_now=eff_now
        )

    alert_reason = _clean_str(details.get("alert_reason"), 64).strip()
    if alert_reason in ("zero_candidates", "multiple_candidates"):
        raw_cands = details.get("candidates")
        cand_seq: list[object] = (
            list(raw_cands) if isinstance(raw_cands, Sequence) and not isinstance(raw_cands, (str, bytes)) else []
        )
        return _record_candidate_ambiguity(
            ctx,
            res,
            cand_seq,
            parsed_map,
            alert_reason=alert_reason,
            target_path=target_path,
            cur_points=cur_points,
            eff_now=eff_now,
        )

    return record_specialization_observed(
        ctx,
        parsed_map,
        account_points=cur_points,
        last_result=f"aborted:{_clean_str(res.validation_error or 'error', 64)}",
        clear_pending=False,
        ts=eff_now,
    )


__all__ = [
    "format_specialization_candidates_summary",
    "record_specialization_outcome",
]
