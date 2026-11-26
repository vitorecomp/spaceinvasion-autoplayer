"""Tests for speed-universe pacing, batched builds, suppressed mid-build refreshes, scaled raids/transports, and RETRO parity."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import pytest

import backend.planner.heuristics  # noqa: F401
from backend.core.config import StrategyConfig
from backend.core.model import (
    BuildingOffer,
    EnergyBalance,
    GameState,
    PlanetState,
    PlannedAction,
    QueueJob,
    Resources,
)
from backend.core.universe_profile import (
    SPEED_UNIVERSE_PROFILE,
    is_speed_universe_profile,
    resolve_universe_profile,
)
from backend.planner.heuristics import plan_actions
from backend.planner.opening.problem import (
    OpeningColonySpec,
    build_opening_simulator,
)
from backend.planner.opening.search import build_cold_start_spec
from backend.planner.opening.strategy import OpeningPolicy, run_opening_simulation
from backend.runtime.commander import (
    BotControlSnapshot,
    LoopRuntimeState,
    compute_next_wakeup_seconds,
    execute_tick_batch,
    should_fetch_buildings,
    should_refresh_buildings_for_wait,
)
from backend.session.executor import ActionExecutor
from backend.session.limiter import PageViewLimiter
from tests.unit.test_universe_profile import make_speed_universe_state


def _make_buildings_html(planet_id: int, bids: Sequence[int]) -> str:
    cards = [
        f'<div class="build-card b-{bid}">'
        f'<a href="indexInternal.es?action=internalDetail&type=building&id={bid}">B{bid}</a>'
        f" Required: 100 Pig iron 50 Metal "
        f'<a class="bau" href="indexInternal.es?action=internalBuildItem&buildingID={bid}&sid=test">'
        f"Build level 2</a></div>"
        for bid in bids
    ]
    opts = f'<option value="indexInternal.es?action=internalBuildings&newPlanet={planet_id}" selected>HW</option>'
    return (
        f'<html><body><form name="fselect"><select name="planet">{opts}</select></form>{"".join(cards)}</body></html>'
    )


@dataclass
class _FakeElement:
    href: str
    on_click: Any

    def click(self) -> None:
        self.on_click(self.href)

    def clear(self) -> None:
        pass

    def send_keys(self, value: str) -> None:
        del value

    def get_attribute(self, name: str) -> str | None:
        return self.href if name == "href" else None

    def is_displayed(self) -> bool:
        return True


class _FakeDriver:
    def __init__(self, page_html: str, on_build_click: Any) -> None:
        self.current_url = "https://uni99.spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome&sid=test"
        self.page_source = page_html
        self._on_build_click = on_build_click

    def execute_script(self, script: str, *args: object) -> object:
        del args
        if "location.href" in script:
            return self.current_url
        return None

    def find_element(self, by: str, value: str) -> _FakeElement:
        del by
        for bid in (1, 2, 3, 4, 5):
            if f"buildingID={bid}" in value:
                return _FakeElement(
                    href=f"indexInternal.es?action=internalBuildItem&buildingID={bid}&sid=test",
                    on_click=self._on_build_click,
                )
        raise AssertionError(f"Unexpected selector: {value}")

    def find_elements(self, by: str, value: str) -> list[_FakeElement]:
        del by, value
        return []


class _FakeBuildBrowserClient:
    def __init__(self, state: GameState, bids: Sequence[int]) -> None:
        self.state = state
        self.page_limiter = PageViewLimiter(
            min_delay_range=(0.0, 0.0),
            max_views_per_minute=500,
            clock=lambda: 1000.0,
            sleeper=lambda _s: None,
        )
        self.timeout = 10.0
        self.max_limiter_wait = 1.0
        self.last_galaxy_coords: tuple[int, int] | None = None
        self.last_home_daily_bonus_present: bool | None = None
        self.navigate_menu_calls: list[str] = []
        self._initial_html = _make_buildings_html(state.active_planet_id, bids)
        self.driver = _FakeDriver("<html></html>", self._handle_build_click)

    def _handle_build_click(self, href: str) -> None:
        self.driver.current_url = f"https://uni99.spaceinvasion.bitmeup.com/{href}"
        self.driver.page_source = self._initial_html

    def ensure_in_game(self, *, priority: str = "normal") -> None:
        del priority

    def navigate_menu(self, action: str, *, priority: str = "normal") -> str:
        del priority
        self.navigate_menu_calls.append(action)
        self.driver.current_url = f"https://uni99.spaceinvasion.bitmeup.com/indexInternal.es?action={action}&sid=test"
        self.driver.page_source = self._initial_html
        return self._initial_html

    def _switch_frame(self, frame_id: str) -> None:
        del frame_id

    def _mark_frame_navigation(self, frame_id: str) -> str:
        del frame_id
        return "nav-1"

    def _wait_frame_ready(
        self, frame_id: str, *, expected_action: str | None = None, nav_token: str | None = None
    ) -> str:
        del frame_id, expected_action, nav_token
        return self.driver.page_source

    def read_planets_overview(self, *, refresh: bool = True) -> GameState:
        del refresh
        return self.state

    def read_menu_status(self) -> tuple[dict[str, int], int | None, int | None]:
        return ({}, 1000, 1)


def _make_commander_state(*, speed: float) -> GameState:
    offers = tuple(
        BuildingOffer(
            building_id=bid,
            name=f"Building {bid}",
            current_level=1,
            target_level=2,
            cost=Resources(100, 50, 0, 0),
            can_build=True,
            status_text="Build level 2",
        )
        for bid in (1, 2, 3, 4, 5)
    )
    hw = PlanetState(
        planet_id=101,
        name="HW",
        coords="01:050:08",
        planet_type="normal",
        temperature=30,
        fields_used=10,
        fields_max=300,
        resources=Resources(500_000, 500_000, 500_000, 500_000),
        storage=Resources(2_000_000, 2_000_000, 2_000_000, 2_000_000),
        energy=EnergyBalance(produced=500, used=100),
        buildings={"b1": 1, "b2": 1, "b3": 1, "b4": 1, "b5": 1},
        building_offers=offers,
    )
    return GameState(
        universe_id=99 if speed > 1.0 else 31,
        user_id=7,
        nickname="Pilot",
        timestamp=1_795_000_000.0,
        planets=(hw,),
        active_planet_id=101,
        speedup_factor=speed,
        raid_stats={"universe_status": {"universe_speed": speed, "fleet_speed_factor": 100.0 if speed > 1.0 else 1.0}},
    )


class _FakeCommanderApi:
    def __init__(self, state: GameState) -> None:
        self.state = state
        self.commands: list[dict[str, object]] = []

    def send_command(self, payload: Mapping[str, object]) -> dict[str, object]:
        self.commands.append(dict(payload))
        return {"ok": True, "executed": True, "dry_run": False, "command": payload.get("command")}

    def get_state(self, *, include_buildings: bool = True) -> GameState:
        del include_buildings
        return self.state


def test_batch_build_clicks_and_retro_single_click(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPACEINVASION_UNIVERSE_PROFILE", raising=False)

    speed_st = _make_commander_state(speed=400.0)
    assert resolve_universe_profile(state=speed_st).build_batch_depth == 5
    retro_st = _make_commander_state(speed=1.0)
    assert resolve_universe_profile(state=retro_st).build_batch_depth == 1

    speed_client = _FakeBuildBrowserClient(speed_st, (1, 2, 3))
    speed_exec = ActionExecutor(dry_run=False, action_delay_range=(0.0, 0.0), sleeper=lambda _s: None)
    for bid in (1, 2, 3):
        act = PlannedAction(
            priority="P1",
            kind="BUILD",
            planet_id=101,
            planet_coords="01:050:08",
            target_name=f"B{bid}",
            reason="batch test",
            target_id=bid,
            target_level=2,
            cost=Resources(100, 50, 0, 0),
            executable_now=True,
        )
        res = speed_exec.execute_action(speed_client, speed_st, act)
        assert res.executed is True
    assert speed_client.navigate_menu_calls == ["internalBuildings"]

    retro_client = _FakeBuildBrowserClient(retro_st, (1, 2))
    retro_exec = ActionExecutor(dry_run=False, action_delay_range=(0.0, 0.0), sleeper=lambda _s: None)
    for bid in (1, 2):
        act = PlannedAction(
            priority="P1",
            kind="BUILD",
            planet_id=101,
            planet_coords="01:050:08",
            target_name=f"B{bid}",
            reason="retro test",
            target_id=bid,
            target_level=2,
            cost=Resources(100, 50, 0, 0),
            executable_now=True,
        )
        res = retro_exec.execute_action(retro_client, retro_st, act)
        assert res.executed is True
    assert retro_client.navigate_menu_calls == ["internalBuildings", "internalBuildings"]

    p102 = PlanetState(
        planet_id=102,
        name="Colony",
        coords="01:050:09",
        planet_type="normal",
        temperature=25,
        fields_used=5,
        fields_max=300,
        resources=Resources(500_000, 500_000, 500_000, 500_000),
        storage=Resources(2_000_000, 2_000_000, 2_000_000, 2_000_000),
        energy=EnergyBalance(produced=500, used=100),
        buildings={"b1": 1},
    )
    two_planet_speed = GameState(**{**speed_st.__dict__, "planets": (speed_st.planets[0], p102)})
    two_planet_retro = GameState(**{**retro_st.__dict__, "planets": (retro_st.planets[0], p102)})

    actions = [
        PlannedAction(
            priority="P1",
            kind="BUILD",
            planet_id=102,
            planet_coords="01:050:09",
            target_name="C1",
            reason="batch",
            target_id=1,
            target_level=2,
            cost=Resources(100, 50, 0, 0),
            executable_now=True,
        ),
        *[
            PlannedAction(
                priority="P2",
                kind="BUILD",
                planet_id=101,
                planet_coords="01:050:08",
                target_name=f"B{bid}",
                reason="batch",
                target_id=bid,
                target_level=2,
                cost=Resources(100, 50, 0, 0),
                executable_now=True,
            )
            for bid in (1, 2, 3, 4, 5)
        ],
    ]
    cfg = StrategyConfig(allow_multi_planet=True, tick_build_streak_max=2)
    speed_api = _FakeCommanderApi(two_planet_speed)
    _st, _rem, _act, _res, outcomes_speed, _after = execute_tick_batch(
        speed_api,
        two_planet_speed,
        list(actions),
        None,
        live=True,
        max_actions=2,
        cfg=cfg,
        is_ai_planner=False,
        active_fsc={},
        recompute=lambda _s, _mq: list(actions),
    )
    assert len(outcomes_speed) == 6

    retro_api = _FakeCommanderApi(two_planet_retro)
    _st2, _rem2, _act2, _res2, outcomes_retro, _after2 = execute_tick_batch(
        retro_api,
        two_planet_retro,
        list(actions),
        None,
        live=True,
        max_actions=2,
        cfg=cfg,
        is_ai_planner=False,
        active_fsc={},
        recompute=lambda _s, _mq: list(actions),
    )
    assert len(outcomes_retro) == 2


def test_no_mid_build_refresh_under_60s_and_wakeup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPACEINVASION_UNIVERSE_PROFILE", raising=False)
    wait_act = PlannedAction(
        priority="P2",
        kind="WAIT_RESOURCES",
        planet_id=101,
        planet_coords="01:050:08",
        target_name="Pig iron mine",
        reason="waiting",
        target_id=1,
        target_level=2,
        cost=Resources(100, 0, 0, 0),
        executable_now=False,
        wait_seconds=20.0,
    )

    short_job = QueueJob(category="building", name="Blast furnace 2", remaining_text="00:00:35", remaining_seconds=35.0)
    long_job = QueueJob(category="building", name="Blast furnace 3", remaining_text="00:02:10", remaining_seconds=130.0)

    sp_short = make_speed_universe_state()
    sp_short = GameState(
        **{
            **sp_short.__dict__,
            "active_queues": (short_job,),
            "planets": (PlanetState(**{**sp_short.planets[0].__dict__, "building_offers": ()}),),
        }
    )
    assert should_refresh_buildings_for_wait(sp_short, [wait_act]) is False

    sp_long = GameState(**{**sp_short.__dict__, "active_queues": (long_job,)})
    assert should_refresh_buildings_for_wait(sp_long, [wait_act]) is True

    retro_base = _make_commander_state(speed=1.0)
    retro_short = GameState(
        **{
            **retro_base.__dict__,
            "active_queues": (short_job,),
            "planets": (PlanetState(**{**retro_base.planets[0].__dict__, "building_offers": ()}),),
        }
    )
    assert should_refresh_buildings_for_wait(retro_short, [wait_act]) is True

    snap = BotControlSnapshot(paused=False)
    rt_speed = LoopRuntimeState(
        last_full_buildings_at=100.0,
        last_speed_pace_active=True,
        last_min_build_queue_rem_s=35.0,
    )
    assert should_fetch_buildings(snap, rt_speed, now_mono=800.0) is False
    rt_retro = LoopRuntimeState(
        last_full_buildings_at=100.0,
        last_speed_pace_active=False,
        last_min_build_queue_rem_s=35.0,
    )
    assert should_fetch_buildings(snap, rt_retro, now_mono=800.0) is True

    ws_speed_short, wr_speed_short = compute_next_wakeup_seconds(sp_short, None, min_interval_s=5.0, max_idle_s=900.0)
    assert ws_speed_short == pytest.approx(37.0)
    assert "building queue completion" in wr_speed_short

    ws_speed_long, _ = compute_next_wakeup_seconds(sp_long, None, min_interval_s=5.0, max_idle_s=900.0)
    assert ws_speed_long > 60.0

    ws_retro_short, _ = compute_next_wakeup_seconds(retro_short, None, min_interval_s=5.0, max_idle_s=900.0)
    assert ws_retro_short > 60.0


def test_speed_scaled_raid_and_transport_thresholds_and_retro_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPACEINVASION_UNIVERSE_PROFILE", raising=False)
    cfg = StrategyConfig(
        allow_raids=True,
        allow_transport=True,
        raid_min_loot_spice_eq=1_500.0,
        attack_min_res_per_hour=500.0,
    )

    micro_target = (
        {
            "coords": "01:050:12",
            "name": "TinyFarm",
            "owner": "InactivePlayer",
            "status_color": "yellow",
            "spied_ts": 1_795_000_000.0,
            "resources": {"pig_iron": 6_000, "metal": 4_000, "kryptonite": 4_000, "spice": 2_000},
            "ships": {},
            "defense": {},
            "scanned_ships": True,
        },
    )
    donor = PlanetState(
        planet_id=101,
        name="Donor",
        coords="01:050:08",
        planet_type="normal",
        temperature=30,
        fields_used=20,
        fields_max=300,
        resources=Resources(2_000, 0, 0, 0),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 100),
        buildings={"b1": 10, "b2": 10, "b3": 10, "b4": 10, "b5": 10, "b9": 6, "b10": 6},
        ships={"s1": 20, "s2": 30, "s3": 30, "s4": 30},
    )
    dest = PlanetState(
        planet_id=102,
        name="Dest",
        coords="01:050:09",
        planet_type="normal",
        temperature=25,
        fields_used=20,
        fields_max=300,
        resources=Resources(10_000, 50_000, 50_000, 50_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(500, 100),
        buildings={"b1": 12, "b2": 12, "b3": 12, "b4": 12, "b5": 12, "b7": 10, "b8": 8, "b9": 8, "b10": 8},
        building_offers=(
            BuildingOffer(
                building_id=1,
                name="Pig iron mine",
                current_level=12,
                target_level=13,
                cost=Resources(10_961, 0, 3_513, 0),
                can_build=False,
                status_text="Not enough resources",
            ),
        ),
    )

    speed_st = GameState(
        universe_id=99,
        user_id=7,
        nickname="SpeedPilot",
        timestamp=1_795_000_000.0,
        planets=(donor, dest),
        active_planet_id=101,
        researches={"r4": 8, "r5": 5},
        speedup_factor=400.0,
        raid_targets=micro_target,
        raid_stats={"universe_status": {"universe_speed": 400.0, "fleet_speed_factor": 100.0}},
    )
    retro_20x_st = GameState(
        universe_id=1,
        user_id=7,
        nickname="RetroPilot",
        timestamp=1_795_000_000.0,
        planets=(donor, dest),
        active_planet_id=101,
        researches={"r4": 8, "r5": 5},
        speedup_factor=20.0,
        raid_targets=micro_target,
        raid_stats={"universe_status": {"universe_speed": 20.0, "fleet_speed_factor": 1.0}},
    )
    assert is_speed_universe_profile(state=speed_st) is True
    assert is_speed_universe_profile(state=retro_20x_st) is False
    assert resolve_universe_profile(state=retro_20x_st).build_batch_depth == 1

    speed_acts = plan_actions(speed_st, config=cfg, now_ts=1_795_000_000.0)
    retro_acts = plan_actions(retro_20x_st, config=cfg, now_ts=1_795_000_000.0)

    assert any(a.kind == "ATTACK" for a in retro_acts)
    assert not any(a.kind == "ATTACK" for a in speed_acts)
    assert any(a.kind == "TRANSPORT" for a in retro_acts)
    assert not any(a.kind == "TRANSPORT" for a in speed_acts)


def test_speed_opening_24h_page_budget_under_3000() -> None:
    base_spec = build_cold_start_spec(
        max_planets=10,
        speedup_factor=400.0,
        tries_per_colony=1.0,
        horizon_hours=24.0,
        engine_colonies=0,
    )
    colonies = tuple(
        OpeningColonySpec(
            coords=f"01:{50 + (idx // 3):03d}:{(idx % 3) + 5:02d}",
            temperature_c=col.temperature_c,
            fields_max=320,
            attempts=1.0,
            target_levels=col.target_levels,
        )
        for idx, col in enumerate(base_spec.colonies)
    )
    spec = replace(
        base_spec,
        homeworld_coords="01:050:01",
        homeworld_fields_max=300,
        colonies=colonies,
        attack_income={"pig_iron": 100_000.0, "metal": 100_000.0, "kryptonite": 100_000.0, "spice": 60_000.0},
        colony_founding_base_hours=180.0 / 3600.0,
        wave_reroll_lag_hours=180.0 / 3600.0,
        inter_planet_travel_hours=180.0 / 3600.0,
    )
    sim, prob = build_opening_simulator(spec)
    steps = prob["steps"]
    pol = OpeningPolicy(
        name="sp_e0_m12_w4",
        hw_mines_pre_r4=12,
        hw_b7_pre_col=6,
        hw_b8_pre_r4=4,
        hw_b9_pre_col=4,
        hw_b10_pre_col=4,
        hw_mine_cap=18,
        hw_b4_cap=10,
        col_mine_bootstrap=10,
        col_b4_target=6,
        col_b7_target=3,
        engine_colonies=0,
        wave1_colonies=4,
    )
    res = run_opening_simulation(sim, prob, spec, pol)
    assert res.founded_count == 10
    assert res.t_planet_cap_h is not None and res.t_planet_cap_h < 2.0

    builds_by_planet: dict[int, list[float]] = {}
    n_research = n_colonize = n_ships = 0
    for i, st in enumerate(steps):
        if sim.end[i] is None:
            continue
        kind = str(st.get("kind") or "")
        if kind == "build":
            builds_by_planet.setdefault(int(st.get("planet") or 0), []).append(float(sim.start[i]))
        elif kind == "research":
            n_research += 1
        elif kind == "colonize":
            n_colonize += 1
        elif kind == "ships":
            n_ships += 1

    depth = SPEED_UNIVERSE_PROFILE.build_batch_depth
    assert depth == 5
    nav_visits = clicks = 0
    for times in builds_by_planet.values():
        cur_batch = 0
        batch_t = -999.0
        for t in sorted(times):
            if cur_batch == 0 or cur_batch >= depth or (t - batch_t) * 3600.0 > 60.0:
                nav_visits += 1
                cur_batch = 1
                batch_t = t
            else:
                cur_batch += 1
            clicks += 1

    total_pages = nav_visits + clicks + (n_research * 2) + ((n_colonize + n_ships) * 3) + 288 + 360 + 20
    assert total_pages <= 3000
