"""Pure HTML parsers for free `internalShop` Offers (`black_friday_gift`, `expansion_tier_1`)."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import parse_game_int
from backend.core.redaction import redact_text
from backend.parsing._common import attr_str, collapse_ws, tag_text
from backend.parsing._shop_free_checks import (
    PAID_QUERY_KEYS,
    SUPPORTED_FREE_SHOP_ITEMS,
    ShopBalanceSnapshot,
    ShopClaimConfirmCheck,
    ShopClaimReceivedInfo,
    ShopFreeControlSpec,
    ShopFreeOfferInspection,
    _build_inspection,
    _has_claimed_hint,
    _has_free_word,
    _has_price_or_currency_markers,
    _is_hidden,
    balances_changed,
    card_balance_change_reason,
    exp_call_extra_unsafe,
    parse_shop_claim_received,
    parse_shop_claim_received_info,
    read_shop_balances,
    verify_shop_free_confirm_dialog,
)

_EXP_SHOP_BUY_RE = re.compile(
    r"""expShopBuy\(\s*(?P<id>-?\d+)\s*,\s*(?P<price>[^,]+?)\s*,\s*(?P<q>["'])(?P<currency>[^"']*)(?P=q)""",
    re.IGNORECASE | re.ASCII,
)


def _offers_root(soup: BeautifulSoup) -> tuple[bool, bool, Tag]:
    tab_btn = soup.select_one('#se-menu button[data-sec="angebote"], button.se-mi[data-sec="angebote"]')
    sec = soup.select_one('section.se-sec[data-sec="angebote"], section[data-sec="angebote"]')
    offers_tab_present = isinstance(tab_btn, Tag) and not _is_hidden(tab_btn)
    if isinstance(sec, Tag):
        classes = set(sec.get("class") or [])
        return offers_tab_present, ("se-on" in classes or not offers_tab_present), sec
    return offers_tab_present, True, soup


def _extract_bf_end_time(soup: BeautifulSoup, card: Tag) -> str:
    bf_wrap = card.find_parent(class_="se-bf")
    if isinstance(bf_wrap, Tag):
        prev = bf_wrap.find_previous_sibling()
        if isinstance(prev, Tag) and "se-h" in (prev.get("class") or []):
            cd = prev.select_one(".se-cd")
            if isinstance(cd, Tag):
                return collapse_ws(tag_text(cd))
    tab_btn = soup.select_one('#se-menu button[data-sec="angebote"], button.se-mi[data-sec="angebote"]')
    return collapse_ws(attr_str(tab_btn, "data-sub")) if isinstance(tab_btn, Tag) else ""


def _extract_bf_contents(card: Tag) -> tuple[str, ...]:
    gift_span = card.select_one(".se-gift-l")
    if isinstance(gift_span, Tag):
        clean = [collapse_ws(seg) for seg in gift_span.get_text("\n", strip=True).splitlines()]
        non_empty = [line for line in clean if line]
        if non_empty:
            return tuple(non_empty)
    items: list[str] = []
    for sp in card.find_all(["span", "li"]):
        cls = set(sp.get("class") or [])
        if "se-task-foot" in cls or "se-btn" in cls:
            continue
        if txt := collapse_ws(tag_text(sp)):
            items.append(txt)
    return tuple(items)


def _card_cost_error(soup: BeautifulSoup, card: Tag, *, card_title: str, text: str) -> str | None:
    if bal_err := card_balance_change_reason(card, read_shop_balances(str(soup))):
        return bal_err
    if _has_price_or_currency_markers(card, text=text):
        return f"Refused: card '{card_title}' displays a price, currency, or purchase marker."
    return None


def _collect_bf_controls(
    all_ctrls: list[Tag], *, card_title: str
) -> tuple[list[ShopFreeControlSpec] | None, str | None]:
    free_ctrls: list[ShopFreeControlSpec] = []
    for ctrl in all_ctrls:
        c_txt = collapse_ws(tag_text(ctrl))
        href = attr_str(ctrl, "href")
        if _has_price_or_currency_markers(ctrl, text=c_txt):
            return None, f"Refused: control {c_txt!r} on '{card_title}' carries a price or paid marker."
        qs = parse_qs(urlparse(href).query)
        bf_vals = [v.strip().lower() for v in qs.get("blackfriday", ())]
        if (
            ctrl.name == "a"
            and "free" in bf_vals
            and "claim" in c_txt.lower()
            and not any(k in qs for k in PAID_QUERY_KEYS)
        ):
            free_ctrls.append(ShopFreeControlSpec("blackfriday_anchor", "a", c_txt, href, "", redact_text(href)))
    return free_ctrls, None


def _inspect_black_friday_card(
    soup: BeautifulSoup,
    root: Tag,
    *,
    offers_tab_present: bool,
    offers_active: bool,
) -> ShopFreeOfferInspection:
    matches = [
        c
        for c in root.select(".se-task")
        if isinstance(c, Tag)
        and isinstance((b := c.find("b")), Tag)
        and collapse_ws(tag_text(b)).lower() == "gift for everyone"
    ]
    if len(matches) != 1:
        bf_box = root.select_one(".se-bf")
        end_time = _extract_bf_end_time(soup, bf_box) if isinstance(bf_box, Tag) else ""
        return _build_inspection(
            item="black_friday_gift",
            offers_tab_present=offers_tab_present,
            offers_section_active=offers_active,
            card_present=bool(matches),
            card_title="Gift for everyone",
            end_time=end_time,
            claimed_hint=(_has_claimed_hint(collapse_ws(tag_text(root))) if not matches else False),
            blocked_reason=(
                f"Ambiguous offers DOM: {len(matches)} cards matched 'Gift for everyone'."
                if matches
                else "Card 'Gift for everyone' was not found on internalShop Offers."
            ),
            blocked_code="shop_free_ambiguous_card" if matches else "shop_free_card_not_found",
        )
    card = matches[0]
    b_node = card.find("b")
    card_title = collapse_ws(tag_text(b_node)) if isinstance(b_node, Tag) else "Gift for everyone"
    end_time = _extract_bf_end_time(soup, card)
    contents = _extract_bf_contents(card)
    foot = card.select_one(".se-task-foot")
    foot_text = collapse_ws(tag_text(foot)) if isinstance(foot, Tag) else ""
    claimed_hint = _has_claimed_hint(foot_text) or _has_claimed_hint(collapse_ws(tag_text(card)))
    all_ctrls = [
        c for c in card.select("a, button, input, [onclick]") if isinstance(c, Tag) and not _is_hidden(c, stop_at=card)
    ]

    price_err = _card_cost_error(
        soup, card, card_title=card_title, text=f"{card_title} {' '.join(contents)} {foot_text}"
    )
    free_ctrls: list[ShopFreeControlSpec] = []
    if price_err is None:
        collected, ctrl_err = _collect_bf_controls(all_ctrls, card_title=card_title)
        price_err = ctrl_err
        free_ctrls = collected or []
    return _build_inspection(
        item="black_friday_gift",
        offers_tab_present=offers_tab_present,
        offers_section_active=offers_active,
        card_present=True,
        card_title=card_title,
        contents=contents,
        end_time=end_time,
        claimed_hint=claimed_hint,
        control_count=len(all_ctrls),
        free_ctrls=tuple(free_ctrls),
        blocked_reason=price_err,
        blocked_code="shop_free_price_detected" if price_err is not None else None,
    )


def _extract_exp_end_time(soup: BeautifulSoup, card: Tag) -> str:
    expshop = card.find_parent(id="expshop") or soup.select_one("#expshop")
    cnt = expshop.select_one(".expshop__count") if isinstance(expshop, Tag) else None
    return collapse_ws(tag_text(cnt)) if isinstance(cnt, Tag) else ""


def _parse_expshop_buy_call(onclick: str) -> tuple[int, int, str] | None:
    m = _EXP_SHOP_BUY_RE.search(onclick or "")
    if not m:
        return None
    pack_id = parse_game_int(m.group("id"))
    raw_price = m.group("price").strip()
    return pack_id, (int(raw_price) if raw_price.isdigit() else -1), m.group("currency").strip()


def _is_free_exp_tuple(parsed: tuple[int, int, str]) -> bool:
    pack_id, price_val, cur_str = parsed
    return pack_id == 1 and price_val == 0 and (not cur_str or cur_str.lower() == "free")


def is_free_exp_shop_buy_onclick(onclick: str) -> bool:
    """Return True iff `onclick` passes `id=1`, `price=0`, `'free'` currency, and safe preview/URL."""
    parsed = _parse_expshop_buy_call(onclick)
    return parsed is not None and _is_free_exp_tuple(parsed) and (exp_call_extra_unsafe(onclick) is None)


def _collect_exp_free_controls(
    card: Tag,
    *,
    card_title: str,
    contents: tuple[str, ...],
    end_time: str,
    claimed_hint: bool,
    foot_text: str,
    offers_tab_present: bool,
    offers_active: bool,
) -> tuple[list[ShopFreeControlSpec] | None, ShopFreeOfferInspection | None, int]:
    onclick_nodes: list[Tag] = ([card] if attr_str(card, "onclick") else []) + [
        c for c in card.select("a, button, [onclick]") if isinstance(c, Tag) and not _is_hidden(c, stop_at=card)
    ]
    visible_btns = [
        b for b in card.select(".exp-btn, button, a") if isinstance(b, Tag) and not _is_hidden(b, stop_at=card)
    ]
    free_badge = card.select_one(".expz__free")
    ctrl_total = max(len(onclick_nodes), len(visible_btns))
    free_ctrls: list[ShopFreeControlSpec] = []
    for node in onclick_nodes:
        oc = attr_str(node, "onclick")
        parsed_call = _parse_expshop_buy_call(oc)
        if parsed_call is None:
            continue
        pack_id, price_val, cur_str = parsed_call
        extra_err = exp_call_extra_unsafe(oc)
        if not _is_free_exp_tuple(parsed_call) or extra_err is not None:
            return (
                None,
                _build_inspection(
                    item="expansion_tier_1",
                    offers_tab_present=offers_tab_present,
                    offers_section_active=offers_active,
                    card_present=True,
                    card_title=card_title,
                    contents=contents,
                    end_time=end_time,
                    claimed_hint=claimed_hint,
                    control_count=len(onclick_nodes),
                    blocked_reason=extra_err
                    or f"Refused: expShopBuy({pack_id}, {price_val}, {cur_str!r}) is not free/price=0.",
                    blocked_code="shop_free_price_detected",
                ),
                ctrl_total,
            )
        btn_txt = collapse_ws(tag_text(visible_btns[0])) if visible_btns else collapse_ws(tag_text(node))
        if (
            "claim" in (foot_text or btn_txt).lower()
            and not _has_price_or_currency_markers(node, text=foot_text or btn_txt)
            and (isinstance(free_badge, Tag) or _has_free_word(card_title))
        ):
            free_ctrls.append(
                ShopFreeControlSpec(
                    "exp_card_click",
                    node.name or "div",
                    foot_text or "Claim",
                    "",
                    oc,
                    redact_text(f"expShopBuy({pack_id},0,{cur_str!r})"),
                )
            )
    return free_ctrls, None, ctrl_total


def _inspect_expansion_tier1_card(
    soup: BeautifulSoup,
    root: Tag,
    *,
    offers_tab_present: bool,
    offers_active: bool,
) -> ShopFreeOfferInspection:
    matches = [
        c
        for c in root.select(".expz")
        if isinstance(c, Tag)
        and isinstance((tn := c.select_one(".expz__tier")), Tag)
        and collapse_ws(tag_text(tn)).lower() == "expansion tier i"
    ]
    if len(matches) != 1:
        return _build_inspection(
            item="expansion_tier_1",
            offers_tab_present=offers_tab_present,
            offers_section_active=offers_active,
            card_present=bool(matches),
            card_title="Expansion Tier I",
            blocked_reason=(
                f"Ambiguous offers DOM: {len(matches)} cards matched 'Expansion Tier I'."
                if matches
                else "Card 'Expansion Tier I' was not found on internalShop Offers."
            ),
            blocked_code="shop_free_ambiguous_card" if matches else "shop_free_card_not_found",
        )
    card = matches[0]
    name_el = card.select_one(".expz__name")
    sub_name = collapse_ws(tag_text(name_el)) if isinstance(name_el, Tag) else ""
    card_title = "Expansion Tier I" if not sub_name else f"Expansion Tier I — {sub_name}"
    contents = tuple(t for el in card.select(".expz__items .entry") if (t := collapse_ws(tag_text(el))))
    end_time = _extract_exp_end_time(soup, card)
    foot = card.select_one(".expz__foot")
    foot_text = collapse_ws(tag_text(foot)) if isinstance(foot, Tag) else ""
    claimed_hint = _has_claimed_hint(foot_text) or "expz--owned" in (card.get("class") or [])

    if price_err := _card_cost_error(
        soup, card, card_title=card_title, text=f"{card_title} {' '.join(contents)} {foot_text}"
    ):
        return _build_inspection(
            item="expansion_tier_1",
            offers_tab_present=offers_tab_present,
            offers_section_active=offers_active,
            card_present=True,
            card_title=card_title,
            contents=contents,
            end_time=end_time,
            claimed_hint=claimed_hint,
            blocked_reason=price_err,
            blocked_code="shop_free_price_detected",
        )

    free_ctrls, err_insp, ctrl_total = _collect_exp_free_controls(
        card,
        card_title=card_title,
        contents=contents,
        end_time=end_time,
        claimed_hint=claimed_hint,
        foot_text=foot_text,
        offers_tab_present=offers_tab_present,
        offers_active=offers_active,
    )
    if err_insp is not None:
        return err_insp
    return _build_inspection(
        item="expansion_tier_1",
        offers_tab_present=offers_tab_present,
        offers_section_active=offers_active,
        card_present=True,
        card_title=card_title,
        contents=contents,
        end_time=end_time,
        claimed_hint=claimed_hint,
        control_count=ctrl_total,
        free_ctrls=tuple(free_ctrls or ()),
    )


def inspect_shop_free_offer(html: str, item: str) -> ShopFreeOfferInspection:
    """Locate and verify one strictly free item (`black_friday_gift` or `expansion_tier_1`) on `internalShop`."""
    if item not in SUPPORTED_FREE_SHOP_ITEMS:
        return _build_inspection(
            item=item,
            offers_tab_present=False,
            offers_section_active=False,
            card_present=False,
            card_title="",
            blocked_reason=f"Unsupported item {item!r}; allowed: {', '.join(SUPPORTED_FREE_SHOP_ITEMS)}.",
            blocked_code="unsupported_shop_free_item",
        )
    soup = BeautifulSoup(html or "", "html.parser")
    offers_tab_present, offers_active, root = _offers_root(soup)
    if item == "black_friday_gift":
        return _inspect_black_friday_card(
            soup, root, offers_tab_present=offers_tab_present, offers_active=offers_active
        )
    return _inspect_expansion_tier1_card(soup, root, offers_tab_present=offers_tab_present, offers_active=offers_active)


__all__ = [
    "SUPPORTED_FREE_SHOP_ITEMS",
    "ShopBalanceSnapshot",
    "ShopClaimConfirmCheck",
    "ShopClaimReceivedInfo",
    "ShopFreeControlSpec",
    "ShopFreeOfferInspection",
    "balances_changed",
    "inspect_shop_free_offer",
    "is_free_exp_shop_buy_onclick",
    "parse_shop_claim_received",
    "parse_shop_claim_received_info",
    "read_shop_balances",
    "verify_shop_free_confirm_dialog",
]
