"""Post-gate sweep cooldown, 1-per-tick deferred sync staggering, and gate page counters."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import math
import threading
import time
from weakref import WeakKeyDictionary

from backend.core.redaction import redact_text
from backend.core.research_queue_state import is_research_slot_busy
from backend.runtime.bridge import _message_detail_fallback
from backend.runtime.bridge._boot_probation import serialize_boot_and_limiter_payload
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._gate_page_floor import (
    arm_galaxy_views_since_gate,
    compute_galaxy_views_since_gate,
    compute_prior_boots_pages_from_samples,
    hydrate_galaxy_views_since_gate,
    parse_optional_gate_count,
    query_prior_boots_pages_db,
    serialize_galaxy_views_since_gate,
)
from backend.runtime.bridge._helpers import bounded_api_str, safe_api_float, safe_api_int
from backend.runtime.bridge._message_hygiene import hydrate_message_hygiene_state, serialize_message_hygiene_state
from backend.runtime.bridge._state_freshness import hydrate_state_freshness, serialize_state_freshness

POST_GATE_SWEEP_COOLDOWN_SECONDS: float = 600.0
POST_GATE_DEFERRED_SYNC_ORDER: tuple[str, ...] = ("research", "shipyard", "merchant", "space_pass")
_VALID_DEFERRED_SYNCS: frozenset[str] = frozenset(POST_GATE_DEFERRED_SYNC_ORDER)


@dataclass(frozen=True)
class PostGateSyncPermit:
    """Scoped permit allowing at most one deferred post-gate sync during a single tick."""

    active: bool = False
    allowed_sync: str | None = None
    skipped_syncs: tuple[str, ...] = ()


@dataclass
class _GateHygieneRuntime:
    deferred_syncs: deque[str] = field(default_factory=deque)
    pages_since_gate_cleared_base: int = 0
    pages_since_gate_cleared_gate_ts: float = 0.0
    gate_cleared_limiter_baseline: int = 0


_HYGIENE_LOCK = threading.Lock()
_HYGIENE_BY_CTX: WeakKeyDictionary[BridgeContext, _GateHygieneRuntime] = WeakKeyDictionary()
_ACTIVE_PERMIT: ContextVar[PostGateSyncPermit | None] = ContextVar("post_gate_sync_permit", default=None)


def _hygiene_rt(ctx: BridgeContext) -> _GateHygieneRuntime:
    with _HYGIENE_LOCK:
        rt = _HYGIENE_BY_CTX.get(ctx)
        if rt is None:
            rt = _GateHygieneRuntime()
            _HYGIENE_BY_CTX[ctx] = rt
        return rt


def arm_post_gate_hygiene(ctx: BridgeContext, *, cleared_ts: float | None = None) -> None:
    """Arm staggered deferred syncs and reset post-gate page baseline when a gate is cleared."""
    rt = _hygiene_rt(ctx)
    cur_views = max(0, safe_api_int(ctx.page_limiter.total_views(), 0))
    eff_cleared = round(max(0.0, safe_api_float(cleared_ts, 0.0)), 3) if cleared_ts is not None else 0.0
    with _HYGIENE_LOCK:
        rt.deferred_syncs = deque(POST_GATE_DEFERRED_SYNC_ORDER)
        rt.pages_since_gate_cleared_base = 0
        rt.pages_since_gate_cleared_gate_ts = eff_cleared
        rt.gate_cleared_limiter_baseline = cur_views
    arm_galaxy_views_since_gate(ctx, cleared_ts=eff_cleared)


def clear_post_gate_deferred_syncs(ctx: BridgeContext) -> None:
    """Discard any queued post-gate deferred syncs (called on new gate or manual pause)."""
    rt = _hygiene_rt(ctx)
    with _HYGIENE_LOCK:
        rt.deferred_syncs.clear()


def pending_post_gate_deferred_syncs(ctx: BridgeContext) -> tuple[str, ...]:
    """Return remaining post-gate deferred sync names in execution order."""
    rt = _hygiene_rt(ctx)
    with _HYGIENE_LOCK:
        return tuple(rt.deferred_syncs)


def has_post_gate_deferred_syncs(ctx: BridgeContext) -> bool:
    """Return True when staggered post-gate syncs still remain to drain."""
    rt = _hygiene_rt(ctx)
    with _HYGIENE_LOCK:
        return bool(rt.deferred_syncs)


def plan_post_gate_tick_sync(
    ctx: BridgeContext,
    *,
    eligible_syncs: Mapping[str, bool] | None = None,
) -> PostGateSyncPermit:
    """Select the single deferred sync permitted on this tick without mutating the queue yet."""
    rt = _hygiene_rt(ctx)
    with _HYGIENE_LOCK:
        queue_copy = list(rt.deferred_syncs)
    if not queue_copy:
        return PostGateSyncPermit(active=False, allowed_sync=None)
    skipped: list[str] = []
    for name in queue_copy:
        if eligible_syncs is not None and not bool(eligible_syncs.get(name, True)):
            skipped.append(name)
            continue
        return PostGateSyncPermit(active=True, allowed_sync=name, skipped_syncs=tuple(skipped))
    return PostGateSyncPermit(active=True, allowed_sync=None, skipped_syncs=tuple(skipped))


def consume_post_gate_tick_sync(ctx: BridgeContext, permit: PostGateSyncPermit) -> None:
    """Pop the permitted (and any skipped ineligible) deferred syncs after a successful tick read."""
    if not permit.active:
        return
    to_drop = set(permit.skipped_syncs)
    if permit.allowed_sync:
        to_drop.add(permit.allowed_sync)
    if not to_drop:
        return
    rt = _hygiene_rt(ctx)
    with _HYGIENE_LOCK:
        rt.deferred_syncs = deque(name for name in rt.deferred_syncs if name not in to_drop)


@contextmanager
def post_gate_sync_scope(permit: PostGateSyncPermit) -> Iterator[None]:
    """Bind `permit` to the current thread/task so merchant & space-pass syncs obey 1-per-tick staggering."""
    if not permit.active:
        yield
        return
    tok = _ACTIVE_PERMIT.set(permit)
    try:
        yield
    finally:
        _ACTIVE_PERMIT.reset(tok)


def is_post_gate_sync_allowed(sync_name: str) -> bool:
    """Return True when `sync_name` is permitted to run on this tick (either steady-state or selected)."""
    permit = _ACTIVE_PERMIT.get()
    if permit is None or not permit.active:
        return True
    return permit.allowed_sync == sync_name


def post_gate_sweep_cooldown_remaining(
    ctx: BridgeContext,
    *,
    last_gate_cleared_ts: float,
    now_ts: float | None = None,
) -> float:
    """Return remaining seconds of the longer post-gate sweep hold (`max(600s, gate_probation_minutes)`)."""
    if last_gate_cleared_ts <= 0.0 or bool(ctx.strategy_config.full_boost_enabled):
        return 0.0
    now = time.time() if now_ts is None else float(now_ts)
    elapsed = now - last_gate_cleared_ts
    if elapsed < 0.0:
        return 0.0
    prob_min = max(0, min(240, safe_api_int(ctx.strategy_config.gate_probation_minutes, 45)))
    cooldown_s = max(POST_GATE_SWEEP_COOLDOWN_SECONDS, float(prob_min) * 60.0)
    return max(0.0, round(cooldown_s - elapsed, 3))


def compute_pages_since_previous_gate(ctx: BridgeContext, *, prev_cleared_ts: float) -> int | None:
    """Return total page views since `prev_cleared_ts`, reconciled with DB `plan_eval_samples` floor."""
    if prev_cleared_ts <= 0.0:
        return None
    rt = _hygiene_rt(ctx)
    cur_total = max(0, safe_api_int(ctx.page_limiter.total_views(), 0))
    with _HYGIENE_LOCK:
        gate_ts = float(rt.pages_since_gate_cleared_gate_ts)
        same_gate = gate_ts <= 0.0 or abs(gate_ts - prev_cleared_ts) <= 2.0
        cur_delta = max(0, cur_total - rt.gate_cleared_limiter_baseline) if same_gate else cur_total
        persisted_total = max(0, int(rt.pages_since_gate_cleared_base + cur_delta)) if same_gate else cur_total
    prior_boots_db = query_prior_boots_pages_db(ctx, prev_cleared_ts=prev_cleared_ts)
    db_floor = max(0, int(prior_boots_db + cur_delta))
    return max(persisted_total, db_floor)


def compute_pages_last_hour(ctx: BridgeContext) -> int:
    """Return total page views recorded over the rolling 3600s window."""
    return max(0, safe_api_int(ctx.page_limiter.views_last_hour(), 0))


def serialize_gate_hygiene_state(
    ctx: BridgeContext,
    *,
    now_wall: float,
) -> dict[str, object]:
    """Serialize deferred post-gate sync queue and rolling page counters for DB persistence."""
    rt = _hygiene_rt(ctx)
    cur_total = max(0, safe_api_int(ctx.page_limiter.total_views(), 0))
    with _HYGIENE_LOCK:
        delta = max(0, cur_total - rt.gate_cleared_limiter_baseline)
        pages_since = max(0, int(rt.pages_since_gate_cleared_base + delta))
        gate_ts = round(max(0.0, float(rt.pages_since_gate_cleared_gate_ts)), 3)
        deferred = list(rt.deferred_syncs)
    return {
        "post_gate_deferred_syncs": deferred,
        "pages_since_gate_cleared": pages_since,
        "pages_since_gate_cleared_gate_ts": gate_ts,
        "page_views_hour_buckets": ctx.page_limiter.hour_view_buckets(now_wall=now_wall),
        **serialize_galaxy_views_since_gate(ctx),
    }


def hydrate_gate_hygiene_state(
    ctx: BridgeContext,
    rt_data: Mapping[str, object],
    *,
    now_wall: float,
) -> None:
    """Restore persisted post-gate deferred syncs and page counters across restarts."""
    rt = _hygiene_rt(ctx)
    raw_def = rt_data.get("post_gate_deferred_syncs")
    loaded_def: list[str] = []
    if isinstance(raw_def, Sequence) and not isinstance(raw_def, (str, bytes)):
        for item in raw_def:
            name = str(item or "").strip().lower()
            if name in _VALID_DEFERRED_SYNCS and name not in loaded_def:
                loaded_def.append(name)
    pages_since = max(0, safe_api_int(rt_data.get("pages_since_gate_cleared"), 0))
    last_cleared_ts = round(max(0.0, safe_api_float(rt_data.get("last_gate_cleared_ts"), 0.0)), 3)
    gate_ts = round(max(0.0, safe_api_float(rt_data.get("pages_since_gate_cleared_gate_ts"), 0.0)), 3)
    if gate_ts <= 0.0 and last_cleared_ts > 0.0:
        gate_ts = last_cleared_ts
    elif last_cleared_ts > 0.0 and last_cleared_ts > gate_ts + 2.0:
        pages_since = 0
        gate_ts = last_cleared_ts
    if gate_ts > 0.0:
        pages_since = max(pages_since, query_prior_boots_pages_db(ctx, prev_cleared_ts=gate_ts))
    cur_total = max(0, safe_api_int(ctx.page_limiter.total_views(), 0))
    with _HYGIENE_LOCK:
        rt.deferred_syncs = deque(loaded_def)
        rt.pages_since_gate_cleared_base = pages_since
        rt.pages_since_gate_cleared_gate_ts = gate_ts
        rt.gate_cleared_limiter_baseline = cur_total
    hydrate_galaxy_views_since_gate(ctx, rt_data)

    raw_buckets = rt_data.get("page_views_hour_buckets")
    if isinstance(raw_buckets, Sequence) and not isinstance(raw_buckets, (str, bytes)):
        clean_buckets: list[list[int]] = []
        for pair in raw_buckets:
            if isinstance(pair, Sequence) and not isinstance(pair, (str, bytes)) and len(pair) == 2:
                b_sec = safe_api_int(pair[0], 0)
                cnt = safe_api_int(pair[1], 0)
                if b_sec > 0 and cnt > 0:
                    clean_buckets.append([b_sec, cnt])
        if clean_buckets:
            ctx.page_limiter.seed_hour_view_buckets(clean_buckets, now_wall=now_wall)


def normalize_recent_action_kinds(raw: object) -> list[str]:
    """Normalize up to 5 recent executed action kinds for the gate cause ledger."""
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    out: list[str] = []
    for item in raw:
        txt = bounded_api_str(item, default="").strip().upper()
        if txt:
            out.append(txt[:64])
        if len(out) >= 5:
            break
    return out


def _opt_nonneg_float(raw: object) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)):
        return round(max(0.0, float(raw)), 3)
    return None


def format_gate_ledger_entry(
    *,
    ts: float,
    kind: str,
    source: str,
    message: str,
    details: Mapping[str, object] | None,
    default_kind: str = "gate_detected",
) -> dict[str, object]:
    """Format a persisted `gate_detected` event row into the flattened dashboard payload."""
    det = details if isinstance(details, Mapping) else {}
    raw_cmd = det.get("command_kind")
    cmd_val = bounded_api_str(raw_cmd, default="").strip() if isinstance(raw_cmd, str) else ""
    raw_page = det.get("requested_page")
    page_val = redact_text(bounded_api_str(raw_page, default="").strip()) if isinstance(raw_page, str) else ""
    since_val = _opt_nonneg_float(det.get("seconds_since_previous_gate_cleared"))
    pv_val = max(0, safe_api_int(det.get("page_views_last_60s"), 0))
    hour_val = parse_optional_gate_count(det.get("pages_last_hour"))
    since_pages_val = parse_optional_gate_count(det.get("pages_since_previous_gate"))
    gal_views_val = parse_optional_gate_count(det.get("galaxy_views_since_gate"))
    since_boot_val = _opt_nonneg_float(det.get("seconds_since_api_boot"))
    spy_60m_val = parse_optional_gate_count(det.get("spy_opens_last_60m"))
    kinds = normalize_recent_action_kinds(det.get("last_executed_action_kinds"))
    return {
        "ts": round(max(0.0, safe_api_float(ts, 0.0)), 3),
        "kind": bounded_api_str(kind, default=default_kind) or default_kind,
        "source": bounded_api_str(source, default="bridge") or "bridge",
        "message": redact_text(bounded_api_str(message, default="")),
        "command_kind": cmd_val or None,
        "requested_page": page_val or None,
        "seconds_since_previous_gate_cleared": since_val,
        "seconds_since_api_boot": since_boot_val,
        "spy_opens_last_60m": spy_60m_val,
        "page_views_last_60s": pv_val,
        "pages_last_hour": hour_val,
        "pages_since_previous_gate": since_pages_val,
        "galaxy_views_since_gate": gal_views_val,
        "last_executed_action_kinds": kinds,
    }


def build_post_gate_sync_eligibility(ctx: BridgeContext) -> dict[str, bool]:
    """Evaluate which of the 4 deferred post-gate syncs are currently eligible to run."""
    cfg = ctx.strategy_config
    st = ctx.last_state
    ap = st.active_planet() if st is not None else None
    b8 = ap.building_level(8) if ap is not None else 1
    b9 = ap.building_level(9) if ap is not None else 1
    res_busy = bool(st is not None and is_research_slot_busy(st, now_ts=time.time()))
    return {
        "research": bool(cfg.allow_research and b8 > 0 and not res_busy),
        "shipyard": bool(cfg.allow_shipyard and b9 > 0),
        "merchant": True,
        "space_pass": bool(cfg.space_pass_status_enabled),
    }


def resolve_dashboard_sync_plan(ctx: BridgeContext, *, fast_resume: bool) -> tuple[bool, bool, PostGateSyncPermit]:
    """Return `(include_research, include_shipyard, permit)` for a live dashboard refresh."""
    if fast_resume:
        return False, False, PostGateSyncPermit()
    if has_post_gate_deferred_syncs(ctx):
        permit = plan_post_gate_tick_sync(ctx, eligible_syncs=build_post_gate_sync_eligibility(ctx))
        return permit.allowed_sync == "research", permit.allowed_sync == "shipyard", permit
    return True, True, PostGateSyncPermit()


def build_hygiene_runtime_payload(ctx: BridgeContext, *, now_wall: float, now_mono: float) -> dict[str, object]:
    """Assemble combined persisted runtime payload for gate, message, limiter, and freshness hygiene."""
    return {
        **serialize_gate_hygiene_state(ctx, now_wall=now_wall),
        **serialize_message_hygiene_state(ctx, now_wall=now_wall, now_mono=now_mono),
        **_message_detail_fallback.serialize_detail_expand_failures(ctx),
        **serialize_state_freshness(ctx, now_wall=now_wall, now_mono=now_mono),
        **serialize_boot_and_limiter_payload(ctx, now_wall=now_wall, now_mono=now_mono),
    }


def hydrate_hygiene_runtime_payload(
    ctx: BridgeContext, rt_data: Mapping[str, object], *, now_wall: float, now_mono: float
) -> None:
    """Restore gate, message, and planet-freshness hygiene state from persisted runtime_state."""
    hydrate_gate_hygiene_state(ctx, rt_data, now_wall=now_wall)
    hydrate_message_hygiene_state(ctx, rt_data, now_wall=now_wall, now_mono=now_mono)
    _message_detail_fallback.hydrate_detail_expand_failures(ctx, rt_data)
    hydrate_state_freshness(ctx, rt_data, now_wall=now_wall, now_mono=now_mono)


__all__ = [
    "POST_GATE_DEFERRED_SYNC_ORDER",
    "POST_GATE_SWEEP_COOLDOWN_SECONDS",
    "PostGateSyncPermit",
    "arm_post_gate_hygiene",
    "build_hygiene_runtime_payload",
    "build_post_gate_sync_eligibility",
    "clear_post_gate_deferred_syncs",
    "compute_galaxy_views_since_gate",
    "compute_pages_last_hour",
    "compute_pages_since_previous_gate",
    "compute_prior_boots_pages_from_samples",
    "consume_post_gate_tick_sync",
    "format_gate_ledger_entry",
    "has_post_gate_deferred_syncs",
    "hydrate_gate_hygiene_state",
    "hydrate_hygiene_runtime_payload",
    "is_post_gate_sync_allowed",
    "normalize_recent_action_kinds",
    "pending_post_gate_deferred_syncs",
    "plan_post_gate_tick_sync",
    "post_gate_sweep_cooldown_remaining",
    "post_gate_sync_scope",
    "resolve_dashboard_sync_plan",
    "serialize_gate_hygiene_state",
]
