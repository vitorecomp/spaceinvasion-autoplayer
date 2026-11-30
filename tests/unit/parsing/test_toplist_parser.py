"""Tests for ``backend.parsing.toplist`` against live fixture ``tests/fixtures/toplist_29nov.html``."""

from __future__ import annotations

from pathlib import Path

from backend.parsing.toplist import (
    ToplistEntry,
    build_toplist_page_query,
    parse_toplist_html,
    resolve_toplist_place_for_rank,
)

_FIXTURE_PATH: Path = Path(__file__).resolve().parents[2] / "fixtures" / "toplist_29nov.html"


def test_parse_toplist_29nov_fixture_pins_ranks_and_pagination() -> None:
    """Real ``internalToplist`` fixture parses all 100 entries with clean names, alliances, and dot-grouped points."""
    html = _FIXTURE_PATH.read_text(encoding="utf-8")
    page = parse_toplist_html(html)

    assert page.point_type == "1"
    assert page.player_type == "1"
    assert page.place == 0
    assert page.place_options == (0, 100, 200, 300, 400, 500, 600, 700, 800, 900)
    assert len(page.entries) == 100

    by_rank = {entry.rank: entry for entry in page.entries}
    assert by_rank[1] == ToplistEntry(rank=1, name="pitbull", alliance="ES-N", points=14_418_425_543)
    assert by_rank[2] == ToplistEntry(rank=2, name="woody2.0", alliance="Next", points=14_031_686_759)
    assert by_rank[10] == ToplistEntry(rank=10, name="Endgegner Massaker_Horst", alliance="DSI", points=5_997_165_733)
    assert by_rank[50] == ToplistEntry(rank=50, name="Jackie_MuadDib", alliance="Atr", points=2_055_790_916)
    assert by_rank[100] == ToplistEntry(rank=100, name="TEMISTOCLES", alliance="Next", points=723_944_678)

    # Usercell hover action panel text ("Profile / Synth network / send message") must never leak into names.
    assert "Profile" not in by_rank[1].name
    assert "send message" not in by_rank[2].name

    assert resolve_toplist_place_for_rank(None, page.place_options) is None
    assert resolve_toplist_place_for_rank(1, page.place_options) is None
    assert resolve_toplist_place_for_rank(100, page.place_options) is None
    assert resolve_toplist_place_for_rank(101, page.place_options) == 100
    assert resolve_toplist_place_for_rank(255, page.place_options) == 200
    assert build_toplist_page_query(200, base_html=html) == "action=internalToplist&playerType=1&pointType=1&place=200"


def test_parse_toplist_paginated_page_with_empty_alliance_and_no_script() -> None:
    """Paginated snippets tolerate empty alliance cells, missing ``change()``, and AZ separator rows."""
    html = """
    <html><body>
      <select name="pointType"><option value="1" selected>Total</option></select>
      <select name="place">
        <option value="0">1-100</option>
        <option value="100" selected>101-200</option>
      </select>
      <table>
        <tr><th>Avatar</th><th>Rank</th><th>Name</th><th>Alliance</th><th>Points</th></tr>
        <tr><th colspan="5">Attack zone 12</th></tr>
        <tr><td></td><td>101</td><td><div class="usercell"><a class="usercell-link">SoloAce</a></div></td><td>-</td><td>710.000.123</td></tr>
        <tr><th colspan="5"></th></tr>
        <tr><td></td><td>102</td><td><div class="usercell"><a class="usercell-link">AlliedTwo</a></div></td><td><a>ALLY</a></td><td>705.000.000</td></tr>
      </table>
    </body></html>
    """
    page = parse_toplist_html(html)
    assert page.place == 100
    assert page.place_options == (0, 100)
    assert page.entries == (
        ToplistEntry(rank=101, name="SoloAce", alliance="", points=710_000_123),
        ToplistEntry(rank=102, name="AlliedTwo", alliance="ALLY", points=705_000_000),
    )
