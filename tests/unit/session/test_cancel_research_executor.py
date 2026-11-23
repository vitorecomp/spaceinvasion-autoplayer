"""Unit tests for `cancel_research` execution in `ActionExecutor` using the E2E fake browser."""

from __future__ import annotations

import pytest

from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, QueueJob, Resources
from backend.session.auth import AntiBotChallengeError
from backend.session.client import GameBrowserClient
from backend.session.executor import ABORT_CONFIRM_BUTTON_SELECTOR, ActionExecutor
from backend.session.limiter import PageViewLimiter
from tests.e2e.harness import FakeClock, FakeDriver, FakeSpaceInvasionServer


def _make_server(
    *,
    active_planet_id: int = 100,
    running_research: dict[str, object] | None = None,
    abort_confirm_mode: str = "confirm",
    abort_handler_js: dict[str, object] | None = None,
    top_show_confirm: bool = False,
    top_abort_layer_html: str | None = None,
    abort_layer_question: str = "Do you really want to cancel this research?",
    abort_layer_buttons_html: str | None = None,
    abort_layer_never_opens: bool = False,
    cancel_research_fails: bool = False,
    include_planet_switcher: bool = True,
) -> tuple[FakeClock, FakeSpaceInvasionServer, FakeDriver, GameBrowserClient]:
    clock = FakeClock(1_700_000_000.0)
    planets = {
        100: {
            "planet_id": 100,
            "name": "Home Prime",
            "coords": "02:380:04",
            "planet_type": "normal",
            "temperature": 25,
            "fields_max": 230,
            "resources": [10_000, 10_000, 10_000, 10_000],
            "storage": [100_000, 100_000, 100_000, 100_000],
            "energy": {"produced": 500, "used": 200},
            "buildings": {"b1": 10, "b8": 5},
            "ships": {},
            "defense": {},
            "building_queue": [],
        },
        200: {
            "planet_id": 200,
            "name": "#PP Planet",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 15,
            "fields_max": 280,
            "resources": [10_000, 10_000, 10_000, 10_000],
            "storage": [100_000, 100_000, 100_000, 100_000],
            "energy": {"produced": 500, "used": 200},
            "buildings": {"b1": 12, "b8": 10},
            "ships": {},
            "defense": {},
            "building_queue": [],
        },
    }
    server = FakeSpaceInvasionServer(
        clock=clock,
        sid="raw_secret_sid_value",
        planets=planets,
        active_planet_id=active_planet_id,
        researches={"r1": 13, "r2": 10},
        running_research=running_research,
        abort_confirm_mode=abort_confirm_mode,
        abort_handler_js=abort_handler_js,
        top_show_confirm=top_show_confirm,
        top_abort_layer_html=top_abort_layer_html,
        abort_layer_question=abort_layer_question,
        abort_layer_buttons_html=abort_layer_buttons_html,
        abort_layer_never_opens=abort_layer_never_opens,
        cancel_research_fails=cancel_research_fails,
        include_planet_switcher=include_planet_switcher,
    )
    driver = FakeDriver(server)
    limiter = PageViewLimiter(
        max_views_per_minute=200,
        min_delay_range=(0.0, 0.0),
        clock=clock.monotonic,
        sleeper=clock.sleep,
    )
    client = GameBrowserClient(
        driver=driver,
        timeout=5.0,
        min_nav_delay=(0.0, 0.0),
        page_limiter=limiter,
    )
    return clock, server, driver, client


def _make_planet(planet_id: int, name: str, coords: str) -> PlanetState:
    return PlanetState(
        planet_id=planet_id,
        name=name,
        coords=coords,
        planet_type="normal",
        temperature=20,
        fields_used=50,
        fields_max=230,
        resources=Resources(10_000, 10_000, 10_000, 10_000),
        storage=Resources(100_000, 100_000, 100_000, 100_000),
        energy=EnergyBalance(produced=500, used=200),
    )


def _make_state(*, active_planet_id: int = 100, queue_coords: str = "") -> GameState:
    queues: tuple[QueueJob, ...] = ()
    if queue_coords is not None:
        queues = (
            QueueJob(
                category="research",
                name="Mining technology (Level 14)",
                origin_coords=queue_coords,
                remaining_text="18:01:22:29",
            ),
        )
    return GameState(
        timestamp=1_700_000_000.0,
        universe_id=31,
        user_id=103603,
        nickname="ventkx86",
        active_planet_id=active_planet_id,
        planets=(
            _make_planet(100, "Home Prime", "02:380:04"),
            _make_planet(200, "#PP Planet", "02:380:12"),
        ),
        researches={"r1": 13, "r2": 10},
        research_names={"r1": "Mining technology", "r2": "Energy technology"},
        active_queues=queues,
    )


def _make_action(research_id: int = 1, level: int = 14, name: str = "Mining technology") -> PlannedAction:
    return PlannedAction(
        priority="P1",
        kind="CANCEL_RESEARCH",
        planet_id=100,
        planet_coords="02:380:04",
        target_id=research_id,
        target_name=name,
        target_level=level,
        reason=f"Operator cancel_research {name} L{level}",
        executable_now=True,
    )


def _make_executor(clock: FakeClock, *, dry_run: bool) -> ActionExecutor:
    return ActionExecutor(
        dry_run=dry_run,
        action_delay_range=(0.0, 0.0),
        clock=clock.monotonic,
        sleeper=clock.sleep,
    )


def _default_running_research(*, show_cancel_anchor: bool = True) -> dict[str, object]:
    return {
        "research_id": 1,
        "name": "Mining technology",
        "level": 14,
        "planet_id": 200,
        "planet_name": "#PP Planet",
        "planet_coords": "02:380:12",
        "remaining": "18:01:22:29",
        "progress": "9%",
        "list_id": 18399581,
        "show_cancel_anchor": show_cancel_anchor,
    }


def test_dry_run_switches_via_newplanet_link_and_reports_redacted_cancel_anchor() -> None:
    clock, server, _driver, client = _make_server(
        active_planet_id=100,
        running_research=_default_running_research(show_cancel_anchor=True),
        include_planet_switcher=False,
    )
    state = _make_state(active_planet_id=100, queue_coords="")
    ex = _make_executor(clock, dry_run=True)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is False
    assert res.dry_run is True
    assert res.validated is True
    assert server.action_log == []
    assert server.running_research is not None
    assert server.active_planet_id == 200
    assert res.details is not None
    assert res.details["running"] is True
    assert res.details["matches_expected"] is True
    assert res.details["has_cancel_anchor"] is True
    assert res.details["cancel_text"] == "Cancel"
    cancel_href = str(res.details["cancel_href"] or "")
    assert cancel_href.startswith("javascript:handleAbortRequest(")
    assert "sid=REDACTED" in cancel_href
    assert "raw_secret_sid_value" not in cancel_href
    assert "Mining technology (Level 14)" in str(res.details["row_text"] or "")
    other_hrefs = res.details["other_anchor_hrefs"]
    assert isinstance(other_hrefs, list) and len(other_hrefs) == 2
    assert all("raw_secret_sid_value" not in str(h) for h in other_hrefs)
    assert client.page_limiter.views_last_60s() >= 2


def test_dry_run_uses_state_queue_planet_directly() -> None:
    clock, server, _driver, client = _make_server(
        active_planet_id=100,
        running_research=_default_running_research(show_cancel_anchor=True),
    )
    state = _make_state(active_planet_id=100, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=True)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is False
    assert res.dry_run is True
    assert res.validated is True
    assert server.active_planet_id == 200
    assert res.details is not None
    assert res.details["has_cancel_anchor"] is True


def test_dry_run_reports_missing_cancel_anchor_without_clicking() -> None:
    clock, server, _driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=False),
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=True)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is False
    assert res.dry_run is True
    assert res.validated is True
    assert server.action_log == []
    assert res.details is not None
    assert res.details["has_cancel_anchor"] is False
    assert res.details["cancel_text"] is None
    assert res.details["cancel_href"] is None


@pytest.mark.parametrize("dry_run", [True, False])
def test_wrong_research_stops_and_clicks_nothing(dry_run: bool) -> None:
    clock, server, _driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=dry_run)

    res = ex.execute_action(client, state, _make_action(2, 14, "Energy technology"))

    assert res.executed is False
    assert res.validated is False
    assert "Mining technology" in res.message
    assert "Energy technology" in res.message
    assert server.action_log == []
    assert server.running_research is not None
    assert res.details is not None and res.details["matches_expected"] is False


@pytest.mark.parametrize("dry_run", [True, False])
def test_wrong_level_stops_and_clicks_nothing(dry_run: bool) -> None:
    clock, server, _driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=dry_run)

    res = ex.execute_action(client, state, _make_action(1, 13))

    assert res.executed is False
    assert res.validated is False
    assert "Level 14" in res.message
    assert "Level 13" in res.message
    assert server.action_log == []
    assert server.running_research is not None
    assert res.details is not None and res.details["matches_expected"] is False


def test_live_cancel_accepts_js_confirm_and_clears_research_queue() -> None:
    clock, server, _driver, client = _make_server(
        active_planet_id=100,
        running_research=_default_running_research(show_cancel_anchor=True),
        abort_confirm_mode="confirm",
    )
    state = _make_state(active_planet_id=100, queue_coords="")
    ex = _make_executor(clock, dry_run=False)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is True
    assert res.dry_run is False
    assert res.validated is True
    assert server.running_research is None
    assert len(server.action_log) == 1
    assert server.action_log[0]["action"] == "cancel_research"
    assert res.details is not None
    assert res.details["confirmation_kind"] == "js_confirm"
    assert res.updated_state is not None
    assert all(q.category != "research" for q in res.updated_state.active_queues)


def test_live_cancel_clicks_in_page_confirmation_layer() -> None:
    assert "data-action" in ABORT_CONFIRM_BUTTON_SELECTOR
    clock, server, _driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
        abort_confirm_mode="layer",
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=False)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is True
    assert res.validated is True
    assert server.running_research is None
    assert res.details is not None
    assert res.details["confirmation_kind"] == "in_page_layer"


def test_live_cancel_direct_navigation_without_prompt() -> None:
    clock, server, _driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
        abort_confirm_mode="direct",
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=False)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is True
    assert res.validated is True
    assert server.running_research is None
    assert res.details is not None
    assert res.details["confirmation_kind"] == "direct"


def test_live_cancel_unmatched_layer_stops_and_reports_observed_controls() -> None:
    clock, server, _driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
        abort_confirm_mode="unknown_layer",
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=False)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is False
    assert res.validated is False
    assert server.running_research is not None
    assert server.action_log == []
    assert res.details is not None
    assert res.details["confirmation_kind"] == "unmatched_after_click"
    observed = res.details["observed_after_click"]
    assert isinstance(observed, list) and observed
    assert any("mystery-ok" in str(item) for item in observed)


def test_live_cancel_ambiguous_layer_refuses_to_guess() -> None:
    clock, server, _driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
        abort_confirm_mode="ambiguous_layer",
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=False)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is False
    assert res.validated is False
    assert server.action_log == []
    assert res.details is not None
    assert res.details["confirmation_kind"] == "ambiguous_layer"


def test_live_cancel_does_not_retry_when_research_stays_running() -> None:
    clock, server, _driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
        abort_confirm_mode="confirm",
        cancel_research_fails=True,
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=False)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is False
    assert res.validated is False
    assert len(server.action_log) == 1
    assert "did not clear running research" in res.message
    assert res.details is not None
    assert any("still_running" in str(x) for x in res.details["observed_after_click"])


def test_live_cancel_without_anchor_stops_cleanly() -> None:
    clock, server, _driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=False),
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=False)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is False
    assert res.validated is False
    assert "no cancel anchor" in res.message.lower()
    assert server.action_log == []


@pytest.mark.parametrize("dry_run", [True, False])
def test_no_running_research_stops_cleanly(dry_run: bool) -> None:
    clock, server, _driver, client = _make_server(active_planet_id=200, running_research=None)
    state = _make_state(active_planet_id=200, queue_coords="")
    ex = _make_executor(clock, dry_run=dry_run)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is False
    assert res.dry_run is dry_run
    assert res.validated is dry_run
    assert server.action_log == []
    assert res.details is not None
    assert res.details["running"] is False
    assert res.details["has_cancel_anchor"] is False


def test_cancel_research_propagates_antibot_gate() -> None:
    clock, server, _driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
    )
    server.inject_antibot = "turnstile"
    server.inject_antibot_on_action = "internalResearch"
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=True)

    with pytest.raises(AntiBotChallengeError):
        ex.execute_action(client, state, _make_action(1, 14))


def test_dry_run_returns_redacted_abort_handler_source_and_callees_capped() -> None:
    long_tail = "x" * 7000
    handler_js: dict[str, object] = {
        "where": "top",
        "source": (
            f"function handleAbortRequest(t, u) {{ top.framework.confirm(u + '&sid=raw_secret_sid_value'); /* {long_tail} */ }}"
        ),
        "callees": {
            "top.framework.confirm": f"function confirm(u) {{ var s = 'sid=raw_secret_sid_value'; /* {long_tail} */ }}",
            "showConfirm": "function showConfirm() { return '?sid=raw_secret_sid_value'; }",
            "helper3": "function helper3() { return 3; }",
            "helper4": "function helper4() { return 4; }",
            "helper5": "function helper5() { return 5; }",
            "helper6_dropped": "function helper6() { return 6; }",
        },
    }
    clock, server, _driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
        abort_handler_js=handler_js,
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=True)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is False
    assert res.dry_run is True
    assert res.validated is True
    assert server.action_log == []
    assert res.details is not None
    assert res.details["abort_handler_where"] == "top"
    src = str(res.details["abort_handler_source"] or "")
    assert src.startswith("function handleAbortRequest(")
    assert len(src) <= 6000
    assert "sid=REDACTED" in src
    assert "raw_secret_sid_value" not in src
    callees = res.details["abort_handler_callees"]
    assert isinstance(callees, dict)
    assert len(callees) == 5
    assert "helper6_dropped" not in callees
    assert "top.framework.confirm" in callees
    assert len(callees["top.framework.confirm"]) <= 6000
    assert "sid=REDACTED" in callees["top.framework.confirm"]
    assert all("raw_secret_sid_value" not in str(v) for v in callees.values())


def test_live_cancel_clicks_matching_top_document_confirmation_layer() -> None:
    clock, server, driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
        abort_confirm_mode="top_layer",
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=False)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is True
    assert res.validated is True
    assert server.running_research is None
    assert driver._top_extra_html == []
    assert res.details is not None
    assert res.details["confirmation_kind"] == "in_page_layer"
    assert str(res.details["confirmation_detail"] or "").startswith("[top]")


def test_live_cancel_unmatched_top_document_layer_is_reported_and_left_open() -> None:
    clock, server, driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
        abort_confirm_mode="top_unknown_layer",
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=False)
    t0 = clock.monotonic()

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert clock.monotonic() - t0 >= 5.0
    assert res.executed is False
    assert res.validated is False
    assert server.running_research is not None
    assert server.action_log == []
    # Confirmation layer was left open without closing.
    assert len(driver._top_extra_html) == 1
    assert "stays open in the top document" in res.message.lower()
    assert res.details is not None
    assert res.details["confirmation_kind"] == "unmatched_after_click"
    observed = res.details["observed_after_click"]
    assert isinstance(observed, list) and observed
    assert any(str(item).startswith("[top]") and "top-framework-modal" in str(item) for item in observed)
    assert any(
        str(item).startswith("[top]") and "fw-yes" in str(item) and "sid=REDACTED" in str(item) for item in observed
    )
    assert all("raw_secret_sid_value" not in str(item) for item in observed)


def test_live_cancel_ambiguous_top_layer_is_left_open() -> None:
    clock, server, driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
        abort_confirm_mode="top_ambiguous_layer",
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=False)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is False
    assert res.validated is False
    assert server.action_log == []
    assert len(driver._top_extra_html) == 1
    assert "stays open in the top document" in res.message.lower()
    assert res.details is not None
    assert res.details["confirmation_kind"] == "ambiguous_layer"
    assert all(str(x).startswith("[top]") for x in res.details["observed_after_click"])


def test_live_cancel_reports_layer_in_other_same_origin_frame() -> None:
    clock, server, _driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
        abort_confirm_mode="other_frame_unknown_layer",
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=False)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is False
    assert res.validated is False
    assert server.action_log == []
    assert res.details is not None
    observed = res.details["observed_after_click"]
    assert isinstance(observed, list) and observed
    assert any(
        str(item).startswith("[frame:F_Navi]") and "navi-ok" in str(item) and "sid=REDACTED" in str(item)
        for item in observed
    )
    assert all("raw_secret_sid_value" not in str(item) for item in observed)


def test_dry_run_reports_top_abort_layer_visibility_and_redacted_html() -> None:
    pre_open = (
        '<div id="si.abortwarn" style="display: block;">'
        '<span id="si.abortwarn-span">Cancel research? '
        '<a href="?sid=raw_secret_sid_value" onclick="abortCallback(true)">Yes</a></span></div>'
    )
    clock, server, _driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
        top_abort_layer_html=pre_open,
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=True)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is False
    assert res.dry_run is True
    assert server.action_log == []
    assert res.details is not None
    assert res.details["abort_layer_visible"] is True
    layer_html = str(res.details["abort_layer_html"] or "")
    assert 'id="si.abortwarn"' in layer_html
    assert "sid=REDACTED" in layer_html
    assert "raw_secret_sid_value" not in layer_html
    assert len(layer_html) <= 4000


def test_live_cancel_top_show_confirm_one_yes_one_no_clicks_and_verifies() -> None:
    clock, server, _driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
        abort_confirm_mode="top_show_confirm",
        top_show_confirm=True,
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=False)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is True
    assert res.validated is True
    assert server.running_research is None
    assert len(server.action_log) == 1
    assert server.action_log[0]["action"] == "cancel_research"
    assert res.details is not None
    assert res.details["confirmation_kind"] == "top_abort_layer"
    assert res.details["abort_layer_visible"] is True
    assert res.updated_state is not None
    assert all(q.category != "research" for q in res.updated_state.active_queues)


def test_live_cancel_top_show_confirm_handles_return_false_anchor_idiom() -> None:
    buttons = (
        '<a href="#" onclick="abortCallback(true); return false;">Yes</a>'
        '<a href="#" onclick="abortCallback(false); return false;">No</a>'
    )
    clock, server, _driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
        abort_confirm_mode="top_show_confirm",
        top_show_confirm=True,
        abort_layer_buttons_html=buttons,
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=False)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is True
    assert res.validated is True
    assert server.running_research is None


def test_live_cancel_top_show_confirm_layer_already_displayed_before_click() -> None:
    stale_open = (
        '<div id="si.abortwarn" style="display: block;"><span id="si.abortwarn-span">Old building question</span></div>'
    )
    clock, server, _driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
        abort_confirm_mode="top_show_confirm",
        top_show_confirm=True,
        top_abort_layer_html=stale_open,
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=False)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is True
    assert res.validated is True
    assert server.running_research is None
    assert res.details is not None
    assert res.details["confirmation_kind"] == "top_abort_layer"


def test_live_cancel_top_show_confirm_two_yes_like_buttons_clicks_nothing() -> None:
    buttons = (
        '<button type="button" onclick="abortCallback(true)">Yes</button>'
        '<button type="button" onclick="abortCallback(1)">Confirm</button>'
        '<button type="button" onclick="abortCallback(false)">No</button>'
    )
    clock, server, driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
        abort_confirm_mode="top_show_confirm",
        top_show_confirm=True,
        abort_layer_buttons_html=buttons,
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=False)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is False
    assert res.validated is False
    assert server.running_research is not None
    assert server.action_log == []
    assert "display: block" in driver._top_abort_layer_html
    assert "stays open in the top document" in res.message.lower()
    assert res.details is not None
    assert res.details["confirmation_kind"] == "abort_layer_ambiguous_controls"
    assert 'id="si.abortwarn"' in str(res.details["abort_layer_html"] or "")
    cands = res.details["abort_layer_candidates"]
    assert isinstance(cands, list) and len(cands) == 3


def test_live_cancel_top_show_confirm_refuses_building_question_text() -> None:
    clock, server, driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
        abort_confirm_mode="top_show_confirm",
        top_show_confirm=True,
        abort_layer_question="Do you really want to cancel this building upgrade?",
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=False)

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert res.executed is False
    assert res.validated is False
    assert server.running_research is not None
    assert server.action_log == []
    assert "display: block" in driver._top_abort_layer_html
    assert "research" in res.message.lower()
    assert "stays open in the top document" in res.message.lower()
    assert res.details is not None
    assert res.details["confirmation_kind"] == "abort_layer_question_mismatch"
    assert 'id="si.abortwarn"' in str(res.details["abort_layer_html"] or "")
    assert len(res.details["abort_layer_candidates"]) == 2


def test_live_cancel_top_show_confirm_refuses_when_layer_never_opens() -> None:
    clock, server, _driver, client = _make_server(
        active_planet_id=200,
        running_research=_default_running_research(show_cancel_anchor=True),
        abort_confirm_mode="top_show_confirm",
        top_show_confirm=True,
        abort_layer_never_opens=True,
    )
    state = _make_state(active_planet_id=200, queue_coords="02:380:12")
    ex = _make_executor(clock, dry_run=False)
    t0 = clock.monotonic()

    res = ex.execute_action(client, state, _make_action(1, 14))

    assert clock.monotonic() - t0 >= 5.0
    assert res.executed is False
    assert res.validated is False
    assert server.action_log == []
    assert res.details is not None
    assert res.details["confirmation_kind"] == "abort_layer_not_displayed"
    assert res.details["abort_layer_visible"] is False
