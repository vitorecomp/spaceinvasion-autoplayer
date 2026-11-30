"""Tests for the page ledger: every page load is counted under the purpose it served.

The test universe limits pages by server load and answers too many with a time ban. Before this the
bot knew how many pages it had loaded in the last minute and nothing about what they were for.
"""

from __future__ import annotations

from pathlib import Path
import threading
from unittest.mock import MagicMock

import pytest

from backend.core.config import StrategyConfig, save_strategy_config
from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.core.page_purpose import (
    PAGE_LEDGER,
    RANK_ACTION,
    RANK_COMMAND,
    RANK_PAGE_KIND,
    UNTAGGED,
    PageLedger,
    current_page_purpose,
    export_spy_fleet_opens,
    fleet_views_snapshot,
    note_galaxy_views,
    note_page_views,
    note_requested_page,
    note_spy_fleet_open,
    page_purpose,
    total_fleet_views,
    total_galaxy_views,
)
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge.execution import ActionExecutionService
from backend.session.limiter import PageViewLimiter


def _pages() -> dict[str, int]:
    by_purpose = PAGE_LEDGER.snapshot()["by_purpose"]
    assert isinstance(by_purpose, dict)
    return dict(by_purpose)


def _gained(before: dict[str, int]) -> dict[str, int]:
    """Return what the process-wide ledger gained since `before`, so other tests' pages do not count."""
    return {k: v - before.get(k, 0) for k, v in _pages().items() if v != before.get(k, 0)}


def _limiter() -> PageViewLimiter:
    return PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=10_000, sleeper=lambda _s: None)


# --- the purpose -------------------------------------------------------------------------------


def test_without_a_block_a_page_has_no_purpose() -> None:
    assert current_page_purpose() == UNTAGGED == "untagged"


def test_an_action_keeps_its_pages_and_a_command_gives_them_up() -> None:
    with page_purpose("tick_once", rank=RANK_COMMAND):
        assert current_page_purpose() == "tick_once"
        with page_purpose("state", rank=RANK_PAGE_KIND):
            assert current_page_purpose() == "state"  # the state read at the start of a tick
        with page_purpose("ATTACK", rank=RANK_ACTION):
            assert current_page_purpose() == "attack"
            with page_purpose("galaxy", rank=RANK_PAGE_KIND):
                assert current_page_purpose() == "attack"  # the galaxy check before the launch
            with page_purpose("state", rank=RANK_PAGE_KIND):
                assert current_page_purpose() == "attack"  # the state read after it
            with page_purpose("scan_galaxy", rank=RANK_COMMAND):
                assert current_page_purpose() == "attack"
        assert current_page_purpose() == "tick_once"
    assert current_page_purpose() == UNTAGGED


def test_the_inner_block_wins_between_equals_and_the_outer_one_returns_after_an_error() -> None:
    with page_purpose("state", rank=RANK_PAGE_KIND):
        with pytest.raises(RuntimeError), page_purpose("messages", rank=RANK_PAGE_KIND):
            assert current_page_purpose() == "messages"
            raise RuntimeError("the page did not load")
        assert current_page_purpose() == "state"
    assert current_page_purpose() == UNTAGGED


def test_a_name_is_trimmed_lowered_and_clipped_and_an_empty_one_changes_nothing() -> None:
    with page_purpose("  Build_Ship ", rank=RANK_ACTION):
        assert current_page_purpose() == "build_ship"
        with page_purpose("", rank=RANK_ACTION):
            assert current_page_purpose() == "build_ship"
    with page_purpose("x" * 200, rank=RANK_COMMAND):
        assert current_page_purpose() == "x" * 48


def test_each_thread_has_its_own_purpose() -> None:
    seen: list[str] = []
    with page_purpose("attack", rank=RANK_ACTION):
        worker = threading.Thread(target=lambda: seen.append(current_page_purpose()))
        worker.start()
        worker.join()
    assert seen == [UNTAGGED]  # a sweep on its own thread never takes the pages of a command beside it


# --- the ledger --------------------------------------------------------------------------------


def test_the_ledger_sums_by_purpose_and_lists_the_largest_first() -> None:
    ledger = PageLedger()
    assert ledger.snapshot() == {"total": 0, "by_purpose": {}}
    ledger.add(3, "recycle")
    ledger.add(5, "attack")
    ledger.add(2, "recycle")
    ledger.add(5, "build")
    ledger.add(0, "spy")
    ledger.add(-4, "spy")
    snap = ledger.snapshot()
    assert snap == {"total": 15, "by_purpose": {"attack": 5, "build": 5, "recycle": 5}}
    assert list(snap["by_purpose"]) == ["attack", "build", "recycle"]  # ties in name order
    ledger.reset()
    assert ledger.snapshot()["total"] == 0


def test_the_limiter_counts_every_page_it_records_under_the_active_purpose() -> None:
    limiter = _limiter()
    before = _pages()
    limiter.acquire()  # nobody said what for
    with page_purpose("attack", rank=RANK_ACTION):
        limiter.acquire(cost=4)
        limiter.acquire(cost=3, record=False)  # asks whether there is room; loads nothing
        limiter.record_view(2)  # pages a script fetched by itself
    with page_purpose("messages", rank=RANK_PAGE_KIND):
        limiter.record_view(7)
        note_page_views(1)
    assert _gained(before) == {UNTAGGED: 1, "attack": 6, "messages": 8}
    assert limiter.views_last_60s() == 14  # the limiter's own count: every recorded page but the direct note


# --- where the purpose is set ------------------------------------------------------------------


def test_the_dispatcher_counts_a_commands_pages_under_its_name() -> None:
    limiter = _limiter()
    registry: CommandRegistry[object] = CommandRegistry()

    def _handler(_bridge: object, _params: object) -> dict[str, object]:
        limiter.acquire(cost=2)
        return {"purpose": current_page_purpose()}

    registry.command("sync_planet_names", needs_browser=True)(_handler)
    before = _pages()
    assert registry.dispatch(object(), {"command": " Sync_Planet_Names "})["purpose"] == "sync_planet_names"
    assert _gained(before) == {"sync_planet_names": 2}
    assert current_page_purpose() == UNTAGGED


def test_executing_an_action_counts_its_pages_under_its_kind() -> None:
    seen: list[tuple[str, bool, str]] = []
    service = object.__new__(ActionExecutionService)

    def _inner(cmd: str, _client: object, _state: object, _action: object, **kwargs: object) -> dict[str, object]:
        with page_purpose("state", rank=RANK_PAGE_KIND):  # the state read after the launch
            seen.append((cmd, bool(kwargs["dry_run"]), current_page_purpose()))
        return {"ok": True}

    service._execute_and_summarize = _inner  # type: ignore[method-assign]
    action = PlannedAction(
        priority="P2", kind="RECYCLE", planet_id=1, planet_coords="02:380:12", target_name="Rubble", reason="debris"
    )
    with page_purpose("tick_once", rank=RANK_COMMAND):
        assert service.execute_and_summarize("tick_once", None, MagicMock(), action, dry_run=False) == {"ok": True}
        assert current_page_purpose() == "tick_once"
    assert seen == [("tick_once", False, "recycle")]


def _planet(pid: int, coords: str) -> PlanetState:
    return PlanetState(
        planet_id=pid,
        name=f"P{pid}",
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=60,
        fields_max=320,
        resources=Resources(50_000, 50_000, 50_000, 50_000),
        storage=Resources(500_000, 500_000, 500_000, 500_000),
        energy=EnergyBalance(1000, 400),
        buildings={"b1": 12, "b2": 10, "b3": 12, "b4": 10, "b5": 12, "b7": 6},
    )


def test_the_plan_evaluation_sample_carries_the_ledger(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    save_strategy_config(StrategyConfig(planner_mode="priority", max_planets=2), cfg_path)
    bridge = GameApiBridge(
        client_factory=lambda _p: MagicMock(), config_path=cfg_path, db_path=tmp_path / "state.db", log_dir=None
    )
    try:
        assert bridge.ctx.db is not None
        before_gv = total_galaxy_views()
        before_fv = total_fleet_views()
        with page_purpose("spy", rank=RANK_ACTION):
            note_requested_page("internalFleet")
            note_page_views(2)
            note_requested_page("internalSendFleet")
            note_page_views(2)
            note_requested_page("internalSendFleetFinish")
            note_page_views(1)
        state = GameState(
            universe_id=31,
            user_id=1,
            nickname="cmdr",
            timestamp=1_795_000_000.0,
            planets=(_planet(801, "02:380:12"), _planet(802, "02:380:08")),
            active_planet_id=801,
        )
        bridge.plan_assembly.plan_with_context(state)
        empire = bridge.ctx.db.get_plan_eval_samples()[0]["empire"]
        assert isinstance(empire, dict)
        pages = empire["pages"]
        assert set(pages) == {"total", "by_purpose", "galaxy_stepper_counted", "galaxy_views", "fleet_views"}
        assert pages["galaxy_stepper_counted"] is True
        assert pages["by_purpose"]["spy"] >= 5
        assert pages["total"] == sum(pages["by_purpose"].values()) >= 5
        assert isinstance(pages["galaxy_views"], dict)
        assert pages["galaxy_views"]["total"] == before_gv
        assert pages["galaxy_views"]["total"] == sum(pages["galaxy_views"]["by_purpose"].values())
        assert isinstance(pages["fleet_views"], dict)
        assert pages["fleet_views"]["total"] == before_fv + 2
        assert pages["fleet_views"]["by_purpose"]["spy"] >= 2
        assert fleet_views_snapshot()["total"] == pages["fleet_views"]["total"]
        assert "boot_id" in empire["runtime"]  # says which process the running totals belong to
    finally:
        bridge.close()


def test_global_page_ledger_pollution_from_prior_test_step_one() -> None:
    PAGE_LEDGER.add(36, "recycle")
    note_galaxy_views(7, kind="recycle")
    note_spy_fleet_open()


def test_global_page_ledger_is_isolated_between_tests_step_two() -> None:
    assert PAGE_LEDGER.snapshot() == {"total": 0, "by_purpose": {}}
    assert total_galaxy_views() == 0
    assert export_spy_fleet_opens() == []
