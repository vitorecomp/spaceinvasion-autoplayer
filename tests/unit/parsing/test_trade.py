"""Unit tests for the pure Merchant page parser (`backend.parsing.trade`)."""

from __future__ import annotations

from backend.parsing.trade import (
    DEFAULT_TRADE_RATES,
    decode_merchant_target_id,
    encode_merchant_target_id,
    expected_trade_receive,
    parse_trade_page,
    parse_trade_resource_id,
    trade_page_to_dict,
)


def _sample_trade_html(
    *,
    submit_text: str = " trade ",
    extra_form_html: str = "",
    outer_banner_html: str = "",
    key_value: str = "abc123token",
    include_ress_js: bool = True,
    planet_id_mode: str = "active_var",
    mode_checked: int = 1,
) -> str:
    js_header = ""
    if include_ress_js:
        js_header = (
            "var ress=[9001487,86268,507054,956366],"
            "max=[112640000,51200000,102400000,25600000],"
            "production=[37.286444,40.879333,35.670833,9.1875];"
        )
    if planet_id_mode == "active_var":
        js_header += "_myActivePlanet=12476;"
    elif planet_id_mode == "header_load":
        js_header += "headerLoad.planetID = 12477;"

    sel_html = (
        '<form name="fselect"><select name="planet">'
        '<option value="indexInternal.es?action=internalTrade&amp;newPlanet=12478" selected="selected">Colony</option>'
        "</select></form>"
    )
    m1_chk = ' checked="checked"' if mode_checked == 1 else ""
    m2_chk = ' checked="checked"' if mode_checked == 2 else ""
    key_inp = f'<input type="hidden" name="key" value="{key_value}">' if key_value is not None else ""
    return (
        "<html><body>"
        f"{outer_banner_html}"
        f"<script>{js_header}</script>"
        f"{sel_html}"
        "<script>"
        "window.SI_TPL = window.SI_TPL || {};"
        "SI_TPL.trade={m1:6,m2:2.5,m3:3,m4:1,n1:'Pig iron',n2:'Metal',n3:'Kryptonite',n4:'Spice'};"
        "</script>"
        '<form id="tradeForm" method="post" action="indexInternal.es?action=internalTrade">'
        f"{key_inp}"
        '<input type="hidden" id="ttype" name="ttype" value="1">'
        '<input type="hidden" id="fromRes" name="from" value="">'
        '<input type="hidden" id="toRes" name="to" value="">'
        '<input type="hidden" id="amountInputHidden" name="amount" value="">'
        f'<input type="radio" name="mode" value="1"{m1_chk}>'
        f'<input type="radio" name="mode" value="2"{m2_chk}>'
        '<div id="step1Tiles">'
        '<label class="res-tile" data-res="1"><div id="step1Amt-1">9,001,487</div></label>'
        '<label class="res-tile" data-res="2"><div id="step1Amt-2">86,268</div></label>'
        '<label class="res-tile" data-res="3"><div id="step1Amt-3">507,054</div></label>'
        '<label class="res-tile" data-res="4"><div id="step1Amt-4">956,366</div></label>'
        "</div>"
        '<div id="step2Tiles">'
        '<label class="res-tile to" data-res="1"></label>'
        '<label class="res-tile to" data-res="2"></label>'
        '<label class="res-tile to" data-res="3"></label>'
        '<label class="res-tile to" data-res="4"></label>'
        "</div>"
        '<input id="amountInput" type="number" value="0">'
        f"{extra_form_html}"
        f'<button type="submit" id="tradeSubmit" disabled="">{submit_text}</button>'
        "</form>"
        '<form id="tradeAllForm"><button type="submit" id="tradeAllSubmit">Trade All</button></form>'
        "</body></html>"
    )


def test_parse_trade_page_extracts_rates_stocks_key_and_planet_id() -> None:
    parsed = parse_trade_page(_sample_trade_html())
    assert parsed is not None
    assert parsed.planet_id == 12476
    # JS float 2.5 must NEVER have its decimal point stripped!
    assert parsed.rates == {"pig_iron": 6.0, "metal": 2.5, "kryptonite": 3.0, "spice": 1.0}
    assert parsed.stocks == {
        "pig_iron": 9_001_487,
        "metal": 86_268,
        "kryptonite": 507_054,
        "spice": 956_366,
    }
    assert parsed.storage_max == {
        "pig_iron": 112_640_000,
        "metal": 51_200_000,
        "kryptonite": 102_400_000,
        "spice": 25_600_000,
    }
    assert abs(parsed.production_per_sec["pig_iron"] - 37.286444) < 1e-6
    assert parsed.key_present is True
    assert parsed.fee_detected is False
    assert parsed.submit_text == "trade"
    assert parsed.mode == 1

    as_dict = trade_page_to_dict(parsed)
    assert as_dict["planet_id"] == 12476
    assert as_dict["fee_detected"] is False
    assert as_dict["key_present"] is True


def test_parse_trade_page_planet_id_and_stock_fallbacks() -> None:
    p_hdr = parse_trade_page(_sample_trade_html(planet_id_mode="header_load"))
    assert p_hdr is not None and p_hdr.planet_id == 12477

    p_sel = parse_trade_page(_sample_trade_html(planet_id_mode="select_only", include_ress_js=False))
    assert p_sel is not None
    assert p_sel.planet_id == 12478
    assert p_sel.stocks == {
        "pig_iron": 9_001_487,
        "metal": 86_268,
        "kryptonite": 507_054,
        "spice": 956_366,
    }


def test_parse_trade_page_fee_guard_flags_submit_text_and_urplasma() -> None:
    # Non-"trade" submit text
    p_fee_btn = parse_trade_page(_sample_trade_html(submit_text="trade 5"))
    assert p_fee_btn is not None
    assert p_fee_btn.fee_detected is True
    assert p_fee_btn.submit_text == "trade 5"

    # Case-insensitive clean "TRADE" is accepted
    p_upper = parse_trade_page(_sample_trade_html(submit_text="  TRADE  "))
    assert p_upper is not None
    assert p_upper.fee_detected is False

    # Element with urplasma class inside #tradeForm
    p_cls = parse_trade_page(_sample_trade_html(extra_form_html='<span class="icon-urplasma">5</span>'))
    assert p_cls is not None
    assert p_cls.fee_detected is True

    # Plain word "urplasma" inside #tradeForm
    p_word = parse_trade_page(_sample_trade_html(extra_form_html="<div>Cost: 5 Urplasma</div>"))
    assert p_word is not None
    assert p_word.fee_detected is True

    # Urplasma mention outside #tradeForm (e.g., top nav balance) must NOT trip fee_detected
    p_outer = parse_trade_page(
        _sample_trade_html(outer_banner_html='<div class="urplasma-balance">Urplasma: 250</div>')
    )
    assert p_outer is not None
    assert p_outer.fee_detected is False

    # Empty key -> key_present is False
    p_nokey = parse_trade_page(_sample_trade_html(key_value=""))
    assert p_nokey is not None
    assert p_nokey.key_present is False


def test_parse_trade_page_missing_or_malformed_returns_none() -> None:
    assert parse_trade_page("") is None
    assert parse_trade_page("<html><body><div>Command central</div></body></html>") is None
    assert parse_trade_page("<<<not valid html>>>") is None


def test_trade_resource_helpers_and_expected_receive() -> None:
    assert parse_trade_resource_id(1) == 1
    assert parse_trade_resource_id("pig_iron") == 1
    assert parse_trade_resource_id("Pig Iron") == 1
    assert parse_trade_resource_id("metal") == 2
    assert parse_trade_resource_id("Kryptonite") == 3
    assert parse_trade_resource_id("4") == 4
    assert parse_trade_resource_id(True) is None
    assert parse_trade_resource_id(5) is None
    assert parse_trade_resource_id("urplasma") is None

    tid = encode_merchant_target_id(1, 2)
    assert tid == 12
    assert decode_merchant_target_id(tid) == (1, 2)
    assert decode_merchant_target_id(11) is None
    assert decode_merchant_target_id(None) is None

    assert expected_trade_receive(3_600_000, 1, 2, DEFAULT_TRADE_RATES) == 1_500_000
    assert expected_trade_receive(12, "pig_iron", "metal", DEFAULT_TRADE_RATES) == 5
    assert expected_trade_receive(6, 1, 2, DEFAULT_TRADE_RATES) == 2
    assert expected_trade_receive(1_000_000, 1, 3, DEFAULT_TRADE_RATES) == 500_000
    assert expected_trade_receive(600, 1, 4, DEFAULT_TRADE_RATES) == 100
    assert expected_trade_receive(100, 1, 1, DEFAULT_TRADE_RATES) == 0
    assert expected_trade_receive(0, 1, 2, DEFAULT_TRADE_RATES) == 0
