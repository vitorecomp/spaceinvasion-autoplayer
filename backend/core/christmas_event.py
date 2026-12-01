"""Pure Christmas Event Gift-O-Mat, 4-color gift counter, and catalog normalization helpers (stdlib + core)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
import time

from backend.core.account_end import parse_account_end_utc_ts
from backend.core.boost_prep import resolve_live_multi_prod_active
from backend.core.coercion import coerce_finite_float, coerce_int, coerce_optional_finite_float
from backend.core.economy_stacking import parse_multi_production_win_text, reading_active_bucket_and_factor
from backend.core.redaction import redact_text

CHRISTMAS_EVENT_META_KEY: str = "christmas_event_state"
CHRISTMAS_BUFF_TIMER_KEYS: tuple[str, ...] = (
    "faster_flights_until_ts",
    "inactive_farmer_until_ts",
    "auto_spend_last_ts",
)
GIFT_O_MAT_EVENT_KIND: str = "gift_o_mat_collected"
GIFT_O_MAT_ERROR_COOLDOWN_SECONDS: float = 300.0
GIFT_COLORS: tuple[str, ...] = ("green", "blue", "yellow", "red")
GIFT_TIER_TO_COLOR: dict[int, str] = {1: "green", 2: "blue", 3: "yellow", 4: "red"}
GIFT_O_MAT_HOURS_TO_OPTION: dict[int, str] = {2: "1", 8: "2", 12: "3"}
GIFT_O_MAT_OPTION_TO_HOURS: dict[str, int] = {"1": 2, "2": 8, "3": 12}
GIFT_O_MAT_DURATION_SECONDS: dict[int, float] = {2: 7200.0, 8: 28800.0, 12: 43200.0}

_VALID_ROBOT_STATES: frozenset[str] = frozenset({"unknown", "idle", "running", "ready", "unavailable"})
_OFFER_CAP: int = 128
_COUNTER_TRAP_RE = re.compile(r"\bgift[\s_-]*counter\b", re.IGNORECASE | re.ASCII)
_FORBIDDEN_OFFER_RE = re.compile(
    r"\b(?:urplasma|gotoshop|santa|real\s*money|echtgeld|eur|usd)\b|[€$£]",
    re.IGNORECASE | re.ASCII,
)
_HOLD_WINDOW_LEAD_SECONDS: float = 24.0 * 3600.0
_HOLD_WINDOW_DURATION_SECONDS: float = 24.0 * 3600.0


def normalize_gift_o_mat_hours(raw: object, *, default: int = 2) -> int:
    """Return validated Gift-O-Mat cycle duration (`2`, `8`, or `12` hours)."""
    val = coerce_int(raw, default)
    return int(val) if int(val) in GIFT_O_MAT_HOURS_TO_OPTION else int(default)


def empty_gift_counts() -> dict[str, int]:
    """Return a clean zeroed 4-color gift counter dict."""
    return {color: 0 for color in GIFT_COLORS}


def _normalize_gift_counts(raw: object) -> dict[str, int]:
    if not isinstance(raw, Mapping):
        return empty_gift_counts()
    return {color: max(0, coerce_int(raw.get(color), 0)) for color in GIFT_COLORS}


def _normalize_robot_block(raw: object, *, now_ts: float) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        return {
            "state": "unknown",
            "ready_ts": 0.0,
            "remaining_seconds": 0.0,
            "selected_hours": None,
            "last_started_ts": 0.0,
            "last_collected_ts": 0.0,
            "last_reward_text": "",
            "runs_completed": 0,
        }
    st_raw = str(raw.get("state") or "unknown").strip().lower()
    eff_state = st_raw if st_raw in _VALID_ROBOT_STATES else "unknown"
    ready_ts = max(0.0, round(coerce_finite_float(raw.get("ready_ts"), 0.0), 3))
    raw_hours = coerce_int(raw.get("selected_hours"), 0)
    sel_hours = raw_hours if raw_hours in GIFT_O_MAT_HOURS_TO_OPTION else None
    last_started_ts = max(0.0, round(coerce_finite_float(raw.get("last_started_ts"), 0.0), 3))
    if eff_state == "running" and sel_hours in GIFT_O_MAT_DURATION_SECONDS and last_started_ts > 0.0:
        dur = GIFT_O_MAT_DURATION_SECONDS[sel_hours]
        if ready_ts > last_started_ts + dur + 300.0:
            ready_ts = round(last_started_ts + dur + 10.0, 3)
    rem = max(0.0, round(ready_ts - now_ts, 3)) if (eff_state == "running" and ready_ts > 0.0) else 0.0
    if eff_state == "running" and ready_ts <= 0.0:
        rem = max(0.0, round(coerce_finite_float(raw.get("remaining_seconds"), 0.0), 3))
    return {
        "state": eff_state,
        "ready_ts": ready_ts,
        "remaining_seconds": rem,
        "selected_hours": sel_hours,
        "last_started_ts": last_started_ts,
        "last_collected_ts": max(0.0, round(coerce_finite_float(raw.get("last_collected_ts"), 0.0), 3)),
        "last_reward_text": redact_text(str(raw.get("last_reward_text") or "").strip())[:280],
        "runs_completed": max(0, coerce_int(raw.get("runs_completed"), 0)),
    }


def _normalize_global_collect(raw: object) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        return {
            "target_name": "",
            "max_amount": 0,
            "already_collected": 0,
            "selectable": {color: [] for color in GIFT_COLORS},
        }
    raw_sel = raw.get("selectable")
    sel_out: dict[str, list[int]] = {}
    for color in GIFT_COLORS:
        vals = raw_sel.get(color) if isinstance(raw_sel, Mapping) else ()
        if isinstance(vals, Sequence) and not isinstance(vals, (str, bytes)):
            sel_out[color] = sorted({max(0, coerce_int(v, 0)) for v in vals})
        else:
            sel_out[color] = []
    return {
        "target_name": redact_text(str(raw.get("target_name") or "").strip())[:160],
        "max_amount": max(0, coerce_int(raw.get("max_amount"), 0)),
        "already_collected": max(0, coerce_int(raw.get("already_collected"), 0)),
        "selectable": sel_out,
    }


def _normalize_offers(raw: object) -> list[dict[str, object]]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    out: list[dict[str, object]] = []
    for item in raw[:_OFFER_CAP]:
        if not isinstance(item, Mapping):
            continue
        tier = min(4, max(0, coerce_int(item.get("tier"), 0)))
        name = redact_text(str(item.get("name") or "").strip())[:160]
        if tier < 1 or not name:
            continue
        out.append(
            {
                "tier": tier,
                "tier_color": GIFT_TIER_TO_COLOR.get(tier, "unknown"),
                "name": name,
                "cost": max(0, coerce_int(item.get("cost"), 0)),
                "idx": max(0, coerce_int(item.get("idx"), 0)),
                "input_id": str(item.get("input_id") or "").strip()[:64],
            }
        )
    return out


def empty_christmas_event_state() -> dict[str, object]:
    """Return a clean initial JSON-safe `christmas_event_state` meta dict."""
    return {
        "gifts": empty_gift_counts(),
        "gifts_seen_ts": 0.0,
        "gift_o_mat": _normalize_robot_block(None, now_ts=0.0),
        "treasure_hunt": {"weekly_count": 0, "weekly_max": 0},
        "global_collect": _normalize_global_collect(None),
        "offers": [],
        "shop_last_seen_ts": 0.0,
        "last_error": "",
        "last_error_ts": 0.0,
    }


def normalize_christmas_event_state(raw: object, *, now_ts: float | None = None) -> dict[str, object]:
    """Normalize persisted `christmas_event_state` meta payload cleanly."""
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    if not isinstance(raw, Mapping):
        return empty_christmas_event_state()
    raw_th = raw.get("treasure_hunt")
    th_count = max(0, coerce_int(raw_th.get("weekly_count") if isinstance(raw_th, Mapping) else 0, 0))
    th_max = max(0, coerce_int(raw_th.get("weekly_max") if isinstance(raw_th, Mapping) else 0, 0))
    out: dict[str, object] = {
        "gifts": _normalize_gift_counts(raw.get("gifts")),
        "gifts_seen_ts": max(0.0, round(coerce_finite_float(raw.get("gifts_seen_ts"), 0.0), 3)),
        "gift_o_mat": _normalize_robot_block(raw.get("gift_o_mat"), now_ts=eff_now),
        "treasure_hunt": {"weekly_count": th_count, "weekly_max": th_max},
        "global_collect": _normalize_global_collect(raw.get("global_collect")),
        "offers": _normalize_offers(raw.get("offers")),
        "shop_last_seen_ts": max(0.0, round(coerce_finite_float(raw.get("shop_last_seen_ts"), 0.0), 3)),
        "last_error": redact_text(str(raw.get("last_error") or "").strip())[:240],
        "last_error_ts": max(0.0, round(coerce_finite_float(raw.get("last_error_ts"), 0.0), 3)),
    }
    if isinstance(raw.get("cycle_start_gifts"), Mapping):
        out["cycle_start_gifts"] = _normalize_gift_counts(raw.get("cycle_start_gifts"))
    for timer_key in CHRISTMAS_BUFF_TIMER_KEYS:
        t_val = round(coerce_finite_float(raw.get(timer_key), 0.0), 3)
        if t_val > 0.0:
            out[timer_key] = t_val
    return out


def is_gift_o_mat_due(
    raw_state: Mapping[str, object],
    *,
    enabled: bool,
    event_active_hint: bool = False,
    now_ts: float | None = None,
) -> bool:
    """Return True only when Gift-O-Mat is idle, ready, countdown elapsed, or unseen while event active."""
    if not enabled:
        return False
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    err_ts = coerce_finite_float(raw_state.get("last_error_ts"), 0.0)
    if err_ts > 0.0 and (eff_now - err_ts) < GIFT_O_MAT_ERROR_COOLDOWN_SECONDS:
        return False
    gom = raw_state.get("gift_o_mat")
    gom_map = gom if isinstance(gom, Mapping) else {}
    gom_st = str(gom_map.get("state") or "unknown").strip().lower()
    if gom_st in ("idle", "ready"):
        return True
    if gom_st == "running":
        ready_ts = coerce_finite_float(gom_map.get("ready_ts"), 0.0)
        return ready_ts > 0.0 and eff_now >= ready_ts
    if gom_st == "unavailable":
        ready_ts = coerce_finite_float(gom_map.get("ready_ts"), 0.0)
        return ready_ts > 0.0 and eff_now >= ready_ts
    gifts_seen = coerce_finite_float(raw_state.get("gifts_seen_ts"), 0.0)
    shop_seen = coerce_finite_float(raw_state.get("shop_last_seen_ts"), 0.0)
    return bool((event_active_hint or gifts_seen > 0.0) and shop_seen <= 0.0)


def format_gift_balances_summary(gifts: Mapping[str, object]) -> str:
    """Format 4-color gift inventory (`G:235 B:69 Y:15 R:0`)."""
    g = max(0, coerce_int(gifts.get("green"), 0))
    b = max(0, coerce_int(gifts.get("blue"), 0))
    y = max(0, coerce_int(gifts.get("yellow"), 0))
    r = max(0, coerce_int(gifts.get("red"), 0))
    return f"G:{g} B:{b} Y:{y} R:{r}"


def format_gift_delta_text(before_gifts: Mapping[str, object], after_gifts: Mapping[str, object]) -> str:
    """Format positive 4-color gift increases (`'+226 green, +106 blue'`)."""
    parts: list[str] = []
    for color in GIFT_COLORS:
        diff = max(0, coerce_int(after_gifts.get(color), 0)) - max(0, coerce_int(before_gifts.get(color), 0))
        if diff > 0:
            parts.append(f"+{diff} {color}")
    return ", ".join(parts)


def find_event_shop_offer(offers: object, *, tier: int, idx: int) -> dict[str, object] | None:
    """Locate one normalized `internalEventShop` offer dict matching `(tier, idx)`."""
    if not isinstance(offers, Sequence) or isinstance(offers, (str, bytes)):
        return None
    for item in offers:
        if not isinstance(item, Mapping):
            continue
        if coerce_int(item.get("tier"), 0) == tier and coerce_int(item.get("idx"), -1) == idx:
            return dict(item)
    return None


def classify_event_shop_offer(name: object) -> dict[str, object]:
    """Classify an Event Shop offer name into multi-production, counter-trap, and safety flags."""
    raw = str(name or "").strip()
    is_multi, factor, duration_hours = parse_multi_production_win_text(raw)
    return {
        "is_multi_prod": bool(is_multi),
        "factor": factor,
        "duration_hours": duration_hours,
        "is_counter_trap": bool(_COUNTER_TRAP_RE.search(raw)),
        "is_forbidden": bool(_FORBIDDEN_OFFER_RE.search(raw)),
    }


def extract_active_multi_prod_factor(stacking_state: Mapping[str, object] | None) -> int | None:
    """Extract the highest active multi-production multiplier recorded in `economy_stacking_state`."""
    if not isinstance(stacking_state, Mapping):
        return None
    factors: list[int] = []
    act = stacking_state.get("active_detection")
    if isinstance(act, Mapping):
        fac = coerce_int(act.get("factor"), 0)
        if fac >= 2:
            factors.append(fac)
    last_eco = stacking_state.get("last_eco_overview")
    if isinstance(last_eco, Mapping):
        _, fac_eco = reading_active_bucket_and_factor({"eco_overview": last_eco})
        if fac_eco is not None and fac_eco >= 2:
            factors.append(fac_eco)
    last_res = stacking_state.get("last_result")
    if isinstance(last_res, Mapping):
        after_r = last_res.get("after_reading")
        if isinstance(after_r, Mapping):
            _, fac_res = reading_active_bucket_and_factor(after_r)
            if fac_res is not None and fac_res >= 2:
                factors.append(fac_res)
    return max(factors) if factors else None


def _check_multi_prod_stacking_guard(
    offer_info: Mapping[str, object],
    *,
    amount: int,
    stacking_state: Mapping[str, object] | None,
    boost_day_start_utc: str,
    now_ts: float,
) -> tuple[bool, str, str]:
    offer_factor_raw = offer_info.get("factor")
    offer_factor = offer_factor_raw if isinstance(offer_factor_raw, int) else None
    dur_raw = offer_info.get("duration_hours")
    offer_hours = dur_raw if isinstance(dur_raw, int) and dur_raw > 0 else 24
    live_active, _, _ = resolve_live_multi_prod_active(stacking_state, now_ts)
    active_factor = extract_active_multi_prod_factor(stacking_state)
    if live_active and active_factor is not None and (offer_factor is None or active_factor > offer_factor):
        return (
            False,
            "stacking_active_higher_multiplier",
            f"Refused multi-production offer ({offer_factor}x): active {active_factor}x boost is running.",
        )
    raw_target = str(boost_day_start_utc or "").strip()
    if raw_target:
        target_ts = coerce_optional_finite_float(parse_account_end_utc_ts(raw_target, field_name="boost_day_start_utc"))
        if target_ts is not None:
            offer_end = now_ts + float(offer_hours * max(1, amount)) * 3600.0
            win_start = target_ts - _HOLD_WINDOW_LEAD_SECONDS
            win_end = target_ts + _HOLD_WINDOW_DURATION_SECONDS
            if (win_start <= now_ts < win_end) or (now_ts < win_end and offer_end > target_ts):
                return (
                    False,
                    "stacking_boost_day_hold_window",
                    f"Refused multi-production offer inside boost-day hold window ({raw_target}).",
                )
    return True, "", ""


def evaluate_buy_christmas_offer_guards(
    offer: Mapping[str, object] | None,
    *,
    gifts: Mapping[str, object],
    amount: int,
    allow_counter_trap: bool = False,
    stacking_state: Mapping[str, object] | None = None,
    boost_day_start_utc: str = "",
    now_ts: float | None = None,
) -> tuple[bool, str, str]:
    """Validate free-gift balance, safety, counter-trap, and multi-production stacking guards."""
    if offer is None:
        return False, "offer_not_found", "Requested Event Shop offer not found in catalog."
    name = str(offer.get("name") or "")
    tier = coerce_int(offer.get("tier"), 0)
    cost = coerce_int(offer.get("cost"), 0)
    color = GIFT_TIER_TO_COLOR.get(tier, "")
    if not color or cost <= 0:
        return False, "invalid_offer_metadata", f"Invalid Event Shop offer metadata (tier={tier}, cost={cost})."
    info = classify_event_shop_offer(name)
    if bool(info["is_forbidden"]):
        return False, "forbidden_offer", f"Refused unsafe Event Shop offer {name!r}."
    if bool(info["is_counter_trap"]) and not allow_counter_trap:
        return (
            False,
            "counter_trap_blocked",
            f"Refused '{name}' (gift-counter trap; pass allow_counter_trap=True to override).",
        )
    needed = cost * max(1, int(amount))
    have = max(0, coerce_int(gifts.get(color), 0))
    if have < needed:
        return False, "insufficient_gifts", f"Insufficient {color} gifts: have {have}, need {needed}."
    if bool(info["is_multi_prod"]):
        eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
        return _check_multi_prod_stacking_guard(
            info,
            amount=amount,
            stacking_state=stacking_state,
            boost_day_start_utc=boost_day_start_utc,
            now_ts=eff_now,
        )
    return True, "", ""


__all__ = [
    "CHRISTMAS_BUFF_TIMER_KEYS",
    "CHRISTMAS_EVENT_META_KEY",
    "GIFT_COLORS",
    "GIFT_O_MAT_DURATION_SECONDS",
    "GIFT_O_MAT_ERROR_COOLDOWN_SECONDS",
    "GIFT_O_MAT_EVENT_KIND",
    "GIFT_O_MAT_HOURS_TO_OPTION",
    "GIFT_O_MAT_OPTION_TO_HOURS",
    "GIFT_TIER_TO_COLOR",
    "classify_event_shop_offer",
    "empty_christmas_event_state",
    "empty_gift_counts",
    "evaluate_buy_christmas_offer_guards",
    "extract_active_multi_prod_factor",
    "find_event_shop_offer",
    "format_gift_balances_summary",
    "format_gift_delta_text",
    "is_gift_o_mat_due",
    "normalize_christmas_event_state",
    "normalize_gift_o_mat_hours",
]
