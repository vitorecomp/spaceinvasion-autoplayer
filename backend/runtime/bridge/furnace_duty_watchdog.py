"""Runtime watchdog for sustained low Blast furnace duty while Metal binds (`#1387`).

Checks live furnace duty (`furnaces_on / furnaces_total`) on every plan-evaluation sample.
If fewer than 85% of Blast furnaces stay ON continuously for >= 60 minutes while Metal binds,
emits one bell notification (`severity="warning"`, `category="furnace_duty_low"`,
`details["requires_action"] = False`, deduped per 6 hours) listing the count and top OFF reasons.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
import threading
import time
from weakref import WeakKeyDictionary

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.model import GameState, PlanetState, normalize_planet_type
from backend.core.starbase_hub_truth import HUB_TRUTH_META_KEY
from backend.core.starbase_value_plan import VALUE_PLAN_META_KEY
from backend.planner.heuristics._types import BLAST_FURNACE
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS

FURNACE_DUTY_WATCHDOG_META_KEY: str = "furnace_duty_watchdog"
FURNACE_DUTY_MIN_RATIO: float = 0.85
FURNACE_DUTY_HOLD_SECONDS: float = 3600.0
FURNACE_DUTY_DEDUPE_SECONDS: float = 6.0 * 3600.0

_LOCK = threading.Lock()
_BY_CTX: WeakKeyDictionary[BridgeContext, dict[str, object]] = WeakKeyDictionary()


def _resolve_observed_binding(
    state: GameState,
    active_plan_result: Mapping[str, object] | None,
) -> str:
    """Return observed Starbase valuation binding (`metal`, `pig_iron`, ...), or `""` if unknown."""
    rs = state.raid_stats if isinstance(state.raid_stats, Mapping) else {}
    ht = rs.get(HUB_TRUTH_META_KEY)
    if isinstance(ht, Mapping):
        bind = str(ht.get("binding") or "").strip().lower()
        if bind:
            return bind
    if isinstance(active_plan_result, Mapping):
        summary = active_plan_result.get("summary")
        if isinstance(summary, Mapping):
            vp = summary.get(VALUE_PLAN_META_KEY)
            if isinstance(vp, Mapping):
                bind = str(vp.get("binding") or "").strip().lower()
                if bind:
                    return bind
    return ""


def _metal_binds_now(
    state: GameState,
    active_plan_result: Mapping[str, object] | None,
) -> bool:
    """Return True when active Starbase valuation (`hub_truth` or `value_plan`) shows Metal binding."""
    return _resolve_observed_binding(state, active_plan_result) == "metal"


def _classify_off_reason(planet: PlanetState, raw_reason: str) -> str:
    txt = (raw_reason or "").strip().lower()
    if "2*w0" in txt or "unprofitable" in txt:
        return "2*w0 >= w1 (unprofitable)"
    if "jit save" in txt:
        return "JIT Pig save"
    if "energy" in txt:
        return "energy deficit"
    if "warehouse" in txt or "storage" in txt or "overflow" in txt or "full" in txt:
        return "Metal warehouse full"
    if "pig iron" in txt or "needs " in txt or "waits for" in txt:
        return "Pig save"
    e_p = coerce_int(planet.energy.produced, 0)
    e_u = coerce_int(planet.energy.used, 0)
    if e_u > 0 and e_p < e_u:
        return "energy deficit"
    sto_m = coerce_int(planet.storage.metal, 0)
    res_m = coerce_int(planet.resources.metal, 0)
    if sto_m > 0 and res_m >= sto_m * 0.95:
        return "Metal warehouse full"
    return "off (no recent throttle reason)"


def _collect_furnace_status(
    ctx: BridgeContext,
    state: GameState,
) -> tuple[int, int, list[tuple[str, int]], list[str]]:
    """Return `(furnaces_on, furnaces_total, top_off_reasons, off_coords)` across normal planets."""
    events: dict[int, dict[str, object]] = {}
    if ctx.db is not None:
        try:
            events.update(ctx.db.get_last_throttle_events())
        except BRIDGE_RUNTIME_ERRORS:
            pass
    for pid, ev in ctx.throttle_events.items():
        if isinstance(ev, Mapping):
            events[int(pid)] = dict(ev)

    total = 0
    on = 0
    reasons: Counter[str] = Counter()
    off_coords: list[str] = []
    for planet in state.planets or ():
        if normalize_planet_type(planet) != "normal" or planet.building_level(BLAST_FURNACE) <= 0:
            continue
        total += 1
        rates = planet.economy_rates
        b2_pct = coerce_int(rates.get("resource2"), 100)
        if b2_pct > 0:
            on += 1
            continue
        off_coords.append(str(planet.coords or f"pid:{planet.planet_id}"))
        ev = events.get(int(planet.planet_id)) or {}
        reasons[_classify_off_reason(planet, str(ev.get("reason") or ""))] += 1
    return on, total, reasons.most_common(3), off_coords


def _load_watchdog_state(ctx: BridgeContext) -> dict[str, object]:
    with _LOCK:
        st = _BY_CTX.get(ctx)
        if st is not None:
            return st
    loaded: dict[str, object] = {"low_since_ts": None, "last_alert_ts": None}
    if ctx.db is not None:
        try:
            raw = ctx.db.load_meta_json(FURNACE_DUTY_WATCHDOG_META_KEY)
        except BRIDGE_RUNTIME_ERRORS:
            raw = None
        if isinstance(raw, Mapping):
            low_v = coerce_finite_float(raw.get("low_since_ts"), -1.0)
            alt_v = coerce_finite_float(raw.get("last_alert_ts"), -1.0)
            loaded["low_since_ts"] = low_v if low_v > 0.0 else None
            loaded["last_alert_ts"] = alt_v if alt_v > 0.0 else None
    with _LOCK:
        _BY_CTX[ctx] = loaded
        return loaded


def _save_watchdog_state(ctx: BridgeContext, st: Mapping[str, object], *, now_ts: float) -> None:
    if ctx.db is None:
        return
    try:
        ctx.db.save_meta_json(
            FURNACE_DUTY_WATCHDOG_META_KEY,
            {"low_since_ts": st.get("low_since_ts"), "last_alert_ts": st.get("last_alert_ts")},
            ts=now_ts,
        )
    except BRIDGE_RUNTIME_ERRORS:
        pass


def check_furnace_duty_watchdog(
    ctx: BridgeContext,
    state: GameState,
    *,
    active_plan_result: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> bool:
    """Evaluate sustained low Blast furnace duty while Metal binds; returns True if a bell alert fired."""
    if ctx.db is None:
        return False
    eff_now = coerce_finite_float(now_ts, 0.0) if now_ts is not None else 0.0
    if eff_now <= 0.0:
        eff_now = coerce_finite_float(state.timestamp, 0.0) or time.time()

    st = _load_watchdog_state(ctx)
    on, total, top_reasons, off_coords = _collect_furnace_status(ctx, state)
    binding = _resolve_observed_binding(state, active_plan_result)
    metal_binds = binding == "metal"
    duty = (float(on) / float(total)) if total > 0 else 1.0

    if not metal_binds or total <= 0 or duty >= FURNACE_DUTY_MIN_RATIO:
        if st.get("low_since_ts") is not None:
            st["low_since_ts"] = None
            _save_watchdog_state(ctx, st, now_ts=eff_now)
        # Never auto-dismiss on unknown binding (e.g., first pre-plan sample) or total == 0 (unfetched buildings).
        if total > 0 and (duty >= FURNACE_DUTY_MIN_RATIO or (binding and not metal_binds)):
            from backend.runtime.bridge._notif_autoclose import dismiss_furnace_duty_alerts_locked

            why_rec = (
                f"Blast furnace duty recovered ({on}/{total} ON)"
                if duty >= FURNACE_DUTY_MIN_RATIO
                else f"Metal no longer binding ({binding})"
            )
            dismiss_furnace_duty_alerts_locked(ctx, why=why_rec, now_ts=eff_now)
        return False

    low_since = st.get("low_since_ts")
    if not isinstance(low_since, (int, float)) or low_since <= 0.0 or eff_now < float(low_since):
        st["low_since_ts"] = round(eff_now, 3)
        _save_watchdog_state(ctx, st, now_ts=eff_now)
        return False

    elapsed_s = eff_now - float(low_since)
    if elapsed_s < FURNACE_DUTY_HOLD_SECONDS:
        return False

    last_alert = st.get("last_alert_ts")
    if (
        isinstance(last_alert, (int, float))
        and last_alert > 0.0
        and (eff_now - float(last_alert)) < FURNACE_DUTY_DEDUPE_SECONDS
    ):
        return False

    reason_txt = ", ".join(f"{label} ({cnt})" for label, cnt in top_reasons) or "none recorded"
    duty_pct = round(duty * 100.0, 1)
    dedupe_bucket = max(0, int(eff_now // FURNACE_DUTY_DEDUPE_SECONDS))
    ctx.db.create_or_bump_notification(
        title=f"Low Blast furnace duty: {on}/{total} ON ({duty_pct:.0f}%)",
        message=(
            f"Only {on}/{total} Blast furnaces ({duty_pct:.0f}% < 85%) have been ON for "
            f"{elapsed_s / 60.0:.0f} min while Metal binds. Top OFF reasons: {reason_txt}."
        ),
        help_prompt="Inspect Blast furnace throttles and valuation weights; furnaces should stay >=85% ON while Metal binds.",
        severity="warning",
        category="furnace_duty_low",
        action_kind="THROTTLE_BUILDING",
        target_name=f"{on}/{total} furnaces ON",
        dedupe_key=f"furnace_duty_low:{dedupe_bucket}",
        details={
            "requires_action": False,
            "furnaces_on": on,
            "furnaces_total": total,
            "duty_pct": duty_pct,
            "elapsed_minutes": round(elapsed_s / 60.0, 1),
            "top_off_reasons": [{"reason": label, "count": cnt} for label, cnt in top_reasons],
            "off_planets": off_coords,
        },
        ts=eff_now,
    )
    st["last_alert_ts"] = round(eff_now, 3)
    _save_watchdog_state(ctx, st, now_ts=eff_now)
    return True


__all__ = [
    "FURNACE_DUTY_DEDUPE_SECONDS",
    "FURNACE_DUTY_HOLD_SECONDS",
    "FURNACE_DUTY_MIN_RATIO",
    "FURNACE_DUTY_WATCHDOG_META_KEY",
    "check_furnace_duty_watchdog",
]
