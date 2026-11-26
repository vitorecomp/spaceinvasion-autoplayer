"""`synth-plan` part 1 (#801): the Synth page parses again when points drop below what is saved."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.parsing.synth import parse_synth_page
from backend.planner.heuristics._actions import _plan_synth_action
from backend.runtime.bridge._db_gateway_synth import build_synth_meta_payload, normalize_synth_status
from backend.runtime.bridge._ledgers_synth import record_synth_execution_outcome
from backend.session.executor._protocols import ExecutorContext
from backend.session.executor.synth import SynthOps

_FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "internal_synth_over_budget.html"
_NOW = datetime(2026, 11, 26, 11, 15, 0, tzinfo=timezone.utc).timestamp()
_ON = (1, 2, 3, 4, 5, 136, 127, 128)
_OFF = (129, 130, 131, 132, 133, 134)


def _html() -> str:
    return _FIXTURE.read_text(encoding="utf-8")


def _state() -> GameState:
    hub = PlanetState(
        planet_id=12476,
        name="Hub",
        coords="02:380:12",
        planet_type="normal",
        temperature=20,
        fields_used=231,
        fields_max=236,
        resources=Resources(5_000_000, 10_000_000, 5_000_000, 60_000_000),
        storage=Resources(90_000_000, 90_000_000, 90_000_000, 90_000_000),
        energy=EnergyBalance(500, 200),
        buildings={"b1": 30, "b2": 30, "b3": 28, "b4": 28, "b5": 20},
        ships={},
        defense={},
    )
    return GameState(
        universe_id=31, user_id=1, nickname="Commander", active_planet_id=12476, planets=(hub,), timestamp=_NOW
    )


def test_live_over_budget_page_parses_points_and_switched_off_nodes() -> None:
    st = parse_synth_page(_html())
    assert st is not None
    assert (st.points.points, st.points.used, st.points.free) == (8, 14, -6)
    assert st.points.over_budget == 6
    assert (st.points.vacation, st.points.virulent, st.points.array, st.points.synth) == (3, 5, 0, 0)
    assert st.active_ids == _ON
    assert st.inactive_ids == _OFF  # the six placed last, switched off by the game but still saved
    assert len(st.nodes) == 347 and len(st.items) == 133 and st.energy == 0


def test_old_page_shape_still_parses() -> None:
    old = _html().replace('"points":8,"used":14,"free":-6', '"points":14,"used":14,"free":0')
    for nid in _OFF:  # old 3-column rows, every saved node on
        old = old.replace(f"[{nid},0,0,1]", f"[{nid},1,0]")
    st = parse_synth_page(old)
    assert st is not None
    assert st.points.free == 0 and st.points.over_budget == 0
    assert st.active_ids == (*_ON, *_OFF) and st.inactive_ids == ()


def test_negative_free_must_equal_the_shortfall() -> None:
    # A negative `free` is only real when it is exactly `points - used` (8 - 14 = -6).
    assert parse_synth_page(_html().replace('"free":-6', '"free":-5')) is None
    assert parse_synth_page(_html().replace('"points":8,"used":14', '"points":8,"used":13')) is None


class _FakeSynthClient:
    def __init__(self, html: str) -> None:
        self._html = html
        self.navigated: list[str] = []
        self.scripts: list[str] = []

        outer = self

        class _Driver:
            def execute_script(self, script: str, *args: object) -> object:
                outer.scripts.append(script)
                raise AssertionError("no Synth click may run while the network is over budget")

            def find_elements(self, *_a: object) -> list[object]:
                return []

            @property
            def page_source(self) -> str:
                return outer._html

        self.driver = _Driver()

    def ensure_in_game(self, *, priority: str = "normal") -> None:
        return None

    def navigate_menu(self, action: str, *, priority: str = "normal") -> str:
        self.navigated.append(action)
        return self._html


def test_executor_checks_reports_over_budget_and_places_nothing() -> None:
    client = _FakeSynthClient(_html())
    ops = SynthOps(ExecutorContext(dry_run=False, action_delay_range=(0.0, 0.0), sleeper=lambda _s: None))
    act = PlannedAction(
        priority="P2", kind="SYNTH_PLACE_NODES", planet_id=12476, planet_coords="02:380:12",
        target_name="Synth Network", reason="Daily Synth network check", executable_now=True,
    )  # fmt: skip
    res = ops.execute_place_nodes(client, _state(), act, dry_run=False)  # type: ignore[arg-type]
    assert res.executed is False and res.validated is True
    assert "over budget 6" in res.message and "switched off [129, 130, 131, 132, 133, 134]" in res.message
    assert client.navigated == ["internalSynth"] and client.scripts == []
    info = ops.last_synth_info
    assert info is not None
    assert info["parsed"] is True and info["free"] == -6 and info["over_budget"] == 6
    assert info["inactive_ids"] == list(_OFF) and info["chosen_ids"] == []

    # The bridge records the reading (no failure, signed free, switched-off ids).
    seen: dict[str, Any] = {}
    record_synth_execution_outcome(
        lambda **kw: seen.update(kw) or {}, info, executed=False, validated=True, dry_run=False, validation_error=None
    )
    assert seen["failed"] is False and seen["free"] == -6 and seen["inactive_ids"] == list(_OFF)


def test_status_keeps_negative_free_and_plans_no_placement_until_points_return() -> None:
    payload = build_synth_meta_payload(
        {}, points=8, used=14, free=-6, active_ids=list(_ON), inactive_ids=list(_OFF), energy=0, ts=_NOW
    )
    status = normalize_synth_status(payload, now_ts=_NOW + 60.0)
    assert status["free"] == -6 and status["over_budget"] == 6 and status["inactive_ids"] == list(_OFF)
    assert status["due"] is False and status["last_error"] == ""
    cfg = StrategyConfig(allow_synth_nodes=True)
    assert _plan_synth_action(_state(), cfg, synth_status=status) is None
    # Next Berlin day: one daily read only (it refreshes points; it never places while free <= 0).
    tomorrow = normalize_synth_status(payload, now_ts=_NOW + 86_400.0)
    act = _plan_synth_action(_state(), cfg, synth_status=tomorrow)
    assert act is not None and act.reason.startswith("Daily Synth network check")


def test_sanitised_fixture_holds_no_session_or_account_data() -> None:
    soup = BeautifulSoup(_html(), "html.parser")
    text = str(soup)
    assert "sid=" not in text and "sid:'REDACTED'" in text
    assert "@" not in text
