"""Unit tests for zero-extra-view passive Uni Urplasma balance extraction."""

from __future__ import annotations

from pathlib import Path

from backend.parsing import parse_header_urplasma_balance, parse_research_page, parse_transmitter_page

_FIXTURE_TRANSMITTER = Path(__file__).resolve().parents[2] / "goldens" / "pages" / "transmitter_free.html"


def test_parse_header_urplasma_from_transmitter_picker_and_preserves_parser_output() -> None:
    html = """
    <html><body>
      <div class="idt-srcpick">
        <a class="idt-srcpick__opt" href="indexInternal.es?action=internalTransmitter&amp;idtSrc=1">Energy 500</a>
        <a class="idt-srcpick__opt" href="indexInternal.es?action=internalTransmitter&amp;idtSrc=3">Urplasma 47</a>
      </div>
      <form id="tradeForm"><button type="submit">Activate 5 Urplasma</button></form>
    </body></html>
    """
    assert parse_header_urplasma_balance(html) == 47

    base_html = _FIXTURE_TRANSMITTER.read_text(encoding="utf-8")
    assert parse_header_urplasma_balance(base_html) == 0
    assert "urplasma_balance" not in parse_transmitter_page(base_html)


def test_parse_header_urplasma_selectors_and_ignores_trade_costs() -> None:
    assert parse_header_urplasma_balance('<div id="urplasma">1,234 UP</div>') == 1234
    assert parse_header_urplasma_balance('<span class="urplasma-balance">88</span>') == 88
    assert parse_header_urplasma_balance('<span data-urplasma="19">ignored</span>') == 19
    assert parse_header_urplasma_balance("<script>var userData = {urplasma: 63};</script>") == 63
    trade_only = '<html><body><form id="tradeForm"><span class="price">5 Urplasma</span></form></body></html>'
    assert parse_header_urplasma_balance(trade_only) is None


def test_parse_research_page_extracts_total_research_time_duration_seconds() -> None:
    html = """
    <html><body>
      <table>
        <tr><td><a href="indexInternal.es?action=internalDetail&type=research&id=1">Mining technology</a> (Level 13)
          Required: 8.192.000 Pig iron 4.096.000 Kryptonite <span>Not enough resources</span></td></tr>
        <tr><td><table><tr><td>Total research time:</td><td>16 D 11:03:42</td></tr></table></td></tr>
      </table>
      <table>
        <tr><td><a href="indexInternal.es?action=internalDetail&type=research&id=2">Energy technology</a> (Level 11)
          Required: 819.200 Metal 1.638.400 Kryptonite 819.200 Spice
          <a class="bau" href="indexInternal.es?action=internalBuildItem&researchID=2">Research level 12</a></td></tr>
        <tr><td><table><tr><td>Total research time:</td><td>04:20:44</td></tr></table></td></tr>
      </table>
    </body></html>
    """
    offers = {o.research_id: o for o in parse_research_page(html, {"r1": 13, "r2": 11})}
    assert offers[1].duration_seconds == 16 * 86400 + 11 * 3600 + 3 * 60 + 42
    assert offers[2].duration_seconds == 4 * 3600 + 20 * 60 + 44
