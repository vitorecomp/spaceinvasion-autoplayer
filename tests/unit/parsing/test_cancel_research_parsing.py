"""Unit tests for parsing the running research row on `internalResearch`."""

from __future__ import annotations

from backend.parsing import ABORT_HREF_PREFIX, RunningResearchRow, parse_running_research_row


def test_parse_running_research_row_with_cancel_anchor_redacts_sid() -> None:
    html = """
    <html><body>
      <table class="ecoshadow">
        <tr>
          <td class="rahmen">
            <a href="indexInternal.es?action=internalDetail&amp;type=research&amp;id=1&amp;sid=tok_secret_123">
              <img src="img.gif"/>
            </a>
          </td>
          <td class="rahmen">
            Mining technology (Level 14) on #PP Planet
            [<a href="?action=internalResearch&amp;newPlanet=12476&amp;sid=tok_secret_123" class="bau">02:380:12</a>]
          </td>
          <td class="rahmen">
            <div id="counter1">
              <table>
                <tr>
                  <td><span id="sicntbar-1-1">18:01:22:29</span></td>
                  <td rowspan="2"><span id="sicntbar-1-2">9%</span></td>
                </tr>
                <tr>
                  <td>
                    <a href='javascript:handleAbortRequest("research", "indexInternal.es?action=internalBuildItem&amp;researchListID=998877&amp;sid=tok_secret_123");' class="bau">Cancel</a>
                  </td>
                </tr>
              </table>
            </div>
          </td>
        </tr>
      </table>
    </body></html>
    """
    row = parse_running_research_row(html)
    assert isinstance(row, RunningResearchRow)
    assert row.name == "Mining technology"
    assert row.level == 14
    assert row.research_id == 1
    assert row.planet_id == 12476
    assert row.planet_coords == "02:380:12"
    assert row.remaining_text == "18:01:22:29"
    assert row.progress_text == "9%"
    assert row.has_cancel_anchor is True
    assert row.cancel_text == "Cancel"
    assert row.cancel_href is not None
    assert row.cancel_href.startswith(ABORT_HREF_PREFIX)
    assert "sid=REDACTED" in row.cancel_href
    assert "tok_secret_123" not in row.cancel_href
    assert "researchListID=998877" in row.cancel_href
    assert "Mining technology (Level 14)" in row.row_text
    assert len(row.other_anchor_hrefs) == 2
    assert all("tok_secret_123" not in href for href in row.other_anchor_hrefs)
    assert any("action=internalDetail&type=research&id=1&sid=REDACTED" in h for h in row.other_anchor_hrefs)
    assert any("newPlanet=12476&sid=REDACTED" in h for h in row.other_anchor_hrefs)


def test_parse_running_research_row_without_cancel_anchor_from_other_planet() -> None:
    html = """
    <html><body>
      <table class="ecoshadow">
        <tr>
          <td class="rahmen">
            <a href="indexInternal.es?action=internalDetail&amp;type=research&amp;id=1&amp;sid=secret_xyz"><img src="x.gif"/></a>
          </td>
          <td class="rahmen">
            Mining technology (Level 14) on #PP Planet
            [<a href="?action=internalResearch&amp;newPlanet=12476&amp;sid=secret_xyz&amp;sid=secret_xyz" class="bau">02:380:12</a>]
          </td>
          <td class="rahmen">
            <div id="counter1">
              <table>
                <tr>
                  <td><span id="sicntbar-1-1">18:01:22:29</span></td>
                  <td rowspan="2"><span id="sicntbar-1-2">9%</span></td>
                </tr>
                <tr><td></td></tr>
              </table>
            </div>
          </td>
        </tr>
      </table>
    </body></html>
    """
    row = parse_running_research_row(html)
    assert row is not None
    assert row.name == "Mining technology"
    assert row.level == 14
    assert row.research_id == 1
    assert row.planet_id == 12476
    assert row.planet_coords == "02:380:12"
    assert row.has_cancel_anchor is False
    assert row.cancel_text is None
    assert row.cancel_href is None
    assert len(row.other_anchor_hrefs) == 2
    assert all("secret_xyz" not in href for href in row.other_anchor_hrefs)


def test_parse_running_research_row_same_planet_without_newplanet_link() -> None:
    html = """
    <html><body>
      <table>
        <tr>
          <td class="rahmen">Energy technology (Level 9)</td>
          <td class="rahmen">
            <div id="counter1">
              <span id="sicntbar-1-1">01:12:00</span>
              <span id="sicntbar-1-2">45%</span>
              <a href='javascript:handleAbortRequest("research", "indexInternal.es?action=internalBuildItem&amp;researchListID=42&amp;sid=abc");'>Abort</a>
            </div>
          </td>
        </tr>
      </table>
    </body></html>
    """
    row = parse_running_research_row(html)
    assert row is not None
    assert row.name == "Energy technology"
    assert row.level == 9
    assert row.research_id is None
    assert row.planet_id is None
    assert row.planet_coords == ""
    assert row.has_cancel_anchor is True
    assert row.cancel_text == "Abort"
    assert row.cancel_href is not None
    assert "sid=REDACTED" in row.cancel_href
    assert "sid=abc" not in row.cancel_href


def test_parse_running_research_row_returns_none_when_idle() -> None:
    idle_html = """
    <html><body>
      <table>
        <tr>
          <td>
            <a href="indexInternal.es?action=internalDetail&amp;type=research&amp;id=1&amp;sid=abc">Mining technology</a>
            Required: 500 Pig iron
            <a class="bau" href="indexInternal.es?action=internalBuildItem&amp;researchID=1&amp;sid=abc">Research level 2</a>
          </td>
        </tr>
      </table>
    </body></html>
    """
    assert parse_running_research_row(idle_html) is None
    assert parse_running_research_row("") is None
    assert parse_running_research_row("<html><body><div>Idle</div></body></html>") is None
