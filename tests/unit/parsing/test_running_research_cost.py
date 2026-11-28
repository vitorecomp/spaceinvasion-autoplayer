"""Tests for running research offer parsing and downstream cost consumers."""

from __future__ import annotations

from pathlib import Path
import tempfile
from unittest.mock import MagicMock

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    QueueJob,
    ResearchOffer,
    Resources,
)
from backend.parsing.pages import parse_research_page
from backend.planner.eta import build_buildings_eta
from backend.planner.research_program import resolve_program_step_cost
from backend.planner.research_queue import build_research_queue
from backend.runtime.api.handlers import build_command_registry
from backend.runtime.bridge import GameApiBridge

_NOW_TS = 1_795_862_000.0
_L14_COST = Resources(pig_iron=0, metal=2_457_600, kryptonite=2_457_600, spice=1_638_400)
_L15_COST = Resources(pig_iron=0, metal=4_915_200, kryptonite=4_915_200, spice=3_276_800)


def _captured_running_r5_html(*, card_status_html: str = "<span>Unavailable</span>") -> str:
    """Return captured live `internalResearch` shape while Diffusion engine L14 is running."""
    return f"""
    <html><body>
      <select name="planet">
        <option value="indexInternal.es?action=internalResearch&amp;newPlanet=12476&amp;sid=tok1" selected="selected">
          02:380:12 #PP Planet
        </option>
      </select>
      <table class="ecoshadow">
        <tr>
          <td class="rahmen">
            <a href="indexInternal.es?action=internalDetail&amp;type=research&amp;id=5&amp;sid=tok1">
              <img src="img.gif"/>
            </a>
          </td>
          <td class="rahmen">
            Diffusion engine (Level 14) on #PP Planet
            [<a href="?action=internalResearch&amp;newPlanet=12476&amp;sid=tok1" class="bau">02:380:12</a>]
          </td>
          <td class="rahmen">
            <div id="counter1">
              <table>
                <tr>
                  <td><span id="sicntbar-1-1">04:16:49</span></td>
                  <td rowspan="2"><span id="sicntbar-1-2">40%</span></td>
                </tr>
                <tr>
                  <td>
                    <a href='javascript:handleAbortRequest("research", "indexInternal.es?action=internalBuildItem&amp;researchListID=18399581&amp;sid=tok1");' class="bau">Cancel</a>
                  </td>
                </tr>
              </table>
            </div>
          </td>
        </tr>
      </table>
      <table>
        <tr>
          <td>
            <a href="indexInternal.es?action=internalDetail&amp;type=research&amp;id=1&amp;sid=tok1">Mining technology</a>
            Required: 8.192.000 Pig iron 0 Metal 4.096.000 Kryptonite 0 Spice
            Total research time: 16 D 22:08:00
            <span>Unavailable</span>
          </td>
        </tr>
      </table>
      <table>
        <tr>
          <td>
            <a href="indexInternal.es?action=internalDetail&amp;type=research&amp;id=5&amp;sid=tok1">Diffusion engine</a>
            Required: 0 Pig iron 4.915.200 Metal 4.915.200 Kryptonite 3.276.800 Spice
            Total research time: 14:13:20
            {card_status_html}
          </td>
        </tr>
      </table>
    </body></html>
    """


def _make_state(*, research_offers: tuple[ResearchOffer, ...]) -> GameState:
    hub = PlanetState(
        planet_id=12476,
        name="#PP Planet",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=120,
        fields_max=220,
        resources=Resources(pig_iron=5_000_000, metal=3_000_000, kryptonite=3_000_000, spice=2_000_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        energy=EnergyBalance(produced=2000, used=1500),
        buildings={"b1": 28, "b2": 28, "b3": 26, "b4": 25, "b8": 12},
        economy_rates={"metal": 10_000, "kryptonite": 10_000, "spice": 10_000, "pig_iron": 10_000},
    )
    colony = PlanetState(
        planet_id=12477,
        name="Colony",
        coords="02:380:14",
        planet_type="normal",
        temperature=15,
        fields_used=50,
        fields_max=200,
        resources=Resources(pig_iron=100_000, metal=100_000, kryptonite=100_000, spice=100_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        energy=EnergyBalance(produced=500, used=200),
        buildings={"b1": 15, "b2": 15, "b3": 15, "b4": 15},
    )
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="TestOp",
        active_planet_id=12476,
        planets=(hub, colony),
        researches={"r1": 13, "r3": 10, "r4": 8, "r5": 13, "r6": 10, "r13": 10, "r14": 6, "r15": 2},
        research_offers=research_offers,
        active_queues=(
            QueueJob(
                category="research",
                name="Diffusion engine (Level 14)",
                target_level=14,
                remaining_text="04:16:49",
                remaining_seconds=15409.0,
                finish_ts=_NOW_TS + 15409.0,
                queue_slot=1,
                detail="Researching (40%)",
            ),
        ),
        speedup_factor=20.0,
        timestamp=_NOW_TS,
    )


def test_parse_running_research_card_captured_shape_drops_next_level_cost() -> None:
    for status_html in ("<span>Unavailable</span>", "<span>In research</span>"):
        html = _captured_running_r5_html(card_status_html=status_html)
        offers = parse_research_page(html, {"r1": 13, "r5": 13})
        by_id = {o.research_id: o for o in offers}

        r5 = by_id[5]
        assert r5.active is True
        assert r5.status_text == "In research"
        assert r5.can_research is False
        assert r5.research_href is None
        assert r5.current_level == 13
        assert r5.target_level == 14
        assert r5.cost in (Resources(), _L14_COST)
        assert r5.cost != _L15_COST
        assert r5.duration_seconds is None

        r1 = by_id[1]
        assert r1.active is False
        assert r1.cost == Resources(pig_iron=8_192_000, metal=0, kryptonite=4_096_000, spice=0)

    # Also handle card-only "In research" HTML without the top queue table and stale researches dict.
    card_only_html = """
    <html><body><table><tr><td>
      <a href="indexInternal.es?action=internalDetail&amp;type=research&amp;id=5&amp;sid=tok1">Diffusion engine</a>
      Required: 0 Pig iron 4.915.200 Metal 4.915.200 Kryptonite 3.276.800 Spice
      Total research time: 14:13:20
      <span>In research</span>
    </td></tr></table></body></html>
    """
    card_only_offers = parse_research_page(card_only_html, {"r5": 13})
    assert len(card_only_offers) == 1
    assert card_only_offers[0].active is True
    assert card_only_offers[0].target_level == 14
    assert card_only_offers[0].cost == Resources()
    assert card_only_offers[0].duration_seconds is None

    stale_res_offers = parse_research_page(_captured_running_r5_html(), {})
    stale_r5 = next(o for o in stale_res_offers if o.research_id == 5)
    assert stale_r5.active is True
    assert stale_r5.current_level == 13
    assert stale_r5.target_level == 14
    assert stale_r5.cost == Resources()


def test_eta_table_uses_running_level_cost_and_no_false_missing() -> None:
    parsed_offers = parse_research_page(_captured_running_r5_html(), {"r1": 13, "r5": 13})
    legacy_poisoned_offer = ResearchOffer(
        research_id=5,
        research_key="r5",
        name="Diffusion engine",
        current_level=13,
        target_level=14,
        cost=_L15_COST,
        can_research=False,
        status_text="In research",
        research_href=None,
        active=True,
        duration_seconds=51_200.0,
    )

    for offers in (parsed_offers, (legacy_poisoned_offer,)):
        state = _make_state(research_offers=offers)
        eta = build_buildings_eta(state, state.planets[0])
        researches = eta.get("researches")
        assert isinstance(researches, list)
        r5_row = next(row for row in researches if row["key"] == "r5")
        assert r5_row["current_level"] == 13
        assert r5_row["next_level"] == 14
        assert r5_row["active"] is True
        assert r5_row["cost"] == {
            "pig_iron": 0,
            "metal": 2_457_600,
            "kryptonite": 2_457_600,
            "spice": 1_638_400,
        }
        assert r5_row["missing_total"] == 0
        assert r5_row["missing"] == {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0}
        horizons = r5_row["horizons"]
        assert isinstance(horizons, list)
        assert horizons[0]["level"] == 14
        assert horizons[0]["cost"] == r5_row["cost"]


def test_resolve_program_step_cost_ignores_active_offer_next_level_cost() -> None:
    parsed_offers = parse_research_page(_captured_running_r5_html(), {"r1": 13, "r5": 13})
    legacy_poisoned_offer = ResearchOffer(
        research_id=5,
        research_key="r5",
        name="Diffusion engine",
        current_level=13,
        target_level=14,
        cost=_L15_COST,
        can_research=False,
        status_text="In research",
        research_href=None,
        active=True,
    )

    for offers in (parsed_offers, (legacy_poisoned_offer,)):
        state = _make_state(research_offers=offers)
        cost, _ = resolve_program_step_cost(state, state.planets[0], "r5", 14)
        assert cost == _L14_COST


def test_research_queue_command_reports_running_level_cost_not_next_level() -> None:
    parsed_offers = parse_research_page(_captured_running_r5_html(), {"r1": 13, "r5": 13})
    legacy_poisoned_offer = ResearchOffer(
        research_id=5,
        research_key="r5",
        name="Diffusion engine",
        current_level=13,
        target_level=14,
        cost=_L15_COST,
        can_research=False,
        status_text="In research",
        research_href=None,
        active=True,
        duration_seconds=51_200.0,
    )

    for offers in (parsed_offers, (legacy_poisoned_offer,)):
        state = _make_state(research_offers=offers)
        entries = build_research_queue(state, StrategyConfig(), now_ts=_NOW_TS)
        running_entry = next(e for e in entries if e.research_key == "r5" and e.target_level == 14)
        assert running_entry.state == "running"
        assert running_entry.cost == _L14_COST
        assert running_entry.missing == Resources()

        with tempfile.TemporaryDirectory() as tmp:
            bridge = GameApiBridge(
                debug_port=9222,
                log_dir=None,
                db_path=Path(tmp) / "test.db",
                client_factory=lambda _port: MagicMock(),
                ensure_session_fn=lambda: None,
            )
            try:
                bridge.ctx.last_state = state
                resp = build_command_registry().dispatch(bridge, {"command": "research_queue", "refresh": False})
                assert resp["ok"] is True
                queue_rows = resp["queue"]
                assert isinstance(queue_rows, list)
                r5_q = next(q for q in queue_rows if q["research_key"] == "r5" and q["target_level"] == 14)
                assert r5_q["state"] == "running"
                assert r5_q["cost"] == {
                    "pig_iron": 0,
                    "metal": 2_457_600,
                    "kryptonite": 2_457_600,
                    "spice": 1_638_400,
                }
                assert r5_q["missing"] == {"pig_iron": 0, "metal": 0, "kryptonite": 0, "spice": 0}
            finally:
                bridge.close()
