"""Safety verification and unique target matching for Bonus Inventory activation controls."""

from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import parse_qs, urlparse

from backend.parsing._common import collapse_ws
from backend.parsing._inventory_rows import InventoryItemRow
from backend.parsing.inventory import BonusInventoryPanelState

_DISALLOWED_ACTIVATE_WORDS: tuple[str, ...] = (
    "urplasma",
    "buy",
    "purchase",
    "kaufen",
    "eur",
    "usd",
    "bits",
    "expshopbuy",
    "internalshop",
    "payment",
    "checkout",
    "price",
    "cost",
    "preis",
)
_DISALLOWED_CURRENCY_SYMBOLS: tuple[str, ...] = ("€", "$")
_ALLOWED_CONTROL_LABELS: frozenset[str] = frozenset({"activate", "aktivieren"})
_ALLOWED_QUERY_ACTIONS: frozenset[str] = frozenset({"internaleconomy"})
_ALLOWED_ACTIVATE_PARAMS: frozenset[str] = frozenset({"enableprod", "enablealienbonus", "usemulti", "usealien"})
_FORBIDDEN_QUERY_PARAMS: frozenset[str] = frozenset({"price", "cost", "urplasma", "bits", "eur", "usd", "buy", "shop"})
_URL_QUERY_EXTRACT_RE = re.compile(r"indexInternal\.es\?[^'\"\s;<>]+", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class InventoryActivateSelection:
    """Result of resolving one unique, safe, activatable Bonus Inventory item row."""

    row: InventoryItemRow | None
    matches: tuple[InventoryItemRow, ...]
    blocked_reason: str | None
    blocked_code: str | None


def _has_forbidden_paid_marker(text: str) -> str | None:
    raw = str(text or "")
    for sym in _DISALLOWED_CURRENCY_SYMBOLS:
        if sym in raw:
            return f"currency symbol {sym!r}"
    low = raw.lower()
    for word in _DISALLOWED_ACTIVATE_WORDS:
        if re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", low):
            return f"disallowed paid/shop token {word!r}"
    return None


def is_safe_inventory_activate_control(*, control_text: str, target: str, row_text: str) -> tuple[bool, str]:
    """Verify one Bonus Inventory activation control is strictly free in-inventory activate, never paid/shop."""
    lbl = collapse_ws(control_text).lower()
    if lbl not in _ALLOWED_CONTROL_LABELS:
        return False, f"Control label {control_text!r} is not 'activate'."

    for label, text in (("control_text", control_text), ("target", target), ("row_text", row_text)):
        bad = _has_forbidden_paid_marker(text)
        if bad is not None:
            return False, f"Refused unsafe {label}: contains {bad}."

    m_url = _URL_QUERY_EXTRACT_RE.search(target or "")
    url_str = m_url.group(0) if m_url else (target if "?" in (target or "") else "")
    if url_str:
        qs = {k.lower(): v for k, v in parse_qs(urlparse(url_str).query).items()}
        for bad_k in _FORBIDDEN_QUERY_PARAMS:
            if bad_k in qs:
                return False, f"Refused unsafe query parameter {bad_k!r} on activation URL."
        act_vals = [v.lower() for v in qs.get("action", ())]
        if act_vals and any(v not in _ALLOWED_QUERY_ACTIONS for v in act_vals):
            return False, f"Refused off-page action={act_vals!r} on activation URL."
        if not any(k in qs for k in _ALLOWED_ACTIVATE_PARAMS):
            return False, "Activation URL lacks enableProd/enableAlienBonus parameter."
    elif not any(
        tok in (target or "").lower()
        for tok in ("internaleconomy", "activate", "enableprod", "enablealienbonus", "usemulti", "usealien")
    ):
        return False, f"Unrecognized non-activate control target {target!r}."

    return True, ""


def _row_haystack(row: InventoryItemRow) -> str:
    parts = [
        row.kind,
        row.subsection,
        row.title,
        row.action_param,
        row.timer_text,
        *row.raw_cells,
    ]
    if row.factor is not None:
        f_txt = str(int(row.factor)) if row.factor.is_integer() else str(row.factor)
        parts.extend((f"x{f_txt}", f"{f_txt}x"))
    if row.percent is not None:
        parts.extend((f"+{row.percent}%", f"{row.percent}%"))
    if row.hours is not None:
        h_txt = str(int(row.hours)) if row.hours.is_integer() else str(row.hours)
        parts.append(f"{h_txt}h")
    return " | ".join(p for p in parts if p)


def _token_matches_haystack(token: str, haystack: str) -> bool:
    clean = token.strip()
    if not clean:
        return True
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(clean)}(?![A-Za-z0-9_])", haystack, re.IGNORECASE) is not None


def _exact_id_or_param_matches(rows: tuple[InventoryItemRow, ...], q: str) -> tuple[InventoryItemRow, ...]:
    q_low = q.lower()
    exact_param = tuple(r for r in rows if r.action_param and r.action_param.lower() == q_low)
    if exact_param:
        return exact_param
    if q.isdigit():
        by_id = tuple(r for r in rows if r.action_param and r.action_param.split("=", 1)[-1] == q)
        if by_id:
            return by_id
    return ()


def match_inventory_activate_target(parsed: BonusInventoryPanelState, item_query: str) -> InventoryActivateSelection:
    """Resolve one unique, safe, activatable ``InventoryItemRow`` from ``#setting-multi``."""
    q = collapse_ws(item_query)
    if not q:
        return InventoryActivateSelection(
            row=None,
            matches=(),
            blocked_reason="Command parameter 'item' must identify one Bonus Inventory item.",
            blocked_code="missing_inventory_item",
        )
    if not parsed.has_panel:
        return InventoryActivateSelection(
            row=None,
            matches=(),
            blocked_reason="Missing #setting-multi Bonus Inventory panel on internalEconomy.",
            blocked_code="inventory_panel_missing",
        )

    matched = _exact_id_or_param_matches(parsed.rows, q)
    if not matched:
        raw_tokens = [tok.strip("(),:|/") for tok in re.split(r"[\s,|/]+", q) if tok.strip("(),:|/")]
        if not raw_tokens:
            return InventoryActivateSelection(
                row=None,
                matches=(),
                blocked_reason=f"Invalid Bonus Inventory item selector {q!r}.",
                blocked_code="missing_inventory_item",
            )
        matched = tuple(
            r for r in parsed.rows if all(_token_matches_haystack(tok, _row_haystack(r)) for tok in raw_tokens)
        )

    if not matched:
        return InventoryActivateSelection(
            row=None,
            matches=(),
            blocked_reason=f"No Bonus Inventory item matches {q!r}.",
            blocked_code="inventory_item_not_found",
        )
    if len(matched) > 1:
        labels = ", ".join(r.action_param or r.title for r in matched[:4])
        return InventoryActivateSelection(
            row=None,
            matches=matched,
            blocked_reason=f"Multiple ({len(matched)}) Bonus Inventory items match {q!r}: {labels}.",
            blocked_code="inventory_item_ambiguous",
        )

    target_row = matched[0]
    if (
        target_row.at_max
        or (target_row.quantity is not None and target_row.quantity <= 0)
        or not target_row.control_text
    ):
        return InventoryActivateSelection(
            row=target_row,
            matches=matched,
            blocked_reason=f"Bonus Inventory item {target_row.title!r} is not activatable (at_max={target_row.at_max}).",
            blocked_code="inventory_item_not_activatable",
        )
    safe, reason = is_safe_inventory_activate_control(
        control_text=target_row.control_text,
        target=target_row.control_target,
        row_text=target_row.title,
    )
    if not safe:
        return InventoryActivateSelection(
            row=target_row,
            matches=matched,
            blocked_reason=reason,
            blocked_code="inventory_unsafe_control",
        )
    return InventoryActivateSelection(row=target_row, matches=matched, blocked_reason=None, blocked_code=None)


__all__ = [
    "InventoryActivateSelection",
    "is_safe_inventory_activate_control",
    "match_inventory_activate_target",
]
