"""Pure stdlib EV-optimal auto-open and auto-spend policies for free Gold chests and Gold Market."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re
import time

from backend.core.coercion import coerce_finite_float, coerce_int

AUTO_OPEN_COOLDOWN_SECONDS: float = 60.0
AUTO_SPEND_COOLDOWN_SECONDS: float = 300.0
AUTO_ERROR_COOLDOWN_SECONDS: float = 300.0
RESEARCH_CUT_BUFFER_SECONDS: float = 600.0
MAX_GOLD_MARKET_BATCH: int = 10
MULTI_PROD_MAX_SPEEDUP_FACTOR: float = 10.0

_FORBIDDEN_OFFER_RE = re.compile(
    r"\b(?:urplasma|gotoshop|payment|checkout|eur|usd|planet\s*move|planeten[\s-]*umzug)\b|[€$£]",
    re.IGNORECASE | re.ASCII,
)
_RES_CUT_RE = re.compile(
    r"(\d+)\s*hours?\s*(?:\(active\)\s*)?resear?ch\s*(?:time\s*)?reduction",
    re.IGNORECASE | re.ASCII,
)
_TX_FREE_RE = re.compile(r"\btransmitter\b.*\bfree[-\s]*game\b", re.IGNORECASE | re.ASCII)
_MULTI_PROD_RE = re.compile(r"\b\d+x\s*produ[ck]tion\b", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class GoldMarketSpendDecision:
    """Single chosen `buy_gold_market_offer` action produced by the Gold Market EV policy."""

    idx: int
    offer_name: str
    amount: int
    unit_cost: int
    total_cost: int
    category: str
    reason: str


@dataclass(frozen=True)
class _ParsedGoldOffer:
    idx: int
    name: str
    cost: int
    kind: str
    cut_hours: int


def classify_gold_market_offer(name: object, *, forbidden: bool = False) -> dict[str, object]:
    """Classify a Gold Market offer name across safety, research cut, TX free-game, and multi-prod."""
    raw = str(name or "").strip()
    is_forbidden = bool(forbidden) or bool(_FORBIDDEN_OFFER_RE.search(raw))
    res_m = _RES_CUT_RE.search(raw) if not is_forbidden else None
    cut_h = int(res_m.group(1)) if res_m is not None else 0
    is_tx = (not is_forbidden) and bool(_TX_FREE_RE.search(raw))
    is_multi = (not is_forbidden) and bool(_MULTI_PROD_RE.search(raw))
    return {
        "is_forbidden": is_forbidden,
        "research_cut_hours": cut_h,
        "is_transmitter": is_tx,
        "is_multi_prod": is_multi,
    }


def _resolve_now(now_ts: float | None) -> float:
    return float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()


def choose_gold_chest_open_batch(
    gold_shop_state: Mapping[str, object] | None,
    *,
    enabled: bool,
    now_ts: float | None = None,
    cooldown_seconds: float = AUTO_OPEN_COOLDOWN_SECONDS,
    error_cooldown_seconds: float = AUTO_ERROR_COOLDOWN_SECONDS,
) -> int | None:
    """Choose largest safe chest open batch (`10`, `5`, or `1`) or `None` when empty/cooldown."""
    if not enabled or not isinstance(gold_shop_state, Mapping):
        return None
    unopened = max(0, coerce_int(gold_shop_state.get("unopened_chests"), 0))
    if unopened <= 0:
        return None
    eff_now = _resolve_now(now_ts)
    last_open = max(0.0, coerce_finite_float(gold_shop_state.get("auto_open_last_ts"), 0.0))
    last_err = max(0.0, coerce_finite_float(gold_shop_state.get("last_error_ts"), 0.0))
    eff_cd = max(AUTO_OPEN_COOLDOWN_SECONDS, coerce_finite_float(cooldown_seconds, AUTO_OPEN_COOLDOWN_SECONDS))
    eff_err_cd = max(
        AUTO_ERROR_COOLDOWN_SECONDS, coerce_finite_float(error_cooldown_seconds, AUTO_ERROR_COOLDOWN_SECONDS)
    )
    if (last_open > 0.0 and (eff_now - last_open) < eff_cd) or (last_err > 0.0 and (eff_now - last_err) < eff_err_cd):
        return None

    raw_batches = gold_shop_state.get("loot_batches")
    allowed_batches: set[int] = set()
    if isinstance(raw_batches, Sequence) and not isinstance(raw_batches, (str, bytes, bytearray)):
        for item in raw_batches:
            val = coerce_int(item, 0)
            if val in (1, 5, 10):
                allowed_batches.add(val)
    if not allowed_batches:
        allowed_batches = {1, 5, 10}
    for candidate in (10, 5, 1):
        if candidate in allowed_batches and unopened >= candidate:
            return candidate
    return None


def _parse_gold_offers(raw_offers: object) -> list[_ParsedGoldOffer]:
    if not isinstance(raw_offers, Sequence) or isinstance(raw_offers, (str, bytes, bytearray)):
        return []
    out: list[_ParsedGoldOffer] = []
    for item in raw_offers:
        if not isinstance(item, Mapping):
            continue
        idx = coerce_int(item.get("idx"), -1)
        cost = coerce_int(item.get("cost"), 0)
        name = str(item.get("name") or "").strip()
        if idx < 0 or cost <= 0 or not name:
            continue
        info = classify_gold_market_offer(name, forbidden=bool(item.get("forbidden", False)))
        if bool(info["is_forbidden"]):
            continue
        cut_h = coerce_int(info.get("research_cut_hours"), 0)
        if cut_h > 0:
            kind = "research_cut"
        elif bool(info["is_transmitter"]):
            kind = "transmitter"
        elif bool(info["is_multi_prod"]):
            kind = "multi_prod"
        else:
            kind = "other"
        out.append(_ParsedGoldOffer(idx=idx, name=name, cost=cost, kind=kind, cut_hours=cut_h))
    return out


def choose_gold_market_auto_spend(
    gold_shop_state: Mapping[str, object] | None,
    *,
    enabled: bool,
    allow_raids: bool = False,
    speedup_factor: float | None = None,
    active_research_remaining_seconds: float | None = None,
    hold_for_research_reduction: bool = True,
    now_ts: float | None = None,
    cooldown_seconds: float = AUTO_SPEND_COOLDOWN_SECONDS,
) -> GoldMarketSpendDecision | None:
    """Choose EV-optimal Gold Market spend (`4h research cut`, or hold when research cuts exist; optional IDT fallback)."""
    del allow_raids, speedup_factor
    if not enabled or not isinstance(gold_shop_state, Mapping):
        return None
    eff_now = _resolve_now(now_ts)
    eff_cd = max(AUTO_SPEND_COOLDOWN_SECONDS, coerce_finite_float(cooldown_seconds, AUTO_SPEND_COOLDOWN_SECONDS))
    last_ts = max(
        0.0,
        coerce_finite_float(gold_shop_state.get("auto_spend_last_ts"), 0.0),
        coerce_finite_float(gold_shop_state.get("last_error_ts"), 0.0),
    )
    if last_ts > 0.0 and (eff_now - last_ts) < eff_cd:
        return None

    raw_bal = gold_shop_state.get("gold_balance")
    balance = coerce_int(raw_bal, -1) if raw_bal is not None else -1
    if balance <= 0:
        return None

    offers = _parse_gold_offers(gold_shop_state.get("offers"))
    if not offers:
        return None

    has_research_cut_offer = any(o.kind == "research_cut" and o.cut_hours > 0 for o in offers)
    rem_s = coerce_finite_float(active_research_remaining_seconds, 0.0)
    for o in offers:
        if o.kind != "research_cut" or o.cut_hours <= 0:
            continue
        unit_s = float(o.cut_hours) * 3600.0
        if rem_s < unit_s + RESEARCH_CUT_BUFFER_SECONDS:
            continue
        max_safe = int((rem_s - RESEARCH_CUT_BUFFER_SECONDS) // unit_s)
        amt = min(MAX_GOLD_MARKET_BATCH, max_safe, balance // o.cost)
        if amt >= 1:
            return GoldMarketSpendDecision(
                idx=o.idx,
                offer_name=o.name,
                amount=amt,
                unit_cost=o.cost,
                total_cost=o.cost * amt,
                category="research_reduction",
                reason=f"active_research_cut_{o.cut_hours}h",
            )

    if hold_for_research_reduction and has_research_cut_offer:
        return None

    for o in offers:
        if o.kind != "transmitter":
            continue
        amt = min(MAX_GOLD_MARKET_BATCH, balance // o.cost)
        if amt >= 1:
            return GoldMarketSpendDecision(
                idx=o.idx,
                offer_name=o.name,
                amount=amt,
                unit_cost=o.cost,
                total_cost=o.cost * amt,
                category="transmitter_free_game",
                reason="gold_transmitter_free_game",
            )
    return None


__all__ = [
    "AUTO_ERROR_COOLDOWN_SECONDS",
    "AUTO_OPEN_COOLDOWN_SECONDS",
    "AUTO_SPEND_COOLDOWN_SECONDS",
    "MAX_GOLD_MARKET_BATCH",
    "MULTI_PROD_MAX_SPEEDUP_FACTOR",
    "RESEARCH_CUT_BUFFER_SECONDS",
    "GoldMarketSpendDecision",
    "choose_gold_chest_open_batch",
    "choose_gold_market_auto_spend",
    "classify_gold_market_offer",
]
