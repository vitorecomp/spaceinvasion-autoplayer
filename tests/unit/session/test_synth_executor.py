"""Unit tests for the Synth network executor (`backend.session.executor.synth`)."""

from __future__ import annotations

import json
from typing import Any

from selenium.webdriver.common.by import By

from backend.core.model import EnergyBalance, GameState, PlanetState, PlannedAction, Resources
from backend.session.executor import ActionExecutor
from backend.session.limiter import PageViewLimiter

_FORBIDDEN_TOKENS = (
    "resetNetwork",
    "btn-reset-all",
    "reset-confirm",
    "upg-confirm",
    "openUpgradeModal",
    "coreup",
    "coredown",
    "core-confirm",
    "openCoreConfirm",
)

_SMALL_NODES = [
    {"id": 0, "name": "root", "parent": [], "children": [1, 10], "grade": 0},
    {"id": 1, "name": "fusion_up", "parent": [0], "children": [2], "grade": 0},
    {"id": 2, "name": "prod_up", "parent": [1], "children": [], "grade": 0},
    {"id": 10, "name": "storage_1_up", "parent": [0], "children": [11], "grade": 0},
    {"id": 11, "name": "res1_up", "parent": [10], "children": [], "grade": 0},
]

_SMALL_ITEMS = {
    "fusion_up": {"descr": "Increase fusion plant energy output by %1.", "category": "colony", "upgrade": {"1": 1}},
    "prod_up": {"descr": "Increase total resource production by %1.", "category": "mine", "upgrade": {"1": 1}},
    "storage_1_up": {"descr": "Increase Pigiron storage capacity by %1.", "category": "colony", "upgrade": {"1": 10}},
    "res1_up": {"descr": "Increase Pigiron production by %1.", "category": "mine", "upgrade": {"1": 1}},
}


def _render_synth_html(
    *,
    skills: list[list[int]],
    points: int,
    used: int,
    free: int,
    energy: int = 4200,
    deleted: bool = False,
) -> str:
    pts_obj = {
        "deleted": deleted,
        "deleteLeft": 259200 if deleted else 0,
        "points": points,
        "used": used,
        "free": free,
    }
    return (
        "<html><body><script>window.SI_TPL=window.SI_TPL||{};"
        f"SI_TPL.synth={{beta:false,sid:'TEST_SID',nodes:{json.dumps(_SMALL_NODES)},"
        f"items:{json.dumps(_SMALL_ITEMS)},skills:{json.dumps(skills)},"
        f"points:{json.dumps(pts_obj)},res:[{energy},0,0,0,0,0]}};"
        "</script><button id='save-path-center'>Save</button></body></html>"
    )


def _sample_state() -> GameState:
    return GameState(
        universe_id=31,
        user_id=103603,
        nickname="tester",
        timestamp=1_700_000_000.0,
        speedup_factor=20.0,
        researches={"r1": 10},
        active_planet_id=101,
        planets=(
            PlanetState(
                planet_id=101,
                name="Prime",
                coords="02:380:12",
                planet_type="normal",
                temperature=10,
                fields_used=120,
                fields_max=250,
                resources=Resources(),
                storage=Resources(pig_iron=1_000_000, metal=1_000_000, kryptonite=1_000_000, spice=1_000_000),
                buildings={"b1": 25, "b2": 20, "b3": 22, "b4": 18, "b5": 25},
                energy=EnergyBalance(produced=6000, used=4000),
            ),
        ),
    )


def _sample_action() -> PlannedAction:
    return PlannedAction(
        priority="P2",
        kind="SYNTH_PLACE_NODES",
        planet_id=101,
        planet_coords="02:380:12",
        target_name="Synth Network",
        reason="Place free Synth nodes",
        executable_now=True,
    )


class _StubButton:
    def __init__(self, stub_client: _StubSynthClient, elem_id: str) -> None:
        self._client = stub_client
        self._id = elem_id

    def click(self) -> None:
        self._client.on_button_click(self._id)


class _StubSynthDriver:
    def __init__(self, client: _StubSynthClient) -> None:
        self._client = client
        self.current_url = "https://w1-spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome"
        self.scripts: list[tuple[str, tuple[Any, ...]]] = []
        self.found_ids: list[str] = []

    @property
    def page_source(self) -> str:
        return self._client.current_html

    def execute_script(self, script: str, *args: Any) -> Any:
        self.scripts.append((script, args))
        return self._client.handle_js(script, args)

    def find_element(self, by: str, value: str) -> _StubButton:
        self.found_ids.append(f"{by}:{value}")
        if by == By.ID and value == "save-path-center":
            return _StubButton(self._client, value)
        raise RuntimeError(f"Unexpected element lookup: {by}={value}")


class _StubSynthClient:
    def __init__(
        self,
        *,
        initial_skills: list[list[int]] | None = None,
        points: int = 2,
        free: int = 2,
        energy: int = 4200,
        deleted: bool = False,
        drop_pending_node: int | None = None,
        fake_active_in_dom: set[int] | None = None,
        post_save_drop_free: bool = True,
        post_save_activate_all: bool = True,
        page_limiter: PageViewLimiter | None = None,
    ) -> None:
        self.skills = list(initial_skills or [])
        self.points = points
        self.used = len(self.skills)
        self.free = free
        self.energy = energy
        self.deleted = deleted
        self.drop_pending_node = drop_pending_node
        self.fake_active_in_dom = set(fake_active_in_dom or ())
        self.post_save_drop_free = post_save_drop_free
        self.post_save_activate_all = post_save_activate_all
        self._virtual_now = 1000.0
        self.page_limiter = page_limiter or PageViewLimiter(
            max_views_per_minute=60,
            min_delay_range=(0.0, 0.0),
            clock=lambda: self._virtual_now,
            sleeper=self._advance_virtual_clock,
        )
        self.timeout = 5.0
        self.max_limiter_wait = 5.0
        self.last_galaxy_coords = None
        self.last_home_daily_bonus_present = None
        self.nav_calls: list[str] = []
        self.clicked_ids: list[str] = []
        self.left_clicked_nodes: list[int] = []
        self.pending_order: list[int] = []
        self.current_html = _render_synth_html(
            skills=self.skills,
            points=self.points,
            used=self.used,
            free=self.free,
            energy=self.energy,
            deleted=self.deleted,
        )
        self.driver = _StubSynthDriver(self)

    def _advance_virtual_clock(self, seconds: float) -> None:
        self._virtual_now += max(0.0, float(seconds)) + 1e-6

    def ensure_in_game(self, *, priority: str = "normal") -> None:
        _ = priority

    def navigate_menu(self, action: str, *, priority: str = "normal") -> str:
        self.page_limiter.acquire(priority=priority, delay_range=(0.0, 0.0))
        self.nav_calls.append(action)
        self.pending_order = []
        return self.current_html

    def _switch_frame(self, frame_id: str) -> None:
        _ = frame_id

    def _mark_frame_navigation(self, frame_id: str) -> str:
        _ = frame_id
        return "tok-1"

    def _wait_frame_ready(
        self, frame_id: str, expected_action: str | None = None, *, nav_token: str | None = None
    ) -> str:
        _ = (frame_id, expected_action, nav_token)
        return self.current_html

    def handle_js(self, script: str, args: tuple[Any, ...]) -> Any:
        # Never allow reset, upgrade, or core scripts.
        for bad in _FORBIDDEN_TOKENS:
            assert bad not in script, f"Forbidden token {bad!r} found in JS: {script}"
        if "preexisting_pending" in script:
            wanted = [int(x) for x in (args[0] if args else ())]
            active = {0} | {int(r[0]) for r in self.skills if r[1] == 1} | self.fake_active_in_dom
            for nid in wanted:
                if nid in active:
                    return {"ok": False, "reason": "already_active_or_root", "node_id": nid}
            return {"ok": True}
        if "path.handleLeftClick(nid)" in script:
            nid = int(args[0])
            self.left_clicked_nodes.append(nid)
            if self.drop_pending_node != nid:
                self.pending_order.append(nid)
            return {"ok": True}
        if "pending_order" in script:
            return {
                "ok": True,
                "pending_order": list(self.pending_order),
                "pending_set": list(self.pending_order),
                "save_ready": len(self.pending_order) > 0,
            }
        if "arguments[0].click()" in script and args:
            args[0].click()
            return None
        return None

    def on_button_click(self, elem_id: str) -> None:
        self.clicked_ids.append(elem_id)
        if elem_id == "save-path-center":
            placed = list(self.pending_order)
            if self.post_save_activate_all:
                for nid in placed:
                    self.skills.append([nid, 1, 0])
            elif placed:
                self.skills.append([placed[0], 1, 0])
            if self.post_save_drop_free:
                self.free = max(0, self.free - len(placed))
                self.used += len(placed)
            self.pending_order = []
            self.current_html = _render_synth_html(
                skills=self.skills,
                points=self.points,
                used=self.used,
                free=self.free,
                energy=self.energy,
                deleted=self.deleted,
            )


def _assert_no_forbidden_actions(client: _StubSynthClient) -> None:
    for script, _ in client.driver.scripts:
        for tok in _FORBIDDEN_TOKENS:
            assert tok not in script
    for fid in client.driver.found_ids:
        assert fid == f"{By.ID}:save-path-center"
    for cid in client.clicked_ids:
        assert cid == "save-path-center"


def test_synth_executor_dry_run_reads_live_page_and_returns_choice_without_clicking() -> None:
    client = _StubSynthClient(points=2, free=2)
    ex = ActionExecutor(
        dry_run=True,
        allow_synth_nodes=False,
        action_delay_range=(0.0, 0.0),
        sleeper=lambda _s: None,
    )
    res = ex.execute_action(client, _sample_state(), _sample_action())
    assert res.executed is False
    assert res.dry_run is True
    assert res.validated is True
    assert client.nav_calls == ["internalSynth"]
    assert client.left_clicked_nodes == []
    assert client.clicked_ids == []
    assert client.page_limiter.views_last_60s() == 1
    info = ex.last_synth_info
    assert info is not None and info["parsed"] is True
    chosen = info["chosen"]
    assert isinstance(chosen, list) and [c["id"] for c in chosen] == [1, 2]
    assert chosen[1]["name"] == "prod_up"
    assert chosen[1]["description"] == "Increase total resource production by 1%."
    assert float(chosen[1]["value"]) > 0.0
    _assert_no_forbidden_actions(client)


def test_synth_executor_live_places_nodes_and_verifies_reload() -> None:
    client = _StubSynthClient(points=2, free=2)
    ex = ActionExecutor(
        dry_run=False,
        allow_synth_nodes=True,
        action_delay_range=(0.0, 0.0),
        sleeper=lambda _s: None,
    )
    res = ex.execute_action(client, _sample_state(), _sample_action())
    assert res.executed is True
    assert res.validated is True
    assert client.nav_calls == ["internalSynth"]
    assert client.left_clicked_nodes == [1, 2]
    assert client.clicked_ids == ["save-path-center"]
    assert client.free == 0
    # 1 view for navigate_menu + 1 paced view for save click
    assert client.page_limiter.views_last_60s() == 2
    info = ex.last_synth_info
    assert info is not None and info["placed"] is True
    assert info["free"] == 0
    assert info["active_ids"] == [1, 2]
    _assert_no_forbidden_actions(client)


def test_synth_executor_pending_list_mismatch_stops_and_saves_nothing() -> None:
    client = _StubSynthClient(points=2, free=2, drop_pending_node=2)
    ex = ActionExecutor(
        dry_run=False,
        allow_synth_nodes=True,
        action_delay_range=(0.0, 0.0),
        sleeper=lambda _s: None,
    )
    res = ex.execute_action(client, _sample_state(), _sample_action())
    assert res.executed is False
    assert res.validated is False
    assert "pending list mismatch" in (res.validation_error or "").lower()
    # Save button was NEVER clicked!
    assert client.clicked_ids == []
    assert client.free == 2
    _assert_no_forbidden_actions(client)


def test_synth_executor_refuses_active_node_before_handle_left_click() -> None:
    # Node 2 is unexpectedly already active in the DOM -> pre-check blocks before any handleLeftClick.
    client = _StubSynthClient(points=2, free=2, fake_active_in_dom={2})
    ex = ActionExecutor(
        dry_run=False,
        allow_synth_nodes=True,
        action_delay_range=(0.0, 0.0),
        sleeper=lambda _s: None,
    )
    res = ex.execute_action(client, _sample_state(), _sample_action())
    assert res.executed is False
    assert res.validated is False
    assert client.left_clicked_nodes == []
    assert client.clicked_ids == []
    _assert_no_forbidden_actions(client)


def test_synth_executor_post_save_verification_failure_does_not_retry() -> None:
    client = _StubSynthClient(points=2, free=2, post_save_drop_free=False)
    ex = ActionExecutor(
        dry_run=False,
        allow_synth_nodes=True,
        action_delay_range=(0.0, 0.0),
        sleeper=lambda _s: None,
    )
    res = ex.execute_action(client, _sample_state(), _sample_action())
    assert res.executed is False
    assert res.validated is False
    assert "verification failed" in (res.validation_error or "").lower()
    assert client.nav_calls == ["internalSynth"]
    assert client.clicked_ids == ["save-path-center"]
    _assert_no_forbidden_actions(client)


def test_synth_executor_reset_active_and_zero_free_and_permission_guard() -> None:
    # Permission guard blocks live execution without touching the browser at all.
    client_guard = _StubSynthClient(points=2, free=2)
    ex_off = ActionExecutor(
        dry_run=False,
        allow_synth_nodes=False,
        action_delay_range=(0.0, 0.0),
        sleeper=lambda _s: None,
    )
    res_off = ex_off.execute_action(client_guard, _sample_state(), _sample_action())
    assert res_off.executed is False
    assert "allow_synth_nodes=true" in res_off.message
    assert client_guard.nav_calls == []

    # Active 72h reset lock refuses without clicking anything.
    client_reset = _StubSynthClient(points=2, free=2, deleted=True)
    ex_on = ActionExecutor(
        dry_run=False,
        allow_synth_nodes=True,
        action_delay_range=(0.0, 0.0),
        sleeper=lambda _s: None,
    )
    res_reset = ex_on.execute_action(client_reset, _sample_state(), _sample_action())
    assert res_reset.executed is False
    assert res_reset.validated is False
    assert client_reset.left_clicked_nodes == []
    assert client_reset.clicked_ids == []

    # Zero free points succeeds cleanly as a daily check with zero clicks.
    client_zero = _StubSynthClient(initial_skills=[[1, 1, 0], [2, 1, 0]], points=2, free=0)
    res_zero = ex_on.execute_action(client_zero, _sample_state(), _sample_action())
    assert res_zero.executed is False
    assert res_zero.validated is True
    assert client_zero.left_clicked_nodes == []
    assert client_zero.clicked_ids == []
    _assert_no_forbidden_actions(client_zero)
