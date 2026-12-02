"""Unit tests for `SPACEINVASION_SPECIALIZATION` env parsing, deny-list guards, and `internalSpecs` parser."""

from __future__ import annotations

import pytest

from backend.core.specialization import (
    choose_next_specialization_path,
    crossed_specialization_milestones,
    is_denied_specialization_control,
    is_safe_specialization_confirm_text,
    load_specialization_env,
    parse_specialization_env,
)
from backend.parsing import parse_specialization_page

# Compact structural fixture mirroring live internalSpecs.html (Fleeter tier 2, 0 free points, no real SID/PII).
LIVE_SHAPE_INTERNAL_SPECS_HTML = """
<html><body><center>
<table><tbody>
  <tr><td><span class="glyphicons glyphicons-remove-circle"></span></td><td>get 2.000.000 points</td></tr>
  <tr><td><span class="glyphicons glyphicons-remove-circle"></span></td><td>get 10.000.000 points</td></tr>
  <tr><td><span class="glyphicons glyphicons-remove-circle"></span></td><td>get 20.000.000 points</td></tr>
  <tr><td><span class="glyphicons glyphicons-remove-circle"></span></td><td>get 30.000.000 points</td></tr>
  <tr><td><span class="glyphicons glyphicons-remove-circle"></span></td><td>get 50.000.000 points</td></tr>
  <tr><td><span class="glyphicons glyphicons-ok-circle"></span></td><td>complete the tutorial</td></tr>
  <tr><td><span class="glyphicons glyphicons-ok-circle"></span></td><td>be out of vacation mode for <b>30 days</b></td></tr>
</tbody></table>
<div class="ecoshadow chat_background">
  Reest possible in: <br><span id="counter-reset">12:21:33:15</span>
  <a href="indexInternal.es?action=internalSpecs&amp;reset=1&amp;sid=SECRET123">Reset</a>
</div>
<div class="ecoshadow chat_background">
  <div class="chat_background"> the miner </div>
  <table class="noshadow"><tbody><tr>
    <td><div class="enabled-no"><table><tr><td><span> Tier 1 </span></td></tr><tr><td><ul><li>+5% mine</li></ul></td></tr><tr><td align="center"></td></tr></table></div></td>
    <td><div class="enabled-no"><table><tr><td><span> Tier 2 </span></td></tr><tr><td><ul><li>+10% mine</li></ul></td></tr><tr><td align="center"></td></tr></table></div></td>
    <td><div class="enabled-no"><table><tr><td><span> Tier 3 </span></td></tr><tr><td><ul><li>+15% mine</li></ul></td></tr><tr><td align="center"></td></tr></table></div></td>
    <td><div class="enabled-no"><table><tr><td><span> Tier 4 </span></td></tr><tr><td><ul><li>+20% mine</li></ul></td></tr><tr><td align="center"></td></tr></table></div></td>
  </tr></tbody></table>
</div>
<div class="ecoshadow chat_background">
  <div class="chat_background"> the fleeter </div>
  <table class="noshadow"><tbody><tr>
    <td><div class="enabled-yes"><table><tr><td><span> Tier 1 </span></td></tr><tr><td><ul><li>+10% reduced fuel costs</li></ul></td></tr><tr><td align="center"></td></tr></table></div></td>
    <td><div class="enabled-yes"><table><tr><td><span> Tier 2 </span></td></tr><tr><td><ul><li>15% reduced fuel costs</li></ul></td></tr><tr><td align="center"></td></tr></table></div></td>
    <td><div class="enabled-no"><table><tr><td><span> Tier 3 </span></td></tr><tr><td><ul><li>25% reduced fuel costs</li></ul></td></tr><tr><td align="center"></td></tr></table></div></td>
    <td><div class="enabled-no"><table><tr><td><span> Tier 4 </span></td></tr><tr><td><ul><li>50% reduced fuel costs</li></ul></td></tr><tr><td align="center"></td></tr></table></div></td>
  </tr></tbody></table>
</div>
<div class="ecoshadow chat_background">
  <div class="chat_background"> the researcher </div>
  <table class="noshadow"><tbody><tr>
    <td><div class="enabled-no"><table><tr><td><span> Tier 1 </span></td></tr><tr><td align="center"></td></tr></table></div></td>
    <td><div class="enabled-no"><table><tr><td><span> Tier 2 </span></td></tr><tr><td align="center"></td></tr></table></div></td>
    <td><div class="enabled-no"><table><tr><td><span> Tier 3 </span></td></tr><tr><td align="center"></td></tr></table></div></td>
    <td><div class="enabled-no"><table><tr><td><span> Tier 4 </span></td></tr><tr><td align="center"></td></tr></table></div></td>
  </tr></tbody></table>
</div>
<div class="ecoshadow chat_background">
  <div class="chat_background"> Alien Hunter </div>
  <table class="noshadow"><tbody><tr>
    <td><div class="enabled-no"><table><tr><td><span> Tier 1 </span></td></tr><tr><td align="center"></td></tr></table></div></td>
    <td><div class="enabled-no"><table><tr><td><span> Tier 2 </span></td></tr><tr><td align="center"></td></tr></table></div></td>
    <td><div class="enabled-no"><table><tr><td><span> Tier 3 </span></td></tr><tr><td align="center"></td></tr></table></div></td>
    <td><div class="enabled-no"><table><tr><td><span> Tier 4 </span></td></tr><tr><td align="center"></td></tr></table></div></td>
  </tr></tbody></table>
</div>
</center></body></html>
"""


def test_parse_live_shape_fixture_fleeter_tier2_zero_free() -> None:
    parsed = parse_specialization_page(LIVE_SHAPE_INTERNAL_SPECS_HTML)
    assert parsed is not None
    assert parsed.tiers == {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0}
    assert parsed.earned_milestones == 2
    assert parsed.total_milestones == 7
    assert parsed.free_points == 0
    assert parsed.reset_countdown_text == "12:21:33:15"
    for path in ("miner", "fleeter", "researcher", "alien"):
        assert parsed.paths[path].candidates == ()


def test_parse_form_submit_counts_as_one_candidate_and_redacts_sid() -> None:
    html = """
    <html><body>
      <div>Free specialization points: 1</div>
      <div class="ecoshadow chat_background">
        <div class="chat_background"> the fleeter </div>
        <table><tr>
          <td><div class="enabled-yes"><span>Tier 1</span></div></td>
          <td><div class="enabled-yes"><span>Tier 2</span></div></td>
          <td><div class="enabled-no"><table>
            <tr><td><span>Tier 3</span></td></tr>
            <tr><td><ul><li>25% reduced fuel costs</li></ul></td></tr>
            <tr><td align="center">
              <form action="indexInternal.es?action=internalSpecs&amp;sid=LEAK999" method="post">
                <input type="hidden" name="spec" value="fleeter" />
                <input type="submit" value="Unlock Tier 3" />
              </form>
            </td></tr>
          </table></div></td>
        </tr></table>
      </div>
    </body></html>
    """
    parsed = parse_specialization_page(html)
    assert parsed is not None
    assert parsed.free_points == 1
    assert parsed.tiers["fleeter"] == 2
    cands = parsed.paths["fleeter"].candidates
    assert len(cands) == 1
    assert cands[0].tag == "input"
    assert cands[0].text == "Unlock Tier 3"
    assert cands[0].tier_hint == 3
    assert cands[0].form_action is not None
    assert "LEAK999" not in cands[0].form_action
    assert "sid=REDACTED" in cands[0].form_action


def test_parse_denies_shop_urplasma_premium_buy_booster_reset_and_prices() -> None:
    html = """
    <html><body>
      <table><tr><td><span class="glyphicons glyphicons-ok-circle"></span></td></tr></table>
      <div class="ecoshadow chat_background">
        <div class="chat_background"> the miner </div>
        <table><tr>
          <td><div class="enabled-no"><table>
            <tr><td><span>Tier 1</span></td></tr>
            <tr><td align="center">
              <a href="indexInternal.es?action=internalShop">Open Shop</a>
              <a href="indexInternal.es?action=internalSpecs&amp;urplasma=50">50 Urplasma</a>
              <button onclick="openPremium()">Premium</button>
              <button>Buy instant unlock</button>
              <a href="indexInternal.es?booster=1">Activate Booster</a>
              <a href="indexInternal.es?reset=1">Reset Specialization</a>
              <a href="indexInternal.es?reest=1">Reest now</a>
              <button>Unlock €4.99</button>
              <button>Unlock $9.99</button>
              <a href="indexInternal.es?action=internalSpecs&amp;spend=miner&amp;sid=TOPSECRET">Activate Tier 1</a>
            </td></tr>
          </table></div></td>
        </tr></table>
      </div>
    </body></html>
    """
    parsed = parse_specialization_page(html)
    assert parsed is not None
    assert parsed.free_points == 1
    block = parsed.paths["miner"]
    assert len(block.denied_candidates) == 9
    assert len(block.candidates) == 1
    assert block.candidates[0].text == "Activate Tier 1"
    assert block.candidates[0].href is not None
    assert "TOPSECRET" not in block.candidates[0].href


def test_parse_odd_or_empty_html_never_raises() -> None:
    assert parse_specialization_page(None) is None
    assert parse_specialization_page("") is None
    assert parse_specialization_page("<html><body><div>Unrelated screen</div></body></html>") is None
    assert parse_specialization_page("<<<not valid html>>> <div class='ecoshadow'>") is None


def test_env_parsing_and_path_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPACEINVASION_SPECIALIZATION", raising=False)
    unset_cfg = load_specialization_env()
    assert not unset_cfg.enabled
    assert unset_cfg.configured == ()
    assert unset_cfg.invalid_tokens == ()

    monkeypatch.setenv("SPACEINVASION_SPECIALIZATION", "  Fleeter , miner , fleeter ")
    ok_cfg = load_specialization_env()
    assert ok_cfg.enabled
    assert ok_cfg.configured == ("fleeter", "miner")
    assert ok_cfg.invalid_tokens == ()

    bad_cfg = parse_specialization_env("fleeter, pirate, alien")
    assert not bad_cfg.enabled
    assert bad_cfg.configured == ()
    assert bad_cfg.invalid_tokens == ("pirate",)

    assert choose_next_specialization_path(("fleeter", "miner"), {"fleeter": 2, "miner": 0}) == "fleeter"
    assert choose_next_specialization_path(("fleeter", "miner"), {"fleeter": 4, "miner": 1}) == "miner"
    assert choose_next_specialization_path(("fleeter", "miner"), {"fleeter": 4, "miner": 4}) is None


def test_milestone_crossing_and_deny_helpers() -> None:
    assert crossed_specialization_milestones(None, 2_500_000) == ()
    assert crossed_specialization_milestones(1_900_000, 2_000_000) == (2_000_000,)
    assert crossed_specialization_milestones(1_900_000, 10_500_000) == (2_000_000, 10_000_000)
    assert crossed_specialization_milestones(2_000_000, 9_999_999) == ()
    assert crossed_specialization_milestones(49_999_999, 50_000_000) == (50_000_000,)
    assert crossed_specialization_milestones(10_000_000, 5_000_000) == ()

    assert not is_denied_specialization_control(text="Activate Tier 3", href="indexInternal.es?action=internalSpecs")
    assert is_denied_specialization_control(text="Reset specialization")
    assert is_denied_specialization_control(text="Buy for 50 Urplasma")
    assert is_denied_specialization_control(text="Unlock", context_text="Costs 4.99 EUR")
    assert is_safe_specialization_confirm_text("Do you want to activate Tier 3 of the fleeter?")
    assert not is_safe_specialization_confirm_text("Reset all specializations for 500 Urplasma?")


def _render_classic_spec_dom(*, fleeter_tier: int, with_activate_links: bool) -> str:
    def _tier_box(tier_num: int, state_cls: str, *, with_act: bool, set_id: int) -> str:
        act_html = (
            f'<a class="spec-tier__act" href="indexInternal.es?action=internalSpecs&amp;set={set_id}&amp;sid=LIVE999">activate</a>'
            if with_act
            else ""
        )
        open_attr = ' open=""' if state_cls == "is-active" else ""
        return (
            f'<details class="spec-tier {state_cls}"{open_attr}>'
            f'<summary class="spec-tier__head">'
            f'<span class="spec-tier__state"></span>'
            f'<span class="spec-tier__name">Tier {tier_num}</span>'
            f"{act_html}"
            f'<span class="spec-tier__chev"></span>'
            f"</summary>"
            f'<div class="spec-tier__body"><ul class="spec-tier__desc"><li>Perk {tier_num}</li></ul></div>'
            f"</details>"
        )

    def _block(slug: str, title: str, unlocked: int, set_id: int) -> str:
        rows = []
        for t in range(1, 5):
            if t < unlocked:
                st, act = "is-done", False
            elif t == unlocked:
                st, act = "is-active", False
            elif t == unlocked + 1:
                st, act = "is-next", with_activate_links
            else:
                st, act = "is-locked", False
            rows.append(_tier_box(t, st, with_act=act, set_id=set_id))
        return (
            f'<div class="ecoshadow chat_background spec-cl spec-cl--{slug}">'
            f'<div class="spec-cl__title chat_background">{title}</div>'
            f'<div class="spec-tiers">{"".join(rows)}</div></div>'
        )

    return (
        "<html><body><center>"
        "<table><tbody>"
        '<tr><td><span class="glyphicons glyphicons-ok-circle"></span></td><td>get 2.000.000 points</td></tr>'
        '<tr><td><span class="glyphicons glyphicons-remove-circle"></span></td><td>get 10.000.000 points</td></tr>'
        '<tr><td><span class="glyphicons glyphicons-remove-circle"></span></td><td>get 20.000.000 points</td></tr>'
        '<tr><td><span class="glyphicons glyphicons-remove-circle"></span></td><td>get 30.000.000 points</td></tr>'
        '<tr><td><span class="glyphicons glyphicons-remove-circle"></span></td><td>get 50.000.000 points</td></tr>'
        '<tr><td><span class="glyphicons glyphicons-ok-circle"></span></td><td>complete the tutorial</td></tr>'
        '<tr><td><span class="glyphicons glyphicons-ok-circle"></span></td><td>be out of vacation mode for 30 days</td></tr>'
        "</tbody></table>"
        + _block("miner", "the miner", 0, 1)
        + _block("fleeter", "the fleeter", fleeter_tier, 2)
        + _block("researcher", "the researcher", 0, 3)
        + _block("alienhunter", "Alien Hunter", 0, 4)
        + "</center></body></html>"
    )


def test_parse_classic_spec_cl_dom_pre_and_post_spend_and_slug_fallback() -> None:
    pre = parse_specialization_page(_render_classic_spec_dom(fleeter_tier=2, with_activate_links=True))
    assert pre is not None
    assert pre.tiers == {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0}
    assert pre.earned_milestones == 3
    assert pre.total_milestones == 7
    assert pre.free_points == 1
    assert pre.paths["fleeter"].title == "the fleeter"
    assert pre.paths["alien"].title == "Alien Hunter"

    fl_cands = pre.paths["fleeter"].candidates
    assert len(fl_cands) == 1
    assert fl_cands[0].tag == "a"
    assert fl_cands[0].text == "activate"
    assert fl_cands[0].tier_hint == 3
    assert fl_cands[0].href == "indexInternal.es?action=internalSpecs&set=2&sid=REDACTED"
    assert pre.paths["miner"].candidates[0].tier_hint == 1
    assert pre.paths["researcher"].candidates[0].tier_hint == 1
    assert pre.paths["alien"].candidates[0].tier_hint == 1

    post = parse_specialization_page(_render_classic_spec_dom(fleeter_tier=3, with_activate_links=False))
    assert post is not None
    assert post.tiers == {"miner": 0, "fleeter": 3, "researcher": 0, "alien": 0}
    assert post.earned_milestones == 3
    assert post.total_milestones == 7
    assert post.free_points == 0
    for path in ("miner", "fleeter", "researcher", "alien"):
        assert post.paths[path].candidates == ()

    # CSS slug fallback works even if localized `.spec-cl__title` text doesn't match English path names.
    localized = """
    <div class="ecoshadow spec-cl spec-cl--alienhunter">
      <div class="spec-cl__title">Jäger</div>
      <details class="spec-tier is-done"><summary><span class="spec-tier__name">Stufe 1</span></summary></details>
      <details class="spec-tier is-active"><summary><span class="spec-tier__name">Stufe 2</span></summary></details>
      <details class="spec-tier is-next"><summary><span class="spec-tier__name">Stufe 3</span>
        <a class="spec-tier__act" href="indexInternal.es?action=internalSpecs&amp;set=4">activate</a>
      </summary></details>
    </div>
    """
    loc_parsed = parse_specialization_page(localized)
    assert loc_parsed is not None
    assert loc_parsed.tiers["alien"] == 2
    assert len(loc_parsed.paths["alien"].candidates) == 1
    assert loc_parsed.paths["alien"].candidates[0].tier_hint == 3
