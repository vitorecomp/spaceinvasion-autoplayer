"""Regression tests preserving unexpired research queues across partial polls (`b46`)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import time
from unittest.mock import MagicMock

from backend.core.config import StrategyConfig
from backend.core.model import (
    EnergyBalance,
    GameState,
    PlanetState,
    QueueJob,
    ResearchOffer,
    Resources,
    TutorialStatus,
    TutorialTask,
)
from backend.core.research_queue_state import is_research_slot_busy
from backend.planner.heuristics import plan_actions
from backend.planner.urplasma_research import URPLASMA_EXTRACTION_ID, plan_balanced_lab_research
from backend.runtime.bridge import GameApiBridge
from backend.session.client._reader_enrich import enrich_research


def _make_empire_state(
    *,
    now_ts: float,
    active_planet_id: int,
    active_queues: tuple[QueueJob, ...] = (),
    research_offers: tuple[ResearchOffer, ...] = (),
) -> GameState:
    hub = PlanetState(
        planet_id=12476,
        name="#PP Planet",
        coords="02:380:12",
        planet_type="normal",
        temperature=25,
        fields_used=220,
        fields_max=254,
        resources=Resources(pig_iron=5_000_000, metal=5_000_000, kryptonite=5_000_000, spice=5_000_000),
        storage=Resources(100_000_000, 100_000_000, 100_000_000, 100_000_000),
        energy=EnergyBalance(produced=25_000, used=20_000),
        buildings={"b1": 31, "b2": 30, "b3": 30, "b4": 23, "b5": 31, "b8": 16, "b9": 13, "b10": 14},
    )
    non_lab_colony = PlanetState(
        planet_id=12440,
        name="Colony",
        coords="02:378:08",
        planet_type="normal",
        temperature=15,
        fields_used=120,
        fields_max=220,
        resources=Resources(pig_iron=500_000, metal=500_000, kryptonite=500_000, spice=500_000),
        storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
        energy=EnergyBalance(produced=5_000, used=4_000),
        buildings={"b1": 30, "b2": 29, "b3": 29, "b4": 21, "b5": 30, "b8": 0, "b10": 7},
    )
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="TestOp",
        active_planet_id=active_planet_id,
        planets=(hub, non_lab_colony),
        researches={
            "r1": 13,
            "r2": 13,
            "r3": 8,
            "r4": 11,
            "r5": 14,
            "r6": 10,
            "r7": 12,
            "r8": 1,
            "r9": 4,
            "r10": 5,
            "r13": 10,
            "r14": 6,
            "r15": 2,
            "r16": 0,
        },
        active_queues=active_queues,
        research_offers=research_offers,
        speedup_factor=20.0,
        timestamp=now_ts,
    )


def _unactionable_offers() -> tuple[ResearchOffer, ...]:
    return (
        ResearchOffer(
            research_id=1,
            research_key="r1",
            name="Mining technology",
            current_level=13,
            target_level=14,
            cost=Resources(pig_iron=8_192_000, metal=0, kryptonite=4_096_000, spice=0),
            can_research=False,
            status_text="Unavailable",
            research_href=None,
            active=False,
        ),
        ResearchOffer(
            research_id=URPLASMA_EXTRACTION_ID,
            research_key="r16",
            name="Urplasma-extraction",
            current_level=0,
            target_level=1,
            cost=Resources(),
            can_research=False,
            status_text="Unavailable",
            research_href=None,
            active=False,
        ),
    )


def _actionable_urplasma_offers() -> tuple[ResearchOffer, ...]:
    return (
        ResearchOffer(
            research_id=1,
            research_key="r1",
            name="Mining technology",
            current_level=13,
            target_level=14,
            cost=Resources(pig_iron=8_192_000, metal=0, kryptonite=4_096_000, spice=0),
            can_research=False,
            status_text="Not enough resources",
            research_href=None,
            active=False,
        ),
        ResearchOffer(
            research_id=URPLASMA_EXTRACTION_ID,
            research_key="r16",
            name="Urplasma-extraction",
            current_level=0,
            target_level=1,
            cost=Resources(),
            can_research=True,
            status_text="Research level 1",
            research_href="indexInternal.es?action=internalBuildItem&researchID=16&sid=tok1",
            active=False,
        ),
    )


@contextmanager
def _open_bridge(tmp_path: Path) -> Iterator[GameApiBridge]:
    bridge = GameApiBridge(
        debug_port=9222,
        log_dir=None,
        db_path=tmp_path / "test.db",
        client_factory=lambda _port: MagicMock(),
        ensure_session_fn=lambda: None,
    )
    bridge.strategy_config = replace(
        bridge.strategy_config,
        allow_research=True,
        research_urplasma_lab_share=0.30,
        allow_multi_planet=True,
    )
    try:
        yield bridge
    finally:
        bridge.close()


def test_partial_poll_preserves_unexpired_research_and_blocks_urplasma(tmp_path: Path) -> None:
    now_ts = time.time()
    running_mining = QueueJob(
        category="research",
        name="Mining technology (Level 14)",
        target_level=14,
        remaining_text="1d 14:01:39",
        remaining_seconds=136_899.0,
        finish_ts=now_ts + 136_899.0,
        queue_slot=1,
        detail="Researching",
    )
    with _open_bridge(tmp_path) as bridge:
        prev_st = _make_empire_state(now_ts=now_ts, active_planet_id=12476, active_queues=(running_mining,))
        bridge.state_cache.record_state(
            prev_st,
            fetched_buildings=True,
            fetched_research=False,
            fetched_shipyard=False,
            fetched_home=True,
            observed_active_planet=True,
        )

        # Partial poll (`fetched_home=False, fetched_research=True`) while on non-lab colony (all cards unactionable).
        partial_st = _make_empire_state(
            now_ts=now_ts + 60.0,
            active_planet_id=12440,
            active_queues=(),
            research_offers=_unactionable_offers(),
        )
        merged = bridge.state_cache.record_state(
            partial_st,
            fetched_buildings=True,
            fetched_research=True,
            fetched_shipyard=False,
            fetched_home=False,
            observed_active_planet=True,
        )

        res_jobs = [q for q in merged.active_queues if q.category == "research"]
        assert len(res_jobs) == 1
        assert res_jobs[0].name == "Mining technology (Level 14)"
        assert is_research_slot_busy(merged, now_ts=now_ts + 60.0) is True

        cfg = StrategyConfig(
            allow_research=True,
            research_urplasma_lab_share=0.30,
            allow_multi_planet=True,
        )
        picked, _meta = plan_balanced_lab_research(
            merged,
            cfg,
            urplasma_lab_ledger={"u_seconds": 0.0, "r_seconds": 100_000.0},
            now_ts=now_ts + 60.0,
        )
        assert picked is None

        actions = plan_actions(merged, config=cfg, now_ts=now_ts + 60.0)
        assert not any(
            a.kind == "RESEARCH"
            and (a.executable_now or a.target_id == URPLASMA_EXTRACTION_ID or "Urplasma" in str(a.reason or ""))
            for a in actions
        )


def test_partial_poll_clears_research_when_actionable_offer_observed(tmp_path: Path) -> None:
    now_ts = time.time()
    early_finish_mining = QueueJob(
        category="research",
        name="Mining technology (Level 14)",
        target_level=14,
        remaining_text="05:00:00",
        remaining_seconds=18_000.0,
        finish_ts=now_ts + 18_000.0,
        queue_slot=1,
        detail="Researching",
    )
    with _open_bridge(tmp_path) as bridge:
        prev_st = _make_empire_state(now_ts=now_ts, active_planet_id=12476, active_queues=(early_finish_mining,))
        bridge.state_cache.record_state(
            prev_st,
            fetched_buildings=True,
            fetched_research=False,
            fetched_shipyard=False,
            fetched_home=True,
            observed_active_planet=True,
        )

        # Research finished early on server: internalResearch now exposes clickable Research links.
        freed_st = _make_empire_state(
            now_ts=now_ts + 60.0,
            active_planet_id=12476,
            active_queues=(),
            research_offers=_actionable_urplasma_offers(),
        )
        merged = bridge.state_cache.record_state(
            freed_st,
            fetched_buildings=True,
            fetched_research=True,
            fetched_shipyard=False,
            fetched_home=False,
            observed_active_planet=True,
        )

        assert all(q.category != "research" for q in merged.active_queues)
        assert is_research_slot_busy(merged, now_ts=now_ts + 60.0) is False

        cfg = StrategyConfig(
            allow_research=True,
            research_urplasma_lab_share=1.0,
            allow_multi_planet=True,
        )
        picked, _meta = plan_balanced_lab_research(
            merged,
            cfg,
            urplasma_lab_ledger={"u_seconds": 0.0, "r_seconds": 100_000.0},
            now_ts=now_ts + 60.0,
        )
        assert picked is not None
        assert picked.kind == "RESEARCH"
        assert picked.target_id == URPLASMA_EXTRACTION_ID
        assert picked.executable_now is True


def test_partial_poll_drops_expired_research_job_even_when_offers_unactionable(tmp_path: Path) -> None:
    now_ts = time.time()
    expired_job = QueueJob(
        category="research",
        name="Mining technology (Level 14)",
        target_level=14,
        remaining_text="00:00:01",
        remaining_seconds=1.0,
        finish_ts=now_ts - 60.0,
        queue_slot=1,
        detail="Researching",
    )
    with _open_bridge(tmp_path) as bridge:
        prev_st = _make_empire_state(now_ts=now_ts - 120.0, active_planet_id=12476, active_queues=(expired_job,))
        bridge.state_cache.record_state(
            prev_st,
            fetched_buildings=True,
            fetched_research=False,
            fetched_shipyard=False,
            fetched_home=True,
            observed_active_planet=True,
        )

        partial_st = _make_empire_state(
            now_ts=now_ts,
            active_planet_id=12440,
            active_queues=(),
            research_offers=_unactionable_offers(),
        )
        merged = bridge.state_cache.record_state(
            partial_st,
            fetched_buildings=True,
            fetched_research=True,
            fetched_shipyard=False,
            fetched_home=False,
            observed_active_planet=True,
        )

        assert all(q.category != "research" for q in merged.active_queues)
        assert is_research_slot_busy(merged, now_ts=now_ts) is False


def test_partial_poll_does_not_duplicate_parsed_research_job(tmp_path: Path) -> None:
    now_ts = time.time()
    job_a = QueueJob(
        category="research",
        name="Mining technology (Level 14)",
        target_level=14,
        remaining_text="1d 14:01:39",
        remaining_seconds=136_899.0,
        finish_ts=now_ts + 136_899.0,
        queue_slot=1,
        detail="Researching",
    )
    job_b = replace(job_a, remaining_text="1d 14:00:39", remaining_seconds=136_839.0)
    with _open_bridge(tmp_path) as bridge:
        prev_st = _make_empire_state(now_ts=now_ts, active_planet_id=12476, active_queues=(job_a,))
        bridge.state_cache.record_state(
            prev_st,
            fetched_buildings=True,
            fetched_research=False,
            fetched_shipyard=False,
            fetched_home=True,
            observed_active_planet=True,
        )

        partial_st = _make_empire_state(
            now_ts=now_ts + 60.0,
            active_planet_id=12476,
            active_queues=(job_b,),
            research_offers=(replace(_unactionable_offers()[0], active=True, status_text="In research"),),
        )
        merged = bridge.state_cache.record_state(
            partial_st,
            fetched_buildings=True,
            fetched_research=True,
            fetched_shipyard=False,
            fetched_home=False,
            observed_active_planet=True,
        )

        res_jobs = [q for q in merged.active_queues if q.category == "research"]
        assert len(res_jobs) == 1
        assert res_jobs[0].remaining_text == "1d 14:00:39"


def test_enrich_research_with_home_preserves_running_job_unless_actionable_offer() -> None:
    now_ts = time.time()
    base_state = _make_empire_state(now_ts=now_ts, active_planet_id=12453)
    hub_planet = replace(base_state.planets[0], planet_id=12476, buildings={"b8": 16})
    lab1_colony = replace(base_state.planets[1], planet_id=12453, coords="02:379:05", buildings={"b8": 1})
    planets = [hub_planet, lab1_colony]

    non_actionable_research_html = """
    <html><body>
      <select name="planet">
        <option value="indexInternal.es?action=internalResearch&amp;newPlanet=12453&amp;sid=tok1" selected="selected">02:379:05 Colony Lab1</option>
      </select>
      <table><tr><td>
        <a href="indexInternal.es?action=internalDetail&amp;type=research&amp;id=1&amp;sid=tok1">Mining technology</a>
        Required: 8.192.000 Pig iron 0 Metal 4.096.000 Kryptonite 0 Spice
        <span>Prerequisites unmet</span>
      </td></tr></table>
    </body></html>
    """
    actionable_research_html = """
    <html><body>
      <select name="planet">
        <option value="indexInternal.es?action=internalResearch&amp;newPlanet=12476&amp;sid=tok1" selected="selected">02:380:12 #PP Planet</option>
      </select>
      <table><tr><td>
        <a href="indexInternal.es?action=internalDetail&amp;type=research&amp;id=16&amp;sid=tok1">Urplasma-extraction</a>
        Required: 0 Pig iron 0 Metal 0 Kryptonite 0 Spice
        <a class="bau" href="indexInternal.es?action=internalBuildItem&amp;researchID=16&amp;sid=tok1">Research level 1</a>
      </td></tr></table>
    </body></html>
    """

    class _FakeFrames:
        def __init__(self, html: str) -> None:
            self.html = html

        def navigate_menu(self, _action: str, **_kw: object) -> str:
            return self.html

    home_running_job = QueueJob(
        category="research",
        name="Mining technology (Level 14)",
        target_level=14,
        remaining_text="1d 14:00:00",
        remaining_seconds=136_800.0,
        finish_ts=now_ts + 136_800.0,
        queue_slot=1,
        detail="Researching",
    )

    open_tut = TutorialStatus(
        step=1,
        total_steps=10,
        tasks=(TutorialTask(description="Research Energy technology", current=0, target=1, category="research"),),
        can_complete=False,
    )

    # Even when enrich_research runs while home already reported a running job (e.g. open tutorial research task),
    # non-actionable cards preserve that running queue job.
    offers_non, _pid, _idx, queues_non = enrich_research(
        _FakeFrames(non_actionable_research_html),  # type: ignore[arg-type]
        base_state,
        planets,
        12453,
        1,
        priority="normal",
        merged_queues=[home_running_job],
        tutorial=open_tut,
    )
    assert len(offers_non) == 1
    assert any(q.category == "research" for q in queues_non)

    # Actionable research link clears stale home job.
    offers_act, pid_act, _idx_act, queues_act = enrich_research(
        _FakeFrames(actionable_research_html),  # type: ignore[arg-type]
        base_state,
        planets,
        12476,
        0,
        priority="normal",
        merged_queues=[home_running_job],
        tutorial=open_tut,
    )
    assert pid_act == 12476
    assert any(o.can_research and o.research_href for o in offers_act)
    assert all(q.category != "research" for q in queues_act)
