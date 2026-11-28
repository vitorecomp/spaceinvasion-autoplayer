"""Urplasma balance observation, cumulative `(u, r)` lab-share ledger, and dashboard summary."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import time

from backend.core.coercion import cap_json_int, coerce_finite_float, coerce_int
from backend.core.model import GameState
from backend.planner.urplasma_research import (
    URPLASMA_EXTRACTION_ID,
    URPLASMA_EXTRACTION_NAME,
    URPLASMA_EXTRACTION_REWARD_UP,
    plan_balanced_lab_research,
    resolve_urplasma_lab_share,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float
from backend.runtime.bridge._planner_jobs_state import get_active_ai_planner
from backend.runtime.bridge._urplasma_ledger import (
    URPLASMA_STATUS_META_KEY,
    compute_busy_delta,
    default_urplasma_status,
    extract_urplasma_exec_fields,
    find_active_research_job,
    flush_busy_ledger,
    load_urplasma_status,
    normalize_urplasma_status,
    opt_nonneg_int,
    opt_ts,
    reset_ledger_dict,
    save_urplasma_status,
)

_LOGGER = logging.getLogger(__name__)
_COMPLETION_GRACE_SECONDS: float = 120.0
_UNBOUNDED_MIN_ELAPSED_SECONDS: float = 3600.0


def reset_urplasma_lab_share_ledger(
    ctx: BridgeContext,
    *,
    target_share: float | None = None,
    ts: float | None = None,
) -> dict[str, object]:
    """Reset `(u_seconds, r_seconds)` when `research_urplasma_lab_share` changes."""
    eff_now = safe_api_float(ts, time.time()) if ts is not None else time.time()
    share = (
        resolve_urplasma_lab_share(ctx.strategy_config) if target_share is None else max(0.0, min(1.0, target_share))
    )
    cur = load_urplasma_status(ctx)
    running = cur.get("lab_active_kind") in ("urplasma", "normal") or bool(cur.get("active", False))
    reset_ledger_dict(cur, share=share, eff_now=eff_now, running=running)
    return save_urplasma_status(ctx, cur, ts=eff_now)


def record_urplasma_balance(
    ctx: BridgeContext,
    balance: int,
    *,
    source: str,
    ts: float | None = None,
) -> dict[str, object]:
    """Persist an observed Uni Urplasma balance without adding extra page loads."""
    eff_now = safe_api_float(ts, time.time()) if ts is not None else time.time()
    clean_bal = cap_json_int(max(0, coerce_int(balance, 0)))
    clean_src = str(source or "page").strip()[:48] or "page"
    cur = load_urplasma_status(ctx)
    if cur.get("balance") == clean_bal and cur.get("balance_source") == clean_src:
        cur["balance_ts"] = round(eff_now, 3)
        return save_urplasma_status(ctx, cur, ts=eff_now, invalidate_dash=False)
    cur["balance"] = clean_bal
    cur["balance_ts"] = round(eff_now, 3)
    cur["balance_source"] = clean_src
    return save_urplasma_status(ctx, cur, ts=eff_now)


def sync_urplasma_client_balance(ctx: BridgeContext, client: object, *, ts: float | None = None) -> None:
    """Record client-observed Uni Urplasma balance onto `ctx` if present on the browser state."""
    try:
        raw_bal = client.last_observed_urplasma_balance  # type: ignore[attr-defined]
    except AttributeError:
        return
    if raw_bal is None or isinstance(raw_bal, bool):
        return
    try:
        raw_src = str(client.last_observed_urplasma_source or "page")  # type: ignore[attr-defined]
    except AttributeError:
        raw_src = "page"
    record_urplasma_balance(ctx, coerce_int(raw_bal, 0), source=raw_src, ts=ts)


def _update_extraction_run_completion(
    cur: dict[str, object],
    *,
    state: GameState | None,
    kind: str | None,
    job_fin: float | None,
    eff_now: float,
) -> bool:
    changed = False
    was_active = bool(cur.get("active", False))
    started_ts = opt_ts(cur.get("active_started_ts"))
    tracked_fin = opt_ts(cur.get("active_finish_ts"))
    if kind == "urplasma":
        if not was_active or started_ts is None:
            cur["active"], cur["active_started_ts"], changed = True, round(eff_now, 3), True
        if job_fin is not None and tracked_fin != job_fin:
            cur["active_finish_ts"], changed = job_fin, True
        return changed
    if was_active and state is not None:
        completed = (
            kind != "normal"
            and started_ts is not None
            and (
                (tracked_fin is not None and eff_now >= tracked_fin - _COMPLETION_GRACE_SECONDS)
                or (tracked_fin is None and (eff_now - started_ts) >= _UNBOUNDED_MIN_ELAPSED_SECONDS)
            )
        )
        if completed:
            runs = max(0, coerce_int(cur.get("runs_completed"), 0)) + 1
            cur["runs_completed"] = runs
            cur["urplasma_earned"] = runs * URPLASMA_EXTRACTION_REWARD_UP
            cur["last_completed_ts"] = round(eff_now, 3)
        cur["active"], cur["active_started_ts"], cur["active_finish_ts"] = False, None, None
        return True
    return False


def sync_urplasma_from_snapshot(
    ctx: BridgeContext,
    state: GameState | None,
    *,
    ts: float | None = None,
) -> dict[str, object]:
    """Track active research busy seconds `(u, r)` and completed extractions (+10 Urplasma/run)."""
    eff_now = safe_api_float(ts, time.time()) if ts is not None else time.time()
    cfg_share = resolve_urplasma_lab_share(ctx.strategy_config)
    cur = load_urplasma_status(ctx)
    kind, label, job_fin = find_active_research_job(state, now_ts=eff_now)
    changed = False

    stored_share = max(0.0, min(1.0, coerce_finite_float(cur.get("target_share"), cfg_share)))
    if abs(stored_share - cfg_share) > 1e-9 or cur.get("ledger_reset_ts") is None:
        reset_ledger_dict(cur, share=cfg_share, eff_now=eff_now, running=(kind is not None))
        changed = True
    elif flush_busy_ledger(cur, eff_now, still_running=(kind is not None)):
        changed = True

    if _update_extraction_run_completion(cur, state=state, kind=kind, job_fin=job_fin, eff_now=eff_now):
        changed = True

    tick_rounded = round(eff_now, 3)
    if kind is not None:
        prev_tick_v = opt_ts(cur.get("lab_last_tick_ts"))
        next_tick = (
            max(prev_tick_v, tick_rounded)
            if (prev_tick_v is not None and cur.get("lab_active_kind") == kind)
            else tick_rounded
        )
        fin_next = job_fin if job_fin is not None else cur.get("lab_finish_ts")
        if (
            cur.get("lab_active_kind") != kind
            or cur.get("lab_active_label") != label
            or cur.get("lab_finish_ts") != fin_next
            or cur.get("lab_last_tick_ts") != next_tick
        ):
            cur["lab_active_kind"] = kind
            cur["lab_active_label"] = label
            cur["lab_finish_ts"] = fin_next
            cur["lab_last_tick_ts"] = next_tick
            changed = True
    elif state is not None and (cur.get("lab_active_kind") is not None or cur.get("lab_last_tick_ts") is not None):
        cur["lab_active_kind"], cur["lab_active_label"], cur["lab_finish_ts"], cur["lab_last_tick_ts"] = (
            None,
            None,
            None,
            None,
        )
        changed = True

    return save_urplasma_status(ctx, cur, ts=eff_now) if changed else cur


def note_urplasma_research_event(
    ctx: BridgeContext,
    *,
    executed: bool,
    dry_run: bool,
    action_kind: str,
    target_id: int | None,
    target_name: str = "",
    state: GameState | None = None,
    ts: float | None = None,
) -> dict[str, object] | None:
    """Update busy ledger & extraction run tracking immediately on live `RESEARCH` / `CANCEL_RESEARCH`."""
    if not executed or dry_run or action_kind not in ("RESEARCH", "CANCEL_RESEARCH"):
        return None
    eff_now = safe_api_float(ts, time.time()) if ts is not None else time.time()
    cur = load_urplasma_status(ctx)
    is_target = target_id == URPLASMA_EXTRACTION_ID or "urplasma" in str(target_name or "").lower()
    _kind, label, job_fin = find_active_research_job(state, now_ts=eff_now)
    if action_kind == "RESEARCH":
        cur["lab_active_kind"] = "urplasma" if is_target else "normal"
        cur["lab_active_label"] = (
            URPLASMA_EXTRACTION_NAME if is_target else (label or str(target_name or "Research")[:80])
        )
        cur["lab_finish_ts"] = job_fin
        cur["lab_last_tick_ts"] = round(eff_now, 3)
        if is_target:
            cur["active"], cur["active_started_ts"], cur["active_finish_ts"] = True, round(eff_now, 3), job_fin
        return save_urplasma_status(ctx, cur, ts=eff_now)
    flush_busy_ledger(cur, eff_now, still_running=False)
    cur["lab_active_kind"], cur["lab_active_label"], cur["lab_finish_ts"], cur["lab_last_tick_ts"] = (
        None,
        None,
        None,
        None,
    )
    if is_target and cur.get("active"):
        cur["active"], cur["active_started_ts"], cur["active_finish_ts"] = False, None, None
    return save_urplasma_status(ctx, cur, ts=eff_now)


def apply_urplasma_postprocess_effects(
    ctx: BridgeContext,
    executor: object,
    fallback_state: GameState | None,
    res: object,
    *,
    ts: float | None = None,
) -> None:
    """Sync observed Urplasma balance and active research run state after action execution."""
    kind, tid, tgt_name, eff_state, exec_flag, dry_flag, tm_info = extract_urplasma_exec_fields(
        executor, fallback_state, res
    )
    if kind == "ACTIVATE_TRANSMITTER" and isinstance(tm_info, Mapping):
        raw_bal = tm_info.get("urplasma_balance")
        if raw_bal is not None and not isinstance(raw_bal, bool):
            record_urplasma_balance(ctx, coerce_int(raw_bal, 0), source="transmitter", ts=ts)
    note_urplasma_research_event(
        ctx,
        executed=exec_flag,
        dry_run=dry_flag,
        action_kind=kind,
        target_id=tid,
        target_name=tgt_name,
        state=eff_state,
        ts=ts,
    )


def get_active_co_planned_research_rows(ctx: BridgeContext) -> list[dict[str, object]]:
    """Return `active.result.planned_research_rows` from the active Config Optimizer run."""
    active_co: Mapping[str, object] | None = None
    if ctx.db is not None:
        try:
            rec = ctx.db.get_active_config_optimizer()
            active_co = rec if isinstance(rec, Mapping) else None
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed loading active CO run for research ledger", exc_info=True)
    elif isinstance(ctx.active_config_opt_mem, Mapping):
        active_co = ctx.active_config_opt_mem
    if not isinstance(active_co, Mapping):
        return []
    res_obj = active_co.get("result")
    res_map = res_obj if isinstance(res_obj, Mapping) else active_co
    rows = res_map.get("planned_research_rows")
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        return []
    return [dict(r) for r in rows if isinstance(r, Mapping)]


def get_urplasma_lab_ledger_input(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return current `(u_seconds, r_seconds, target_share)` including live in-flight busy delta."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    cfg_share = resolve_urplasma_lab_share(ctx.strategy_config)
    cur = load_urplasma_status(ctx)
    stored_share = max(0.0, min(1.0, coerce_finite_float(cur.get("target_share"), cfg_share)))
    if abs(stored_share - cfg_share) > 1e-9:
        return {"target_share": round(cfg_share, 4), "u_seconds": 0.0, "r_seconds": 0.0}
    u_s = max(0.0, coerce_finite_float(cur.get("u_seconds"), 0.0))
    r_s = max(0.0, coerce_finite_float(cur.get("r_seconds"), 0.0))
    delta = compute_busy_delta(cur, eff_now, still_running=True)
    if delta > 0.0:
        if cur.get("lab_active_kind") == "urplasma":
            u_s += delta
        elif cur.get("lab_active_kind") == "normal":
            r_s += delta
    return {"target_share": round(cfg_share, 4), "u_seconds": round(u_s, 1), "r_seconds": round(r_s, 1)}


def get_urplasma_dashboard_status(
    ctx: BridgeContext,
    state: GameState | None = None,
    *,
    space_pass_status: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Return JSON-ready `urplasma` summary for `/dashboard`."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    cur = load_urplasma_status(ctx)
    ledger = get_urplasma_lab_ledger_input(ctx, now_ts=eff_now)
    cfg_share = resolve_urplasma_lab_share(ctx.strategy_config)
    u_s = coerce_finite_float(ledger.get("u_seconds"), 0.0)
    r_s = coerce_finite_float(ledger.get("r_seconds"), 0.0)
    tot_s = u_s + r_s
    realized = round(u_s / tot_s, 4) if tot_s > 0.0 else None
    kind, label, job_fin = find_active_research_job(state, now_ts=eff_now)
    is_active = bool(cur.get("active", False)) or (kind == "urplasma")
    eff_kind = kind or (cur.get("lab_active_kind") if isinstance(cur.get("lab_active_kind"), str) else None)
    eff_label = label or (cur.get("lab_active_label") if isinstance(cur.get("lab_active_label"), str) else None)
    fin_ts = job_fin if job_fin is not None else opt_ts(cur.get("active_finish_ts"))
    rem_s = round(max(0.0, fin_ts - eff_now), 1) if (is_active and fin_ts is not None) else None

    co_rows = get_active_co_planned_research_rows(ctx) if state is not None else []
    active_ai = get_active_ai_planner(ctx) if state is not None else None
    raw_ai_res = active_ai.get("result") if isinstance(active_ai, Mapping) else None
    ai_res: Mapping[str, object] | None = raw_ai_res if isinstance(raw_ai_res, Mapping) else None
    next_act, meta = (
        plan_balanced_lab_research(
            state,
            ctx.strategy_config,
            planned_research_rows=co_rows,
            urplasma_lab_ledger=ledger,
            space_pass_status=space_pass_status,
            ai_plan_result=ai_res,
            now_ts=eff_now,
        )
        if state is not None
        else (None, {"decision": "", "next_label": ""})
    )
    pct_txt = (
        f"{round(realized * 100.0):d}%/{round(cfg_share * 100.0):d}%"
        if realized is not None
        else f"0%/{round(cfg_share * 100.0):d}%"
    )
    if eff_kind == "urplasma":
        line = f"Running {URPLASMA_EXTRACTION_NAME} (0 res, +10 UP; share {pct_txt})"
        nxt = str(meta.get("next_label") or "")
    elif eff_kind == "normal" and eff_label:
        line = f"Running {eff_label} (share {pct_txt})"
        nxt = str(meta.get("next_label") or "")
    elif next_act is not None:
        line = str(meta.get("decision") or f"Queued {next_act.target_name}")
        nxt = (
            URPLASMA_EXTRACTION_NAME
            if next_act.target_id == URPLASMA_EXTRACTION_ID
            else f"{next_act.target_name} Lv. {next_act.target_level}"
        )
    else:
        line = "Lab idle (Urplasma share 0%)" if cfg_share <= 0.0 else f"Lab idle (share {pct_txt})"
        nxt = str(meta.get("next_label") or "")
    return {
        "balance": opt_nonneg_int(cur.get("balance")),
        "balance_ts": opt_ts(cur.get("balance_ts")),
        "balance_source": cur.get("balance_source"),
        "global_balance": opt_nonneg_int(cur.get("global_balance")),
        "global_balance_ts": opt_ts(cur.get("global_balance_ts")),
        "global_balance_source": cur.get("global_balance_source"),
        "runs_completed": max(0, coerce_int(cur.get("runs_completed"), 0)),
        "urplasma_earned": max(0, coerce_int(cur.get("urplasma_earned"), 0)),
        "active": is_active,
        "active_finish_ts": fin_ts if is_active else None,
        "active_remaining_seconds": rem_s if is_active else None,
        "last_completed_ts": opt_ts(cur.get("last_completed_ts")),
        "u_seconds": u_s,
        "r_seconds": r_s,
        "target_share": round(cfg_share, 4),
        "realized_share": realized,
        "ledger_reset_ts": opt_ts(cur.get("ledger_reset_ts")),
        "lab_active_kind": eff_kind,
        "lab_active_label": eff_label,
        "lab_decision_line": line,
        "next_label": nxt,
    }


__all__ = [
    "URPLASMA_STATUS_META_KEY",
    "apply_urplasma_postprocess_effects",
    "default_urplasma_status",
    "get_active_co_planned_research_rows",
    "get_urplasma_dashboard_status",
    "get_urplasma_lab_ledger_input",
    "normalize_urplasma_status",
    "note_urplasma_research_event",
    "record_urplasma_balance",
    "reset_urplasma_lab_share_ledger",
    "sync_urplasma_client_balance",
    "sync_urplasma_from_snapshot",
]
