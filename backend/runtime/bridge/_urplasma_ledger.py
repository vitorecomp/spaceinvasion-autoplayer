"""Low-level `urplasma_status` storage, normalization, and busy-only `(u, r)` delta helpers."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import weakref

from backend.core.coercion import cap_json_int, coerce_finite_float, coerce_int
from backend.core.model import GameState
from backend.planner.urplasma_research import (
    DEFAULT_URPLASMA_LAB_SHARE,
    URPLASMA_EXTRACTION_ID,
    URPLASMA_EXTRACTION_NAME,
    URPLASMA_EXTRACTION_REWARD_UP,
    resolve_urplasma_lab_share,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS

_LOGGER = logging.getLogger(__name__)
URPLASMA_STATUS_META_KEY: str = "urplasma_status"
_MAX_UNBOUNDED_TICK_SECONDS: float = 172800.0
_MEM_CACHE: weakref.WeakKeyDictionary[object, dict[str, object]] = weakref.WeakKeyDictionary()


def default_urplasma_status(*, target_share: float = DEFAULT_URPLASMA_LAB_SHARE) -> dict[str, object]:
    """Return empty normalized `urplasma_status` dictionary."""
    clamped_share = max(0.0, min(1.0, coerce_finite_float(target_share, DEFAULT_URPLASMA_LAB_SHARE)))
    return {
        "balance": None,
        "balance_ts": None,
        "balance_source": None,
        "global_balance": None,
        "global_balance_ts": None,
        "global_balance_source": None,
        "runs_completed": 0,
        "urplasma_earned": 0,
        "active": False,
        "active_started_ts": None,
        "active_finish_ts": None,
        "active_remaining_seconds": None,
        "last_completed_ts": None,
        "target_share": round(clamped_share, 4),
        "u_seconds": 0.0,
        "r_seconds": 0.0,
        "ledger_reset_ts": None,
        "lab_active_kind": None,
        "lab_active_label": None,
        "lab_finish_ts": None,
        "lab_last_tick_ts": None,
    }


def opt_nonneg_int(raw: object) -> int | None:
    """Coerce non-negative int or return `None`."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)) or (isinstance(raw, str) and raw.strip()):
        return cap_json_int(max(0, coerce_int(raw, 0)))
    return None


def opt_ts(raw: object) -> float | None:
    """Coerce positive finite UNIX timestamp or return `None`."""
    if raw is None or isinstance(raw, bool):
        return None
    val = coerce_finite_float(raw, 0.0)
    return round(val, 3) if val > 0.0 else None


def normalize_urplasma_status(
    raw: object,
    *,
    default_share: float = DEFAULT_URPLASMA_LAB_SHARE,
) -> dict[str, object]:
    """Normalize persisted or partial `urplasma_status` dictionaries cleanly."""
    out = default_urplasma_status(target_share=default_share)
    if not isinstance(raw, Mapping):
        return out
    runs = max(0, coerce_int(raw.get("runs_completed"), 0))
    earned = max(
        runs * URPLASMA_EXTRACTION_REWARD_UP,
        coerce_int(raw.get("urplasma_earned"), runs * URPLASMA_EXTRACTION_REWARD_UP),
    )
    src = str(raw.get("balance_source") or "").strip()[:48] or None
    g_src = str(raw.get("global_balance_source") or "").strip()[:48] or None
    share_v = max(0.0, min(1.0, coerce_finite_float(raw.get("target_share"), default_share)))
    kind_raw = str(raw.get("lab_active_kind") or "").strip().lower()
    lab_kind = kind_raw if kind_raw in ("urplasma", "normal") else None
    lab_lbl = str(raw.get("lab_active_label") or "").strip()[:80] or None
    out.update(
        {
            "balance": opt_nonneg_int(raw.get("balance")),
            "balance_ts": opt_ts(raw.get("balance_ts")),
            "balance_source": src,
            "global_balance": opt_nonneg_int(raw.get("global_balance")),
            "global_balance_ts": opt_ts(raw.get("global_balance_ts")),
            "global_balance_source": g_src,
            "runs_completed": cap_json_int(runs),
            "urplasma_earned": cap_json_int(earned),
            "active": bool(raw.get("active", False)),
            "active_started_ts": opt_ts(raw.get("active_started_ts")),
            "active_finish_ts": opt_ts(raw.get("active_finish_ts")),
            "active_remaining_seconds": None,
            "last_completed_ts": opt_ts(raw.get("last_completed_ts")),
            "target_share": round(share_v, 4),
            "u_seconds": round(max(0.0, coerce_finite_float(raw.get("u_seconds"), 0.0)), 3),
            "r_seconds": round(max(0.0, coerce_finite_float(raw.get("r_seconds"), 0.0)), 3),
            "ledger_reset_ts": opt_ts(raw.get("ledger_reset_ts")),
            "lab_active_kind": lab_kind,
            "lab_active_label": lab_lbl,
            "lab_finish_ts": opt_ts(raw.get("lab_finish_ts")),
            "lab_last_tick_ts": opt_ts(raw.get("lab_last_tick_ts")),
        }
    )
    return out


def load_urplasma_status(ctx: BridgeContext) -> dict[str, object]:
    """Load normalized `urplasma_status` from DB meta or in-memory cache."""
    cfg_share = resolve_urplasma_lab_share(ctx.strategy_config)
    raw: object = _MEM_CACHE.get(ctx)
    if ctx.db is not None:
        try:
            loaded = ctx.db.load_meta_json(URPLASMA_STATUS_META_KEY)
            if isinstance(loaded, Mapping) and loaded:
                raw = loaded
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to load urplasma_status from meta", exc_info=True)
    norm = normalize_urplasma_status(raw, default_share=cfg_share)
    _MEM_CACHE[ctx] = dict(norm)
    return norm


def save_urplasma_status(
    ctx: BridgeContext,
    status: Mapping[str, object],
    *,
    ts: float,
    invalidate_dash: bool = True,
) -> dict[str, object]:
    """Persist normalized `urplasma_status` to memory and DB meta."""
    cfg_share = resolve_urplasma_lab_share(ctx.strategy_config)
    norm = normalize_urplasma_status(status, default_share=cfg_share)
    _MEM_CACHE[ctx] = dict(norm)
    if invalidate_dash and ctx.db is not None:
        try:
            ctx.db.save_meta_json(URPLASMA_STATUS_META_KEY, norm, ts=ts)
        except BRIDGE_RUNTIME_ERRORS:
            _LOGGER.debug("Failed to persist urplasma_status to meta", exc_info=True)
    if invalidate_dash:
        ctx.invalidate_dashboard_cache()
    return norm


def find_active_research_job(
    state: GameState | None,
    *,
    now_ts: float,
) -> tuple[str | None, str | None, float | None]:
    """Return `(kind, label, finish_ts)` for the running research job, or `(None, None, None)`."""
    if state is None:
        return None, None, None
    for job in state.active_queues or ():
        if str(job.category or "").strip().lower() != "research":
            continue
        name = str(job.name or "").strip() or "Research"
        lvl = cap_json_int(max(0, coerce_int(job.target_level, 0)))
        is_up = "urplasma" in name.lower()
        kind = "urplasma" if is_up else "normal"
        label = URPLASMA_EXTRACTION_NAME if is_up else (f"{name} Lv. {lvl}" if lvl > 0 else name)
        fin = opt_ts(job.finish_ts)
        if fin is None:
            rem = coerce_finite_float(job.remaining_seconds, 0.0)
            if rem > 0.0:
                fin = round(now_ts + rem, 3)
        return kind, label[:80], fin
    for off in state.research_offers or ():
        if not bool(off.active):
            continue
        rid = coerce_int(off.research_id, 0)
        name = str(off.name or "").strip() or "Research"
        is_up = rid == URPLASMA_EXTRACTION_ID or "urplasma" in name.lower()
        tgt = cap_json_int(max(0, coerce_int(off.target_level, 0)))
        kind = "urplasma" if is_up else "normal"
        label = URPLASMA_EXTRACTION_NAME if is_up else (f"{name} Lv. {tgt}" if tgt > 0 else name)
        return kind, label[:80], None
    return None, None, None


def compute_busy_delta(cur: Mapping[str, object], eff_now: float, *, still_running: bool) -> float:
    """Compute elapsed busy seconds since last tick, never counting post-finish idle time."""
    prev_kind = cur.get("lab_active_kind")
    prev_tick = opt_ts(cur.get("lab_last_tick_ts"))
    if prev_kind not in ("urplasma", "normal") or prev_tick is None or eff_now <= prev_tick:
        return 0.0
    prev_fin = opt_ts(cur.get("lab_finish_ts"))
    if prev_fin is not None:
        end_ts = min(eff_now, prev_fin)
    elif still_running:
        end_ts = min(eff_now, prev_tick + _MAX_UNBOUNDED_TICK_SECONDS)
    else:
        return 0.0
    return max(0.0, round(end_ts - prev_tick, 3))


def flush_busy_ledger(cur: dict[str, object], eff_now: float, *, still_running: bool) -> bool:
    """Flush `compute_busy_delta` into `u_seconds` or `r_seconds` and advance tick timestamp."""
    delta = compute_busy_delta(cur, eff_now, still_running=still_running)
    if delta <= 0.0:
        return False
    field_key = "u_seconds" if cur.get("lab_active_kind") == "urplasma" else "r_seconds"
    cur[field_key] = round(max(0.0, coerce_finite_float(cur.get(field_key), 0.0)) + delta, 3)
    cur["lab_last_tick_ts"] = round(eff_now, 3)
    return True


def extract_urplasma_exec_fields(
    executor: object,
    fallback_state: GameState | None,
    res: object,
) -> tuple[str, int | None, str, GameState | None, bool, bool, object]:
    """Read `(kind, target_id, target_name, eff_state, executed, dry_run, tm_info)` without `getattr`."""
    try:
        act = res.action  # type: ignore[attr-defined]
        kind = str(act.kind or "")
        raw_tid: object = act.target_id
        tgt_name = str(act.target_name or "")
    except AttributeError:
        kind, raw_tid, tgt_name = "", None, ""
    try:
        upd_state: object = res.updated_state  # type: ignore[attr-defined]
        exec_flag = bool(res.executed)  # type: ignore[attr-defined]
        dry_flag = bool(res.dry_run)  # type: ignore[attr-defined]
    except AttributeError:
        upd_state, exec_flag, dry_flag = None, False, True
    try:
        tm_info: object = executor.last_transmitter_info  # type: ignore[attr-defined]
    except AttributeError:
        tm_info = None
    tid = coerce_int(raw_tid, 0) if isinstance(raw_tid, int) and not isinstance(raw_tid, bool) else None
    eff_state = upd_state if isinstance(upd_state, GameState) else fallback_state
    return kind, tid, tgt_name, eff_state, exec_flag, dry_flag, tm_info


def reset_ledger_dict(cur: dict[str, object], *, share: float, eff_now: float, running: bool) -> None:
    """Zero `(u_seconds, r_seconds)` counters for a new target share."""
    cur["target_share"] = round(max(0.0, min(1.0, share)), 4)
    cur["u_seconds"] = 0.0
    cur["r_seconds"] = 0.0
    cur["ledger_reset_ts"] = round(eff_now, 3)
    cur["lab_last_tick_ts"] = round(eff_now, 3) if running else None
