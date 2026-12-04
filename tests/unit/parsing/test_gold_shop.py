"""Hermetic unit tests for read-only `#pump` Gold header and Gold Shop HTML parsers."""

from __future__ import annotations

from backend.parsing.gold_shop import (
    GoldShopOffer,
    GoldShopStatus,
    parse_gold_event_shop,
    parse_header_gold_balance,
)


def _header_html(pump_value: str, *, include_christmas: bool = True) -> str:
    xmas = (
        "<div onclick=\"location.href='indexInternal.es?action=internalEventShop&amp;sid=SECRET_SID_123';\">"
        "Gift-O-Mat</div>"
        if include_christmas
        else ""
    )
    return (
        '<div class="header-wrapper">'
        '<table><tr><td><a href="indexInternal.es?action=internalEventShop&amp;autoevent=1&amp;sid=SECRET_SID_123" '
        'style="border: 0px;" title="To the event"><img src="img/events/gold/gold_new.png"></a></td>'
        '<td><a href="indexInternal.es?action=internalEventShop&amp;autoevent=1&amp;sid=SECRET_SID_123"> Gold </a>'
        f'<div id="pump"><a href="indexInternal.es?action=internalEventShop&amp;autoevent=1&amp;sid=SECRET_SID_123">'
        f"<b>{pump_value}</b></a></div></td></tr></table>"
        f"{xmas}"
        "</div>"
    )


def test_parse_header_gold_balance_live_markup_and_locale_numbers() -> None:
    """Parse exact `#pump` integer including `0`, formatted numbers, and missing/portal pages."""
    html_zero = f"<html><body>{_header_html('0')}</body></html>"
    assert parse_header_gold_balance(html_zero) == 0

    html_formatted = f"<html><body>{_header_html('1.250')}</body></html>"
    assert parse_header_gold_balance(html_formatted) == 1250

    html_comma = f"<html><body>{_header_html('42,500')}</body></html>"
    assert parse_header_gold_balance(html_comma) == 42500

    assert parse_header_gold_balance("") is None
    assert parse_header_gold_balance("<html><body><div>No event header</div></body></html>") is None
    assert (
        parse_header_gold_balance(
            '<html><body><div class="bitmeup-login"><div id="pump"><b>99</b></div></div></body></html>'
        )
        is None
    )
    assert (
        parse_header_gold_balance(
            '<html><body><div class="sip-tab-universe"><div id="pump"><b>99</b></div></div></body></html>'
        )
        is None
    )


def test_parse_gold_event_shop_ignores_normal_home_page_header_noise() -> None:
    """Normal `internalHome` with header Gold link must not falsely set `page_present=True`."""
    home_html = (
        "<html><body>"
        f"{_header_html('320')}"
        '<div class="page-content">'
        '<div id="bnews-body">Gold Shop news teaser with autoevent=1</div>'
        '<div id="acc-overview">Gold summary</div>'
        "<div>Overview of Fleet and Mines</div>"
        "</div></body></html>"
    )
    st = parse_gold_event_shop(home_html)
    assert isinstance(st, GoldShopStatus)
    assert st.page_present is False
    assert st.gold_balance == 320
    assert st.offers == ()
    assert st.text_excerpt == ""


def test_parse_gold_event_shop_offers_treasure_hunt_forbidden_and_redaction() -> None:
    """Parse read-only Gold Shop `buy_pack` + card offers, Urplasma/real-money flags, and redacted excerpt."""
    long_filler = "X" * 1700
    shop_html = (
        "<html><body>"
        f"{_header_html('2.500')}"
        '<div class="page-content">'
        '<div class="nachricht ecoshadow">'
        "<h2>Gold Event Shop</h2>"
        '<img src="img/events/gold/gold_new.png" />'
        "<div>Treasure hunt: 150 / 1.400</div>"
        "<button onclick=\"buy_pack(1, 'Pig Iron Pack?sid=MYSECRET999', 250, 3, 'gp_3')\">"
        "Buy 250 Gold</button>"
        "<button onclick=\"buy_pack(2, 'Urplasma Mega Pack', 500, 4, 'up_4')\">"
        "500 Urplasma</button>"
        '<div class="shop-item" data-idx="9">'
        '<h3 class="title">Spice Supply Bundle</h3>'
        "<span>750 Gold</span>"
        '<input type="number" id="qty_spice_9" value="1" />'
        '<button type="button" onclick="selectOffer(9)">Inspect</button>'
        "</div>"
        '<div class="offer" data-offer-id="10">'
        '<strong class="name">Starter Pack EUR</strong>'
        "<span>4.99 EUR</span>"
        '<a href="gotoShop?sid=LEAKEDTOKEN777">Order €</a>'
        "</div>"
        f"<p>sid=SHOULD_REDACT_99 {long_filler}</p>"
        "</div></div></body></html>"
    )
    st = parse_gold_event_shop(shop_html)
    assert st.page_present is True
    assert st.gold_balance == 2500
    assert st.treasure_hunt_count == 150
    assert st.treasure_hunt_max == 1400
    assert len(st.offers) == 4

    assert st.offers[0] == GoldShopOffer(
        name="Pig Iron Pack?sid=REDACTED",
        cost=250,
        idx=3,
        input_id="gp_3",
        tier=1,
        forbidden=False,
    )
    assert st.offers[1].name == "Urplasma Mega Pack"
    assert st.offers[1].cost == 500
    assert st.offers[1].tier == 2
    assert st.offers[1].forbidden is True

    assert st.offers[2] == GoldShopOffer(
        name="Spice Supply Bundle",
        cost=750,
        idx=9,
        input_id="qty_spice_9",
        tier=0,
        forbidden=False,
    )
    assert st.offers[3].name == "Starter Pack EUR"
    assert st.offers[3].idx == 10
    assert st.offers[3].forbidden is True

    assert len(st.text_excerpt) <= 1500
    assert "SHOULD_REDACT_99" not in st.text_excerpt
    assert "MYSECRET999" not in st.text_excerpt


def test_parse_gold_shop_live_u31_chests_and_four_arg_buy_pack_without_amount_dupes() -> None:
    """Parse live U31 chest widget (`x40`, `1/5/10`), `hunted this week`, 4-arg `buy_pack`, and no Amount dupes."""
    live_html = (
        "<html><body>"
        f"{_header_html('35')}"
        '<div class="page-content">'
        '<div class="nachricht ecoshadow">'
        '<img src="/img/events/gold/chest.jpeg" /> <span>x40</span>'
        '<input type="button" value="1x loot" onclick="location.href=\'indexInternal.es?action=internalEventShop&amp;sid=S1&amp;autoevent=1&amp;chest=1\';" />'
        '<input type="button" value="5x loot" onclick="location.href=\'indexInternal.es?action=internalEventShop&amp;sid=S1&amp;autoevent=1&amp;chest=5\';" />'
        '<input type="button" value="10x loot" onclick="location.href=\'indexInternal.es?action=internalEventShop&amp;sid=S1&amp;autoevent=1&amp;chest=10\';" />'
        "</div>"
        '<div class="nachricht ecoshadow"><div>hunted this week: 40 / 700</div></div>'
        '<div class="nachricht ecoshadow">'
        "<h3>4 hours reseach time reduction</h3>"
        '<b>5</b><img src="/img/events/gold/gold_new.png" />'
        '<div id="gold-amount-2" style="display:none;">'
        '<table><tr><td>Amount</td><td><input id="gold-amount-2-input" value="1" /></td></tr></table>'
        '<input type="button" value="continue" onclick="buy_pack(\'4 hours reseach time reduction\',5, 2, \'gold-amount-2-input\');" />'
        "</div></div>"
        '<div class="nachricht ecoshadow">'
        "<h3>Int. Transmitter Free Game</h3>"
        '<b>5</b><img src="/img/events/gold/gold_new.png" />'
        '<div id="gold-amount-3" style="display:none;">'
        '<span>Amount</span><input id="gold-amount-3-input" value="1" />'
        '<input type="button" value="continue" onclick="buy_pack(\'Int. Transmitter Free Game\',5, 3, \'gold-amount-3-input\');" />'
        "</div></div>"
        '<div class="nachricht ecoshadow">'
        "<h3>2x produktion</h3>"
        '<b>10</b><img src="/img/events/gold/gold_new.png" />'
        '<div id="gold-amount-4" style="display:none;">'
        '<input id="gold-amount-4-input" value="1" />'
        '<input type="button" value="continue" onclick="buy_pack(\'2x produktion\',10, 4, \'gold-amount-4-input\');" />'
        "</div></div>"
        '<div class="nachricht ecoshadow">'
        "<h3>Planet move</h3>"
        '<b>100</b><img src="/img/events/gold/gold_new.png" />'
        '<div id="gold-amount-5" style="display:none;">'
        '<input id="gold-amount-5-input" value="1" />'
        '<input type="button" value="continue" onclick="buy_pack(\'Planet move\',100, 5, \'gold-amount-5-input\');" />'
        "</div></div>"
        '<div id="gs-overlay" style="display:none;">'
        '<div id="gs-ov-item"></div><div id="gs-ov-price"></div>'
        '<button type="button" class="gsov__go" onclick="gsConfirmGo();">Exchange</button>'
        '<button type="button" class="gsov__cancel" onclick="gsCloseConfirm();">Cancel</button>'
        "</div>"
        "</div></body></html>"
    )
    st = parse_gold_event_shop(live_html)
    assert st.page_present is True
    assert st.gold_balance == 35
    assert st.unopened_chests == 40
    assert st.loot_batches == (1, 5, 10)
    assert st.treasure_hunt_count == 40
    assert st.treasure_hunt_max == 700
    assert len(st.offers) == 4
    assert all(o.cost > 0 and o.name.lower() != "amount" for o in st.offers)
    assert st.offers[0] == GoldShopOffer(
        name="4 hours reseach time reduction",
        cost=5,
        idx=2,
        input_id="gold-amount-2-input",
        tier=0,
        forbidden=False,
    )
    assert st.offers[1].name == "Int. Transmitter Free Game" and st.offers[1].idx == 3 and not st.offers[1].forbidden
    assert st.offers[2].name == "2x produktion" and st.offers[2].cost == 10 and not st.offers[2].forbidden
    assert st.offers[3].name == "Planet move" and st.offers[3].forbidden is True
