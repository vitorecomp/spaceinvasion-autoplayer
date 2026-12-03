"""End-to-end offline tests for live Event Planet (`#flight-event`) flights and special glowing rubble."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from backend.combat.target_discovery import rank_and_filter_raid_targets
from backend.core.action_priority import ai_tick_rank_key
from backend.core.config import StrategyConfig
from backend.core.event_rules import EVENT_TREASURE_CHESTS
from backend.core.full_events import (
    full_events_sort_override,
    has_active_fleet_special_event,
)
from backend.core.model import (
    EnergyBalance,
    FleetAlert,
    GameState,
    PlannedAction,
    PlanetState,
    QueueJob,
    Resources,
)
from backend.db.repos import GalaxySlotInput
from backend.db.store import DatabaseStore
from backend.parsing.galaxy import parse_galaxy_system_html
from backend.parsing.models import GalaxySlot
from backend.planner.heuristics import plan_actions
from backend.runtime.api.handlers import build_command_registry
from backend.runtime.bridge import GameApiBridge
from backend.runtime.bridge._event_planet_hunt import (
    EVENT_PLANET_HUNT_HOME_MAX_AGE_MINUTES,
    is_event_planet_hunt_active,
    is_event_planet_hunt_debris_bypass,
)
from backend.runtime.bridge._event_planets import (
    EVENT_FLIGHT_ALREADY_VISITED_COOLDOWN_S,
    EVENT_FLIGHT_DEFAULT_COOLDOWN_S,
    apply_event_planet_fields_to_item,
    count_ready_event_planets_for_ctx,
    inject_event_planet_rows,
    record_event_flight_outcome,
    summarize_event_planets_for_ctx,
    sync_event_planets_for_ctx,
)
from backend.runtime.bridge._exec_preflight_cache import (
    lookup_cached_system_slot,
    sync_live_debris_slot_to_runtime,
)
from backend.runtime.bridge._sweep_format import sweep_debris_backlog_status_for_ctx
from backend.runtime.bridge._sweep_need import (
    check_auto_sweep_blocked_locked,
    galaxy_block_max_age_seconds,
    select_stale_home_systems_locked,
)
from backend.runtime.bridge._sweep_worker import choose_worker_sweep_mode_locked, pick_due_worker_sweep_mode_locked
from backend.runtime.bridge._targeted_spacia_guard import galaxy_scan_config_key
from backend.runtime.commander.payloads import action_to_command_payload
from backend.session.client._galaxy_event import dispatch_galaxy_event_via_ui
from backend.session.client._galaxy_event_dom import html_has_fresh_system_json, inspect_event_dom_snapshot
from backend.session.client._state import ClientSessionState
from backend.session.client.guards import PageGuardChecker
from backend.session.executor import ActionExecutor, ExecutionResult
from backend.session.limiter import PageViewLimiter


def _make_planet(
    planet_id: int = 101,
    coords: str = "02:380:01",
    *,
    ships: dict[str, int] | None = None,
    buildings: dict[str, int] | None = None,
    planet_type: str = "normal",
) -> PlanetState:
    return PlanetState(
        planet_id=planet_id,
        name=f"Colony {planet_id}",
        coords=coords,
        planet_type=planet_type,
        temperature=20,
        fields_used=50,
        fields_max=300,
        resources=Resources(pig_iron=500_000, metal=500_000, kryptonite=500_000, spice=500_000),
        storage=Resources(pig_iron=10_000_000, metal=10_000_000, kryptonite=10_000_000, spice=10_000_000),
        energy=EnergyBalance(800, 200),
        buildings=dict(buildings or {"b1": 20, "b2": 20, "b3": 20, "b4": 20, "b6": 20, "b8": 10, "b9": 10, "b12": 12}),
        ships=dict(ships or {"s10": 10, "s11": 200, "s3": 100}),
    )


def _make_state(
    now_ts: float,
    *,
    planets: tuple[PlanetState, ...] | None = None,
    raid_targets: tuple[dict[str, object], ...] = (),
    raid_stats: dict[str, object] | None = None,
    active_queues: tuple[QueueJob, ...] = (),
    fleet_alerts: tuple[FleetAlert, ...] = (),
) -> GameState:
    pls = planets if planets is not None else (_make_planet(),)
    rs = dict(raid_stats or {})
    rs.setdefault("fleet_slot_limits", {str(p.planet_id): 10 for p in pls})
    return GameState(
        universe_id=31,
        user_id=1,
        nickname="Hero",
        active_planet_id=pls[0].planet_id,
        planets=pls,
        researches={"r4": 8, "r5": 8, "r6": 10, "r7": 8, "r12": 6},
        raid_targets=raid_targets,
        raid_stats=rs,
        active_queues=active_queues,
        fleet_alerts=fleet_alerts,
        timestamp=now_ts,
    )


def test_treasure_hunt_recency_guard_and_event_flight_sort_order() -> None:
    """`treasure_hunt.weekly_max` respects the 14d recency window; `EVENT_FLIGHT` and special rubble sort first."""
    now_ts = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    stale_rs = {
        "christmas_event": {
            "gifts_seen_ts": now_ts - (20.0 * 86400.0),
            "shop_last_seen_ts": 0.0,
            "treasure_hunt": {"weekly_max": 100, "weekly_collected": 12},
        }
    }
    assert has_active_fleet_special_event(stale_rs, now_ts=now_ts) is False

    fresh_rs = {
        "christmas_event": {
            "gifts_seen_ts": 0.0,
            "shop_last_seen_ts": now_ts - 600.0,
            "treasure_hunt": {"weekly_max": 100, "weekly_collected": 12},
        }
    }
    assert has_active_fleet_special_event(fresh_rs, now_ts=now_ts) is True

    no_ts_rs = {
        "christmas_event": {
            "gifts_seen_ts": 0.0,
            "shop_last_seen_ts": 0.0,
            "treasure_hunt": {"weekly_max": 100, "weekly_collected": 0},
        }
    }
    assert has_active_fleet_special_event(no_ts_rs, now_ts=now_ts) is True

    state = _make_state(now_ts, raid_stats={"christmas_event": {"gifts_seen_ts": now_ts - 60.0}})
    p1_col_esc = PlannedAction(
        priority="P1",
        kind="STATION",
        planet_id=101,
        planet_coords="02:380:01",
        target_name="Colony 02:380:02",
        reason="[Colony escape reserve] station 5 s3",
        executable_now=True,
    )
    ev_flight = PlannedAction(
        priority="P1",
        kind="EVENT_FLIGHT",
        planet_id=101,
        planet_coords="02:380:01",
        target_id=10,
        target_level=1,
        target_name="02:380:04 (Event Planet)",
        reason="Santa/Event flight: Send 1x Spy probe (s10) to event planet 02:380:04",
        executable_now=True,
    )
    special_rec = PlannedAction(
        priority="P2",
        kind="RECYCLE",
        planet_id=101,
        planet_coords="02:380:01",
        target_name="02:380:03",
        reason="Special event rubble: Harvest debris (100,000 res/h)",
        executable_now=True,
    )
    ordinary_rec = PlannedAction(
        priority="P2",
        kind="RECYCLE",
        planet_id=101,
        planet_coords="02:380:01",
        target_name="02:380:05",
        reason="Harvest debris (900,000 res/h)",
        executable_now=True,
    )
    ov_esc = full_events_sort_override(p1_col_esc, state=state, now_ts=now_ts)
    ov_ev = full_events_sort_override(ev_flight, state=state, now_ts=now_ts)
    ov_sp = full_events_sort_override(special_rec, state=state, now_ts=now_ts)
    ov_ord = full_events_sort_override(ordinary_rec, state=state, now_ts=now_ts)
    assert ov_esc is not None and ov_ev is not None and ov_sp is not None and ov_ord is not None
    assert ov_esc < ov_ev < ov_sp < ov_ord

    k_esc = ai_tick_rank_key(p1_col_esc, set(), state=state, full_events_mode=True)
    k_ev = ai_tick_rank_key(ev_flight, set(), state=state, full_events_mode=True)
    k_sp = ai_tick_rank_key(special_rec, set(), state=state, full_events_mode=True)
    k_ord = ai_tick_rank_key(ordinary_rec, set(), state=state, full_events_mode=True)
    assert k_esc < k_ev < k_sp < k_ord


def test_parse_galaxy_event_planet_and_special_rubble_json_and_dom() -> None:
    """Parser detects `isEventPlanet`, `planet_7*.gif`, 5th rubblefield flag `>= 2`, and `rubble-glow-special`."""
    payload = {
        "gal": 2,
        "sun": 380,
        "planets": {
            "3": {
                "isEventPlanet": False,
                "id": 12467,
                "position": 3,
                "coords": "02:380:03",
                "name": "NormalColony",
                "image": "/img/planet/planet_12_small.gif",
                "uid": 999,
                "user": {"name": "YellowGuy", "inactiv": 1},
                "rubblefield": [120000, 100000, 80000, 50000, 2],
            },
            "4": {
                "isEventPlanet": True,
                "id": 12468,
                "position": 4,
                "coords": "02:380:04",
                "name": "",
                "image": "/img/planet/planet_71_small.gif",
                "uid": 0,
                "user": False,
                "rubblefield": [6364267, 5832260, 4811446, 5341208, 2],
                "colonize": [100, 280, 0],
            },
            "5": {
                "isEventPlanet": False,
                "id": 12469,
                "position": 5,
                "coords": "02:380:05",
                "name": "OrdinaryDebris",
                "image": "/img/planet/planet_14_small.gif",
                "uid": 1001,
                "user": {"name": "OtherGuy", "inactiv": 1},
                "rubblefield": [50000, 50000, 50000, 50000, 1],
            },
        },
    }
    html = f"""
    <html><body>
      <textarea id="json-element">{json.dumps(payload)}</textarea>
      <div id="galaxy-bar"></div>
    </body></html>
    """
    slots = {s.position: s for s in parse_galaxy_system_html(html, galaxy=2, system=380)}
    assert slots[4].is_event_planet is True
    assert slots[4].event_planet_image == "/img/planet/planet_71_small.gif"
    assert slots[4].status_color == "free"
    assert slots[4].has_debris is True
    assert slots[4].is_special_rubble is True
    assert slots[4].debris_pig_iron == 6364267

    assert slots[3].is_event_planet is False
    assert slots[3].has_debris is True
    assert slots[3].is_special_rubble is True

    assert slots[5].is_event_planet is False
    assert slots[5].has_debris is True
    assert slots[5].is_special_rubble is False

    dom_only_html = """
    <html><body>
      <table>
        <tr id="slot-4">
          <td>4</td>
          <td><img src="/img/planet/planet_72_small.gif" /></td>
          <td></td>
          <td></td>
          <td><div class="rubble-glow-special"></div></td>
        </tr>
        <tr id="slot-6">
          <td>6</td>
          <td><img src="/img/planet/planet_05_small.gif" /></td>
          <td></td>
          <td></td>
          <td><div class="rubble-glow-special" style="display: none;"></div></td>
        </tr>
      </table>
    </body></html>
    """
    dom_slots = {s.position: s for s in parse_galaxy_system_html(dom_only_html, galaxy=2, system=380)}
    assert dom_slots[4].is_event_planet is True
    assert dom_slots[4].event_planet_image == "/img/planet/planet_72_small.gif"
    assert dom_slots[4].is_special_rubble is True
    assert dom_slots[6].is_event_planet is False
    assert dom_slots[6].is_special_rubble is False


def test_db_event_planets_sync_cooldown_preserve_debris_clear_and_prune(pg_dsn: str) -> None:
    """DB meta sync upserts event/special slots, preserves cooldowns, clears special rubble on harvest, and prunes >48h."""
    store = DatabaseStore.from_dsn(pg_dsn)
    t0 = 1_764_700_000.0
    slots_v1 = [
        GalaxySlotInput(
            coords="02:380:04",
            position=4,
            planet_name="",
            owner="",
            status_color="free",
            has_debris=True,
            debris_pig_iron=6_000_000,
            debris_metal=5_000_000,
            debris_kryptonite=4_000_000,
            debris_spice=5_000_000,
            is_event_planet=True,
            event_planet_image="/img/planet/planet_71_small.gif",
            is_special_rubble=True,
        ),
        GalaxySlotInput(
            coords="02:380:03",
            position=3,
            planet_name="SpecialDebrisOnly",
            owner="YellowGuy",
            status_color="yellow",
            has_debris=True,
            debris_pig_iron=100_000,
            debris_metal=100_000,
            debris_kryptonite=100_000,
            debris_spice=100_000,
            is_event_planet=False,
            is_special_rubble=True,
        ),
    ]
    with store.repositories() as repos:
        repos.galaxy.record_system_scan(2, 380, slots=slots_v1, ts=t0, sync_spy_targets=True)
        meta1 = repos.settings.get_meta_json("event_planets_state")
        assert isinstance(meta1, dict)
        assert meta1["02:380:04"]["is_event_planet"] is True
        assert meta1["02:380:04"]["is_special_rubble"] is True
        assert meta1["02:380:03"]["is_event_planet"] is False
        assert meta1["02:380:03"]["is_special_rubble"] is True

        # Seed a launch cooldown and verify re-scan preserves it
        meta1["02:380:04"]["last_launched_ts"] = t0 + 10.0
        meta1["02:380:04"]["cooldown_until_ts"] = t0 + 600.0
        repos.settings.upsert_meta_json("event_planets_state", meta1, ts=t0 + 10.0)

        repos.galaxy.record_system_scan(2, 380, slots=slots_v1, ts=t0 + 60.0, sync_spy_targets=False)
        meta2 = repos.settings.get_meta_json("event_planets_state")
        assert isinstance(meta2, dict)
        assert meta2["02:380:04"]["cooldown_until_ts"] == t0 + 600.0

        # Clearing debris clears is_special_rubble on 02:380:03 (removes entry) and keeps 02:380:04 event planet
        repos.intel.set_target_debris("02:380:03", has_debris=False)
        repos.intel.set_target_debris("02:380:04", has_debris=False)
        meta3 = repos.settings.get_meta_json("event_planets_state")
        assert isinstance(meta3, dict)
        assert "02:380:03" not in meta3
        assert meta3["02:380:04"]["is_event_planet"] is True
        assert meta3["02:380:04"]["is_special_rubble"] is False

        # Re-scanning > 48h later prunes stale entries
        repos.galaxy.record_system_scan(
            2,
            381,
            slots=[GalaxySlotInput(coords="02:381:01", position=1, status_color="free")],
            ts=t0 + 50.0 * 3600.0,
            sync_spy_targets=True,
        )
        meta4 = repos.settings.get_meta_json("event_planets_state")
        assert isinstance(meta4, dict)
        assert "02:380:04" not in meta4


def test_target_discovery_keeps_and_ranks_event_planet_rows() -> None:
    """`rank_and_filter_raid_targets` never drops free `is_event_planet` rows and ranks them ahead of free colonies."""
    rows: list[dict[str, object]] = [
        {
            "coords": "02:380:02",
            "status_color": "free",
            "owner": "",
            "has_debris": False,
            "uninhabited_fields": 340,
            "is_event_planet": False,
        },
        {
            "coords": "02:380:04",
            "status_color": "free",
            "owner": "",
            "has_debris": False,
            "is_event_planet": True,
            "event_planet_image": "/img/planet/planet_71_small.gif",
        },
    ]
    ranked = rank_and_filter_raid_targets(
        rows,
        origin_coords=["02:380:01"],
        raid_ships={"s10": 5, "s3": 100},
        researches={1: 10},
        include_free_colonies=False,
    )
    coords_out = [str(r.get("coords")) for r in ranked]
    assert "02:380:04" in coords_out
    assert "02:380:02" not in coords_out

    ranked_both = rank_and_filter_raid_targets(
        rows,
        origin_coords=["02:380:01"],
        raid_ships={"s10": 5, "s3": 100},
        researches={1: 10},
        include_free_colonies=True,
    )
    coords_both = [str(r.get("coords")) for r in ranked_both]
    assert coords_both.index("02:380:04") < coords_both.index("02:380:02")


def test_planner_event_flight_and_special_rubble_priority() -> None:
    """Planner emits `EVENT_FLIGHT` (P1/P2), skips in-flight/cooldown, avoids colony-spy waste, and prioritizes special rubble."""
    now_ts = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    p1 = _make_planet(101, "02:380:01", ships={"s10": 2, "s11": 500, "s3": 100})
    targets = (
        {
            "coords": "02:380:04",
            "status_color": "free",
            "owner": "",
            "has_debris": True,
            "debris_pig_iron": 2_000_000,
            "debris_metal": 2_000_000,
            "debris_kryptonite": 2_000_000,
            "debris_spice": 2_000_000,
            "is_event_planet": True,
            "event_planet_image": "/img/planet/planet_71_small.gif",
            "is_special_rubble": True,
            "event_cooldown_until_ts": 0.0,
            "colonize_max_fields": 340,
        },
        {
            "coords": "02:380:06",
            "status_color": "free",
            "owner": "",
            "has_debris": False,
            "is_event_planet": True,
            "event_cooldown_until_ts": now_ts + 900.0,
        },
        {
            "coords": "02:380:07",
            "status_color": "free",
            "owner": "",
            "has_debris": False,
            "is_event_planet": True,
            "event_cooldown_until_ts": 0.0,
        },
        {
            "coords": "02:380:08",
            "status_color": "yellow",
            "owner": "RichRubble",
            "has_debris": True,
            "debris_pig_iron": 8_000_000,
            "debris_metal": 8_000_000,
            "debris_kryptonite": 8_000_000,
            "debris_spice": 8_000_000,
            "is_special_rubble": False,
        },
    )
    in_flight_job = QueueJob(
        category="fleet",
        name="Santa-Flight → [02:380:07]",
        remaining_text="00:08:00",
        remaining_seconds=480.0,
        finish_ts=now_ts + 480.0,
        origin_coords="02:380:01",
        detail="Outbound · 1x s10",
    )
    state = _make_state(
        now_ts,
        planets=(p1,),
        raid_targets=targets,
        raid_stats={"christmas_event": {"gifts_seen_ts": now_ts - 60.0}},
        active_queues=(in_flight_job,),
    )
    cfg_on = StrategyConfig(allow_galaxy_scan=True, allow_raids=True, allow_colonize=True, full_events_mode=True)
    plan_on = plan_actions(state, config=cfg_on, now_ts=now_ts)
    ev_acts = [a for a in plan_on if a.kind == "EVENT_FLIGHT"]
    assert len(ev_acts) == 1
    assert "02:380:04" in ev_acts[0].target_name
    assert ev_acts[0].priority == "P1"
    assert ev_acts[0].target_id == 10
    assert ev_acts[0].target_level == 1
    assert ev_acts[0].executable_now is True
    # Cooldown (02:380:06) and in-flight (02:380:07) are skipped
    assert not any("02:380:06" in a.target_name or "02:380:07" in a.target_name for a in ev_acts)
    # Event planet is never wasted on colony SPY or COLONIZE
    assert not any(a.kind in ("SPY", "COLONIZE") and "02:380:04" in a.target_name for a in plan_on)

    # Special glowing rubble on 02:380:04 ranks strictly ahead of larger ordinary rubble on 02:380:08
    rec_acts = [a for a in plan_on if a.kind == "RECYCLE" and a.executable_now]
    assert len(rec_acts) >= 2
    assert "02:380:04" in rec_acts[0].target_name
    assert "Special event rubble:" in rec_acts[0].reason

    # With full_events_mode=False, EVENT_FLIGHT is still planned at P2
    cfg_off = StrategyConfig(allow_galaxy_scan=True, allow_raids=False, full_events_mode=False)
    plan_off = plan_actions(state, config=cfg_off, now_ts=now_ts)
    ev_off = [a for a in plan_off if a.kind == "EVENT_FLIGHT"]
    assert len(ev_off) == 1
    assert ev_off[0].priority == "P2"

    # Hostile alert on origin locks EVENT_FLIGHT
    hostile_state = _make_state(
        now_ts,
        planets=(p1,),
        raid_targets=targets,
        fleet_alerts=(
            FleetAlert(
                mission="Attack",
                hostile=True,
                summary="Hostile attack on 02:380:01",
                target_coords="02:380:01",
                origin_coords="02:380:09",
                remaining_seconds=600.0,
                arrival_ts=now_ts + 600.0,
                attacker="Enemy",
            ),
        ),
    )
    plan_hostile = plan_actions(hostile_state, config=cfg_on, now_ts=now_ts)
    assert not any(a.kind == "EVENT_FLIGHT" and a.executable_now for a in plan_hostile)


class _FakeEl:
    def __init__(
        self,
        *,
        text: str = "",
        attrs: dict[str, str] | None = None,
        displayed: bool = True,
        enabled: bool = True,
        on_click=None,
    ) -> None:
        self.text = text
        self.attrs = dict(attrs or {})
        self._displayed = displayed
        self._enabled = enabled
        self._on_click = on_click

    def is_displayed(self) -> bool:
        return self._displayed

    def is_enabled(self) -> bool:
        return self._enabled

    def get_attribute(self, name: str) -> str | None:
        return self.attrs.get(name)

    def click(self) -> None:
        if self._on_click is not None:
            self._on_click()

    def clear(self) -> None:
        self.attrs["value"] = ""

    def send_keys(self, val: str) -> None:
        self.attrs["value"] = str(val)


class _Fake2DGalaxyDriver:
    def __init__(self, *, is_event_planet: bool = True, ships_count: int = 10, gone_after_click: bool = False) -> None:
        self.is_event_planet = is_event_planet
        self.ships_count = ships_count
        self.gone_after_click = gone_after_click
        self.slots_used = 1
        self.slots_max = 10
        self.selected_pos = 0
        self.clicked_launch = False
        self.error_text = ""
        self.page_source = self._build_html()

        self._fa_gal = _FakeEl(attrs={"value": "2"})
        self._fa_sun = _FakeEl(attrs={"value": "380"})
        self._fa_pla = _FakeEl(attrs={"value": "0"})
        self._planet_coords = _FakeEl(text="02:380:01")
        self._planet_slots = _FakeEl(text="1/10")
        self._flight_event = _FakeEl(attrs={"title": "Santa-Flight"}, displayed=False)
        self._flight_event_ships = _FakeEl(text=str(ships_count), displayed=False)
        self._fleet_event = _FakeEl(attrs={"value": ""}, displayed=False)
        self._launch_btn = _FakeEl(attrs={"title": "Santa-Flight"}, displayed=False, on_click=self._handle_launch)
        self._dot = _FakeEl(on_click=self._handle_dot_click)
        self._ms_ok = _FakeEl(displayed=False)
        self._err_box = _FakeEl(displayed=False)
        self._err_txt = _FakeEl(text="")

    def _build_html(self) -> str:
        payload = {
            "gal": 2,
            "sun": 380,
            "planets": {
                "4": {
                    "isEventPlanet": self.is_event_planet,
                    "id": 12468,
                    "position": 4,
                    "coords": "02:380:04",
                    "name": "",
                    "image": "/img/planet/planet_71_small.gif" if self.is_event_planet else "",
                    "uid": 0,
                    "user": False,
                    "rubblefield": [6364267, 5832260, 4811446, 5341208, 2] if self.is_event_planet else [0, 0, 0, 0, 0],
                }
            },
        }
        return f'<html><body><div id="galaxy-bar"></div><textarea id="json-element">{json.dumps(payload)}</textarea></body></html>'

    def _handle_dot_click(self) -> None:
        self.selected_pos = 4
        self._fa_pla.attrs["value"] = "4"
        if self.is_event_planet:
            self._flight_event._displayed = True
            self._flight_event_ships._displayed = True
            self._fleet_event._displayed = True
            self._launch_btn._displayed = True

    def _handle_launch(self) -> None:
        self.clicked_launch = True
        if self.error_text:
            self._err_box._displayed = True
            self._err_txt.text = self.error_text
            return
        qty = int(self._fleet_event.attrs.get("value") or "1")
        self.slots_used += 1
        self.ships_count = max(0, self.ships_count - qty)
        self._planet_slots.text = f"{self.slots_used}/{self.slots_max}"
        self._flight_event_ships.text = str(self.ships_count)
        self._ms_ok._displayed = True
        if self.gone_after_click:
            self.is_event_planet = False
            self.page_source = self._build_html()

    def execute_script(self, script: str, *_args: object) -> object:
        if "location.href" in script:
            return "https://uni.example/internalGalaxy"
        return None

    def find_elements(self, _by: object, css: str) -> list[_FakeEl]:
        if css == "#json-element":
            payload_start = self.page_source.find("{")
            payload_end = self.page_source.rfind("}") + 1
            return [_FakeEl(attrs={"value": self.page_source[payload_start:payload_end]})]
        if css == "#fa-gal":
            return [self._fa_gal]
        if css == "#fa-sun":
            return [self._fa_sun]
        if css == "#fa-pla":
            return [self._fa_pla]
        if css == "#planet-coords":
            return [self._planet_coords]
        if css == "#planet-slots":
            return [self._planet_slots]
        if "planet-hit" in css:
            return [self._dot]
        if css == "#flight-event":
            return [self._flight_event]
        if css == "#flight-event-ships":
            return [self._flight_event_ships]
        if css == "#fleet-event":
            return [self._fleet_event]
        if "fa-space-shuttle" in css:
            return [self._launch_btn]
        if "message-fleetstart" in css and "-2" not in css:
            return [self._ms_ok]
        if css == "#message-error":
            return [self._err_box]
        if css == "#message-error-text":
            return [self._err_txt]
        return []


def test_2d_galaxy_event_dispatch_ui_and_executor() -> None:
    """2D Galaxy `#flight-event` clicks real DOM controls, confirms slots/probes, handles gone targets, and integrates with `ActionExecutor`."""
    drv = _Fake2DGalaxyDriver(is_event_planet=True, ships_count=10, gone_after_click=False)
    limiter = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=100)
    c_state = ClientSessionState(
        driver=drv,
        detach_on_close=True,
        page_limiter=limiter,
        min_nav_delay_override=(0.0, 0.0),
        min_nav_delay=(0.0, 0.0),
        timeout=5.0,
        max_limiter_wait=5.0,
    )
    frames = SimpleNamespace(switch_frame=lambda _name: None)
    guards = PageGuardChecker(c_state)
    dom = SimpleNamespace(sync_galaxy_json_textarea=lambda: None)

    out = dispatch_galaxy_event_via_ui(
        c_state,
        frames,  # type: ignore[arg-type]
        guards,
        dom,  # type: ignore[arg-type]
        lambda **kw: (drv.page_source, kw["galaxy"], kw["system"]),
        galaxy=2,
        system=380,
        position=4,
        quantity=1,
        priority="interactive",
        expected_origin_coords="02:380:01",
    )
    assert out["started"] is True
    assert out["confirmation_reason"] == "slots_inc"
    assert out["slots_used"] == 2
    assert out["remaining_probes"] == 9
    assert out["event_label"] == "Santa-Flight"
    assert out["target_gone"] is False
    assert drv.clicked_launch is True

    # Target already gone before click
    drv_gone = _Fake2DGalaxyDriver(is_event_planet=False, ships_count=10)
    c_state_gone = ClientSessionState(
        driver=drv_gone,
        detach_on_close=True,
        page_limiter=limiter,
        min_nav_delay_override=(0.0, 0.0),
        min_nav_delay=(0.0, 0.0),
        timeout=5.0,
        max_limiter_wait=5.0,
    )
    out_gone = dispatch_galaxy_event_via_ui(
        c_state_gone,
        frames,  # type: ignore[arg-type]
        PageGuardChecker(c_state_gone),
        dom,  # type: ignore[arg-type]
        lambda **kw: (drv_gone.page_source, kw["galaxy"], kw["system"]),
        galaxy=2,
        system=380,
        position=4,
        quantity=1,
        priority="interactive",
    )
    assert out_gone["started"] is False
    assert out_gone["target_gone"] is True
    assert drv_gone.clicked_launch is False

    # Insufficient probes in #flight-event-ships
    drv_empty = _Fake2DGalaxyDriver(is_event_planet=True, ships_count=0)
    c_state_empty = ClientSessionState(
        driver=drv_empty,
        detach_on_close=True,
        page_limiter=limiter,
        min_nav_delay_override=(0.0, 0.0),
        min_nav_delay=(0.0, 0.0),
        timeout=5.0,
        max_limiter_wait=5.0,
    )
    out_empty = dispatch_galaxy_event_via_ui(
        c_state_empty,
        frames,  # type: ignore[arg-type]
        PageGuardChecker(c_state_empty),
        dom,  # type: ignore[arg-type]
        lambda **kw: (drv_empty.page_source, kw["galaxy"], kw["system"]),
        galaxy=2,
        system=380,
        position=4,
        quantity=1,
        priority="interactive",
    )
    assert out_empty["started"] is False
    assert "insufficient" in str(out_empty["error"]).lower()
    assert drv_empty.clicked_launch is False

    # ActionExecutor dispatch for EVENT_FLIGHT
    now_ts = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    state = _make_state(now_ts)

    class _FakeClient:
        driver = drv
        page_limiter = limiter
        timeout = 5.0
        max_limiter_wait = 5.0
        last_galaxy_coords = (2, 380)
        last_home_daily_bonus_present = None

        def _switch_frame(self, _frame_id: str) -> None:
            return None

        def read_planets_overview(self, *, refresh: bool = False, priority: str = "normal") -> GameState:
            _ = (refresh, priority)
            return state

        def dispatch_galaxy_event(self, **_kw: object) -> dict[str, object]:
            return {
                "supported": True,
                "submitted": True,
                "started": True,
                "target_gone": False,
                "target_still_event_planet": True,
                "event_label": "Santa-Flight",
                "confirmation_reason": "slots_inc",
                "slots_used": 2,
                "slots_max": 10,
                "remaining_probes": 9,
                "html": drv.page_source,
                "galaxy": 2,
                "system": 380,
            }

    act = PlannedAction(
        priority="P1",
        kind="EVENT_FLIGHT",
        planet_id=101,
        planet_coords="02:380:01",
        target_id=10,
        target_level=1,
        target_name="02:380:04 (Event Planet)",
        reason="Santa/Event flight",
        executable_now=True,
    )
    executor = ActionExecutor(dry_run=False, action_delay_range=(0.0, 0.0), page_limiter=limiter)
    res = executor.execute_action(_FakeClient(), state, act)  # type: ignore[arg-type]
    assert res.executed is True
    assert res.updated_state is not None
    assert res.updated_state.planets[0].ships["s10"] == 9
    assert any("02:380:04" in q.name for q in res.updated_state.active_queues)
    assert len(executor.last_galaxy_slots) >= 1


def test_bridge_command_event_flight_outcomes_commander_and_sweep_worker(pg_dsn: str, tmp_path: Path) -> None:
    """Tests `@command('event_flight')`, cooldown/clear outcomes, commander payload, config key, and sweep bypass."""
    now_ts = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc).timestamp()

    # 1. Commander payload mapping
    act = PlannedAction(
        priority="P1",
        kind="EVENT_FLIGHT",
        planet_id=101,
        planet_coords="02:380:01",
        target_id=10,
        target_level=1,
        target_name="02:380:04 (Event Planet)",
        reason="Santa/Event flight",
        executable_now=True,
    )
    cmd_payload = action_to_command_payload(act, dry_run=False)
    assert cmd_payload is not None
    assert cmd_payload["command"] == "event_flight"
    assert cmd_payload["target_coords"] == "02:380:04"
    assert cmd_payload["quantity"] == 1
    assert cmd_payload["planet_id"] == 101

    # 2. galaxy_scan_config_key includes full_events_mode
    k_off = galaxy_scan_config_key(StrategyConfig(full_events_mode=False))
    k_on = galaxy_scan_config_key(StrategyConfig(full_events_mode=True))
    assert k_off != k_on

    # 3. Registry & bridge dry-run + outcomes + sweep worker home bypass
    reg = build_command_registry()
    assert reg.get("event_flight") is not None

    bridge = GameApiBridge(
        debug_port=19998,
        novnc_url="http://127.0.0.1:19998",
        env_file=tmp_path / "no.env",
        config_path=tmp_path / "strategy.json",
        log_dir=None,
        db_path=pg_dsn,
        db_url=pg_dsn,
        ensure_session_fn=lambda: None,
        defer_initial_snapshot=True,
    )
    try:
        state = _make_state(now_ts, raid_stats={"christmas_event": {"gifts_seen_ts": now_ts - 60.0}})

        class _DryClient:
            driver = None

            def __enter__(self) -> _DryClient:
                return self

            def __exit__(self, *_a: object) -> None:
                return None

            def ensure_in_game(self, *, priority: str = "normal") -> None:
                _ = priority

            def read_planets_overview(self, *, refresh: bool = False, priority: str = "normal") -> GameState:
                _ = (refresh, priority)
                return state

            def read_full_snapshot(self, **_kw: object) -> GameState:
                return state

            def page_source_safe(self) -> str:
                return ""

        bridge.ctx.client_factory = lambda _port: _DryClient()  # type: ignore[assignment]
        bridge.ctx.last_state = state
        bridge.ctx.last_state_at = time.monotonic()
        bridge.ctx.strategy_config = StrategyConfig(
            allow_galaxy_scan=True,
            full_events_mode=True,
            home_galaxy_sweeps_per_day=2,
            strategic_sweep_budget=10,
        )
        # Dry run command through bridge command dispatcher
        dry_resp = bridge.handle_command(
            {"command": "event_flight", "target_coords": "02:380:04", "quantity": 1, "planet_id": 101, "dry_run": True}
        )
        assert dry_resp["ok"] is True
        assert dry_resp["dry_run"] is True
        assert dry_resp["executed"] is False

        # Event planet sync + summary + ready count
        ev_slot = GalaxySlot(
            coords="02:380:04",
            position=4,
            name="",
            owner="",
            status_color="free",
            has_debris=True,
            debris_pig_iron=1_000_000,
            is_event_planet=True,
            event_planet_image="/img/planet/planet_71_small.gif",
            is_special_rubble=True,
        )
        sync_event_planets_for_ctx(bridge.ctx, [ev_slot], now_ts=now_ts)
        assert count_ready_event_planets_for_ctx(bridge.ctx, now_ts=now_ts) == 1
        summary = summarize_event_planets_for_ctx(bridge.ctx, now_ts=now_ts)
        assert summary["active_event_planets"] == 1
        assert summary["ready_event_planets"] == 1
        assert summary["special_rubble_count"] == 1

        # Outcome A: launched while still event planet -> cooldown >= 300s
        record_event_flight_outcome(
            bridge.ctx,
            state,
            ExecutionResult(
                executed=True,
                dry_run=False,
                action=act,
                message="Dispatched",
                details={"target_coords": "02:380:04", "target_gone": False, "target_still_event_planet": True},
            ),
            now_ts=now_ts,
        )
        cd_after = float(bridge.ctx.event_planets["02:380:04"]["cooldown_until_ts"])
        assert cd_after >= now_ts + EVENT_FLIGHT_DEFAULT_COOLDOWN_S
        assert count_ready_event_planets_for_ctx(bridge.ctx, now_ts=now_ts + 10.0) == 0

        # Outcome B: already visited error -> 6h cooldown
        record_event_flight_outcome(
            bridge.ctx,
            state,
            ExecutionResult(
                executed=False,
                dry_run=False,
                action=act,
                message="Aborted: already visited this event planet.",
                details={"target_coords": "02:380:04", "target_gone": False, "target_still_event_planet": True},
            ),
            now_ts=now_ts,
        )
        assert float(bridge.ctx.event_planets["02:380:04"]["cooldown_until_ts"]) >= (
            now_ts + EVENT_FLIGHT_ALREADY_VISITED_COOLDOWN_S
        )

        # Outcome C: target_gone clears is_event_planet (keeps special rubble if present)
        record_event_flight_outcome(
            bridge.ctx,
            state,
            ExecutionResult(
                executed=False,
                dry_run=False,
                action=act,
                message="Aborted: event planet gone.",
                details={"target_coords": "02:380:04", "target_gone": True, "target_still_event_planet": False},
            ),
            now_ts=now_ts,
        )
        assert bridge.ctx.event_planets["02:380:04"]["is_event_planet"] is False

        # Sweep worker: when full_events_mode=True + Christmas active + 0 ready event planets,
        # home sweep bypasses debris backlog pause and runs ahead of strategic!
        bridge.ctx.event_planets.clear()
        sw_state: Mapping[str, object] = {
            "next_home_sweep_due_ts": 0.0,
            "next_strategic_sweep_due_ts": 0.0,
            "last_strategic_sweep_ts": 0.0,
            "last_sweep_completed_ts": 0.0,
        }
        import backend.runtime.bridge._sweep_worker as sw_mod

        orig_debris = sw_mod.sweep_debris_backlog_status_for_ctx
        orig_price = sw_mod.check_sweep_view_price_deferral
        orig_stale = sw_mod.has_stale_home_systems_locked
        orig_strat = sw_mod.query_strategic_plan_for_ctx
        orig_rem = sw_mod.targeted_spacia_views_remaining
        orig_prob = sw_mod.is_ctx_gate_probation_active
        orig_hold = sw_mod.is_post_gate_sweep_hold_active
        orig_brake = sw_mod.is_auto_sweep_gate_view_braked
        try:
            sw_mod.sweep_debris_backlog_status_for_ctx = lambda _ctx: {"paused": True}
            sw_mod.check_sweep_view_price_deferral = lambda _ctx, **_kw: (False, "")
            sw_mod.has_stale_home_systems_locked = lambda _ctx, **_kw: True
            sw_mod.query_strategic_plan_for_ctx = lambda _ctx, **_kw: {"due_count": 3}
            sw_mod.targeted_spacia_views_remaining = lambda _ctx, **_kw: (10, 0, 10, 0, 100)
            sw_mod.is_ctx_gate_probation_active = lambda _ctx, **_kw: False
            sw_mod.is_post_gate_sweep_hold_active = lambda _ctx, **_kw: (False, 0.0)
            sw_mod.is_auto_sweep_gate_view_braked = lambda _ctx: (False, "")

            # 0 ready event planets -> home runs FIRST (ahead of strategic) even though debris backlog is paused
            assert pick_due_worker_sweep_mode_locked(bridge.ctx, sw_state, now_ts=now_ts) == "home"

            # 2 ready event planets (< 5) -> strategic runs first; if strategic has 0 due, home still bypasses backlog pause
            for p_idx in (4, 5):
                bridge.ctx.event_planets[f"02:380:{p_idx:02d}"] = {
                    "is_event_planet": True,
                    "image": "",
                    "is_special_rubble": False,
                    "last_seen_ts": now_ts,
                    "last_launched_ts": 0.0,
                    "cooldown_until_ts": 0.0,
                }
            assert pick_due_worker_sweep_mode_locked(bridge.ctx, sw_state, now_ts=now_ts) == "strategic"
            sw_mod.query_strategic_plan_for_ctx = lambda _ctx, **_kw: {"due_count": 0}
            assert pick_due_worker_sweep_mode_locked(bridge.ctx, sw_state, now_ts=now_ts) == "home"

            # 5 ready event planets (>= 5) -> debris backlog pause applies again
            for p_idx in (6, 7, 8):
                bridge.ctx.event_planets[f"02:380:{p_idx:02d}"] = {
                    "is_event_planet": True,
                    "image": "",
                    "is_special_rubble": False,
                    "last_seen_ts": now_ts,
                    "last_launched_ts": 0.0,
                    "cooldown_until_ts": 0.0,
                }
            assert pick_due_worker_sweep_mode_locked(bridge.ctx, sw_state, now_ts=now_ts) is None
        finally:
            sw_mod.sweep_debris_backlog_status_for_ctx = orig_debris
            sw_mod.check_sweep_view_price_deferral = orig_price
            sw_mod.has_stale_home_systems_locked = orig_stale
            sw_mod.query_strategic_plan_for_ctx = orig_strat
            sw_mod.targeted_spacia_views_remaining = orig_rem
            sw_mod.is_ctx_gate_probation_active = orig_prob
            sw_mod.is_post_gate_sweep_hold_active = orig_hold
            sw_mod.is_auto_sweep_gate_view_braked = orig_brake
    finally:
        bridge.close()
        _ = MagicMock


def test_post_reload_hydration_recycle_db_cache_spin_guard_and_hostile_lock(pg_dsn: str, tmp_path: Path) -> None:
    """Regressions for #2084: post-reload hydration, DB-cached recycle preflight, spin guard, and hostile lock."""
    now_ts = float(int(time.time()))
    p1 = _make_planet(101, "02:380:01", ships={"s10": 10, "s11": 500, "s3": 100})
    persisted_state = _make_state(
        now_ts,
        planets=(p1,),
        raid_stats={"christmas_event": {"gifts_seen_ts": now_ts - 60.0}},
    )
    ev_slot = GalaxySlot(
        coords="02:380:04",
        position=4,
        name="",
        owner="",
        status_color="free",
        has_debris=True,
        debris_pig_iron=6_000_000,
        debris_metal=5_000_000,
        debris_kryptonite=4_000_000,
        debris_spice=5_000_000,
        is_event_planet=True,
        event_planet_image="/img/planet/planet_71_small.gif",
        is_special_rubble=True,
    )

    ev_slot_2 = GalaxySlot(
        coords="02:380:09",
        position=9,
        name="",
        owner="",
        status_color="free",
        has_debris=False,
        is_event_planet=True,
        event_planet_image="/img/planet/planet_72_small.gif",
        is_special_rubble=False,
    )

    # 1. Populate PG in bridge #1, then restart fresh bridge #2 with defer_noncritical=False
    b1 = GameApiBridge(
        debug_port=19998,
        novnc_url="http://127.0.0.1:19998",
        env_file=tmp_path / "no.env",
        config_path=tmp_path / "strategy.json",
        log_dir=None,
        db_path=pg_dsn,
        db_url=pg_dsn,
        ensure_session_fn=lambda: None,
        defer_initial_snapshot=True,
    )
    try:
        assert b1.ctx.db is not None
        b1.ctx.db.record_state_snapshot(persisted_state)
        b1.ctx.db.save_meta_json(
            "christmas_event_state",
            {"gifts": {"red": 5}, "gifts_seen_ts": now_ts - 60.0},
            ts=now_ts,
        )
        b1.ctx.db.record_galaxy_scan(2, 380, [ev_slot, ev_slot_2], ts=now_ts)
        b1.ctx.db.record_galaxy_slots([ev_slot, ev_slot_2], ts=now_ts)
    finally:
        b1.close()

    b2 = GameApiBridge(
        debug_port=19998,
        novnc_url="http://127.0.0.1:19998",
        env_file=tmp_path / "no.env",
        config_path=tmp_path / "strategy.json",
        log_dir=None,
        db_path=pg_dsn,
        db_url=pg_dsn,
        ensure_session_fn=lambda: None,
        defer_initial_snapshot=True,
    )
    try:
        # Hydrate synchronously (defer_noncritical=False) as on boot/reload;
        # cached ctx.raid_targets & ctx.last_state must already carry event flags without a second refresh.
        b2.lifecycle.hydrate_persisted_bridge_state(defer_noncritical=False)
        assert "02:380:04" in b2.ctx.event_planets
        assert "02:380:09" in b2.ctx.event_planets
        assert b2.ctx.last_state is not None
        cached_ev_rows = [r for r in b2.ctx.raid_targets if str(r.get("coords")) == "02:380:04"]
        assert len(cached_ev_rows) == 1
        assert cached_ev_rows[0].get("is_event_planet") is True
        assert cached_ev_rows[0].get("is_special_rubble") is True
        plan_reload = plan_actions(
            b2.ctx.last_state,
            config=StrategyConfig(allow_galaxy_scan=True, allow_raids=True, full_events_mode=True),
            now_ts=now_ts,
        )
        assert any(a.kind == "EVENT_FLIGHT" and "02:380:04" in a.target_name for a in plan_reload)
        assert any(
            a.kind == "RECYCLE" and "02:380:04" in a.target_name and "Special event rubble:" in a.reason
            for a in plan_reload
        )

        # 2. DB-cached RECYCLE preflight after restart (empty in-memory system cache) must NOT erase ctx.event_planets
        b2.ctx.preflight_galaxy_system_cache.clear()
        hit, db_slot = lookup_cached_system_slot(
            b2.ctx, 2, 380, "02:380:04", max_age_seconds=1800.0, now_ts=now_ts + 10.0
        )
        assert hit is True and db_slot is not None
        assert db_slot.is_event_planet is True
        assert db_slot.is_special_rubble is True
        assert db_slot.event_planet_image == "/img/planet/planet_71_small.gif"
        sync_live_debris_slot_to_runtime(b2.ctx, "02:380:04", 2, 380, db_slot, from_cache=True)
        assert "02:380:04" in b2.ctx.event_planets
        assert "02:380:09" in b2.ctx.event_planets
        assert b2.ctx.event_planets["02:380:04"]["is_event_planet"] is True

        # 3. Spin guard on unexecuted live EVENT_FLIGHT failures
        act = PlannedAction(
            priority="P1",
            kind="EVENT_FLIGHT",
            planet_id=101,
            planet_coords="02:380:01",
            target_id=10,
            target_level=1,
            target_name="02:380:04 (Event Planet)",
            reason="Santa/Event flight",
            executable_now=True,
        )
        # 3a. Fleet-slot-busy abort leaves per-target cooldown untouched (0.0)
        b2.ctx.event_planets["02:380:04"]["cooldown_until_ts"] = 0.0
        record_event_flight_outcome(
            b2.ctx,
            persisted_state,
            ExecutionResult(
                executed=False,
                dry_run=False,
                action=act,
                message="Aborted: no free fleet slot on [02:380:01].",
                details={"target_coords": "02:380:04", "target_gone": False, "target_still_event_planet": True},
            ),
            now_ts=now_ts,
        )
        assert float(b2.ctx.event_planets["02:380:04"]["cooldown_until_ts"]) == 0.0

        # 3b. #flight-event hidden -> bounded fallback cooldown >= 300s persisted
        record_event_flight_outcome(
            b2.ctx,
            persisted_state,
            ExecutionResult(
                executed=False,
                dry_run=False,
                action=act,
                message="Aborted: 2D Galaxy #flight-event bar hidden or unavailable.",
                details={"target_coords": "02:380:04", "target_gone": False, "target_still_event_planet": True},
            ),
            now_ts=now_ts,
        )
        assert float(b2.ctx.event_planets["02:380:04"]["cooldown_until_ts"]) >= now_ts + EVENT_FLIGHT_DEFAULT_COOLDOWN_S

        # 3c. DOM confirmation timeout -> bounded fallback cooldown >= 300s
        b2.ctx.event_planets["02:380:04"]["cooldown_until_ts"] = 0.0
        record_event_flight_outcome(
            b2.ctx,
            persisted_state,
            ExecutionResult(
                executed=False,
                dry_run=False,
                action=act,
                message="Aborted: 2D Galaxy event-flight launch could not be confirmed in visible DOM after click.",
                details={"target_coords": "02:380:04", "target_gone": False, "target_still_event_planet": True},
            ),
            now_ts=now_ts,
        )
        assert float(b2.ctx.event_planets["02:380:04"]["cooldown_until_ts"]) >= now_ts + EVENT_FLIGHT_DEFAULT_COOLDOWN_S

        # 3d. Localized German already-visited error -> 6h cooldown
        b2.ctx.event_planets["02:380:04"]["cooldown_until_ts"] = 0.0
        record_event_flight_outcome(
            b2.ctx,
            persisted_state,
            ExecutionResult(
                executed=False,
                dry_run=False,
                action=act,
                message="Aborted: Du kannst diesen Eventplaneten nicht mehr anfliegen.",
                details={"target_coords": "02:380:04", "target_gone": False, "target_still_event_planet": True},
            ),
            now_ts=now_ts,
        )
        assert float(b2.ctx.event_planets["02:380:04"]["cooldown_until_ts"]) >= (
            now_ts + EVENT_FLIGHT_ALREADY_VISITED_COOLDOWN_S
        )

        # 4. Origin hostile-lock abort in @command("event_flight")
        hostile_state = _make_state(
            now_ts,
            planets=(p1,),
            fleet_alerts=(
                FleetAlert(
                    mission="Attack",
                    hostile=True,
                    summary="Hostile attack on 02:380:01",
                    target_coords="02:380:01",
                    origin_coords="02:380:09",
                    remaining_seconds=600.0,
                    arrival_ts=now_ts + 600.0,
                    attacker="Enemy",
                ),
            ),
        )

        class _HostileClient:
            driver = None

            def __enter__(self) -> _HostileClient:
                return self

            def __exit__(self, *_a: object) -> None:
                return None

            def ensure_in_game(self, *, priority: str = "normal") -> None:
                _ = priority

            def read_planets_overview(self, *, refresh: bool = False, priority: str = "normal") -> GameState:
                _ = (refresh, priority)
                return hostile_state

            def read_full_snapshot(self, **_kw: object) -> GameState:
                return hostile_state

            def page_source_safe(self) -> str:
                return ""

        b2.ctx.client_factory = lambda _port: _HostileClient()  # type: ignore[assignment]
        b2.ctx.last_state = hostile_state
        b2.ctx.last_state_at = time.monotonic()
        hostile_resp = b2.handle_command(
            {"command": "event_flight", "target_coords": "02:380:04", "quantity": 1, "planet_id": 101, "dry_run": False}
        )
        assert hostile_resp["ok"] is True
        assert hostile_resp["executed"] is False
        assert "hostile attack alert" in str(hostile_resp.get("message") or "").lower()
    finally:
        b2.close()


def test_event_planet_hunt_home_sweep_guard_and_6h_staleness_cap(pg_dsn: str, tmp_path: Path) -> None:
    """Regressions for b43: home-sweep guard bypasses debris backlog & caps staleness to 6h during Event Planet hunt."""
    now_ts = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    p1 = _make_planet(101, "02:380:01", ships={"s10": 10, "s11": 10, "s3": 50})
    xmas_state = _make_state(
        now_ts,
        planets=(p1,),
        raid_stats={"christmas_event": {"gifts_seen_ts": now_ts - 60.0}},
    )
    treasure_state = _make_state(
        now_ts,
        planets=(p1,),
        raid_stats={
            "event_calendar": {
                "entries": [
                    {
                        "slug": EVENT_TREASURE_CHESTS,
                        "name": "Treasure Chests",
                        "start_date": "2026-12-01",
                        "end_date": "2026-12-08",
                        "active": True,
                    }
                ]
            }
        },
    )
    sw_state: Mapping[str, object] = {
        "next_home_sweep_due_ts": 0.0,
        "next_strategic_sweep_due_ts": 0.0,
        "last_strategic_sweep_ts": 0.0,
        "last_sweep_completed_ts": 0.0,
    }
    bridge = GameApiBridge(
        debug_port=19998,
        novnc_url="http://127.0.0.1:19998",
        env_file=tmp_path / "no.env",
        config_path=tmp_path / "strategy.json",
        log_dir=None,
        db_path=pg_dsn,
        db_url=pg_dsn,
        ensure_session_fn=lambda: None,
        defer_initial_snapshot=True,
    )
    try:
        ctx = bridge.ctx
        ctx.boot_ts = now_ts - 7200.0
        ctx.boot_probation_until_ts = 0.0
        ctx.gate_probation_until_ts = 0.0
        ctx.last_state = xmas_state
        ctx.strategy_config = StrategyConfig(
            allow_galaxy_scan=True,
            full_events_mode=True,
            home_galaxy_sweeps_per_day=2,
            strategic_sweep_budget=0,
        )
        # Real debris backlog >= 2.5d (10 s11 vs 800M known debris in G2)
        ctx.galaxy_debris_amounts = {
            "02:380:08": {
                "pig_iron": 200_000_000,
                "metal": 200_000_000,
                "kryptonite": 200_000_000,
                "spice": 200_000_000,
                "updated_ts": int(now_ts - 60.0),
            }
        }
        assert bool(sweep_debris_backlog_status_for_ctx(ctx, now_ts=now_ts).get("paused")) is True

        # All 400 systems in G2 scanned 7h ago (> 6h hunt cap, < 72h RubbleOFF floor)
        scanned_7h = {f"02:{sys_n:03d}": now_ts - (7.0 * 3600.0) for sys_n in range(1, 401)}
        ctx.scanned_systems = dict(scanned_7h)

        # 1. Full Events ON + Christmas active + 0 ready event planets:
        #    6h staleness cap active, 7h-old G2 systems eligible, and full worker choice is unblocked ("home")
        assert is_event_planet_hunt_active(ctx, now_ts=now_ts) is True
        assert is_event_planet_hunt_debris_bypass(ctx, now_ts=now_ts) is True
        assert galaxy_block_max_age_seconds(ctx, now_ts=now_ts) == float(EVENT_PLANET_HUNT_HOME_MAX_AGE_MINUTES * 60)
        picked_7h = select_stale_home_systems_locked(
            ctx, galaxy=2, max_count=5, now_ts=now_ts, scanned_systems_override=scanned_7h, own_battle_debris_systems=()
        )
        assert len(picked_7h) == 5 and picked_7h[0] == (2, 380)
        mode, is_manual, backoff = choose_worker_sweep_mode_locked(
            ctx, sw_state, now_ts=now_ts, manual_home=False, manual_uni=False, has_p0_p1_ready_fn=None
        )
        assert (mode, is_manual, backoff) == ("home", False, False)
        blk_on, _, _ = check_auto_sweep_blocked_locked(ctx, is_manual=False, now_ts=now_ts, sweep_mode="home")
        assert blk_on is False

        # 1b. 5h-old G2 systems stay fresh (< 6h cap)
        scanned_5h = {f"02:{sys_n:03d}": now_ts - (5.0 * 3600.0) for sys_n in range(1, 401)}
        assert (
            select_stale_home_systems_locked(
                ctx,
                galaxy=2,
                max_count=5,
                now_ts=now_ts,
                scanned_systems_override=scanned_5h,
                own_battle_debris_systems=(),
            )
            == []
        )

        # 2. Treasure Chests calendar week (without Christmas) activates the same bypass + 6h cap
        ctx.last_state = treasure_state
        assert is_event_planet_hunt_active(ctx, now_ts=now_ts) is True
        assert is_event_planet_hunt_debris_bypass(ctx, now_ts=now_ts) is True
        assert choose_worker_sweep_mode_locked(
            ctx, sw_state, now_ts=now_ts, manual_home=False, manual_uni=False, has_p0_p1_ready_fn=None
        ) == ("home", False, False)

        # 3. Safety guards remain enforced even when Event Planet hunt bypass is active
        def _ready_p1() -> tuple[bool, str]:
            return True, "Deferred galaxy sweep for ready P1 action (BUILD: Metal mine)."

        assert (
            choose_worker_sweep_mode_locked(
                ctx, sw_state, now_ts=now_ts, manual_home=False, manual_uni=False, has_p0_p1_ready_fn=_ready_p1
            )[0]
            is None
        )
        # Even when systems are >= 1.5x overdue (10h > 9h), high-value P1 action still blocks via evaluate_auto_sweep_blocked_locked
        assert ctx.db is not None
        ctx.db.record_galaxy_scan(2, 380, [], ts=now_ts - (10.0 * 3600.0))
        assert choose_worker_sweep_mode_locked(
            ctx, sw_state, now_ts=now_ts, manual_home=False, manual_uni=False, has_p0_p1_ready_fn=_ready_p1
        ) == (None, False, False)
        ctx.last_state = _make_state(
            now_ts,
            planets=(p1,),
            raid_stats={"christmas_event": {"gifts_seen_ts": now_ts - 60.0}},
            fleet_alerts=(
                FleetAlert(
                    mission="Attack",
                    hostile=True,
                    summary="Hostile attack on 02:380:01",
                    target_coords="02:380:01",
                    origin_coords="02:380:09",
                    remaining_seconds=600.0,
                    arrival_ts=now_ts + 600.0,
                    attacker="Enemy",
                ),
            ),
        )
        assert choose_worker_sweep_mode_locked(
            ctx, sw_state, now_ts=now_ts, manual_home=False, manual_uni=False, has_p0_p1_ready_fn=None
        ) == (None, False, True)
        ctx.last_state = xmas_state

        # 4. >= 5 ready event planets disables debris bypass & restores 72h staleness floor
        for p_idx in (4, 5, 6, 7, 8):
            ctx.event_planets[f"02:380:{p_idx:02d}"] = {
                "is_event_planet": True,
                "image": "",
                "is_special_rubble": False,
                "last_seen_ts": now_ts,
                "last_launched_ts": 0.0,
                "cooldown_until_ts": 0.0,
            }
        assert is_event_planet_hunt_debris_bypass(ctx, now_ts=now_ts) is False
        assert galaxy_block_max_age_seconds(ctx, now_ts=now_ts) >= 4320.0 * 60.0
        assert (
            select_stale_home_systems_locked(
                ctx,
                galaxy=2,
                max_count=5,
                now_ts=now_ts,
                scanned_systems_override=scanned_7h,
                own_battle_debris_systems=(),
            )
            == []
        )
        blk_5, _, _ = check_auto_sweep_blocked_locked(ctx, is_manual=False, now_ts=now_ts, sweep_mode="home")
        assert blk_5 is True
        assert choose_worker_sweep_mode_locked(
            ctx, sw_state, now_ts=now_ts, manual_home=False, manual_uni=False, has_p0_p1_ready_fn=None
        ) == (None, False, True)

        # 5. full_events_mode=False with 0 event planets keeps debris backlog pause & 72h floor
        ctx.event_planets.clear()
        ctx.strategy_config = StrategyConfig(
            allow_galaxy_scan=True,
            full_events_mode=False,
            home_galaxy_sweeps_per_day=2,
            strategic_sweep_budget=0,
        )
        assert is_event_planet_hunt_active(ctx, now_ts=now_ts) is False
        assert is_event_planet_hunt_debris_bypass(ctx, now_ts=now_ts) is False
        assert galaxy_block_max_age_seconds(ctx, now_ts=now_ts) >= 4320.0 * 60.0
        assert (
            select_stale_home_systems_locked(
                ctx,
                galaxy=2,
                max_count=5,
                now_ts=now_ts,
                scanned_systems_override=scanned_7h,
                own_battle_debris_systems=(),
            )
            == []
        )
        blk_off, _, _ = check_auto_sweep_blocked_locked(ctx, is_manual=False, now_ts=now_ts, sweep_mode="home")
        assert blk_off is True
        assert choose_worker_sweep_mode_locked(
            ctx, sw_state, now_ts=now_ts, manual_home=False, manual_uni=False, has_p0_p1_ready_fn=None
        ) == (None, False, True)
    finally:
        bridge.close()


def test_b47_event_flight_single_js_snapshot_dot_priority_freshness_and_clustering() -> None:
    """Tests b47: single-JS read-only snapshot, Selenium fallback, `.planet-hit` priority, freshness, and clustering."""
    from selenium.common.exceptions import ElementClickInterceptedException

    # 1. Read-only single-JS-call snapshot fast path + skip redundant sync + `.planet-hit[data-planet=...]` first
    class _FastJs2DDriver(_Fake2DGalaxyDriver):
        def __init__(self, *, intercept_primary_dot: bool = False) -> None:
            super().__init__(is_event_planet=True, ships_count=10, gone_after_click=False)
            self.queried_css: list[str] = []
            self.js_snap_calls = 0
            self._intercept_primary = intercept_primary_dot
            self._primary_dot = _FakeEl(
                displayed=True,
                on_click=(
                    (lambda: (_ for _ in ()).throw(ElementClickInterceptedException("wrapper intercepted")))
                    if intercept_primary_dot
                    else self._handle_dot_click
                ),
            )
            self._fallback_dot = _FakeEl(displayed=True, on_click=self._handle_dot_click)

        def execute_script(self, script: str, *args: object) -> object:
            if "location.href" in script:
                return "https://uni.example/internalGalaxy"
            if "_ok: true" in script:
                self.js_snap_calls += 1
                pos = int(args[0]) if args and isinstance(args[0], int) else 0
                want_meta = bool(args[1]) if len(args) > 1 else False
                out: dict[str, object] = {
                    "_ok": True,
                    "pageview_throttled": False,
                    "error_text": self._err_txt.text if self._err_box.is_displayed() else "",
                    "slots_text": self._planet_slots.text,
                    "ships_text": self._flight_event_ships.text,
                    "event_visible": self._flight_event.is_displayed(),
                    "ms_visible": self._ms_ok.is_displayed(),
                    "ms2_visible": False,
                    "target_coords_text": "",
                }
                if want_meta:
                    out["origin_coords"] = self._planet_coords.text
                    out["fa_gal"] = self._fa_gal.attrs.get("value", "")
                    out["fa_sun"] = self._fa_sun.attrs.get("value", "")
                    out["event_label"] = "Santa-Flight" if self._flight_event.is_displayed() else ""
                if pos > 0:
                    out["json_present"] = True
                    out["is_event_planet"] = bool(self.is_event_planet and pos == 4)
                    out["planet_id"] = 12468 if pos == 4 else None
                return out
            return None

        def find_elements(self, by: object, css: str) -> list[_FakeEl]:
            self.queried_css.append(css)
            if css == '.planet-hit[data-planet="12468"]':
                return [self._primary_dot]
            if css == '.planet-hit[data-planet="12468"] div[onclick*="clickPlanet"]':
                return [self._fallback_dot]
            return super().find_elements(by, css)

    fast_drv = _FastJs2DDriver()
    assert html_has_fresh_system_json(fast_drv.page_source, 2, 380) is True
    assert html_has_fresh_system_json('<textarea id="json-element"></textarea>', 2, 380) is False

    # Parity check between JS fast path and Selenium fallback path
    js_snap = inspect_event_dom_snapshot(
        fast_drv, position=4, include_meta=True, html=fast_drv.page_source, galaxy=2, system=380
    )
    sel_drv = _Fake2DGalaxyDriver(is_event_planet=True, ships_count=10)
    sel_snap = inspect_event_dom_snapshot(
        sel_drv, position=4, include_meta=True, html=sel_drv.page_source, galaxy=2, system=380
    )
    assert (
        js_snap.slots,
        js_snap.ships,
        js_snap.json_present,
        js_snap.is_event_planet,
        js_snap.planet_id,
        js_snap.fa_gal,
        js_snap.fa_sun,
    ) == (
        sel_snap.slots,
        sel_snap.ships,
        sel_snap.json_present,
        sel_snap.is_event_planet,
        sel_snap.planet_id,
        sel_snap.fa_gal,
        sel_snap.fa_sun,
    )

    fast_drv.queried_css.clear()
    fast_drv.js_snap_calls = 0
    sync_calls = 0

    def _count_sync() -> None:
        nonlocal sync_calls
        sync_calls += 1

    limiter = PageViewLimiter(min_delay_range=(0.0, 0.0), max_views_per_minute=100)
    c_state = ClientSessionState(
        driver=fast_drv,
        detach_on_close=True,
        page_limiter=limiter,
        min_nav_delay_override=(0.0, 0.0),
        min_nav_delay=(0.0, 0.0),
        timeout=5.0,
        max_limiter_wait=5.0,
    )
    frames = SimpleNamespace(switch_frame=lambda _name: None)
    guards = PageGuardChecker(c_state)
    dom = SimpleNamespace(sync_galaxy_json_textarea=_count_sync)
    out = dispatch_galaxy_event_via_ui(
        c_state,
        frames,  # type: ignore[arg-type]
        guards,
        dom,  # type: ignore[arg-type]
        lambda **kw: (fast_drv.page_source, kw["galaxy"], kw["system"]),
        galaxy=2,
        system=380,
        position=4,
        quantity=1,
        priority="interactive",
        expected_origin_coords="02:380:01",
    )
    assert out["started"] is True
    assert out["confirmation_reason"] == "slots_inc"
    assert out["slots_used"] == 2
    assert out["remaining_probes"] == 9
    assert fast_drv.js_snap_calls >= 4
    # Pre-click redundant sync skipped (only 1 sync in _ensure_2d_system_ready + 1 post-click sync = 2, NOT 3)
    assert sync_calls == 2
    # Zero Selenium find_elements calls for snapshot/poll selectors on JS fast path!
    forbidden_on_fast = {
        "#planet-slots",
        "#flight-event-ships",
        "#flight-event",
        "#message-error",
        "#pageview-error",
        "#fa-gal",
        "#fa-sun",
        "#planet-coords",
        "#json-element",
    }
    assert forbidden_on_fast.isdisjoint(set(fast_drv.queried_css))
    # Primary `.planet-hit[data-planet="12468"]` tried FIRST (child fallback never needed)
    assert '.planet-hit[data-planet="12468"]' in fast_drv.queried_css
    assert '.planet-hit[data-planet="12468"] div[onclick*="clickPlanet"]' not in fast_drv.queried_css

    # Fallback child selector still works when `.planet-hit[data-planet="12468"]` is intercepted
    fb_drv = _FastJs2DDriver(intercept_primary_dot=True)
    fb_state = ClientSessionState(
        driver=fb_drv,
        detach_on_close=True,
        page_limiter=limiter,
        min_nav_delay_override=(0.0, 0.0),
        min_nav_delay=(0.0, 0.0),
        timeout=5.0,
        max_limiter_wait=5.0,
    )
    out_fb = dispatch_galaxy_event_via_ui(
        fb_state,
        frames,  # type: ignore[arg-type]
        PageGuardChecker(fb_state),
        SimpleNamespace(sync_galaxy_json_textarea=lambda: None),  # type: ignore[arg-type]
        lambda **kw: (fb_drv.page_source, kw["galaxy"], kw["system"]),
        galaxy=2,
        system=380,
        position=4,
        quantity=1,
        priority="interactive",
    )
    assert out_fb["started"] is True
    idx_primary = fb_drv.queried_css.index('.planet-hit[data-planet="12468"]')
    idx_child = fb_drv.queried_css.index('.planet-hit[data-planet="12468"] div[onclick*="clickPlanet"]')
    assert idx_primary < idx_child

    # 2. Bridge metadata carries `event_last_seen_ts` on both inject & apply paths
    now_ts = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    fake_ctx = SimpleNamespace(
        event_planets={
            "02:064:01": {
                "is_event_planet": True,
                "image": "/img/planet/planet_71_small.gif",
                "is_special_rubble": False,
                "last_seen_ts": now_ts - 120.0,
                "last_launched_ts": 0.0,
                "cooldown_until_ts": 0.0,
            }
        },
        galaxy_debris_amounts={},
    )
    injected: list[dict[str, object]] = []
    inject_event_planet_rows(fake_ctx, injected, set(), now_ts=now_ts)  # type: ignore[arg-type]
    assert len(injected) == 1 and injected[0]["event_last_seen_ts"] == now_ts - 120.0
    enriched_item: dict[str, object] = {"coords": "02:064:01", "has_debris": False}
    apply_event_planet_fields_to_item(fake_ctx, enriched_item, "02:064:01")  # type: ignore[arg-type]
    assert enriched_item["event_last_seen_ts"] == now_ts - 120.0

    # 3. Fresh > stale (>3h) ordering & same-system clustering (`02:064:01/02/03/08` grouped before `02:065` & stale `02:380:04`)
    p_home = _make_planet(101, "02:380:01", ships={"s10": 20, "s11": 50}, buildings={"b10": 10})
    p_near_64 = _make_planet(102, "02:064:05", ships={"s10": 20, "s11": 50}, buildings={"b10": 10})
    state_cluster = _make_state(
        now_ts,
        planets=(p_home, p_near_64),
        raid_targets=(
            # Closer to p_home (same system!), yet stale (> 3h old) -> MUST sort AFTER fresh clusters!
            {
                "coords": "02:380:04",
                "is_event_planet": True,
                "event_cooldown_until_ts": 0.0,
                "event_last_seen_ts": now_ts - (4.0 * 3600.0),
                "has_debris": False,
            },
            # Fresh cluster in 02:064 (interleaved positions) + neighbor fresh 02:065:01
            {
                "coords": "02:064:08",
                "is_event_planet": True,
                "event_cooldown_until_ts": 0.0,
                "event_last_seen_ts": now_ts - 600.0,
                "has_debris": False,
            },
            {
                "coords": "02:065:01",
                "is_event_planet": True,
                "event_cooldown_until_ts": 0.0,
                "event_last_seen_ts": now_ts - 600.0,
                "has_debris": False,
            },
            {
                "coords": "02:064:01",
                "is_event_planet": True,
                "event_cooldown_until_ts": 0.0,
                "event_last_seen_ts": now_ts - 600.0,
                "has_debris": False,
            },
            {
                "coords": "02:064:03",
                "is_event_planet": True,
                "event_cooldown_until_ts": 0.0,
                "event_last_seen_ts": now_ts - 600.0,
                "has_debris": False,
            },
            {
                "coords": "02:064:02",
                "is_event_planet": True,
                "event_cooldown_until_ts": 0.0,
                "event_last_seen_ts": now_ts - 600.0,
                "has_debris": False,
            },
        ),
        raid_stats={"christmas_event": {"gifts_seen_ts": now_ts - 60.0}},
    )
    cfg = StrategyConfig(allow_galaxy_scan=True, allow_raids=True, full_events_mode=True)
    ev_acts = [a for a in plan_actions(state_cluster, config=cfg, now_ts=now_ts) if a.kind == "EVENT_FLIGHT"]
    ordered_coords = [a.target_name.split()[0] for a in ev_acts]
    assert ordered_coords == [
        "02:064:01",
        "02:064:02",
        "02:064:03",
        "02:064:08",
        "02:065:01",
        "02:380:04",
    ]

    # 4. Same-origin sticky reuse inside multi-gift system `02:064` (even when pos 14 is closer to colony 102)
    p_low = _make_planet(201, "02:064:01", ships={"s10": 10}, buildings={"b10": 10})
    p_high = _make_planet(202, "02:064:15", ships={"s10": 10}, buildings={"b10": 10})
    multi_targets = (
        {"coords": "02:064:02", "is_event_planet": True, "event_last_seen_ts": now_ts - 60.0, "has_debris": False},
        {"coords": "02:064:08", "is_event_planet": True, "event_last_seen_ts": now_ts - 60.0, "has_debris": False},
        {"coords": "02:064:14", "is_event_planet": True, "event_last_seen_ts": now_ts - 60.0, "has_debris": False},
    )
    st_sticky = _make_state(
        now_ts,
        planets=(p_low, p_high),
        raid_targets=multi_targets,
        raid_stats={"christmas_event": {"gifts_seen_ts": now_ts - 60.0}},
    )
    sticky_acts = [a for a in plan_actions(st_sticky, config=cfg, now_ts=now_ts) if a.kind == "EVENT_FLIGHT"]
    assert [a.target_name.split()[0] for a in sticky_acts] == ["02:064:02", "02:064:08", "02:064:14"]
    assert [a.planet_id for a in sticky_acts] == [201, 201, 201]

    # When sticky origin runs out of s10 after 2 flights, target 3 cleanly falls over to colony 202
    p_low_2 = _make_planet(201, "02:064:01", ships={"s10": 2}, buildings={"b10": 10})
    st_fallback = _make_state(
        now_ts,
        planets=(p_low_2, p_high),
        raid_targets=multi_targets,
        raid_stats={"christmas_event": {"gifts_seen_ts": now_ts - 60.0}},
    )
    fb_acts = [a for a in plan_actions(st_fallback, config=cfg, now_ts=now_ts) if a.kind == "EVENT_FLIGHT"]
    assert [a.planet_id for a in fb_acts] == [201, 201, 202]
