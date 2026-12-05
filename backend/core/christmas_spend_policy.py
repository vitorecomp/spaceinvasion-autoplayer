"""Pure stdlib EV-optimal auto-spend policy for free Christmas Event Shop gifts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re
import time

from backend.core.christmas_event import (
    GIFT_COLORS,
    GIFT_TIER_TO_COLOR,
    classify_event_shop_offer,
    evaluate_buy_christmas_offer_guards,
)
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.research_queue_state import (
    resolve_active_research_remaining_seconds,
    resolve_reducible_active_research_remaining_seconds,
)

AUTO_SPEND_COOLDOWN_SECONDS: float = 300.0
BUFF_RENEWAL_LEAD_SECONDS: float = 1800.0
BUFF_RESERVE_LOOKAHEAD_SECONDS: float = 12.0 * 3600.0
RESEARCH_CUT_BUFFER_SECONDS: float = 600.0
MULTI_PROD_MAX_SPEEDUP_FACTOR: float = 10.0

_FLIGHTS_RE = re.compile(r"20%\s*faster\s+flights", re.IGNORECASE | re.ASCII)
_FARMER_RE = re.compile(r"\binactive\s+farmer\b", re.IGNORECASE | re.ASCII)
_RES_CUT_RE = re.compile(r"(\d+)\s*hours?\s*(?:\(active\)\s*)?research\s+time\s+reduction", re.I | re.ASCII)
_TX_FREE_RE = re.compile(r"\btransmitter\b.*\bfree[-\s]*game\b", re.IGNORECASE | re.ASCII)
_HOURS_RE = re.compile(r"\((\d+)\s*(?:hours?|h)\)", re.IGNORECASE | re.ASCII)
_RESEARCH_TIERS: tuple[tuple[int, int, int], ...] = ((4, 96, 2), (3, 48, 3), (2, 10, 5), (1, 4, 5))


@dataclass(frozen=True)
class ChristmasAutoSpendDecision:
    """Single chosen `buy_christmas_offer` action produced by the EV auto-spend policy."""

    tier: int
    idx: int
    amount: int
    tier_color: str
    offer_name: str
    unit_cost: int
    total_cost: int
    category: str
    reason: str


@dataclass(frozen=True)
class _ShopOffer:
    raw: dict[str, object]
    tier: int
    color: str
    idx: int
    cost: int
    name: str
    kind: str
    cut_h: int
    factor: int | None
    hours: int


def _dec(o: _ShopOffer, amount: int, cat: str, reason: str) -> ChristmasAutoSpendDecision:
    return ChristmasAutoSpendDecision(
        tier=o.tier,
        idx=o.idx,
        amount=amount,
        tier_color=o.color,
        offer_name=o.name,
        unit_cost=o.cost,
        total_cost=o.cost * amount,
        category=cat,
        reason=reason,
    )


def classify_auto_spend_offer(name: object) -> dict[str, object]:
    """Classify an Event Shop offer name across buff, research-cut, IDT, multi-prod, and safety kinds."""
    raw = str(name or "").strip()
    base = classify_event_shop_offer(raw)
    blocked = bool(base["is_forbidden"]) or bool(base["is_counter_trap"])
    res_m, hrs_m, dur_raw = _RES_CUT_RE.search(raw), _HOURS_RE.search(raw), base.get("duration_hours")
    dur_h = dur_raw if isinstance(dur_raw, int) and dur_raw > 0 else (int(hrs_m.group(1)) if hrs_m else 24)
    return {
        **base,
        "duration_hours": dur_h,
        "is_faster_flights": (not blocked) and bool(_FLIGHTS_RE.search(raw)),
        "is_inactive_farmer": (not blocked) and bool(_FARMER_RE.search(raw)),
        "research_cut_hours": int(res_m.group(1)) if (not blocked and res_m is not None) else 0,
        "is_transmitter": (not blocked) and bool(_TX_FREE_RE.search(raw)),
    }


def compute_auto_spend_buff_reserves(
    gifts: Mapping[str, object],
    *,
    allow_raids: bool,
    faster_flights_until_ts: float,
    inactive_farmer_until_ts: float,
    now_ts: float,
) -> tuple[int, int]:
    """Compute `(reserve_blue, reserve_green)` keeping 24h buff renewals funded within 12h."""
    blue = max(0, coerce_int(gifts.get("blue"), 0))
    ff_due = faster_flights_until_ts <= now_ts + BUFF_RESERVE_LOOKAHEAD_SECONDS
    if_due = bool(allow_raids) and (inactive_farmer_until_ts <= now_ts + BUFF_RESERVE_LOOKAHEAD_SECONDS)
    return (300 if ff_due else 0) + (500 if if_due else 0), (500 if ff_due and blue < 300 else 0)


def _offer_kind(info: Mapping[str, object]) -> str:
    if bool(info["is_faster_flights"]):
        return "faster_flights"
    if bool(info["is_inactive_farmer"]):
        return "inactive_farmer"
    if coerce_int(info.get("research_cut_hours"), 0) > 0:
        return "research_cut"
    if bool(info["is_transmitter"]):
        return "transmitter"
    return "multi_prod" if bool(info["is_multi_prod"]) else "other"


def _parse_offers(raw_offers: object) -> list[_ShopOffer]:
    if not isinstance(raw_offers, Sequence) or isinstance(raw_offers, (str, bytes)):
        return []
    out: list[_ShopOffer] = []
    for item in raw_offers:
        if not isinstance(item, Mapping):
            continue
        tier, cost = coerce_int(item.get("tier"), 0), coerce_int(item.get("cost"), 0)
        idx, color = coerce_int(item.get("idx"), -1), GIFT_TIER_TO_COLOR.get(tier, "")
        name = str(item.get("name") or "").strip()
        if not color or cost <= 0 or idx < 0 or not name:
            continue
        info = classify_auto_spend_offer(name)
        if bool(info["is_forbidden"]) or bool(info["is_counter_trap"]):
            continue
        fac, hrs = info.get("factor"), max(1, coerce_int(info.get("duration_hours"), 24))
        raw = {**dict(item), "tier": tier, "tier_color": color, "cost": cost, "idx": idx, "name": name}
        out.append(
            _ShopOffer(
                raw,
                tier,
                color,
                idx,
                cost,
                name,
                _offer_kind(info),
                coerce_int(info.get("research_cut_hours"), 0),
                fac if isinstance(fac, int) else None,
                hrs,
            )
        )
    return out


def _pick_buff(
    offers: Sequence[_ShopOffer], gifts: Mapping[str, int], *, kind: str, reason: str
) -> ChristmasAutoSpendDecision | None:
    for tier in (3, 2, 1, 4):
        for o in offers:
            if o.tier == tier and o.kind == kind and gifts.get(o.color, 0) >= o.cost:
                return _dec(o, 1, kind, reason)
    return None


def _pick_research(
    offers: Sequence[_ShopOffer], spendable: Mapping[str, int], *, rem_s: float | None
) -> tuple[ChristmasAutoSpendDecision | None, bool]:
    if rem_s is None or rem_s <= 0.0:
        return None, False
    any_q = False
    for tier, exp_h, max_batch in _RESEARCH_TIERS:
        if rem_s < float(exp_h) * 3600.0 + RESEARCH_CUT_BUFFER_SECONDS:
            continue
        max_safe = int((rem_s - RESEARCH_CUT_BUFFER_SECONDS) // (float(exp_h) * 3600.0))
        for o in offers:
            if o.tier == tier and o.kind == "research_cut" and o.cut_h == exp_h:
                any_q = True
                if (amt := min(max_batch, max_safe, spendable.get(o.color, 0) // o.cost)) >= 1:
                    return _dec(o, amt, "research_reduction", f"active_research_cut_{exp_h}h"), True
    return None, any_q


def _pick_multi_prod(
    offers: Sequence[_ShopOffer],
    spendable: Mapping[str, int],
    *,
    stacking_state: Mapping[str, object] | None,
    boost_day_start_utc: str,
    eff_now: float,
) -> ChristmasAutoSpendDecision | None:
    has_y3x = any(o.kind == "multi_prod" and o.tier == 3 and o.factor == 3 and o.cost <= 300 for o in offers)
    ranked: list[tuple[float, int, int, _ShopOffer]] = []
    for o in offers:
        if o.kind != "multi_prod" or (o.tier == 3 and o.factor == 5 and o.cost >= 1000 and has_y3x):
            continue
        if spendable.get(o.color, 0) < o.cost:
            continue
        ok, _, _ = evaluate_buy_christmas_offer_guards(
            o.raw,
            gifts=spendable,
            amount=1,
            allow_counter_trap=False,
            stacking_state=stacking_state,
            boost_day_start_utc=boost_day_start_utc,
            now_ts=eff_now,
        )
        if ok:
            ranked.append((float(max(1, (o.factor or 2) - 1) * o.hours) / float(o.cost), o.tier, -o.idx, o))
    if not ranked:
        return None
    ranked.sort(reverse=True)
    b = ranked[0][3]
    return _dec(b, 1, "multi_production", f"multi_prod_{b.factor or 2}x")


def choose_christmas_shop_auto_spend(
    christmas_event: Mapping[str, object] | None,
    *,
    enabled: bool,
    allow_raids: bool,
    speedup_factor: float | None = None,
    active_research_remaining_seconds: float | None = None,
    hold_for_research_reduction: bool = True,
    boost_day_start_utc: str = "",
    stacking_state: Mapping[str, object] | None = None,
    now_ts: float | None = None,
    cooldown_seconds: float = AUTO_SPEND_COOLDOWN_SECONDS,
) -> ChristmasAutoSpendDecision | None:
    """Choose at most one EV-optimal Event Shop free-gift purchase, or `None` when deferred/empty."""
    if not enabled or not isinstance(christmas_event, Mapping):
        return None
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    eff_cd = max(AUTO_SPEND_COOLDOWN_SECONDS, coerce_finite_float(cooldown_seconds, AUTO_SPEND_COOLDOWN_SECONDS))
    last_ts = max(
        0.0,
        coerce_finite_float(christmas_event.get("auto_spend_last_ts"), 0.0),
        coerce_finite_float(christmas_event.get("last_error_ts"), 0.0),
    )
    if (last_ts > 0.0 and (eff_now - last_ts) < eff_cd) or not (offers := _parse_offers(christmas_event.get("offers"))):
        return None
    g_raw = christmas_event.get("gifts")
    g_map: Mapping[str, object] = g_raw if isinstance(g_raw, Mapping) else {}
    gifts = {c: max(0, coerce_int(g_map.get(c), 0)) for c in GIFT_COLORS}
    ff_until = max(0.0, coerce_finite_float(christmas_event.get("faster_flights_until_ts"), 0.0))
    if_until = max(0.0, coerce_finite_float(christmas_event.get("inactive_farmer_until_ts"), 0.0))

    if ff_until <= eff_now + BUFF_RENEWAL_LEAD_SECONDS and (
        p := _pick_buff(offers, gifts, kind="faster_flights", reason="renew_20pct_faster_flights")
    ):
        return p
    if (
        allow_raids
        and if_until <= eff_now + BUFF_RENEWAL_LEAD_SECONDS
        and (p := _pick_buff(offers, gifts, kind="inactive_farmer", reason="renew_inactive_farmer"))
    ):
        return p

    rb, rg = compute_auto_spend_buff_reserves(
        gifts,
        allow_raids=allow_raids,
        faster_flights_until_ts=ff_until,
        inactive_farmer_until_ts=if_until,
        now_ts=eff_now,
    )
    spendable = {
        "green": max(0, gifts["green"] - rg),
        "blue": max(0, gifts["blue"] - rb),
        "yellow": gifts["yellow"],
        "red": gifts["red"],
    }
    res_pick, any_res_q = _pick_research(offers, spendable, rem_s=active_research_remaining_seconds)
    if res_pick is not None:
        return res_pick
    has_research_cut_offer = any(o.kind == "research_cut" and o.cut_h > 0 for o in offers)
    if hold_for_research_reduction and has_research_cut_offer:
        return None
    if not any_res_q:
        for tier in (2, 1):
            for o in offers:
                if (
                    o.tier == tier
                    and o.kind == "transmitter"
                    and (amt := min(5, spendable.get(o.color, 0) // o.cost)) >= 1
                ):
                    return _dec(o, amt, "transmitter_free_game", "surplus_transmitter_free_game")
    if speedup_factor is not None and 0.0 < float(speedup_factor) < MULTI_PROD_MAX_SPEEDUP_FACTOR:
        return _pick_multi_prod(
            offers, spendable, stacking_state=stacking_state, boost_day_start_utc=boost_day_start_utc, eff_now=eff_now
        )
    return None


__all__ = [
    "AUTO_SPEND_COOLDOWN_SECONDS",
    "BUFF_RENEWAL_LEAD_SECONDS",
    "BUFF_RESERVE_LOOKAHEAD_SECONDS",
    "MULTI_PROD_MAX_SPEEDUP_FACTOR",
    "RESEARCH_CUT_BUFFER_SECONDS",
    "ChristmasAutoSpendDecision",
    "choose_christmas_shop_auto_spend",
    "classify_auto_spend_offer",
    "compute_auto_spend_buff_reserves",
    "resolve_active_research_remaining_seconds",
    "resolve_reducible_active_research_remaining_seconds",
]
