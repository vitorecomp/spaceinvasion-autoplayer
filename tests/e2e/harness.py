"""Isolated E2E test harness: FakeClock, FakeSpaceInvasionServer, FakeBrowserShell, HTTP bridge, and Node UI runner."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
import copy
from html import escape as _html_escape
import importlib
import inspect
import json
import math
from pathlib import Path
import pkgutil
import re
import shutil
import sys
import tempfile
import threading
import time as _real_time
from typing import Any, Optional
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup, Tag
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    NoAlertPresentException,
    NoSuchElementException,
    StaleElementReferenceException,
    UnexpectedAlertPresentException,
)
from selenium.webdriver.common.by import By

import commander
import backend.runtime.api as api_pkg
from backend.runtime.api.http_server import create_api_server
import backend.runtime.bridge as bridge_pkg
from backend.runtime.bridge import GameApiBridge
import backend.runtime.commander as commander_pkg
import backend.session.browser as browser_mod
import backend.session.client as client_mod
from backend.session.client import GameBrowserClient
from backend.runtime.commander_client import GameApiClient
from backend.core.config import StrategyConfig
from backend.db.config_store import save_strategy_config
import backend.session.executor as executor_mod
import backend.combat.flight as fleet_mod
import backend.combat._rank_history as rank_history_mod
from backend.core import catalog as game_data
from backend.core.synth import SYNTH_UPGRADE_MAX_TIER, synth_upgrade_tier_cost
import backend.core.teleporter_status as teleporter_status_core_mod
import backend.db.storage as storage_mod
import backend.planner.heuristics._fleet_context as fleet_ctx_mod
import backend.planner.heuristics.blast_furnace as blast_furnace_mod


def _fmt_dot_int(val: int) -> str:
    return f"{int(val):,}".replace(",", ".")


_GAME_BROWSER_CLIENT_PARAMS: frozenset[str] = frozenset(inspect.signature(GameBrowserClient.__init__).parameters)
_GAME_API_BRIDGE_SIG = inspect.signature(GameApiBridge.__init__)
_GAME_API_BRIDGE_PARAMS: frozenset[str] = frozenset(_GAME_API_BRIDGE_SIG.parameters)
_GAME_API_BRIDGE_HAS_VAR_KW: bool = any(
    p.kind == inspect.Parameter.VAR_KEYWORD for p in _GAME_API_BRIDGE_SIG.parameters.values()
)
_CLOCK_PATCH_MODULES: Optional[tuple[Any, ...]] = None


def _get_clock_patch_modules() -> tuple[Any, ...]:
    global _CLOCK_PATCH_MODULES
    if _CLOCK_PATCH_MODULES is not None:
        return _CLOCK_PATCH_MODULES
    import backend.db as db_pkg
    import backend.parsing as parsing_pkg
    import backend.planner as planner_pkg

    clock_mods: list[Any] = [
        client_mod,
        executor_mod,
        storage_mod,
        fleet_mod,
        rank_history_mod,
        fleet_ctx_mod,
        blast_furnace_mod,
        teleporter_status_core_mod,
        commander,
    ]
    for pkg in (bridge_pkg, api_pkg, commander_pkg, client_mod, executor_mod, db_pkg, parsing_pkg, planner_pkg):
        clock_mods.append(pkg)
        if hasattr(pkg, "__path__"):
            for mod_info in pkgutil.walk_packages(pkg.__path__, prefix=f"{pkg.__name__}."):
                if ".migrations." in mod_info.name or mod_info.name.endswith(".migrations"):
                    continue
                sub = sys.modules.get(mod_info.name)
                if sub is None:
                    sub = importlib.import_module(mod_info.name)
                clock_mods.append(sub)
    seen_ids: set[int] = set()
    unique_mods: list[Any] = []
    for mod in clock_mods:
        if id(mod) in seen_ids or "time" not in getattr(mod, "__dict__", {}):
            continue
        seen_ids.add(id(mod))
        unique_mods.append(mod)
    _CLOCK_PATCH_MODULES = tuple(unique_mods)
    return _CLOCK_PATCH_MODULES


class FakeClock:
    """Thread-safe virtual clock that never corrupts stdlib `selectors` timeouts."""

    def __init__(self, initial: float = 1_700_000_000.0, *, realtime: bool = True) -> None:
        self._lock = threading.RLock()
        self._base = float(initial)
        self._realtime = bool(realtime)
        self._start_real = _real_time.monotonic()
        self._virtual_offset = 0.0
        self.sleep_calls: list[float] = []

    def monotonic(self) -> float:
        with self._lock:
            real_dt = (_real_time.monotonic() - self._start_real) if self._realtime else 0.0
            return self._base + real_dt + self._virtual_offset

    def time(self) -> float:
        return self.monotonic()

    def advance(self, seconds: float) -> float:
        with self._lock:
            self._virtual_offset += float(seconds)
            return self.monotonic()

    def sleep(self, seconds: float) -> None:
        dt = float(seconds)
        with self._lock:
            self.sleep_calls.append(dt)
            if dt > 0:
                self._virtual_offset += dt


class _ClockTimeProxy:
    """Module-level drop-in replacement for `time` scoped strictly to backend modules."""

    def __init__(self, clock: FakeClock) -> None:
        self._clock = clock

    def monotonic(self) -> float:
        return self._clock.monotonic()

    def time(self) -> float:
        return self._clock.time()

    def sleep(self, seconds: float) -> None:
        self._clock.sleep(seconds)

    def __getattr__(self, name: str) -> Any:
        return getattr(_real_time, name)


def _default_planets() -> dict[int, dict[str, Any]]:
    return {
        12476: {
            "planet_id": 12476,
            "name": "Homeworld",
            "coords": "02:380:12",
            "planet_type": "normal",
            "temperature": 31,
            "fields_max": 230,
            "resources": [12000, 8000, 6000, 3000],
            "storage": [100000, 100000, 100000, 100000],
            "energy": {"produced": 250, "used": 140},
            "buildings": {
                "b1": 5,
                "b2": 4,
                "b3": 4,
                "b4": 2,
                "b5": 7,
                "b7": 3,
                "b8": 2,
                "b9": 2,
            },
            "ships": {"s1": 6, "s4": 15, "s10": 5},
            "defense": {"d1": 2},
            "economy_rates": {
                "resource1": 100,
                "resource2": 100,
                "resource3": 100,
                "resource4": 100,
                "resource5": 100,
            },
            "building_queue": [],
            "building_offers": None,
            "ship_offers": None,
        }
    }


def _default_galaxy_systems() -> dict[tuple[int, int], list[dict[str, Any]]]:
    return {
        (2, 380): [
            {
                "position": 4,
                "name": "IdlePrime",
                "owner": "SleepyOne",
                "status_color": "yellow",
                "has_debris": False,
                "is_spacia": False,
                "spy_href": "indexInternal.es?action=internalFleet&mission=spio&gal=2&sun=380&pla=4",
            },
            {
                "position": 6,
                "name": "RivalBase",
                "owner": "PlayerX",
                "status_color": "light_red",
                "has_debris": False,
                "is_spacia": False,
                "spy_href": "indexInternal.es?action=internalFleet&mission=spio&gal=2&sun=380&pla=6",
            },
            {
                "position": 9,
                "name": "Spacia Outpost",
                "owner": "Spacia",
                "status_color": "yellow",
                "has_debris": True,
                "is_spacia": True,
                "spy_href": "indexInternal.es?action=internalFleet&mission=spio&gal=2&sun=380&pla=9",
            },
            {
                "position": 12,
                "name": "Homeworld",
                "owner": "ventkx86",
                "status_color": "white",
                "has_debris": False,
                "is_spacia": False,
                "spy_href": None,
            },
        ],
        (2, 381): [
            {
                "position": 5,
                "name": "DustyMoon",
                "owner": "Idle381",
                "status_color": "yellow",
                "has_debris": False,
                "is_spacia": False,
                "spy_href": "indexInternal.es?action=internalFleet&mission=spio&gal=2&sun=381&pla=5",
            },
            {
                "position": 11,
                "name": "Spacia Forward",
                "owner": "Spacia",
                "status_color": "yellow",
                "has_debris": True,
                "is_spacia": True,
                "spy_href": "indexInternal.es?action=internalFleet&mission=spio&gal=2&sun=381&pla=11",
            },
        ],
        (2, 382): [
            {
                "position": 7,
                "name": "QuietColony",
                "owner": "Idle382",
                "status_color": "yellow",
                "has_debris": True,
                "is_spacia": False,
                "spy_href": "indexInternal.es?action=internalFleet&mission=spio&gal=2&sun=382&pla=7",
            },
        ],
    }


class FakeSpaceInvasionServer:
    """Stateful simulated BitMeUp server supporting multi-planet DOM dialects and rolling throttles."""

    def __init__(
        self,
        *,
        clock: Optional[FakeClock] = None,
        universe_id: int = 31,
        user_id: int = 103603,
        nickname: str = "ventkx86",
        sid: str = "abc123def456",
        sid_mode: str = "prefixed",
        p_galaxy_mode: str = "in_frame",
        galaxy_layout: str = "classic_table",
        fleet_form_dialect: str = "standard",
        speedup_factor: float = 1.0,
        newbie_protection: bool = True,
        account_points: int = 1250,
        account_rank: int = 393,
        planets: Optional[dict[int, dict[str, Any]]] = None,
        active_planet_id: Optional[int] = None,
        researches: Optional[dict[str, int]] = None,
        research_offers: Optional[list[dict[str, Any]]] = None,
        running_research: Optional[dict[str, Any]] = None,
        abort_confirm_mode: str = "confirm",
        abort_handler_js: Optional[dict[str, Any]] = None,
        top_show_confirm: bool = False,
        top_abort_layer_html: Optional[str] = None,
        abort_layer_question: str = "Do you really want to cancel this research?",
        abort_layer_buttons_html: Optional[str] = None,
        abort_layer_never_opens: bool = False,
        cancel_research_fails: bool = False,
        include_planet_switcher: bool = True,
        tutorial: Optional[dict[str, Any]] = None,
        hostile_alerts: Optional[list[str]] = None,
        unread_messages: Optional[dict[str, int]] = None,
        galaxy_systems: Optional[dict[tuple[int, int], list[dict[str, Any]]]] = None,
        spy_reports: Optional[dict[str, dict[str, Any]]] = None,
        rate_limit_threshold: Optional[int] = None,
        server_cooldown_s: float = 60.0,
        redirect_on_rate_limit: bool = False,
        rate_limit_on_frame: Optional[str] = None,
        async_nav_polls: int = 0,
        async_href_lag: bool = False,
        instant_builds: bool = True,
        timed_research_seconds: Optional[float] = None,
        deduct_dispatched_ships: bool = False,
        render_yield_s: float = 0.0,
        extra_menu_items: Optional[Sequence[tuple[str, str]]] = None,
        space_pass: Optional[dict[str, Any]] = None,
        merchant: Optional[dict[str, Any]] = None,
        specialization: Optional[dict[str, Any]] = None,
        toplist_pages: Optional[dict[int, Sequence[dict[str, Any]]]] = None,
        toplist_pages_by_type: Optional[dict[str, dict[int, Sequence[dict[str, Any]]]]] = None,
    ) -> None:
        self.clock = clock or FakeClock()
        self.universe_id = universe_id
        self.user_id = user_id
        self.nickname = nickname
        self.sid = sid
        self.sid_mode = sid_mode
        self.p_galaxy_mode = p_galaxy_mode
        self.galaxy_layout = galaxy_layout
        self.fleet_form_dialect = fleet_form_dialect
        self.speedup_factor = speedup_factor
        self.newbie_protection = newbie_protection
        self.account_points = account_points
        self.account_rank = account_rank

        self.planets: dict[int, dict[str, Any]] = planets if planets is not None else _default_planets()
        self.active_planet_id: int = (
            active_planet_id if active_planet_id is not None else next(iter(self.planets.keys()), 0)
        )
        self.researches: dict[str, int] = dict(researches or {"r1": 1, "r2": 2, "r3": 2, "r4": 4, "r7": 2})
        self.research_offers: Optional[list[dict[str, Any]]] = research_offers
        self.running_research: Optional[dict[str, Any]] = (
            dict(running_research) if running_research is not None else None
        )
        self.abort_confirm_mode: str = str(abort_confirm_mode)
        self.abort_handler_js: Optional[dict[str, Any]] = (
            dict(abort_handler_js) if abort_handler_js is not None else None
        )
        self.top_show_confirm: bool = bool(top_show_confirm)
        self.top_abort_layer_html: Optional[str] = top_abort_layer_html
        self.abort_layer_question: str = str(abort_layer_question)
        self.abort_layer_buttons_html: Optional[str] = abort_layer_buttons_html
        self.abort_layer_never_opens: bool = bool(abort_layer_never_opens)
        self.cancel_research_fails: bool = bool(cancel_research_fails)
        self.include_planet_switcher: bool = bool(include_planet_switcher)
        self.tutorial: Optional[dict[str, Any]] = tutorial
        self.hostile_alerts: list[str] = list(hostile_alerts or [])
        self.enemy_fadata_rows: list[str] = []
        self.own_fadata_rows: list[str] = []
        self.raw_fadata_js: Optional[str] = None
        self.unread_messages: dict[str, int] = dict(unread_messages or {"total": 0, "spio": 0})
        self.alien_fleet_assembled: bool = False
        self.alien_holes: dict[tuple[int, int], dict[str, Any]] = {
            (2, 380): {
                "id": 9001,
                "g": 2,
                "s": 380,
                "l": 0,
                "att": False,
                "al": 3,
                "t": {"p": 400, "s": {"4": {"a": 2}}},
                "r": {"s": 100_000, "e": 5, "o": {}},
            }
        }
        self.alien_plan_ships: dict[str, int] = {"1": 10, "2": 20, "4": 10}
        self.alien_shipdata: dict[str, dict[str, Any]] = {
            "1": {"damage": 2, "capacity": 5000},
            "2": {"damage": 5, "capacity": 25000},
            "4": {"damage": 50, "capacity": 50},
        }
        self.alien_ha_left: int = 2
        self.alien_ha_max: int = 2
        self.alien_is_spectral: bool = False
        self.alien_flight_error: Optional[str] = None
        self.alien_force_plan_ships_mismatch: Optional[dict[str, int]] = None
        self.alien_force_hidden_checkbox_stick: bool = False
        self.alien_forbidden_start_marker: Optional[str] = None
        self.teleporter_pages: dict[int, dict[str, Any]] = {}
        self.enable_teleport_mission: bool = False
        self.colonize_step2_extra_html: str = ""
        self.fleet_step2_speed_select: bool = False
        self.research_requires_lab: bool = False
        self.colonize_step2_override_html: str = ""
        self.galaxy_systems: dict[tuple[int, int], list[dict[str, Any]]] = (
            galaxy_systems if galaxy_systems is not None else _default_galaxy_systems()
        )
        self.galaxy_spy_error: Optional[str] = None
        self.galaxy_spy_unconfirmed: bool = False
        self.spy_reports: dict[str, dict[str, Any]] = dict(spy_reports or {})
        self.spio_messages: list[str] = []
        self.battle_messages: list[str] = []

        self.rate_limit_threshold = rate_limit_threshold
        self.server_cooldown_s = float(server_cooldown_s)
        self.force_rate_limit_remaining = 0
        self.throttle_until = 0.0
        self.redirect_on_rate_limit = redirect_on_rate_limit
        self.rate_limit_on_frame = rate_limit_on_frame
        self.inject_antibot: Optional[str] = None
        self.inject_antibot_on_action: Optional[str] = None
        self.inject_session_expired: bool = False
        self.async_nav_polls = int(async_nav_polls)
        self.async_href_lag = bool(async_href_lag)
        self.async_intermediate_ready_state: str = "loading"
        self.async_interactive_html_transform: Optional[Any] = None
        self.p0_fast_batch_js_hook: Optional[Any] = None
        self.inject_intercepted_clicks = 0
        self.inject_stale_clicks = 0
        self.instant_builds = instant_builds
        self.timed_research_seconds: Optional[float] = (
            float(timed_research_seconds) if timed_research_seconds is not None else None
        )
        self.completed_research_history: list[dict[str, Any]] = []
        self.deduct_dispatched_ships = deduct_dispatched_ships
        self.render_yield_s = float(render_yield_s)
        self.extra_menu_items: tuple[tuple[str, str], ...] = tuple(
            (str(a), str(lbl)) for a, lbl in (extra_menu_items or ())
        )
        self.shop_global_urplasma: int = 1250
        self.shop_uni_urplasma: int = 340
        self.shop_offers_enabled: bool = False
        self.universe_hub_enabled: bool = False
        self.universe_missions_loaded_html: Optional[str] = None
        self.economy_inventory_loaded_html: Optional[str] = None
        self.synth_tier: int = 0
        self.synth_energy: int = 500
        self.synth_total_points: int = 2
        self.synth_used: int = 0
        self.synth_free: int = 2
        self.synth_deleted: bool = False
        self.synth_delete_left: int = 0
        self.synth_active_nodes: list[int] = []
        self.synth_inactive_nodes: list[int] = []
        self.synth_nodes: Optional[list[dict[str, Any]]] = None
        self.synth_items: Optional[dict[str, Any]] = None
        self.synth_tier_cost_tamper: Optional[dict[int, str]] = None
        self.synth_row_currency_tamper: Optional[dict[int, str]] = None
        self.synth_post_upgrade_urplasma_drop: int = 0
        self.space_pass: Optional[dict[str, Any]] = (
            {
                **space_pass,
                "tasks": [dict(t) for t in space_pass.get("tasks", [])],
            }
            if space_pass is not None
            else None
        )
        self.merchant: Optional[dict[str, Any]] = dict(merchant) if merchant is not None else None
        self.specialization: Optional[dict[str, Any]] = (
            copy.deepcopy(specialization) if specialization is not None else None
        )
        self.toplist_pages: Optional[dict[int, list[dict[str, Any]]]] = (
            {int(k): [dict(r) for r in v] for k, v in toplist_pages.items()} if toplist_pages is not None else None
        )
        self.toplist_pages_by_type: Optional[dict[str, dict[int, list[dict[str, Any]]]]] = (
            {
                str(pt): {int(k): [dict(r) for r in v] for k, v in pages.items()}
                for pt, pages in toplist_pages_by_type.items()
            }
            if toplist_pages_by_type is not None
            else None
        )
        self._render_counter_lock = threading.Lock()
        self._active_renders = 0
        self.concurrent_render_collisions = 0

        self.launched_fleets: list[dict[str, Any]] = []
        self.render_fleet_actions_table: bool = False
        self._next_flight_id: int = 330000101
        self.recalled_flight_ids: list[str] = []
        self.page_view_log: list[dict[str, Any]] = []
        self.action_log: list[dict[str, Any]] = []
        self._view_timestamps: deque[float] = deque()
        self._planets_snapshot_json: str = self._serialize_planets_json()
        self._last_fleet_payload: dict[str, Any] = {}

    def sid_query(self) -> str:
        if not self.sid or self.sid_mode == "empty":
            return ""
        if self.sid.startswith("sid="):
            return self.sid
        return f"sid={self.sid}"

    def menu_sid_js_value(self) -> str:
        if not self.sid or self.sid_mode == "empty":
            return ""
        if self.sid_mode == "raw":
            return self.sid.removeprefix("sid=")
        if self.sid.startswith("sid="):
            return self.sid
        return f"sid={self.sid}"

    def clear_throttle(self) -> None:
        self.force_rate_limit_remaining = 0
        self.throttle_until = 0.0
        self._view_timestamps.clear()

    def sync_planets_snapshot(self) -> None:
        self._planets_snapshot_json = self._serialize_planets_json()

    def _serialize_planets_json(self) -> str:
        p_list: list[dict[str, Any]] = []
        for pid, p in self.planets.items():
            b_map: dict[str, dict[str, Any]] = {}
            for bkey, lvl in (p.get("buildings") or {}).items():
                bid = int(str(bkey).lstrip("b")) if str(bkey).lstrip("b").isdigit() else 0
                bname = (game_data.BUILDING_BY_ID.get(bid) or {}).get("name", f"Building {bid}")
                b_map[str(bkey)] = {"name": bname, "level": int(lvl)}
            s_map: dict[str, dict[str, Any]] = {}
            for skey, qty in (p.get("ships") or {}).items():
                slug = game_data.SHIP_SLUG_BY_KEY.get(str(skey))
                sname = (game_data.SHIPS.get(slug or "") or {}).get("name", str(skey))
                s_map[str(skey)] = {"name": sname, "level": int(qty)}
            d_map: dict[str, dict[str, Any]] = {}
            for dkey, qty in (p.get("defense") or {}).items():
                slug = game_data.DEFENSE_SLUG_BY_KEY.get(str(dkey))
                dname = (game_data.DEFENSES.get(slug or "") or {}).get("name", str(dkey))
                d_map[str(dkey)] = {"name": dname, "level": int(qty)}
            p_list.append(
                {
                    "id": int(pid),
                    "type": str(p.get("planet_type", "normal")),
                    "name": str(p.get("name", f"Planet {pid}")),
                    "coords": str(p.get("coords", "01:001:01")),
                    "temperature": int(p.get("temperature", 20)),
                    "fields": int(p.get("fields_max", 230)),
                    "resources": list(p.get("resources", [0, 0, 0, 0])),
                    "storage": list(p.get("storage", [100000, 100000, 100000, 100000])),
                    "energy": dict(p.get("energy", {"produced": 0, "used": 0})),
                    "buildings": b_map,
                    "ships": s_map,
                    "defense": d_map,
                }
            )
        r_map: dict[str, dict[str, Any]] = {}
        for rkey, lvl in self.researches.items():
            rname = (game_data.RESEARCH_BY_ID.get(rkey) or {}).get("name", rkey)
            r_map[rkey] = {"name": rname, "level": int(lvl)}
        payload = {
            "info": {
                "si": "classic",
                "v": 1,
                "user": {"userID": self.user_id, "nickname": self.nickname},
                "type": "planet-overview",
                "universe": {"id": self.universe_id},
                "ts": self.clock.time(),
            },
            "planets": p_list,
            "researches": r_map,
            "specs": {"miner": 0, "fleeter": 0},
        }
        return json.dumps(payload)

    def _active_planet(self) -> dict[str, Any]:
        if self.active_planet_id in self.planets:
            return self.planets[self.active_planet_id]
        if not self.planets:
            return {
                "planet_id": 0,
                "name": "Empty",
                "coords": "01:001:01",
                "planet_type": "normal",
                "temperature": 20,
                "fields_max": 230,
                "resources": [0, 0, 0, 0],
                "storage": [100000, 100000, 100000, 100000],
                "energy": {"produced": 0, "used": 0},
                "buildings": {},
                "ships": {},
                "defense": {},
                "building_queue": [],
            }
        first_id = next(iter(self.planets.keys()))
        self.active_planet_id = first_id
        return self.planets[first_id]

    def _apply_new_planet_param(self, qs: dict[str, list[str]]) -> None:
        raw_np = qs.get("newPlanet", [None])[0]
        if raw_np and str(raw_np).isdigit():
            pid = int(raw_np)
            if pid in self.planets:
                self.active_planet_id = pid

    def _record_server_view(self, frame_id: str, action: str, url: str) -> Optional[tuple[str, str]]:
        now = self.clock.monotonic()
        cutoff = now - 60.0
        while self._view_timestamps and self._view_timestamps[0] < cutoff:
            self._view_timestamps.popleft()

        self.page_view_log.append(
            {
                "ts": now,
                "frame": frame_id,
                "action": action,
                "url": url,
            }
        )

        if self.inject_session_expired:
            return (
                "https://spaceinvasion.bitmeup.com/?locale=en",
                "<html><body><div>Session expired. Please log in again.</div></body></html>",
            )

        if self.inject_antibot and (self.inject_antibot_on_action is None or self.inject_antibot_on_action == action):
            if self.inject_antibot == "turnstile":
                return (
                    "https://spaceinvasion.bitmeup.com/cdn-cgi/challenge",
                    '<html><body><div class="cf-turnstile">Cloudflare Turnstile security verification</div></body></html>',
                )
            return (
                url,
                '<html><body><div class="g-recaptcha">Please solve the CAPTCHA challenge</div></body></html>',
            )

        frame_matches = self.rate_limit_on_frame is None or self.rate_limit_on_frame == frame_id
        should_throttle = False
        if frame_matches:
            if self.force_rate_limit_remaining > 0:
                self.force_rate_limit_remaining -= 1
                should_throttle = True
            elif now < self.throttle_until:
                should_throttle = True
            elif self.rate_limit_threshold is not None and len(self._view_timestamps) >= self.rate_limit_threshold:
                should_throttle = True

        self._view_timestamps.append(now)

        if should_throttle:
            self.throttle_until = max(self.throttle_until, now + self.server_cooldown_s)
            err_url = "indexInternal.es?error=ratelimit" if self.redirect_on_rate_limit else url
            return (
                err_url,
                "<html><body><div class='error'>You've made more than 30 page views at last minute. "
                "Please wait a bit before continuing.</div></body></html>",
            )
        return None

    def _planet_switcher_html(self, action: str) -> str:
        if not self.include_planet_switcher:
            return ""
        sq = self.sid_query()
        ap = self._active_planet()
        opts = []
        rows = []
        for pid, p in self.planets.items():
            sel = ' selected="selected"' if pid == self.active_planet_id else ""
            val = f"indexInternal.es?action={action}&newPlanet={pid}" + (f"&{sq}" if sq else "")
            opts.append(f'<option value="{val}"{sel}>[{p["coords"]}] {p["name"]}</option>')
            rows.append(
                f'<tr style="cursor:pointer;">'
                f"<td onclick=\"location.href='{val}';\">[{p['coords']}] {p['name']}</td>"
                f"</tr>"
            )
        chooser = (
            '<table style="width:180px;" cellpadding="0" cellspacing="0" '
            "onmouseover=\"document.getElementById('planet-chooser').style.display='block';\" "
            "onmouseout=\"document.getElementById('planet-chooser').style.display='none';\">"
            f'<tbody><tr><td><div class="ecoshadow chat_background"> {ap["coords"]} {ap["name"]} </div></td></tr>'
            '<tr><td><div style="position:relative;">'
            '<div style="position:absolute;z-index:99;display:none;" class="ecoshadow" id="planet-chooser">'
            f"<table><tbody>{''.join(rows)}</tbody></table></div></div></td></tr></tbody></table>"
        )
        hidden_sel = (
            '<div style="display:none;"><form name="fselect" style="display:inline">'
            '<select name="planet" onchange="location.href=this.options[this.selectedIndex].value;">'
            f"{''.join(opts)}</select></form></div>"
        )
        return f"{chooser}{hidden_sel}"

    def render_frame(self, frame_id: str, url: str, form_data: Optional[dict[str, Any]] = None) -> tuple[str, str]:
        with self._render_counter_lock:
            self._active_renders += 1
            if self._active_renders > 1:
                self.concurrent_render_collisions += 1
        try:
            return self._render_frame_inner(frame_id, url, form_data=form_data)
        finally:
            with self._render_counter_lock:
                self._active_renders -= 1

    def _advance_timed_research(self) -> None:
        rr = self.running_research
        if not isinstance(rr, dict):
            return
        fin = rr.get("finish_ts")
        if fin is None:
            return
        now_t = self.clock.time()
        if now_t >= float(fin):
            rid = int(rr.get("research_id", 1))
            rkey = f"r{rid}"
            nxt = int(rr.get("level", int(self.researches.get(rkey, 0)) + 1))
            if rid != 16:
                self.researches[rkey] = max(int(self.researches.get(rkey, 0)), nxt)
            self.completed_research_history.append(
                {
                    "research_id": rid,
                    "level": nxt,
                    "started_ts": rr.get("started_ts"),
                    "finish_ts": float(fin),
                }
            )
            self.running_research = None

    def _render_frame_inner(
        self, frame_id: str, url: str, form_data: Optional[dict[str, Any]] = None
    ) -> tuple[str, str]:
        self._advance_timed_research()
        if self.render_yield_s > 0.0:
            _real_time.sleep(self.render_yield_s)
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        action = qs.get("action", [""])[0]
        if not action:
            if frame_id == "F_Navi":
                action = "internalMenu"
            elif frame_id == "F_planets":
                action = "internalPlanetsOverview"
            else:
                action = "internalHome"

        fault = self._record_server_view(frame_id, action, url)
        if fault is not None:
            return fault

        self._apply_new_planet_param(qs)
        sq = self.sid_query()
        sq_amp = f"&{sq}" if sq else ""

        if frame_id == "F_Navi":
            sid_js = json.dumps(self.menu_sid_js_value())
            pts_str = _fmt_dot_int(self.account_points)
            spio_cnt = int(self.unread_messages.get("spio", 0))
            battle_cnt = int(self.unread_messages.get("battle", 0))
            msg_links = (
                f'<a href="indexInternal.es?action=internalMessages{sq_amp}">no new messages</a>'
                f'<a href="indexInternal.es?action=internalMessages&type=spio{sq_amp}">Spying ({spio_cnt})</a>'
            )
            if battle_cnt > 0:
                msg_links += (
                    f'<a href="indexInternal.es?action=internalMessages&type=battle{sq_amp}">Battles ({battle_cnt})</a>'
                )
            nav_items = [
                ("internalHome", "Command central"),
                ("internalBuildings", "Buildings"),
                ("internalEconomy", "Industry"),
                ("internalResearch", "Research"),
                ("internalWeaponFactory", "Weapons factory"),
                ("internalDefense", "Defence"),
                ("internalFleet", "Fleet commands"),
                ("internalSynth", "Synth"),
                ("internalUniverse", "Overview"),
                *self.extra_menu_items,
            ]
            if self.space_pass is not None and not any(act == "internalSpacePass" for act, _ in nav_items):
                nav_items.append(("internalSpacePass", "Space-Pass"))
            if self.specialization is not None and not any(act == "internalSpecs" for act, _ in nav_items):
                nav_items.append(("internalSpecs", "Specialization"))
            if self.merchant is not None and not any(act == "internalTrade" for act, _ in nav_items):
                nav_items.append(("internalTrade", "Merchant"))
            if (self.toplist_pages is not None or self.toplist_pages_by_type is not None) and not any(
                act == "internalToplist" for act, _ in nav_items
            ):
                nav_items.append(("internalToplist", "Toplist"))
            nav_links = " ".join(f'<a href="indexInternal.es?action={act}{sq_amp}">{lbl}</a>' for act, lbl in nav_items)
            gal_link = '<a href="#" onclick="p_galaxy()">Galaxy</a>'
            html = (
                f"<html><body>"
                f"<script>window.SI_TPL = window.SI_TPL || {{}}; window.SI_TPL.menu = {{sid: {sid_js}}};</script>"
                f"<div>12:00:00 {self.nickname} Points {pts_str} # {self.account_rank}</div>"
                f"{msg_links} {nav_links} {gal_link}"
                f"</body></html>"
            )
            return url, html

        if frame_id == "F_planets":
            self.sync_planets_snapshot()
            return (
                url,
                f'<html><body><script id="json-container" type="application/json">{self._planets_snapshot_json}</script></body></html>',
            )

        # F_Hauptframe routes
        if action == "internalHome":
            if form_data and "tutorialComplete" in form_data and self.tutorial:
                self.tutorial["can_complete"] = False
                self.tutorial["step"] = int(self.tutorial.get("step", 1)) + 1
                self.tutorial["tasks"] = []
                ap = self._active_planet()
                ap["resources"][0] += 5000
                self.action_log.append({"action": "claim_tutorial", "step": self.tutorial["step"]})

            ap = self._active_planet()
            newbie_html = (
                "<div>Up to 10.000 points,no attacks can be launched on you!</div>" if self.newbie_protection else ""
            )
            alerts_html = "".join(
                f'<div class="attack-alert" id="attack_alert_{i}">{msg}</div>'
                for i, msg in enumerate(self.hostile_alerts, start=1)
            )
            tut_html = ""
            if self.tutorial is not None:
                step = self.tutorial.get("step", 1)
                total = self.tutorial.get("total_steps", 11)
                disp = "" if self.tutorial.get("displayed", True) else ' style="display:none"'
                tasks_html = " ".join(str(t.get("description") or "") for t in (self.tutorial.get("tasks") or []))
                reward_txt = self.tutorial.get("reward_text", "")
                claim_form = ""
                if self.tutorial.get("can_complete"):
                    claim_form = (
                        f'<form action="indexInternal.es?action=internalHome{sq_amp}" method="POST">'
                        '<input name="tutorialComplete" type="hidden" value="1"/>'
                        '<input type="submit" value="Mission complete"/></form>'
                    )
                tut_html = (
                    f"<div>Tutorial {step} / {total}</div>"
                    '<a id="tutorial.show" href="#">Show</a>'
                    f'<div id="tutorial.text"{disp}>{tasks_html} '
                    f"You receive the following resources: {reward_txt} {claim_form}</div>"
                )
            q_html = ""
            if ap.get("building_queue"):
                q_txt = ", ".join(f"{q['name']} (Level {q['target_level']})" for q in ap["building_queue"])
                q_html += f'<div id="sp-own-building">{q_txt}</div>'
            if self.running_research is not None:
                rr = self.running_research
                rr_name = str(rr.get("name") or f"Research {rr.get('research_id', 1)}")
                rr_lvl = int(rr.get("level", 1))
                q_html += f'<div id="sp-own-research">{rr_name} (Level {rr_lvl})</div>'
                if rr.get("finish_ts") is not None:
                    now_t = self.clock.time()
                    rem_i = max(1, int(math.ceil(float(rr["finish_ts"]) - now_t)))
                    tot_i = max(rem_i, int(round(float(rr.get("duration_s", rem_i)))))
                    q_html += (
                        f'<span id="sp-own-research-left" data-left="{rem_i}" '
                        f'data-start-ts="{int(now_t * 1000)}" data-total="{tot_i}"></span>'
                    )
            fa_script = ""
            if isinstance(self.raw_fadata_js, str) and self.raw_fadata_js.strip():
                fa_script = f"<script>{self.raw_fadata_js}</script>"
            elif self.own_fadata_rows or self.enemy_fadata_rows:
                fa_sections: list[str] = []
                if self.own_fadata_rows:
                    fa_sections.append(
                        f'{{"title":"Own fleet","type":"own","rows":[{", ".join(self.own_fadata_rows)}]}}'
                    )
                if self.enemy_fadata_rows:
                    fa_sections.append(
                        f'{{"title":"Enemy fleet","type":"enemy","rows":[{", ".join(self.enemy_fadata_rows)}]}}'
                    )
                fa_script = f"<script>var faData = [{', '.join(fa_sections)}];</script>"
            html = (
                f"<html><body>"
                f"<script>window.SI_TPL = window.SI_TPL || {{}}; SI_TPL.headerLoad={{planetID:{ap['planet_id']}}};</script>"
                f"{fa_script}"
                f"{self._planet_switcher_html('internalHome')}"
                f"{newbie_html}<div>active factor: x{self.speedup_factor}</div>"
                f"{alerts_html}{tut_html}{q_html}"
                f"</body></html>"
            )
            return url, html

        if action == "internalBuildItem":
            ap = self._active_planet()
            if "buildingID" in qs:
                bid = int(qs["buildingID"][0])
                bkey = f"b{bid}"
                cur = int(ap["buildings"].get(bkey, 0))
                nxt = cur + 1
                cost = game_data.building_cost(bid, nxt)
                res = ap["resources"]
                if (
                    res[0] >= cost.get("pig_iron", 0)
                    and res[1] >= cost.get("metal", 0)
                    and res[2] >= cost.get("kryptonite", 0)
                    and res[3] >= cost.get("spice", 0)
                ):
                    res[0] -= cost.get("pig_iron", 0)
                    res[1] -= cost.get("metal", 0)
                    res[2] -= cost.get("kryptonite", 0)
                    res[3] -= cost.get("spice", 0)
                    if self.instant_builds:
                        ap["buildings"][bkey] = nxt
                        edelta = game_data.building_energy_delta(bid, nxt)
                        if edelta >= 0:
                            ap["energy"]["produced"] += edelta
                        else:
                            ap["energy"]["used"] += -edelta
                    else:
                        bname = (game_data.BUILDING_BY_ID.get(bid) or {}).get("name", f"Building {bid}")
                        ap.setdefault("building_queue", []).append(
                            {"name": bname, "building_id": bid, "target_level": nxt}
                        )
                    self.action_log.append({"action": "build", "planet_id": ap["planet_id"], "bid": bid, "level": nxt})
                # Note: intentionally do NOT update _planets_snapshot_json (stale F_planets fidelity)
                _, b_html = self._render_buildings_html(ap, sq_amp, built_msg="Construction queue: Cancel")
                return f"indexInternal.es?action=internalBuildings{sq_amp}", b_html

            if "researchListID" in qs:
                list_id = str(qs["researchListID"][0])
                self.action_log.append(
                    {"action": "cancel_research", "planet_id": ap["planet_id"], "research_list_id": list_id}
                )
                if not self.cancel_research_fails:
                    self.running_research = None
                _, r_html = self._render_research_html(ap, sq_amp)
                return f"indexInternal.es?action=internalResearch{sq_amp}", r_html

            if "researchID" in qs:
                rid = int(qs["researchID"][0])
                rkey = f"r{rid}"
                cur = int(self.researches.get(rkey, 0))
                nxt = cur + 1
                info = game_data.RESEARCH_BY_ID.get(rkey) or {}
                cost = ((info.get("levels") or {}).get(nxt) or {}).get("cost") or {}
                res = ap["resources"]
                if (
                    res[0] >= cost.get("pig_iron", 0)
                    and res[1] >= cost.get("metal", 0)
                    and res[2] >= cost.get("kryptonite", 0)
                    and res[3] >= cost.get("spice", 0)
                ):
                    res[0] -= cost.get("pig_iron", 0)
                    res[1] -= cost.get("metal", 0)
                    res[2] -= cost.get("kryptonite", 0)
                    res[3] -= cost.get("spice", 0)
                    if self.instant_builds:
                        self.researches[rkey] = nxt
                    elif self.timed_research_seconds is not None and self.running_research is None:
                        now_t = self.clock.time()
                        dur_s = float(self.timed_research_seconds)
                        self.running_research = {
                            "research_id": rid,
                            "name": str(info.get("name") or rkey),
                            "level": nxt,
                            "planet_id": ap["planet_id"],
                            "planet_name": ap["name"],
                            "planet_coords": ap["coords"],
                            "started_ts": now_t,
                            "finish_ts": now_t + dur_s,
                            "duration_s": dur_s,
                        }
                    self.action_log.append({"action": "research", "rid": rid, "level": nxt, "ts": self.clock.time()})
                _, r_html = self._render_research_html(ap, sq_amp, active_msg="In research (Cancel)")
                return f"indexInternal.es?action=internalResearch{sq_amp}", r_html

            if "buildShip" in qs and form_data is not None:
                for k, v in form_data.items():
                    m = re.fullmatch(r"ship\[(\d+)\]", str(k))
                    if not m:
                        continue
                    qty = max(0, int(v or 0))
                    if qty <= 0:
                        continue
                    sid_num = int(m.group(1))
                    skey = f"s{sid_num}"
                    slug = game_data.SHIP_SLUG_BY_KEY.get(skey)
                    cost = (game_data.SHIPS.get(slug or "") or {}).get("base_cost") or {}
                    res = ap["resources"]
                    res[0] = max(0, res[0] - int(cost.get("pig_iron", 0)) * qty)
                    res[1] = max(0, res[1] - int(cost.get("metal", 0)) * qty)
                    res[2] = max(0, res[2] - int(cost.get("kryptonite", 0)) * qty)
                    res[3] = max(0, res[3] - int(cost.get("spice", 0)) * qty)
                    ap.setdefault("ships", {})[skey] = int(ap["ships"].get(skey, 0)) + qty
                    self.action_log.append(
                        {"action": "build_ship", "planet_id": ap["planet_id"], "sid": sid_num, "qty": qty}
                    )
                return f"indexInternal.es?action=internalWeaponFactory{sq_amp}", self._render_weapon_factory_html(
                    ap, sq_amp
                )

        if action == "internalBuildings":
            ap = self._active_planet()
            _, b_html = self._render_buildings_html(ap, sq_amp)
            return url, b_html

        if action == "internalResearch":
            ap = self._active_planet()
            _, r_html = self._render_research_html(ap, sq_amp)
            return url, r_html

        if action == "internalWeaponFactory":
            ap = self._active_planet()
            return url, self._render_weapon_factory_html(ap, sq_amp)

        if action == "internalEconomy":
            ap = self._active_planet()
            if form_data:
                rates = ap.setdefault("economy_rates", {})
                for i in range(1, 6):
                    rk = f"resource{i}"
                    if rk in form_data:
                        rates[rk] = int(form_data[rk])
                self.action_log.append({"action": "economy", "planet_id": ap["planet_id"], "rates": dict(rates)})
            return url, self._render_economy_html(ap, sq_amp)

        if action == "internalGalaxy":
            ap = self._active_planet()
            parts = [p.strip() for p in ap["coords"].split(":")]
            def_gal = int(parts[0]) if len(parts) >= 2 else 1
            def_sys = int(parts[1]) if len(parts) >= 2 else 1
            fd = form_data or {}
            raw_gal = (
                fd.get("galaxy") or fd.get("gal") or qs.get("galaxy", [None])[0] or qs.get("gal", [None])[0] or def_gal
            )
            raw_sys = (
                fd.get("system") or fd.get("sun") or qs.get("system", [None])[0] or qs.get("sun", [None])[0] or def_sys
            )
            gal = max(1, int(raw_gal))
            sys_num = max(1, int(raw_sys))
            return url, self._render_galaxy_html(gal, sys_num, sq_amp)

        if action == "internalFleet":
            ap = self._active_planet()
            if form_data is not None and form_data.get("abort"):
                abort_fid = str(form_data.get("abort") or "").strip()
                for lf in self.launched_fleets:
                    if str(lf.get("flight_id") or "") == abort_fid and lf.get("outbound", True):
                        lf["outbound"] = False
                        lf["returning"] = True
                        self.recalled_flight_ids.append(abort_fid)
                        break
            # Quick-spy link support if mission=spio in query
            if qs.get("mission", [""])[0] == "spio" and qs.get("gal") and qs.get("sun") and qs.get("pla"):
                t_coords = f"{int(qs['gal'][0]):02d}:{int(qs['sun'][0]):03d}:{int(qs['pla'][0]):02d}"
                self._execute_spy_mission(ap, t_coords, probe_count=1)
            return url, self._render_fleet_step1_html(ap, sq_amp)

        if action == "internalSendFleetFinish":
            ap = self._active_planet()
            if form_data is not None:
                return self._handle_fleet_launch(ap, form_data, sq_amp)
            return f"indexInternal.es?action=internalSendFleet{sq_amp}", self._render_fleet_step2_html(ap, sq_amp)

        if action == "internalSendFleet":
            ap = self._active_planet()
            step = qs.get("step", [""])[0]
            if step == "launch" and form_data is not None:
                return self._handle_fleet_launch(ap, form_data, sq_amp)
            # Step 1 -> Step 2 transition
            if form_data is not None:
                self._last_fleet_payload = dict(form_data)
            return f"indexInternal.es?action=internalSendFleet{sq_amp}", self._render_fleet_step2_html(ap, sq_amp)

        if action == "internalMessages":
            mtype = qs.get("type", ["normal"])[0]
            if mtype == "spio":
                return url, self._render_spio_messages_html()
            if mtype == "battle":
                return url, self._render_battle_messages_html()
            return url, "<html><body><div>Messages inbox</div></body></html>"

        if action in (
            "internalAlien",
            "internalAlienScan",
            "internalAlienShop",
            "internalAlienBossRanking",
        ):
            return url, self._render_alien_html(action, sq_amp, qs=qs, form_data=form_data)

        if action == "internalSynth":
            return self._handle_synth_page(url, qs, sq_amp)

        if action == "internalSpacePass":
            ap = self._active_planet()
            return self._handle_space_pass_page(ap, url, qs, sq_amp)

        if action == "internalTrade":
            ap = self._active_planet()
            return self._handle_merchant_page(ap, url, form_data, sq_amp)

        if action == "internalSpecs":
            return self._handle_specialization_page(url, qs, sq_amp)

        if action == "internalDetail" and qs.get("type", [""])[0] == "building" and qs.get("id", [""])[0] == "18":
            ap = self._active_planet()
            if int(ap["planet_id"]) in self.teleporter_pages:
                return url, self._render_teleporter_detail_html(ap, sq_amp)

        if action == "internalTeleporterActivate":
            ap = self._active_planet()
            tp = self.teleporter_pages.get(int(ap["planet_id"]))
            if tp is not None and int(tp.get("particles", 0)) >= 50_000:
                tp["portal_active"] = True
                if tp.get("deduct_on_activate"):
                    tp["particles"] = max(0, int(tp.get("particles", 0)) - 50_000)
                self.action_log.append({"action": "teleporter_activate", "planet_id": ap["planet_id"]})
            return (
                f"indexInternal.es?action=internalDetail&type=building&id=18{sq_amp}",
                self._render_teleporter_detail_html(ap, sq_amp),
            )

        if action == "internalShop":
            return url, self._render_shop_html()

        if action == "internalUniverse" and self.universe_hub_enabled:
            return url, self._render_universe_hub_html()

        if action == "internalToplist" and (self.toplist_pages is not None or self.toplist_pages_by_type is not None):
            raw_pt = str((qs.get("pointType") or ["1"])[-1]).strip() or "1"
            raw_place = (qs.get("place") or ["0"])[-1]
            place_val = int(raw_place) if str(raw_place).isdigit() else 0
            return url, self._render_toplist_html(place_val, sq_amp, point_type=raw_pt)

        return url, f"<html><body><div>Screen: {action}</div></body></html>"

    def _render_toplist_html(self, place: int, sq_amp: str, *, point_type: str = "1") -> str:
        eff_pt = str(point_type or "1").strip() or "1"
        pages = (
            self.toplist_pages_by_type[eff_pt]
            if self.toplist_pages_by_type is not None and eff_pt in self.toplist_pages_by_type
            else (self.toplist_pages or {})
        )
        eff_place = place if place in pages else (sorted(pages)[0] if pages else 0)
        opts_html = "".join(
            f'<option value="{p}"{" selected" if p == eff_place else ""}>{p + 1}-{p + 100}</option>'
            for p in sorted(pages)
        )
        pt_labels = {
            "1": "Total",
            "2": "Spaceship/Defence",
            "3": "Building",
            "4": "Research",
            "6": "Spice",
        }
        pt_opts_html = "".join(
            f'<option value="{code}"{" selected" if code == eff_pt else ""}>{lbl}</option>'
            for code, lbl in pt_labels.items()
        )
        rows = pages.get(eff_place, [])
        tr_html = "".join(
            f'<tr class="hover-gray-gab">'
            f'<td class="avatar-cell"></td>'
            f'<td align="center"><div>{int(r["rank"])}</div></td>'
            f'<td align="left"><div class="usercell"><a class="usercell-link" href="indexInternal.es?action=internalProfile{sq_amp}">{r["name"]}</a></div>'
            f'<div class="usercell-actions"><a href="#">Profile</a></div></td>'
            f'<td align="center">{r.get("alliance", "")}</td>'
            f'<td align="right">{_fmt_dot_int(int(r["points"]))}</td>'
            f"</tr>"
            for r in rows
        )
        return (
            f"<html><head><script>"
            f"function change(value,type){{location.href='indexInternal.es?action=internalToplist&playerType=1&pointType=1&place=0&'+type+'='+value+'{sq_amp}';}}"
            f"</script></head><body>"
            f'<div id="spaceinvasion-menu">'
            f'<select name="pointType" onchange="change(this.options[this.selectedIndex].value, \'pointType\')">'
            f"{pt_opts_html}</select>"
            f'<select name="place" onchange="change(this.options[this.selectedIndex].value, \'place\')">{opts_html}</select>'
            f"</div>"
            f"<table><tbody>"
            f"<tr><th>Avatar</th><th>Rank</th><th>Name</th><th>Alliance</th><th>Points</th></tr>"
            f'<tr><th colspan="5">Attack zone 20</th></tr>'
            f"{tr_html}"
            f"</tbody></table></body></html>"
        )

    def _render_universe_hub_html(self) -> str:
        pio_view = {
            "active": True,
            "pending": True,
            "tiers": [
                {
                    "id": 1,
                    "key": "erste-schritte",
                    "name": "First Steps",
                    "completed": False,
                    "locked": False,
                    "running": False,
                    "claimable": False,
                    "tasks": [{"key": "chapter", "label": "Complete chapter 1", "goal": 1, "value": 0, "done": False}],
                    "rewards": [
                        {"type": "up", "label": "250 Urplasma", "short": "250"},
                        {"type": "idt", "label": "10x Int. Transmitter Free-Game", "short": "10x"},
                    ],
                },
                {
                    "id": 2,
                    "key": "aufsteiger",
                    "name": "Climber",
                    "completed": False,
                    "locked": True,
                    "running": False,
                    "claimable": False,
                    "tasks": [{"key": "chapter", "label": "Complete chapter 3", "goal": 3, "value": 0, "done": False}],
                    "rewards": [{"type": "up", "label": "500 Urplasma", "short": "500"}],
                },
                {
                    "id": 3,
                    "key": "veteran",
                    "name": "Veteran",
                    "completed": False,
                    "locked": True,
                    "running": False,
                    "claimable": False,
                    "tasks": [{"key": "chapter", "label": "Complete chapter 5", "goal": 5, "value": 0, "done": False}],
                    "rewards": [{"type": "up", "label": "500 Urplasma", "short": "500"}],
                },
            ],
            "startsAt": 1789077600,
            "endsAt": 1798757999,
            "now": 1795828951,
            "universe": "RETRO",
        }
        return (
            "<html><head><title>Overview and events</title></head><body>"
            '<nav id="spaceinvasion-menu" class="ecoshadow rows-1">'
            '<button class="menu__item is-active" data-targetid="uni-tab-events" data-uid="1">Events</button>'
            '<button class="menu__item" data-targetid="uni-tab-missions" data-uid="2">Missions</button>'
            '<button class="menu__item" data-targetid="uni-tab-overview" data-uid="3">Universe overview</button>'
            "</nav>"
            '<div id="uni-tab-events" class="menu-panel is-visible" style="display: block;">'
            '<div class="pio" id="pionier-box">'
            '<div class="pio__title">Pioneer Path</div>'
            '<span class="pio__cd" id="pio-cd">Ends in <b>33 d 21:37:28</b></span>'
            '<div class="pio__sub" id="pio-sub">Mebula Legends launch event</div>'
            '<a class="pio__play" href="https://mebulalegends.bitmeup.com" id="pio-play" target="_blank">Play Mebula Legends</a>'
            '<div class="pio__tiers">'
            '<div class="pio__tier" data-tier="1"><span class="pio__num">1</span><span class="pio__tname">First Steps</span><span class="pio__tstate">Open</span></div>'
            '<div class="pio__tier" data-tier="2"><span class="pio__num">2</span><span class="pio__tname">Climber</span><span class="pio__tstate">Locked</span></div>'
            '<div class="pio__tier" data-tier="3"><span class="pio__num">3</span><span class="pio__tname">Veteran</span><span class="pio__tstate">Locked</span></div>'
            "</div>"
            f"<script>window.__pio={{view:{json.dumps(pio_view)},txt:{{}},ajax:'indexInternal.es?action=internalPionier&sid={self.sid}'}};</script>"
            "</div></div>"
            '<div id="uni-tab-missions" class="menu-panel" style="display: block; max-height: 0px;">'
            '<table><tbody><tr><td class="rahmen"><span>Missions in the BITMEUP network</span></td></tr>'
            '<tr><td class="chat_background"><div id="uni-quests">'
            '<div id="uni-q-strip" style="display:none;"></div>'
            '<div class="uq__wait" id="uni-q-wait">Loading missions …</div>'
            '<div hidden="" id="uni-q-none">No missions are available for this account right now.</div>'
            "</div></td></tr></tbody></table></div></body></html>"
        )

    def _render_shop_html(self) -> str:
        sid_q = f"sid={self.sid}"
        offers_block = ""
        if self.shop_offers_enabled:
            offers_block = (
                '<div id="se" class="se" data-balance="0">'
                '<div id="se-menu">'
                '<button type="button" class="se-x se-mi" data-sec="angebote" data-sub="Ends in 9d 14 h">Offers</button>'
                '<button type="button" class="se-x se-mi se-on" data-sec="urplasma">Urplasma</button>'
                "</div>"
                '<section class="se-sec" data-sec="angebote">'
                '<div class="se-h">Black Friday <span class="se-cd">ends in <b>9d 14:28:10</b></span></div>'
                '<div class="se-bf"><div class="se-x se-task se-task--free">'
                "<b>Gift for everyone</b>"
                '<span class="se-gift-l">25x Int. Transmitter Free-Game<br/>5x Multi-Production (24 hours)</span>'
                '<div class="se-task-foot">'
                f'<a class="se-btn se-btn--ok" href="indexInternal.es?action=internalShop&amp;blackfriday=free&amp;{sid_q}">Claim</a>'
                "</div></div></div></section></div>"
            )
        return (
            "<html><head><title>Urplasma Shop</title></head>"
            '<body><div class="shop-header">'
            f'<span data-global-urplasma="{int(self.shop_global_urplasma)}">'
            f"Global Urplasma: {int(self.shop_global_urplasma)}</span> "
            f'<span data-uni-urplasma="{int(self.shop_uni_urplasma)}">'
            f"Uni Urplasma: {int(self.shop_uni_urplasma)}</span>"
            f'</div><a href="indexInternal.es?action=internalShop&amp;{sid_q}">Urplasma Shop</a>'
            f"{offers_block}</body></html>"
        )

    def _render_teleporter_detail_html(self, ap: dict[str, Any], sq_amp: str) -> str:
        tp = self.teleporter_pages.get(int(ap["planet_id"]), {})
        lvl = max(int(tp.get("level", ap["buildings"].get("b18", 1))), 1)
        cur = int(tp.get("particles", 0))
        pmax = int(tp.get("particles_max", 50_000 * lvl))
        active = bool(tp.get("portal_active", False))
        status_html = "<div>Wormhole is active (00:55:00)</div>" if active else "<div>Wormhole is inactive</div>"
        if tp.get("urplasma_only"):
            act_html = (
                f'<a class="urplasma" href="indexInternal.es?action=internalTeleporterActivate{sq_amp}">'
                '<img src="img/urplasma.png" alt="Urplasma"/> Activate (10 Urplasma)</a>'
            )
        elif active:
            act_html = ""
        else:
            act_html = f'<a href="indexInternal.es?action=internalTeleporterActivate{sq_amp}">Activate Teleporter</a>'
        return (
            f'<html><body><div class="page-content">'
            f"<h2>Teleporter (Level {lvl})</h2>"
            f"<div>Loaded particles: {cur} / {pmax}</div>"
            f"<div>Requirements: 50.000 particles to activate.</div>"
            f"{status_html}{act_html}</div></body></html>"
        )

    def _handle_specialization_page(
        self,
        url: str,
        qs: dict[str, list[str]],
        sq_amp: str,
    ) -> tuple[str, str]:
        if self.specialization is None:
            return url, "<html><body><div>Screen: internalSpecs</div></body></html>"
        raw_html = self.specialization.get("raw_html")
        if isinstance(raw_html, str) and raw_html:
            if "spendSpec" in qs:
                self.action_log.append({"action": "specialization_spend", "path": str(qs["spendSpec"][0])})
            return url, raw_html.replace("{sq_amp}", sq_amp)
        tiers_map = self.specialization.setdefault("tiers", {"miner": 0, "fleeter": 2, "researcher": 0, "alien": 0})
        for pkey in ("miner", "fleeter", "researcher", "alien"):
            tiers_map.setdefault(pkey, 0)
        earned = int(self.specialization.get("earned_milestones", sum(int(v) for v in tiers_map.values())))
        if "resetSpec" in qs:
            self.action_log.append({"action": "specialization_reset_FORBIDDEN"})
        if "spendSpec" in qs:
            target = str(qs["spendSpec"][0]).strip().lower()
            self.action_log.append({"action": "specialization_spend", "path": target})
            spent_now = sum(int(tiers_map.get(k, 0)) for k in ("miner", "fleeter", "researcher", "alien"))
            free_now = max(0, earned - spent_now)
            if (
                not bool(self.specialization.get("fail_verify", False))
                and target in tiers_map
                and free_now > 0
                and int(tiers_map[target]) < 4
            ):
                tiers_map[target] = int(tiers_map[target]) + 1
        spent = sum(int(tiers_map.get(k, 0)) for k in ("miner", "fleeter", "researcher", "alien"))
        free_pts = max(0, earned - spent)
        milestone_labels = (
            "get 2.000.000 points",
            "get 10.000.000 points",
            "get 20.000.000 points",
            "get 30.000.000 points",
            "get 50.000.000 points",
            "complete the tutorial",
            "be out of vacation mode for <b>30 days</b>",
        )
        m_rows: list[str] = []
        for idx, lbl in enumerate(milestone_labels):
            icon = "glyphicons-ok-circle" if idx < earned else "glyphicons-remove-circle"
            m_rows.append(f'<tr><td><span class="glyphicons {icon}"></span></td><td>{lbl}</td></tr>')
        reset_cd = str(self.specialization.get("reset_countdown", "12:21:33:15"))
        reset_box = (
            '<div class="ecoshadow chat_background">'
            f'Reest possible in: <br><span id="counter-reset">{_html_escape(reset_cd)}</span>'
            f'<a href="indexInternal.es?action=internalSpecs&amp;resetSpec=1{sq_amp}">Reset for 500 Urplasma</a>'
            "</div>"
        )
        extra_ctrls = self.specialization.get("extra_controls") or {}
        omit_default = bool(self.specialization.get("omit_controls", False))
        confirm_txt = self.specialization.get("confirm_text")
        confirm_attr = f' data-confirm-text="{_html_escape(str(confirm_txt))}"' if confirm_txt else ""
        titles = (
            ("miner", "the miner"),
            ("fleeter", "the fleeter"),
            ("researcher", "the researcher"),
            ("alien", "Alien Hunter"),
        )
        blocks_html: list[str] = []
        for pkey, title in titles:
            cur_t = max(0, min(4, int(tiers_map.get(pkey, 0))))
            tier_tds: list[str] = []
            for tnum in range(1, 5):
                cls = "enabled-yes" if tnum <= cur_t else "enabled-no"
                ctrl_html = ""
                if tnum == cur_t + 1 and free_pts > 0 and not omit_default:
                    ctrl_html = (
                        f'<a href="indexInternal.es?action=internalSpecs&amp;spendSpec={pkey}{sq_amp}"'
                        f"{confirm_attr}>Activate Tier {tnum}</a>"
                    )
                if tnum == min(4, cur_t + 1) and isinstance(extra_ctrls, dict) and pkey in extra_ctrls:
                    raw_ex = extra_ctrls[pkey]
                    if isinstance(raw_ex, list):
                        ctrl_html += " ".join(str(item).replace("{sq_amp}", sq_amp) for item in raw_ex)
                tier_tds.append(
                    f'<td valign="top"><div class="{cls}"><table><tbody>'
                    f'<tr><td align="center"><span> Tier {tnum} </span></td></tr>'
                    f"<tr><td><ul><li>+10% reduced fuel costs</li></ul></td></tr>"
                    f'<tr><td align="center">{ctrl_html}</td></tr>'
                    "</tbody></table></div></td>"
                )
            blocks_html.append(
                '<div class="ecoshadow chat_background">'
                f'<div class="chat_background"> {title} </div>'
                f'<table class="noshadow"><tbody><tr>{"".join(tier_tds)}</tr></tbody></table>'
                "</div>"
            )
        html = (
            "<html><body><center>"
            f"<table><tbody>{''.join(m_rows)}</tbody></table>"
            f"{reset_box}{''.join(blocks_html)}"
            "</center></body></html>"
        )
        return url, html

    def _apply_synth_save(self, pending_ids: Sequence[int]) -> None:
        cleaned = [int(nid) for nid in pending_ids if isinstance(nid, int) and nid > 0]
        if not cleaned:
            return
        for nid in cleaned:
            if nid not in self.synth_active_nodes:
                self.synth_active_nodes.append(nid)
            if nid in self.synth_inactive_nodes:
                self.synth_inactive_nodes.remove(nid)
        self.synth_used = len(self.synth_active_nodes) + len(self.synth_inactive_nodes)
        self.synth_free = int(self.synth_total_points) - self.synth_used
        self.action_log.append({"action": "synth_place", "nodes": cleaned})

    def _handle_synth_page(self, url: str, qs: dict[str, list[str]], sq_amp: str) -> tuple[str, str]:
        if "synthup" in qs and not self.synth_deleted and self.synth_tier < SYNTH_UPGRADE_MAX_TIER:
            nxt = self.synth_tier + 1
            cost = synth_upgrade_tier_cost(nxt)
            if self.synth_energy >= cost:
                self.synth_energy -= cost
                self.synth_tier = nxt
                self.synth_total_points += 1
                if self.synth_inactive_nodes:
                    restored = self.synth_inactive_nodes.pop(0)
                    if restored not in self.synth_active_nodes:
                        self.synth_active_nodes.append(restored)
                self.synth_used = len(self.synth_active_nodes) + len(self.synth_inactive_nodes)
                self.synth_free = int(self.synth_total_points) - self.synth_used
                if self.synth_post_upgrade_urplasma_drop > 0:
                    self.shop_global_urplasma = max(
                        0, int(self.shop_global_urplasma) - int(self.synth_post_upgrade_urplasma_drop)
                    )
                self.action_log.append({"action": "synth_upgrade", "tier": nxt, "cost": cost})
        switcher = self._planet_switcher_html("internalSynth")
        return url, self._render_synth_html(switcher=switcher, sq_amp=sq_amp)

    def _render_synth_html(self, *, switcher: str = "", sq_amp: str = "") -> str:
        sid_js = json.dumps(self.menu_sid_js_value())
        nodes = self.synth_nodes or [
            {"id": 0, "name": "root", "parent": [], "children": [1], "grade": 0},
            {"id": 1, "name": "fusion_up", "parent": [0], "children": [2], "grade": 0},
            {"id": 2, "name": "prod_up", "parent": [1], "children": [], "grade": 0},
        ]
        items = self.synth_items or {
            "fusion_up": {
                "descr": "Increase fusion plant energy output by %1.",
                "category": "economy",
                "upgrade": {"1": 1},
                "rule": {},
            },
            "prod_up": {
                "descr": "Increase total resource production by %1.",
                "category": "economy",
                "upgrade": {"1": 1},
                "rule": {},
            },
        }
        skills = [
            *[[int(nid), 1, 0] for nid in self.synth_active_nodes],
            *[[int(nid), 0, 0] for nid in self.synth_inactive_nodes],
        ]
        self.synth_used = len(skills)
        self.synth_free = int(self.synth_total_points) - self.synth_used
        points = {
            "points": int(self.synth_total_points),
            "used": int(self.synth_used),
            "free": int(self.synth_free),
            "synth": int(self.synth_tier),
            "deleted": bool(self.synth_deleted),
            "deleteLeft": int(self.synth_delete_left),
        }
        nxt_tier = self.synth_tier + 1 if self.synth_tier < SYNTH_UPGRADE_MAX_TIER else None
        tamper_costs = self.synth_tier_cost_tamper or {}
        tamper_curr = self.synth_row_currency_tamper or {}
        rows_html: list[str] = []
        for t in range(1, SYNTH_UPGRADE_MAX_TIER + 1):
            cost_val = synth_upgrade_tier_cost(t)
            cost_txt = tamper_costs.get(t, f"{cost_val:,}".replace(",", "."))
            curr_extra = tamper_curr.get(t, "")
            opacity = ' style=";"' if t <= self.synth_tier + 1 else ' style="opacity: 0.6;"'
            if nxt_tier is not None and t == nxt_tier:
                if self.synth_energy >= cost_val and not self.synth_deleted:
                    btn_html = (
                        '<button class="btn save-cta glow" style="background: var(--ui-color);" '
                        f"onclick=\"location.href='indexInternal.es?action=internalSynth&amp;synthup=1{sq_amp}';\">"
                        "Upgrade</button>"
                    )
                else:
                    btn_html = '<button class="btn save-cta" style="background: #555;">Upgrade</button>'
            else:
                btn_html = ""
            rows_html.append(
                f'<tr class="nachricht hover-gray"{opacity}>'
                f'<td align="center" style="font-size: 14px; font-weight: bolder;"> Tier {t} </td>'
                f'<td align="right"><table><tbody><tr><td style="font-size: 14px;"> {cost_txt} {curr_extra}</td>'
                '<td><img src="/images/synth/synth.png" style="width: 30px;"/></td></tr></tbody></table></td>'
                f'<td align="center">{btn_html}</td></tr>'
            )
        bal_html = (
            f'<div style="display:none;"><span data-global-urplasma="{int(self.shop_global_urplasma)}">'
            f"{int(self.shop_global_urplasma)}</span></div>"
        )
        return (
            f"<html><body>{switcher}{bal_html}"
            '<div class="synth-tabs">'
            '<button class="synth-tab is-active" id="tab-network">Network</button>'
            '<button class="synth-tab" id="tab-upgrades">Upgrades</button>'
            "</div>"
            '<section class="synth-panel show" id="panel-network">'
            '<button id="save-path-center">Save</button>'
            "</section>"
            '<section class="synth-panel" id="panel-upgrades" style="display:none;">'
            "<div>Each development tier costs more Synth Energy.</div>"
            '<div class="upassi-entry">'
            f'<a class="btn-activate" href="indexInternal.es?action=internalSynth&amp;activateSynthAssi=1{sq_amp}">activate</a>'
            "</div>"
            f"<table><tbody>{''.join(rows_html)}</tbody></table>"
            "</section>"
            "<script>window.SI_TPL = window.SI_TPL || {};"
            f"SI_TPL.synth={{beta:false,sid:{sid_js},nodes:{json.dumps(nodes)},"
            f"items:{json.dumps(items)},skills:{json.dumps(skills)},points:{json.dumps(points)},"
            f"res:[{int(self.synth_energy)},0,0,0,0,0]}};"
            "</script></body></html>"
        )

    def _handle_space_pass_page(
        self,
        ap: dict[str, Any],
        url: str,
        qs: dict[str, list[str]],
        sq_amp: str,
    ) -> tuple[str, str]:
        switcher = self._planet_switcher_html("internalSpacePass")
        if self.space_pass is None:
            return url, f"<html><body>{switcher}<div>Screen: internalSpacePass</div></body></html>"
        if "getReward" in qs:
            raw_stage = str(qs["getReward"][0])
            raw_var = str(qs.get("v", ["0"])[0])
            stage_num = int(raw_stage) if raw_stage.isdigit() else -1
            self.action_log.append(
                {
                    "action": "space_pass_claim",
                    "planet_id": ap["planet_id"],
                    "stage": stage_num,
                    "variant": raw_var,
                }
            )
            for idx, task in enumerate(self.space_pass.get("tasks", [])):
                if int(task.get("stage", idx + 1)) == stage_num:
                    if not task.get("keep_control_after_claim", False):
                        task["free_claimed"] = True
                        if isinstance(task.get("unlock_merchant"), dict):
                            self.merchant = dict(task["unlock_merchant"])
                    break
        return url, self._render_space_pass_html(switcher, sq_amp)

    def _merchant_rates(self) -> dict[int, float]:
        cfg = self.merchant or {}
        raw_obj = cfg.get("rates")
        raw: dict[Any, Any] = raw_obj if isinstance(raw_obj, dict) else {}
        return {
            1: float(raw.get("pig_iron", raw.get(1, 6.0))),
            2: float(raw.get("metal", raw.get(2, 2.5))),
            3: float(raw.get("kryptonite", raw.get(3, 3.0))),
            4: float(raw.get("spice", raw.get(4, 1.0))),
        }

    def _handle_merchant_page(
        self,
        ap: dict[str, Any],
        url: str,
        form_data: Optional[dict[str, Any]],
        sq_amp: str,
    ) -> tuple[str, str]:
        switcher = self._planet_switcher_html("internalTrade")
        if self.merchant is None:
            return url, f"<html><body>{switcher}<div>Screen: internalTrade</div></body></html>"
        rates = self._merchant_rates()
        if form_data and form_data.get("from") and form_data.get("to") and form_data.get("amount"):
            try:
                from_id = int(str(form_data.get("from", "0")))
                to_id = int(str(form_data.get("to", "0")))
                amount = int(str(form_data.get("amount", "0")))
                ttype = str(form_data.get("ttype", "1")).strip()
                key = str(form_data.get("key", "")).strip()
            except ValueError:
                from_id, to_id, amount, ttype, key = 0, 0, 0, "", ""
            if ttype == "1" and key and from_id in rates and to_id in rates and from_id != to_id and amount > 0:
                recv = math.floor(float(amount) * (rates[to_id] / rates[from_id]))
                override = self.merchant.get("post_trade_delta_override")
                if isinstance(override, dict):
                    from_delta = int(override.get("from_delta", -amount))
                    to_delta = int(override.get("to_delta", recv))
                else:
                    from_delta = -amount
                    to_delta = recv
                ap["resources"][from_id - 1] = max(0, int(ap["resources"][from_id - 1]) + from_delta)
                ap["resources"][to_id - 1] = max(0, int(ap["resources"][to_id - 1]) + to_delta)
                self.action_log.append(
                    {
                        "action": "merchant_trade",
                        "planet_id": ap["planet_id"],
                        "from": from_id,
                        "to": to_id,
                        "amount": amount,
                        "received": recv,
                    }
                )
        return url, self._render_merchant_html(ap, switcher, sq_amp, rates)

    def _render_merchant_html(
        self,
        ap: dict[str, Any],
        switcher: str,
        sq_amp: str,
        rates: dict[int, float],
    ) -> str:
        cfg = self.merchant or {}
        res = [int(x) for x in ap.get("resources", [0, 0, 0, 0])[:4]]
        cap = [int(x) for x in ap.get("storage", [0, 0, 0, 0])[:4]]
        prod = list(cfg.get("production_per_sec", [0.0, 0.0, 0.0, 0.0]))[:4]
        pid = int(ap["planet_id"])
        key_val = str(cfg.get("key", "fake-trade-key-123"))
        submit_text = str(cfg.get("submit_text", "trade"))
        urplasma_html = ""
        if cfg.get("urplasma_class"):
            urplasma_html += '<span class="urplasma-fee">5</span>'
        if cfg.get("urplasma_word"):
            urplasma_html += "<span>Cost: 5 Urplasma</span>"
        labels = {1: "Pig iron", 2: "Metal", 3: "Kryptonite", 4: "Spice"}
        step1_tiles = "".join(
            f'<label class="res-tile" data-res="{rid}">'
            f'<input type="radio" name="step1"><div class="res-name">{labels[rid]}</div>'
            f'<div id="step1Amt-{rid}">{res[rid - 1]:,}</div></label>'
            for rid in (1, 2, 3, 4)
        )
        step2_tiles = "".join(
            f'<label class="res-tile to" data-res="{rid}">'
            f'<input type="radio" name="step2"><div class="res-name">{labels[rid]}</div>'
            f'<div id="toReceive-{rid}">—</div></label>'
            for rid in (1, 2, 3, 4)
        )
        return (
            "<html><body>"
            f"<script>var ress={json.dumps(res)},max={json.dumps(cap)},production={json.dumps(prod)},"
            f"_myActivePlanet={pid};</script>"
            f"{switcher}"
            f'<input class="form" type="button" '
            f"onclick=\"location.href='indexInternal.es?action=internalTrade&amp;completeAchievement=6_3{sq_amp}'\" "
            f'value="Complete">'
            "<script>window.SI_TPL = window.SI_TPL || {};"
            f"SI_TPL.trade={{m1:{rates[1]},m2:{rates[2]},m3:{rates[3]},m4:{rates[4]},"
            "n1:'Pig iron',n2:'Metal',n3:'Kryptonite',n4:'Spice'};</script>"
            f'<form id="tradeForm" method="post" action="indexInternal.es?action=internalTrade{sq_amp}">'
            f'<input type="hidden" name="sid" value="{self.sid}">'
            f'<input type="hidden" name="key" value="{key_val}">'
            '<input type="hidden" id="ttype" name="ttype" value="1">'
            '<input type="hidden" id="fromRes" name="from" value="">'
            '<input type="hidden" id="toRes" name="to" value="">'
            '<input type="hidden" id="amountInputHidden" name="amount" value="">'
            '<input type="radio" name="mode" value="1" checked="checked">'
            '<input type="radio" name="mode" value="2">'
            f'<div id="step1Tiles">{step1_tiles}</div>'
            f'<div id="step2Tiles">{step2_tiles}</div>'
            '<div id="amountSection"><input id="amountInput" type="number" min="0" step="1" value="0"></div>'
            '<div id="finalSection"><span id="fromAmount">—</span><span id="toAmount">—</span>'
            f"{urplasma_html}"
            f'<button type="submit" id="tradeSubmit" class="cta-btn" disabled=""> {submit_text} </button>'
            "</div></form>"
            f'<form id="tradeAllForm" method="post" action="indexInternal.es?action=internalTrade{sq_amp}">'
            '<button type="submit" id="tradeAllSubmit">Trade All</button></form>'
            "</body></html>"
        )

    def _render_space_pass_controls(
        self,
        controls: Sequence[dict[str, Any]],
        *,
        stage: int,
        sq_amp: str,
    ) -> str:
        parts: list[str] = []
        for ctrl in controls:
            tag = str(ctrl.get("tag") or "a").lower()
            text = _html_escape(str(ctrl.get("text") or "Collect"))
            attrs: list[str] = []
            if "href" in ctrl and ctrl["href"] is not None:
                raw_href = str(ctrl["href"]).replace("{sq_amp}", sq_amp)
                attrs.append(f'href="{_html_escape(raw_href)}"')
            elif tag == "a" and not ctrl.get("onclick"):
                attrs.append(f'href="indexInternal.es?action=internalSpacePass&amp;getReward={stage}&amp;v=0{sq_amp}"')
            if "onclick" in ctrl and ctrl["onclick"] is not None:
                raw_oc = str(ctrl["onclick"]).replace("{sq_amp}", sq_amp)
                attrs.append(f'onclick="{_html_escape(raw_oc)}"')
            if ctrl.get("confirm_text"):
                attrs.append(f'data-confirm-text="{_html_escape(str(ctrl["confirm_text"]))}"')
            if ctrl.get("spacepass_url"):
                raw_u = str(ctrl["spacepass_url"]).replace("{sq_amp}", sq_amp)
                attrs.append(f'data-spacepass-url="{_html_escape(raw_u)}"')
            attr_s = (" " + " ".join(attrs)) if attrs else ""
            if tag == "input":
                parts.append(f'<div><input type="button" value="{text}"{attr_s}/></div>')
            else:
                parts.append(f"<div><{tag}{attr_s}>{text}</{tag}></div>")
        return "".join(parts)

    def _render_space_pass_html(self, switcher: str, sq_amp: str) -> str:
        sp = self.space_pass or {}
        rt_text = _html_escape(str(sp.get("runtime_text") or "10:15:42:58"))
        rt_secs = int(sp.get("runtime_seconds", 920578))
        cards: list[str] = []
        for idx, task in enumerate(sp.get("tasks", [])):
            stage = int(task.get("stage", idx + 1))
            period = _html_escape(str(task.get("period") or "Daily"))
            raw_name = task.get("name")
            name_html = "&nbsp;" if raw_name in (None, "", "&nbsp;") else _html_escape(str(raw_name))
            desc = _html_escape(str(task.get("description") or ""))
            done_s = _fmt_dot_int(int(task.get("done", 0)))
            goal_s = _fmt_dot_int(int(task.get("goal", 1)))
            b_price = task.get("booster_urplasma_price")
            booster_html = ""
            if b_price is not None:
                p_str = _fmt_dot_int(int(b_price))
                booster_html = (
                    f'<div class="booster" id="booster-{stage}">'
                    f'<div class="booster2">'
                    f'<a href="indexInternal.es?action=internalSpacePass&amp;boost={stage}{sq_amp}" '
                    f'onclick="boostTask({stage})">{p_str}</a>'
                    f"</div></div>"
                )
            free_rew = "".join(f"<div>{_html_escape(str(r))}</div>" for r in task.get("free_rewards", []))
            if task.get("free_claimed"):
                free_ctrl_html = "<div>Collected</div>"
            else:
                free_ctrl_html = self._render_space_pass_controls(
                    task.get("free_controls", ()), stage=stage, sq_amp=sq_amp
                )
            vip_rew = "".join(f"<div>{_html_escape(str(r))}</div>" for r in task.get("vip_rewards", []))
            vip_ctrl_html = self._render_space_pass_controls(task.get("vip_controls", ()), stage=stage, sq_amp=sq_amp)
            cards.append(
                f'<div class="task-card" onmouseover="handleBoostOver({stage})">'
                f"<div>{period}</div>"
                f"<div>{name_html}<span>{desc}</span></div>"
                f"<div>{done_s} / {goal_s}</div>"
                f"{booster_html}"
                f"<div><div>Free</div><div>{free_rew}{free_ctrl_html}</div></div>"
                f"<div><div>VIP Pass</div><div>{vip_rew}{vip_ctrl_html}</div></div>"
                f"</div>"
            )
        return (
            f"<html><body>{switcher}"
            f'<div class="bp-header">'
            f'<div>runtime: <span id="counter-spacepass">{rt_text}</span></div>'
            f"<script>window.SI_TPL = window.SI_TPL || {{}}; window.SI_TPL.spacePass = {{passLeft: {rt_secs}}};</script>"
            f'<a href="indexInternal.es?action=internalSpacePass&amp;getPass=1{sq_amp}">buy for 500</a>'
            f"</div>"
            f"{''.join(cards)}"
            f"</body></html>"
        )

    def _render_buildings_html(
        self,
        ap: dict[str, Any],
        sq_amp: str,
        *,
        built_msg: str = "",
    ) -> tuple[str, str]:
        switcher = self._planet_switcher_html("internalBuildings")
        q_items = ap.get("building_queue") or []
        q_rows = "".join(f"<tr><td>{q['name']} (Level {q['target_level']})</td></tr>" for q in q_items)
        q_table = (
            f'<table class="ecoshadow"><tr><td>Construction queue ( {len(q_items)} Elements )</td></tr>{q_rows}</table>'
        )
        if built_msg:
            q_table += f"<div>{built_msg}</div>"

        custom_offers = ap.get("building_offers")
        cards: list[str] = []
        if custom_offers is not None:
            for o in custom_offers:
                bid = int(o["building_id"])
                name = o["name"]
                cost = o["cost"]
                cost_str = f"{_fmt_dot_int(cost[0])} Pig iron {_fmt_dot_int(cost[1])} Metal {_fmt_dot_int(cost[2])} Kryptonite {_fmt_dot_int(cost[3])} Spice"
                if o.get("can_build", False):
                    act_html = f'<a class="bau" href="indexInternal.es?action=internalBuildItem&buildingID={bid}{sq_amp}">Build level {o["target_level"]}</a>'
                else:
                    act_html = f"<span>{o.get('status_text', 'Not enough resources')}</span>"
                cards.append(
                    f'<div class="ecoshadow build-card b-{bid}">'
                    f'<a href="indexInternal.es?action=internalDetail&type=building&id={bid}{sq_amp}">{name}</a> '
                    f"Required: {cost_str} {act_html}</div>"
                )
        else:
            res = ap["resources"]
            for bid in sorted(game_data.BUILDING_BY_ID.keys()):
                info = game_data.BUILDING_BY_ID[bid]
                if ap.get("planet_type") == "asteroid" and not info.get("asteroid_ok", False):
                    continue
                cur = int(ap["buildings"].get(f"b{bid}", 0))
                nxt = cur + 1
                cost = game_data.building_cost(bid, nxt)
                if not cost:
                    continue
                unmet = game_data.missing_prerequisites(
                    "buildings", bid, buildings=ap["buildings"], researches=self.researches
                )
                cost_str = (
                    f"{_fmt_dot_int(cost.get('pig_iron', 0))} Pig iron "
                    f"{_fmt_dot_int(cost.get('metal', 0))} Metal "
                    f"{_fmt_dot_int(cost.get('kryptonite', 0))} Kryptonite "
                    f"{_fmt_dot_int(cost.get('spice', 0))} Spice"
                )
                afford = (
                    res[0] >= cost.get("pig_iron", 0)
                    and res[1] >= cost.get("metal", 0)
                    and res[2] >= cost.get("kryptonite", 0)
                    and res[3] >= cost.get("spice", 0)
                )
                if not unmet and afford:
                    act_html = f'<a class="bau" href="indexInternal.es?action=internalBuildItem&buildingID={bid}{sq_amp}">Build level {nxt}</a>'
                elif unmet:
                    act_html = "<span>Prerequisites unmet</span>"
                else:
                    act_html = "<span>Not enough resources</span>"
                cards.append(
                    f'<div class="ecoshadow build-card b-{bid}">'
                    f'<a href="indexInternal.es?action=internalDetail&type=building&id={bid}{sq_amp}">{info["name"]}</a> '
                    f"Required: {cost_str} {act_html}</div>"
                )
        return "", f"<html><body>{switcher}{q_table}{''.join(cards)}</body></html>"

    def _render_research_html(
        self,
        ap: dict[str, Any],
        sq_amp: str,
        *,
        active_msg: str = "",
    ) -> tuple[str, str]:
        switcher = self._planet_switcher_html("internalResearch")
        res = ap["resources"]
        cards: list[str] = []
        if self.research_requires_lab and int((ap.get("buildings") or {}).get("b8", 0)) < 1:
            return "", f"<html><body>{switcher}<div>Research lab required on this planet.</div></body></html>"
        if self.research_offers is not None:
            for o in self.research_offers:
                rid = int(o["research_id"])
                c = o["cost"]
                cost_str = f"{_fmt_dot_int(c[0])} Pig iron {_fmt_dot_int(c[1])} Metal {_fmt_dot_int(c[2])} Kryptonite {_fmt_dot_int(c[3])} Spice"
                if o.get("can_research", False):
                    act_html = f'<a class="bau" href="indexInternal.es?action=internalBuildItem&researchID={rid}{sq_amp}">Research level {o["target_level"]}</a>'
                else:
                    act_html = f"<span>{o.get('status_text', 'Not enough resources')}</span>"
                cards.append(
                    f'<table><tr><td><a href="indexInternal.es?action=internalDetail&type=research&id={rid}{sq_amp}">{o["name"]}</a> '
                    f"Required: {cost_str} {act_html}</td></tr></table>"
                )
        else:
            for rkey, info in game_data.RESEARCH_BY_ID.items():
                rid = int(rkey[1:])
                cur = int(self.researches.get(rkey, 0))
                nxt = cur + 1
                c = ((info.get("levels") or {}).get(nxt) or {}).get("cost") or {}
                if not c:
                    continue
                unmet = game_data.missing_prerequisites(
                    "research", rkey, buildings=ap["buildings"], researches=self.researches
                )
                cost_str = (
                    f"{_fmt_dot_int(c.get('pig_iron', 0))} Pig iron "
                    f"{_fmt_dot_int(c.get('metal', 0))} Metal "
                    f"{_fmt_dot_int(c.get('kryptonite', 0))} Kryptonite "
                    f"{_fmt_dot_int(c.get('spice', 0))} Spice"
                )
                afford = (
                    res[0] >= c.get("pig_iron", 0)
                    and res[1] >= c.get("metal", 0)
                    and res[2] >= c.get("kryptonite", 0)
                    and res[3] >= c.get("spice", 0)
                )
                if self.running_research is not None:
                    rr_id = int(self.running_research.get("research_id", -1))
                    act_html = "<span>In research</span>" if rr_id == rid else "<span>Unavailable</span>"
                elif not unmet and afford:
                    act_html = f'<a class="bau" href="indexInternal.es?action=internalBuildItem&researchID={rid}{sq_amp}">Research level {nxt}</a>'
                elif unmet:
                    act_html = "<span>Prerequisites unmet</span>"
                else:
                    act_html = "<span>Not enough resources</span>"
                cards.append(
                    f'<table><tr><td><a href="indexInternal.es?action=internalDetail&type=research&id={rid}{sq_amp}">{info["name"]}</a> '
                    f"Required: {cost_str} {act_html}</td></tr></table>"
                )
        running_html = ""
        if self.running_research is not None:
            rr = self.running_research
            rid = int(rr.get("research_id", 1))
            rkey = f"r{rid}"
            default_name = str((game_data.RESEARCH_BY_ID.get(rkey) or {}).get("name") or f"Research {rid}")
            rname = str(rr.get("name") or default_name)
            rlvl = int(rr.get("level", 1))
            rpid = int(rr.get("planet_id", ap["planet_id"]))
            rplanet = self.planets.get(rpid) or ap
            pname = str(rr.get("planet_name") or rplanet.get("name") or f"Planet {rpid}")
            pcoords = str(rr.get("planet_coords") or rplanet.get("coords") or "01:001:01")
            if rr.get("finish_ts") is not None:
                rem_i = max(1, int(math.ceil(float(rr["finish_ts"]) - self.clock.time())))
                hh, rem_m = divmod(rem_i, 3600)
                mm, ss = divmod(rem_m, 60)
                rem = f"{hh:02d}:{mm:02d}:{ss:02d}"
            else:
                rem = str(rr.get("remaining") or "18:01:22:29")
            prog = str(rr.get("progress") or "9%")
            list_id = int(rr.get("list_id", 18399581))
            abort_kind = str(rr.get("abort_kind") or "research")
            cancel_txt = str(rr.get("cancel_text") or "Cancel")
            show_cancel = bool(rr.get("show_cancel_anchor", True)) and int(ap["planet_id"]) == rpid
            cancel_cell = ""
            if show_cancel:
                abort_url = f"indexInternal.es?action=internalBuildItem&researchListID={list_id}{sq_amp}"
                cancel_cell = (
                    f'<a href=\'javascript:handleAbortRequest("{abort_kind}", "{abort_url}");\' '
                    f'class="bau">{cancel_txt}</a>'
                )
            planet_link = f'<a href="?action=internalResearch&newPlanet={rpid}{sq_amp}" class="bau">{pcoords}</a>'
            detail_link = f'<a href="indexInternal.es?action=internalDetail&type=research&id={rid}{sq_amp}"><img src="img.gif"/></a>'
            running_html = (
                '<table class="ecoshadow"><tr>'
                f'<td class="rahmen">{detail_link}</td>'
                f'<td class="rahmen"> {rname} (Level {rlvl}) on {pname} [{planet_link}] </td>'
                '<td class="rahmen"><div id="counter1"><table>'
                f'<tr><td><span id="sicntbar-1-1">{rem}</span></td>'
                f'<td rowspan="2"><span id="sicntbar-1-2">{prog}</span></td></tr>'
                f"<tr><td>{cancel_cell}</td></tr>"
                "</table></div></td>"
                "</tr></table>"
            )
        extra = f"<div>{active_msg}</div>" if active_msg else ""
        return "", f"<html><body>{switcher}{running_html}{extra}{''.join(cards)}</body></html>"

    def _render_weapon_factory_html(self, ap: dict[str, Any], sq_amp: str) -> str:
        switcher = self._planet_switcher_html("internalWeaponFactory")
        res = ap["resources"]
        cards: list[str] = []
        custom = ap.get("ship_offers")
        if custom is not None:
            for o in custom:
                sid_num = int(o["unit_id"])
                c = o["cost"]
                cost_str = f"{_fmt_dot_int(c[0])} Pig iron {_fmt_dot_int(c[1])} Metal {_fmt_dot_int(c[2])} Kryptonite {_fmt_dot_int(c[3])} Spice"
                inp_html = (
                    f'<input type="text" name="ship[{sid_num}]" value="0"/>'
                    if o.get("can_build", True)
                    else "<span>Locked</span>"
                )
                cards.append(
                    f'<table><tr><td><a href="indexInternal.es?action=internalDetail&type=ship&id={sid_num}{sq_amp}">{o["name"]}</a> '
                    f"Available: {o.get('owned', 0)} Required: {cost_str} {inp_html}</td></tr></table>"
                )
        else:
            for skey, slug in game_data.SHIP_SLUG_BY_KEY.items():
                sid_num = int(skey[1:])
                info = game_data.SHIPS.get(slug) or {}
                c = info.get("base_cost") or {}
                owned = int((ap.get("ships") or {}).get(skey, 0))
                unmet = game_data.missing_prerequisites(
                    "ships", slug, buildings=ap["buildings"], researches=self.researches
                )
                cost_str = (
                    f"{_fmt_dot_int(c.get('pig_iron', 0))} Pig iron "
                    f"{_fmt_dot_int(c.get('metal', 0))} Metal "
                    f"{_fmt_dot_int(c.get('kryptonite', 0))} Kryptonite "
                    f"{_fmt_dot_int(c.get('spice', 0))} Spice"
                )
                afford = (
                    res[0] >= c.get("pig_iron", 0)
                    and res[1] >= c.get("metal", 0)
                    and res[2] >= c.get("kryptonite", 0)
                    and res[3] >= c.get("spice", 0)
                )
                inp_html = (
                    f'<input type="text" name="ship[{sid_num}]" value="0"/>'
                    if (not unmet and afford)
                    else "<span>Locked / insufficient</span>"
                )
                cards.append(
                    f'<table><tr><td><a href="indexInternal.es?action=internalDetail&type=ship&id={sid_num}{sq_amp}">{info.get("name", slug)}</a> '
                    f"Available: {owned} Required: {cost_str} {inp_html}</td></tr></table>"
                )
        return (
            f"<html><body>{switcher}"
            f'<form action="indexInternal.es?action=internalBuildItem&buildShip=1{sq_amp}" method="POST">'
            f"{''.join(cards)}"
            f'<input type="submit" value="Build"/></form></body></html>'
        )

    def _render_economy_html(self, ap: dict[str, Any], sq_amp: str) -> str:
        switcher = self._planet_switcher_html("internalEconomy")
        rates = ap.get("economy_rates") or {}
        selects: list[str] = []
        for i in range(1, 6):
            rk = f"resource{i}"
            cur = int(rates.get(rk, 100))
            opts = "".join(
                f'<option value="{pct}"{' selected="selected"' if pct == cur else ""}>{pct}%</option>'
                for pct in range(100, -1, -10)
            )
            selects.append(f'<select name="{rk}">{opts}</select>')
        eco_js = (
            "<script>window.SI_TPL=window.SI_TPL||{};"
            f'SI_TPL.ecoOverview={{globalTime:60,sid:"{self.sid}",prodLeft:null,eventLeft:null}};</script>'
        )
        inv_nav = (
            '<nav class="ecoshadow rows-1" data-odd="" id="spaceinvasion-menu">'
            '<button class="menu__item is-active" data-targetid="setting-settings" data-uid="1">Production Settings</button>'
            '<button class="menu__item" data-targetid="setting-multi" data-uid="4">Bonus Inventory</button>'
            "</nav>"
        )
        inv_panel = (
            '<div class="menu-panel" id="setting-multi" style="display: block; max-height: 0px;">'
            "<center>"
            "<div><div>multi production stock <span>Capacity 0/10</span></div><div>no multi productions available</div></div>"
            "<div><div>alien bonus stock <span>Capacity 0/10</span></div><div>no alien bonus items in inventory</div></div>"
            "</center></div>"
        )
        return (
            f"<html><body>{switcher}{eco_js}{inv_nav}"
            f'<form id="ress" action="indexInternal.es?action=internalEconomy{sq_amp}" method="POST">'
            f"{''.join(selects)}"
            f'<input type="submit" value="Calculate"/></form>{inv_panel}</body></html>'
        )

    def _galaxy_blackhole_snapshot(self, gal: int, sys_num: int) -> dict[str, Any]:
        hole = self.alien_holes.get((gal, sys_num))
        if hole is None:
            return {"hasHole": False, "hole": None, "my": None, "shipdata": dict(self.alien_shipdata), "issue": None}
        my_obj: dict[str, Any] = {
            "points": int(self.account_points),
            "ships": {"plan": dict(self.alien_plan_ships)},
            "alien": {"ha": {"l": int(self.alien_ha_left), "m": int(self.alien_ha_max)}},
        }
        shipdata = {k: dict(v) for k, v in self.alien_shipdata.items()}
        issue: Any = True
        t_obj = hole.get("t")
        if not isinstance(t_obj, dict):
            issue = ""
        elif self.alien_is_spectral:
            issue = "Spectral black hole"
        elif int(hole.get("al", 0)) <= 0:
            issue = "No attacks left"
        elif hole.get("att"):
            issue = "Already attacked"
        else:
            lvl = int(hole.get("l", 0))
            pts = int(self.account_points)
            if not ((pts < 25_000_000 and lvl == 0) or (pts >= 25_000_000 and lvl > 0)):
                issue = "Attack zone mismatch"
            else:
                tot_pow = sum(
                    int(self.alien_plan_ships.get(sk, 0)) * float((shipdata.get(sk) or {}).get("damage", 0))
                    for sk in self.alien_plan_ships
                )
                if tot_pow < float(t_obj.get("p", 0)):
                    issue = "Not enough power"
                else:
                    req_s = t_obj.get("s") or {}
                    for sk, sv in req_s.items():
                        need = int(sv.get("a", 0)) if isinstance(sv, dict) else int(sv)
                        if int(self.alien_plan_ships.get(str(sk), 0)) < need:
                            issue = "Missing required ships"
                            break
        return {"hasHole": True, "hole": copy.deepcopy(hole), "my": my_obj, "shipdata": shipdata, "issue": issue}

    def _render_galaxy_2d_html(
        self, ap: dict[str, Any], by_pos: dict[int, dict[str, Any]], gal: int, sys_num: int, sq_amp: str
    ) -> str:
        used_slots = len(
            [f for f in self.launched_fleets if int(f.get("origin_planet_id", -1)) == int(ap["planet_id"])]
        )
        max_slots = max(1, int(ap.get("fleet_slots_max", 1 + int((ap.get("buildings") or {}).get("b10", 0)))))
        s10_cnt = max(0, int((ap.get("ships") or {}).get("s10", 0)))
        can_spy = used_slots < max_slots and s10_cnt > 0
        planets_json: dict[str, dict[str, Any]] = {}
        hits_html: list[str] = []
        for pos in range(1, 17):
            s = by_pos.get(pos)
            pid_pos = gal * 100000 + sys_num * 100 + pos
            if s:
                row: dict[str, Any] = {
                    "id": pid_pos,
                    "position": pos,
                    "uid": int(s.get("uid", 0 if s.get("status_color") == "free" else 50000 + pos)),
                    "name": str(s.get("name") or ""),
                    "uname": str(s.get("owner") or ""),
                    "spacia": bool(s.get("is_spacia")),
                    "status_color": str(s.get("status_color") or "yellow"),
                }
                if s.get("has_debris"):
                    raw_rub = s.get("rubble")
                    row["rubble"] = (
                        list(raw_rub)
                        if isinstance(raw_rub, (list, tuple)) and len(raw_rub) == 4
                        else [1000, 1000, 0, 0]
                    )
                if s.get("asteroid"):
                    row["asteroid"] = True
                if s.get("colonize"):
                    row["colonize"] = s["colonize"]
                if s.get("temperature") is not None:
                    row["temperature"] = s["temperature"]
            else:
                row = {"id": pid_pos, "position": pos, "uid": 0, "name": "", "uname": "", "colonize": [150, 250, 0]}
            planets_json[str(pos)] = row
            occ_html = ""
            if s:
                sc = _html_escape(str(row.get("status_color") or "yellow"))
                pname_esc = _html_escape(str(row.get("name") or ""))
                uname_esc = _html_escape(str(row.get("uname") or ""))
                name_tag = (
                    f'<span class="spacia-planet">{pname_esc}</span>' if row.get("spacia") else f"<b>{pname_esc}</b>"
                )
                own_part = f" ({uname_esc})" if uname_esc else ""
                rubble_html = (
                    '<div class="rubble-orbit" name="rubblefield"></div>'
                    if row.get("rubble")
                    else '<div class="rubble-orbit" name="rubblefield" style="display:none;"></div>'
                )
                astro_html = f'<div name="astro" id="astro-{pos}"></div>' if row.get("asteroid") else ""
                occ_html = f'<span data-status="{sc}">{name_tag}{own_part}</span>{rubble_html}{astro_html}'
            hits_html.append(
                f'<div class="planet-hit" data-planet="{pid_pos}">'
                f'<div onclick="si.clickPlanet({pid_pos});"><div>{pos}</div>{occ_html}</div>'
                f"</div>"
            )
        json_payload = json.dumps(
            {
                "position": {"galaxy": gal, "system": sys_num, "able": True, "galaxies": 5, "systems": 400},
                "planets": planets_json,
                "my": {
                    "planet": {"id": ap["planet_id"], "coords": ap["coords"], "name": ap["name"]},
                    "on": {"slots": {"used": used_slots, "max": max_slots}},
                    "ships": {"spy": s10_cnt},
                },
            }
        )
        spy_disp = "display:block;" if can_spy else "display:none;"
        slots_disp = "display:block;" if used_slots >= max_slots else "display:none;"
        bh_html = ""
        if (gal, sys_num) in self.alien_holes:
            bh_html = (
                f'<div id="hole-container" data-bh-gal="{gal}" data-bh-sys="{sys_num}">'
                '<div class="bh-hit" onclick="si.clickBlackHole(event);">Black Hole</div>'
                '<div id="blackhole-context"></div>'
                '<div id="blackhole-attack" style="display:none;"></div>'
                "</div>"
            )
        return (
            "<html><body>"
            "<script>window.SI_TPL = window.SI_TPL || {}; "
            "SI_TPL.galaxy = {maxGalaxies: 5, maxSystem: 400};</script>"
            f'<span id="planet-coords">{ap["coords"]}</span>'
            f'<span id="planet-name">{ap["name"]}</span>'
            f'<span id="planet-slots">{used_slots} / {max_slots}</span>'
            f'<img src="img/gal_back.gif" onclick="si.navigateGalaxy(-1);" alt="-"/>'
            f'<input type="text" id="fa-gal" value="{gal}"/>'
            f'<img src="img/gal_forward.gif" onclick="si.navigateGalaxy(1);" alt="+"/>'
            f'<img src="img/gal_back.gif" onclick="si.navigateSystem(-1);" alt="-"/>'
            f'<input type="text" id="fa-sun" value="{sys_num}"/>'
            f'<img src="img/gal_forward.gif" onclick="si.navigateSystem(1);" alt="+"/>'
            '<input type="text" id="fa-pla" value="1"/>'
            f'<textarea id="json-element" style="display:none;">{json_payload}</textarea>'
            '<div id="galaxy-message" style="display:none;">'
            '<div id="message-fleetstart" style="display:none;">Mission started successfully!</div>'
            '<div id="message-fleetstart-2" style="display:none;">Mission started (<span id="target-coords"></span>)</div>'
            '<div id="message-error" style="display:none;"><span id="message-error-text"></span></div>'
            '<div id="pageview-error" style="display:none;"><span id="pageview-amount"></span></div>'
            "</div>"
            f'<div id="galaxy-view"><div id="galaxy-container">{bh_html}{"".join(hits_html)}</div></div>'
            '<div id="galaxy-bar">'
            f'<div id="flight-spy" style="{spy_disp}" onmouseover="si.overSpionage();" onmouseout="si.outSpionage();">'
            f'<div id="flight-spy-ships">{s10_cnt}</div>'
            '<input type="text" id="fleet-spy" value="1"/>'
            '<span class="fas fa-search" onclick="si.startFlight(\'spy\',event);"></span>'
            '<div id="spionage-target" style="display:none;">Target: '
            '<select id="flight-spy-target" onclick="si.lockSpionage(this);">'
            '<option value="0">Planet</option><option value="1">Asteroid</option>'
            "</select></div></div>"
            f'<div id="flight-slots" style="{slots_disp}">No free fleet slots</div>'
            "</div>"
            "</body></html>"
        )

    def _render_galaxy_html(self, gal: int, sys_num: int, sq_amp: str) -> str:
        by_pos = {int(s["position"]): s for s in self.galaxy_systems.get((gal, sys_num), [])}
        if self.galaxy_layout == "2d_map":
            return self._render_galaxy_2d_html(self._active_planet(), by_pos, gal, sys_num, sq_amp)
        if self.galaxy_layout == "empty":
            by_pos = {}
        header = f'<div class="galaxy-header">Galaxy [{gal:02d}:{sys_num:03d}]</div>'
        nav_form = (
            f'<form action="indexInternal.es?action=internalGalaxy{sq_amp}" method="POST">'
            f'<input type="text" name="galaxy" value="{gal}"/>'
            f'<input type="text" name="system" value="{sys_num}"/>'
            f'<input type="submit" value="Show"/>'
            f"</form>"
        )
        bh_html = ""
        if (gal, sys_num) in self.alien_holes:
            bh_html = (
                f'<div id="hole-container" data-bh-gal="{gal}" data-bh-sys="{sys_num}">'
                '<div class="bh-hit" onclick="si.clickBlackHole(event);">Black Hole</div>'
                '<div id="blackhole-context"></div>'
                '<div id="blackhole-attack" style="display:none;"></div>'
                "</div>"
            )
        if self.galaxy_layout == "modern_div":
            rows = []
            for pos in range(1, 17):
                s = by_pos.get(pos)
                if s:
                    color = s.get("status_color", "yellow")
                    debris = '<span class="debris">Debris</span>' if s.get("has_debris") else ""
                    spy = f'<a href="{s["spy_href"]}{sq_amp}">Spy</a>' if s.get("spy_href") else ""
                    rows.append(
                        f'<div class="galaxy-row galaxy_{color}" data-pos="{pos}">'
                        f'<span class="pos">{pos}</span> <span class="pname">{s["name"]}</span> '
                        f'<span class="owner">{s["owner"]}</span> {debris} {spy}</div>'
                    )
                else:
                    rows.append(f'<div class="galaxy-row" data-pos="{pos}"><span class="pos">{pos}</span></div>')
            return f"<html><body>{header}{nav_form}{bh_html}{''.join(rows)}</body></html>"

        trs: list[str] = []
        for pos in range(1, 17):
            s = by_pos.get(pos)
            if s:
                color = s.get("status_color", "yellow")
                debris = " debris" if s.get("has_debris") else ""
                spy = f'<a href="{s["spy_href"]}{sq_amp}">Spy</a>' if s.get("spy_href") else ""
                if self.galaxy_layout == "icon_table":
                    trs.append(
                        f'<tr class="galaxy_{color}">'
                        f'<td><img src="p.png" alt="planet"/></td>'
                        f"<td>[{pos:02d}]</td>"
                        f'<td><span class="galaxy_{color}">{s["name"]}</span>{debris}</td>'
                        f"<td>{s['owner']}</td>"
                        f"<td>{spy}</td></tr>"
                    )
                else:
                    trs.append(
                        f'<tr class="galaxy_{color}">'
                        f"<td>{pos}</td>"
                        f'<td><span class="galaxy_{color}">{s["name"]}</span>{debris}</td>'
                        f"<td>{s['owner']}</td>"
                        f"<td>{spy}</td></tr>"
                    )
            else:
                if self.galaxy_layout == "icon_table":
                    trs.append(f"<tr><td></td><td>[{pos:02d}]</td><td></td><td></td><td></td></tr>")
                else:
                    trs.append(f"<tr><td>{pos}</td><td></td><td></td><td></td></tr>")
        return f"<html><body>{header}{nav_form}{bh_html}<table>{''.join(trs)}</table></body></html>"

    def _render_fleet_step1_html(self, ap: dict[str, Any], sq_amp: str) -> str:
        ships = ap.get("ships") or {}
        if self.fleet_form_dialect == "named_fleet":
            inputs = "".join(
                f'<label>{skey}: <input type="text" name="ship_{skey[1:]}" value="0"/></label>'
                for skey, qty in ships.items()
                if int(qty or 0) > 0
            )
            return (
                "<html><body>"
                f'<form name="fleet" action="indexInternal.es?action=internalSendFleet{sq_amp}" method="POST">'
                f"{inputs}"
                '<input type="text" name="gal" value="2"/><input type="text" name="sun" value="380"/><input type="text" name="pla" value="4"/>'
                '<input type="submit" value="Continue"/></form></body></html>'
            )

        # Standard SpaceInvasion dialect (real internalFleet.html layout):
        # 1) Header carries #planet-chooser + hidden <form name="fselect"><select name="planet"> (newPlanet=<pid>)
        # 2) <form name="fleet" action="...internalSendFleet..."> holds BOTH target/favourites <select name="planet">,
        #    ship[N] inputs, and gal/sun/pla fields (and NO #planet-coords on internalFleet!)
        header_switcher = self._planet_switcher_html("internalFleet")
        fav_opts = '<option value="::">Your Favourites</option>' + "".join(
            f'<option value="{p["coords"]}">Fav {p["name"]}</option>' for p in self.planets.values()
        )
        planet_dest_opts = '<option value="">Please select</option>' + "".join(
            f'<option value="{p["coords"]}">{p["name"]} [{p["coords"]}]</option>' for p in self.planets.values()
        )
        ship_inputs = "".join(
            f'<label>{skey} (max {int(qty)}): <input type="text" name="ship[{skey[1:]}]" value="0"/></label>'
            for skey, qty in ships.items()
            if int(qty or 0) > 0
        )
        send_form = (
            f'<form name="fleet" action="indexInternal.es?action=internalSendFleet{sq_amp}" method="POST">'
            f'<select name="planet">{fav_opts}</select>'
            f'<select name="planet">{planet_dest_opts}</select>'
            f"{ship_inputs}"
            '<input type="text" name="gal" value="2"/>'
            '<input type="text" name="sun" value="380"/>'
            '<input type="text" name="pla" value="1"/>'
            '<input type="submit" value="Continue"/>'
            "</form>"
        )
        actions_table_html = self._render_fleet_actions_table_html(sq_amp) if self.render_fleet_actions_table else ""
        return (
            "<html><body>"
            f"<script>window.SI_TPL = window.SI_TPL || {{}}; SI_TPL.headerLoad={{planetID:{ap['planet_id']}}};</script>"
            f"{header_switcher}{send_form}{actions_table_html}</body></html>"
        )

    def _render_fleet_actions_table_html(self, sq_amp: str) -> str:
        from backend.core import catalog as game_data

        ship_names = {
            k: str(game_data.SHIPS[slug]["name"])
            for k, slug in game_data.SHIP_SLUG_BY_KEY.items()
            if slug in game_data.SHIPS
        }
        mission_names = {
            "1": "Attack",
            "2": "Recycle",
            "3": "Transport",
            "4": "Station",
            "5": "Escape flight",
            "6": "Spy",
        }
        rows_html: list[str] = []
        for idx, lf in enumerate(self.launched_fleets, start=1):
            fid = str(lf.get("flight_id") or "")
            ships = lf.get("ships") or {}
            units = sum(int(v) for v in ships.values() if int(v) > 0)
            outbound = bool(lf.get("outbound", True))
            leg_tag = "(O)" if outbound else "(R)"
            m_lbl = mission_names.get(str(lf.get("mission") or "").upper(), str(lf.get("mission") or "Escape flight"))
            if str(lf.get("mission") or "").upper() == "SAVE":
                m_lbl = "Escape flight"
            ship_lines = "".join(
                f"{int(qty)} {ship_names[skey]}<br/>"
                for skey, qty in ships.items()
                if int(qty) > 0 and skey in ship_names
            )
            rem_s = max(0, int(lf.get("remaining_seconds", 3600)))
            hh, rem_m = divmod(rem_s, 3600)
            mm, ss = divmod(rem_m, 60)
            hms = f"{hh:02d}:{mm:02d}:{ss:02d}"
            abort_html = (
                f'<form action="indexInternal.es?action=internalFleet{sq_amp}" method="POST" style="display:inline">'
                f'<input name="abort" type="hidden" value="{fid}"/>'
                f'<div class="fa-countdown">{hms}</div>'
                f'<input class="planet" type="submit" value="Recall"/></form>'
                if outbound and fid
                else "&nbsp;"
            )
            rows_html.append(
                f'<tr><td class="nachricht fa-c-no">{idx}</td>'
                f'<td class="nachricht fa-c-count"><span class="fa-tooltip-wrap">'
                f'<a class="bau" href="#" onclick="return false;"> {units} Unit(s) {leg_tag} </a>'
                f'<span class="fa-tooltip chat_background">{ship_lines}<hr/>None</span></span></td>'
                f'<td class="nachricht fa-c-mission">{m_lbl}</td>'
                f'<td class="nachricht fa-c-start"><span class="fa-coord">{lf.get("origin_coords", "")}</span></td>'
                f'<td class="nachricht fa-c-starttime">2026-11-26 04:00:00</td>'
                f'<td class="nachricht fa-c-dest"><span class="fa-coord">{lf.get("target_coords", "")}</span></td>'
                f'<td class="nachricht fa-c-arrival">2026-11-26 05:00:00</td>'
                f'<td class="nachricht fa-c-abort">{abort_html}</td></tr>'
            )
        return f'<table class="fleetactions-table"><tbody id="fleetactions.body">{"".join(rows_html)}</tbody></table>'

    def _render_fleet_step2_html(self, ap: dict[str, Any], sq_amp: str) -> str:
        if self.colonize_step2_override_html:
            return self.colonize_step2_override_html.replace("{sq_amp}", sq_amp)
        if self.fleet_form_dialect == "named_fleet":
            return (
                "<html><body>"
                f'<form action="indexInternal.es?action=internalSendFleet&step=launch{sq_amp}" method="POST">'
                '<label><input type="radio" id="mission_1" name="mission" value="1"/> Attack</label>'
                '<label><input type="radio" id="mission_6" name="mission" value="6"/> Spying</label>'
                '<input type="submit" value="Launch Fleet"/></form></body></html>'
            )
        teleport_extra = ""
        if self.enable_teleport_mission:
            teleport_extra = (
                '<label><input type="radio" id="mission_10" name="mission" value="10"/> Teleport</label>'
                '<input type="text" name="res1" value="0"/>'
                '<input type="text" name="res2" value="0"/>'
                '<input type="text" name="res3" value="0"/>'
                '<input type="text" name="res4" value="0"/>'
            )
        if self.fleet_step2_speed_select:
            speed_opts = "".join(
                f'<option value="{pct}"' + (' selected="selected"' if pct == 100 else "") + f">{pct}%</option>"
                for pct in range(100, 0, -10)
            )
            speed_ctrl_html = f'<select name="speed" onchange="updateFlightSpeed(this);">{speed_opts}</select>'
        else:
            # Standard dialect includes decoy #fav_form + speed radio value="1" before mission radios!
            speed_ctrl_html = (
                '<label><input type="radio" name="speed" value="1"/> 10%</label>'
                '<label><input type="radio" name="speed" value="10" checked="checked"/> 100%</label>'
            )
        return (
            "<html><body>"
            f'<form id="fav_form" action="indexInternal.es?action=internalFleet{sq_amp}" method="POST">'
            '<input type="submit" value="Save Fav"/></form>'
            f'<form id="send_fleet_form" action="indexInternal.es?action=internalSendFleet&step=launch{sq_amp}" method="POST">'
            f"{speed_ctrl_html}"
            '<label><input type="radio" id="mission_1" name="mission" value="1"/> Attack</label>'
            '<label><input type="radio" id="mission_2" name="mission" value="2"/> Recycle</label>'
            '<label><input type="radio" id="mission_3" name="mission" value="3"/> Transport</label>'
            '<label><input type="radio" id="mission_5" name="mission" value="5"/> Escape flight</label>'
            '<label><input type="radio" id="mission_6" name="mission" value="6"/> Spying</label>'
            f"{teleport_extra}{self.colonize_step2_extra_html}"
            '<input type="text" name="roheisen" value="0"/>'
            '<input type="text" name="metall" value="0"/>'
            '<input type="text" name="kryptonit" value="0"/>'
            '<input type="text" name="spice" value="0"/>'
            '<input type="submit" value="Launch Fleet"/></form></body></html>'
        )

    def _execute_spy_mission(self, ap: dict[str, Any], target_coords: str, probe_count: int = 1) -> None:
        rep = self.spy_reports.get(target_coords)
        if rep is None:
            rep = {
                "owner": "Unknown",
                "resources": {"pig_iron": 15000, "metal": 10000, "kryptonite": 5000, "spice": 2000},
                "fleet": {},
                "defense": {"d1": 1},
                "dug_in": False,
                "is_spacia": False,
            }
        res = rep.get("resources") or {}
        parts = [
            f"Espionage report for {target_coords}",
            f"{'Spacia' if rep.get('is_spacia') else rep.get('owner', '')}",
            f"Pig iron: {_fmt_dot_int(res.get('pig_iron', 0))}",
            f"Metal: {_fmt_dot_int(res.get('metal', 0))}",
            f"Kryptonite: {_fmt_dot_int(res.get('kryptonite', 0))}",
            f"Spice: {_fmt_dot_int(res.get('spice', 0))}",
        ]
        for skey, qty in (rep.get("fleet") or {}).items():
            slug = game_data.SHIP_SLUG_BY_KEY.get(skey)
            uname = (game_data.SHIPS.get(slug or "") or {}).get("name", skey)
            parts.append(f"{uname}: {_fmt_dot_int(qty)}")
        for dkey, qty in (rep.get("defense") or {}).items():
            slug = game_data.DEFENSE_SLUG_BY_KEY.get(dkey)
            uname = (game_data.DEFENSES.get(slug or "") or {}).get("name", dkey)
            parts.append(f"{uname}: {_fmt_dot_int(qty)}")
        if rep.get("dug_in") is True:
            parts.append("Defenses are dug-in")
        elif rep.get("dug_in") is False:
            parts.append("Defenses are not dug-in")
        if rep.get("uninhabited_fields") is not None:
            parts.append(f"approx. {rep['uninhabited_fields']} fields")

        msg_html = f'<div class="spio-report">{" ".join(parts)}</div>'
        self.spio_messages.append(msg_html)
        self.unread_messages["spio"] = int(self.unread_messages.get("spio", 0)) + 1
        self.launched_fleets.append(
            {
                "ts": self.clock.time(),
                "origin_planet_id": ap["planet_id"],
                "origin_coords": ap["coords"],
                "target_coords": target_coords,
                "mission": "6",
                "ships": {"s10": probe_count},
            }
        )

    def _handle_fleet_launch(self, ap: dict[str, Any], form_data: dict[str, Any], sq_amp: str) -> tuple[str, str]:
        p1 = self._last_fleet_payload or {}
        gal = int(p1.get("gal") or form_data.get("gal") or 1)
        sun = int(p1.get("sun") or form_data.get("sun") or 1)
        pla = int(p1.get("pla") or form_data.get("pla") or 1)
        target_coords = f"{gal:02d}:{sun:03d}:{pla:02d}"
        mission = str(form_data.get("todo") or form_data.get("mission") or "1")

        ships_sent: dict[str, int] = {}
        for k, v in p1.items():
            m = re.fullmatch(r"ship(?:_(\d+)|\[(\d+)\])", str(k))
            if not m:
                continue
            sid_num = int(m.group(1) or m.group(2))
            qty = max(0, int(v or 0))
            if qty > 0:
                skey = f"s{sid_num}"
                ships_sent[skey] = qty
                if self.deduct_dispatched_ships:
                    ap["ships"][skey] = max(0, int(ap["ships"].get(skey, 0)) - qty)

        if mission == "6":
            self._execute_spy_mission(ap, target_coords, probe_count=ships_sent.get("s10", 1))
        else:
            cargo = {}
            if mission == "10" and self.enable_teleport_mission:
                for rk, fk in (("pig_iron", "res1"), ("metal", "res2"), ("kryptonite", "res3"), ("spice", "res4")):
                    cargo[rk] = max(0, int(form_data.get(fk) or 0))
                src_tp = self.teleporter_pages.get(int(ap["planet_id"]))
                if src_tp is not None:
                    src_tp["particles"] = max(0, int(src_tp.get("particles", 0)) - int(src_tp.get("jump_cost", 50_000)))
                    src_tp["portal_active"] = False
                dst_p = next((p for p in self.planets.values() if p.get("coords") == target_coords), None)
                if dst_p is not None:
                    dst_tp = self.teleporter_pages.get(int(dst_p["planet_id"]))
                    if dst_tp is not None:
                        dst_tp["particles"] = max(
                            0, int(dst_tp.get("particles", 0)) - int(dst_tp.get("jump_cost", 50_000))
                        )
                        dst_tp["portal_active"] = False
                    for idx, rk in enumerate(("pig_iron", "metal", "kryptonite", "spice")):
                        amt = min(int(ap["resources"][idx]), int(cargo.get(rk, 0)))
                        ap["resources"][idx] -= amt
                        dst_p["resources"][idx] += amt
            elif mission in ("5", "SAVE", "3", "TRANSPORT", "4", "COLONIZE", "COLONIZE-RK"):
                parsed_cargo: dict[str, int] = {}
                for rk, fkeys in (
                    ("pig_iron", ("fleet_roh", "roheisen")),
                    ("metal", ("fleet_met", "metall")),
                    ("kryptonite", ("fleet_kry", "kryptonit")),
                    ("spice", ("fleet_spi", "spice")),
                ):
                    raw_val = next((form_data.get(fk) for fk in fkeys if form_data.get(fk) is not None), 0)
                    parsed_cargo[rk] = max(0, int(raw_val or 0))
                if any(parsed_cargo.values()):
                    cargo = parsed_cargo
                    for idx, rk in enumerate(("pig_iron", "metal", "kryptonite", "spice")):
                        amt = min(int(ap["resources"][idx]), int(cargo.get(rk, 0)))
                        ap["resources"][idx] -= amt
            raw_speed = form_data.get("speed")
            fid_str = str(self._next_flight_id)
            self._next_flight_id += 1
            self.launched_fleets.append(
                {
                    "flight_id": fid_str,
                    "outbound": True,
                    "returning": False,
                    "remaining_seconds": 3600,
                    "ts": self.clock.time(),
                    "origin_planet_id": ap["planet_id"],
                    "origin_coords": ap["coords"],
                    "target_coords": target_coords,
                    "mission": mission,
                    "ships": ships_sent,
                    **({"speed": str(raw_speed)} if (self.fleet_step2_speed_select and raw_speed is not None) else {}),
                    **({"cargo": cargo} if cargo else {}),
                }
            )
        step1_body = self._render_fleet_step1_html(ap, sq_amp).removeprefix("<html><body>")
        return (
            f"indexInternal.es?action=internalFleet{sq_amp}",
            f"<html><body><div class='success'>Fleet dispatched to {target_coords} (mission={mission}).</div>{step1_body}",
        )

    def _render_spio_messages_html(self) -> str:
        self.unread_messages["spio"] = 0
        body = "".join(self.spio_messages) if self.spio_messages else "<div>No espionage messages.</div>"
        return f"<html><body>{body}</body></html>"

    def _render_battle_messages_html(self) -> str:
        self.unread_messages["battle"] = 0
        body = "".join(self.battle_messages) if self.battle_messages else "<div>No battle reports.</div>"
        return f"<html><body>{body}</body></html>"

    def _render_alien_html(
        self,
        action: str,
        sq_amp: str,
        *,
        qs: dict[str, list[str]],
        form_data: Optional[dict[str, Any]],
    ) -> str:
        if action == "internalAlien":
            if qs.get("create", [""])[0] == "1" or form_data is not None:
                self.alien_fleet_assembled = True
                self.action_log.append({"action": "alien_wave_setup", "ships": dict(form_data or {})})
            if self.alien_fleet_assembled:
                return (
                    '<html><body><div class="page-content">'
                    "<div>active attack wave</div>"
                    '<div>left: <span id="counter-wave">03:17:53:07</span></div>'
                    "<div>2026-11-20 => 2026-11-26</div>"
                    "<div>Alien wave fleet assembled and ready.</div>"
                    "<table><tr><td>Attacks:</td><td>0 / 100</td></tr>"
                    "<tr><td>emblems looted:</td><td>0 / 1.500</td></tr>"
                    "<tr><td>spice looted:</td><td>0 / 500.000</td></tr></table>"
                    "<div>fleet strength (start): 4.800 (100%)</div>"
                    "<div>fleet strength (current): 4.800 (100%)</div>"
                    "<table><tr><td>Ship</td><td>remaining fleets / Start-Fleets</td></tr>"
                    '<tr><td><a href="indexInternal.es?action=internalDetail&amp;type=ship&amp;id=1">Small transport</a></td><td>10 / 10</td></tr>'
                    '<tr><td><a href="indexInternal.es?action=internalDetail&amp;type=ship&amp;id=2">Large transport</a></td><td>20 / 20</td></tr>'
                    '<tr><td><a href="indexInternal.es?action=internalDetail&amp;type=ship&amp;id=4">Small fighter</a></td><td>10 / 10</td></tr></table>'
                    f'<a href="indexInternal.es?action=internalAlienScan{sq_amp}">Alien scanner</a>'
                    "</div></body></html>"
                )
            rows = (
                '<tr><td>Small transport</td><td><input type="text" value="0" id="ship-1" name="ship1">'
                ' / <a href="javascript:app.setShip(1, 47);">47</a></td></tr>'
                '<tr><td>Large transport</td><td><input type="text" value="0" id="ship-2" name="ship2">'
                ' / <a href="javascript:app.setShip(2, 104);">104</a></td></tr>'
                '<tr><td>Small fighter</td><td><input type="text" value="0" id="ship-4" name="ship4">'
                ' / <a href="javascript:app.setShip(4, 145);">145</a></td></tr>'
            )
            tpl = 'SI_TPL.alien={beta:false,mypower:10168,ships:[[1,{"s":0,"a":47,"p":2,"min":0}],[2,{"s":0,"a":104,"p":5,"min":0}],[4,{"s":0,"a":145,"p":50,"min":0}],]};'
            return (
                '<html><body><div class="page-content">'
                "<div>active attack wave</div>"
                '<div>left: <span id="counter-wave">03:17:53:07</span></div>'
                "<div>2026-11-20 => 2026-11-26</div>"
                "<div>You haven't compose a fleet for this weeks attack wave!</div>"
                '<div id="setup-confirm" style="display:none;">Are you sure? <span id="miss-dmg"></span>'
                ' Damage is not used! <div onclick="app.send();">setup fleet now</div></div>'
                f'<form action="indexInternal.es?action=internalAlien&amp;create=1{sq_amp}" method="POST" id="fleet-create">'
                f'<input type="hidden" name="sid" value="{self.sid}">'
                f"<table>{rows}</table>"
                '<div>fleet power: <span id="fleet-dmg">0</span> available (tactical) fleet strength (25%): 10.168</div>'
                '<input type="button" id="goButton" value="compose fleet" onclick="app.setup();">'
                "</form>"
                f'<div><a href="indexInternal.es?action=internalAlienScan{sq_amp}">Alien scanner</a> '
                f'<a href="indexInternal.es?action=internalAlienShop{sq_amp}">Alien shop</a></div>'
                f"<script>window.SI_TPL=window.SI_TPL||{{}};{tpl}</script>"
                "</div></body></html>"
            )
        if action == "internalAlienScan":
            return (
                '<html><body><div class="page-content">'
                f"<div>Screen: {action}</div><div>Alien Scanner</div>"
                '<div class="bh-container bh-bg-l0" id="hole-9001" style="display: none;">'
                '<a href="javascript:openGalaxyMapView(2, 380);"> [02:380] </a>'
                '<div class="bh-container-normal"><div class="header">Attack:</div> 400</div>'
                '<div class="bh-container-normal"><div class="header">Ships:</div>'
                "<table><tr><td>2x</td><td>Small fighter</td></tr></table></div>"
                '<div class="bh-container-normal"><div class="header">rewards:</div>'
                '<table><tr><td>100.000</td><td>Spice</td></tr><tr><td>5</td><td><img src="/images/client/emblem.png"></td></tr></table></div>'
                "</div>"
                '<div class="bh-container bh-bg-l1" id="hole-9002" style="display: none;">'
                '<a href="javascript:openGalaxyMapView(3, 125);"> [03:125] </a>'
                '<div class="bh-container-normal"><div class="header">Attack:</div> 25.000</div>'
                '<div class="bh-container-normal"><div class="header">Ships:</div> no ships</div>'
                '<div class="bh-container-normal"><div class="header">rewards:</div>'
                '<table><tr><td>2.500.000</td><td>Spice</td></tr><tr><td>20</td><td><img src="/images/client/emblem.png"></td></tr>'
                '<tr><td>13</td><td><span class="mentor_star"></span></td></tr></table></div>'
                "</div>"
                f'<a href="indexInternal.es?action=internalAlien{sq_amp}">Back to wave</a>'
                "</div></body></html>"
            )
        return f'<html><body><div class="page-content"><div>Screen: {action}</div></div></body></html>'


class _FrameState:
    def __init__(self, frame_id: str, url: str, html: str) -> None:
        self.frame_id = frame_id
        self.url = url
        self.previous_url = url
        self.html = html
        self.soup = BeautifulSoup(html, "html.parser")
        self.gen_id = 1
        self.ready_polls_remaining = 0
        self.pending_url: Optional[str] = None
        self.pending_html: Optional[str] = None
        self.window_vars: dict[str, Any] = {}
        self.hidden_ids: set[str] = set()
        self._init_hidden()

    def _init_hidden(self) -> None:
        self.hidden_ids.clear()
        for el in self.soup.find_all(id=True):
            style = str(el.get("style") or "").replace(" ", "").lower()
            if "display:none" in style:
                self.hidden_ids.add(str(el["id"]))

    def commit_now(self, new_url: str, new_html: str) -> None:
        self.previous_url = self.url
        self.url = new_url
        self.html = new_html
        self.soup = BeautifulSoup(new_html, "html.parser")
        self.gen_id += 1
        self.window_vars.clear()
        self.ready_polls_remaining = 0
        self.pending_url = None
        self.pending_html = None
        self._init_hidden()

    def start_async(self, new_url: str, new_html: str, polls: int) -> None:
        self.pending_url = new_url
        self.pending_html = new_html
        self.ready_polls_remaining = polls

    def maybe_advance_poll(self) -> None:
        if self.ready_polls_remaining <= 0:
            return
        self.ready_polls_remaining -= 1
        if self.ready_polls_remaining == 0 and self.pending_url is not None and self.pending_html is not None:
            self.commit_now(self.pending_url, self.pending_html)


def _find_tags(root: Any, by: str, value: str) -> list[Any]:
    if by == By.ID:
        hit = root.find(id=value)
        return [hit] if hit is not None else []
    if by == By.NAME:
        return list(root.find_all(attrs={"name": value}))
    if by == By.TAG_NAME:
        return list(root.find_all(value))
    if by == By.CLASS_NAME:
        return list(root.select(f".{value}"))
    if by == By.CSS_SELECTOR:
        return list(root.select(value))
    if by == By.LINK_TEXT:
        return [a for a in root.find_all("a") if a.get_text(strip=True) == value]
    if by == By.PARTIAL_LINK_TEXT:
        return [a for a in root.find_all("a") if value in a.get_text(strip=True)]
    raise ValueError(f"Unsupported By selector: {by!r}")


class FakeWebElement:
    """bs4-backed Selenium WebElement supporting Select, forms, inputs, clicks, and staleness."""

    def __init__(self, driver: FakeDriver, frame_id: Optional[str], gen_id: int, tag: Any) -> None:
        self._driver = driver
        self._frame_id = frame_id
        self._gen_id = gen_id
        self._tag = tag

    def _assert_fresh(self) -> Optional[_FrameState]:
        if self._frame_id is None:
            return None
        frame = self._driver._frames[self._frame_id]
        if self._gen_id != frame.gen_id:
            raise StaleElementReferenceException(f"Stale element in {self._frame_id}")
        return frame

    @property
    def tag_name(self) -> str:
        self._assert_fresh()
        return str(self._tag.name or "").lower()

    @property
    def text(self) -> str:
        self._assert_fresh()
        return " ".join(self._tag.get_text(" ", strip=True).split())

    def get_dom_attribute(self, name: str) -> Optional[str]:
        self._assert_fresh()
        val = self._tag.get(name)
        if val is None:
            return None
        if isinstance(val, list):
            return " ".join(str(x) for x in val)
        return str(val)

    def get_attribute(self, name: str) -> Optional[str]:
        self._assert_fresh()
        if name == "textContent":
            return str(self._tag.get_text())
        if name == "outerHTML":
            return str(self._tag)
        val = self._tag.get(name)
        if name in ("selected", "checked", "disabled", "multiple"):
            return "true" if self._tag.has_attr(name) else None
        if name == "value" and self._tag.name == "option" and val is None:
            return str(self._tag.get_text(strip=True))
        if name == "value" and self._tag.name == "select" and val is None:
            s_opt = self._tag.find("option", selected=True) or self._tag.find("option")
            if s_opt is not None:
                o_val = s_opt.get("value")
                return str(o_val) if o_val is not None else str(s_opt.get_text(strip=True))
        if val is None:
            return None
        if isinstance(val, list):
            return " ".join(str(x) for x in val)
        return str(val)

    def is_displayed(self) -> bool:
        frame = self._assert_fresh()
        node: Any = self._tag
        while isinstance(node, Tag):
            el_id = str(node.get("id") or "")
            if frame is not None and el_id in frame.hidden_ids:
                return False
            style = str(node.get("style") or "").replace(" ", "").lower()
            if "display:none" in style:
                return False
            node = node.parent
        return True

    def is_enabled(self) -> bool:
        self._assert_fresh()
        return not self._tag.has_attr("disabled")

    def is_selected(self) -> bool:
        self._assert_fresh()
        return bool(self._tag.has_attr("selected") or self._tag.has_attr("checked"))

    def find_element(self, by: str, value: str) -> FakeWebElement:
        self._assert_fresh()
        hits = _find_tags(self._tag, by, value)
        if not hits:
            raise NoSuchElementException(f"No element matching {by}={value!r}")
        return FakeWebElement(self._driver, self._frame_id, self._gen_id, hits[0])

    def find_elements(self, by: str, value: str) -> list[FakeWebElement]:
        self._assert_fresh()
        return [FakeWebElement(self._driver, self._frame_id, self._gen_id, t) for t in _find_tags(self._tag, by, value)]

    def clear(self) -> None:
        self._assert_fresh()
        self._tag["value"] = ""
        self._sync_plan_ship_input("")
        self._sync_merchant_trade_form()

    def send_keys(self, keys: str) -> None:
        self._assert_fresh()
        s_keys = str(keys)
        if "\ue003" in s_keys or "\ue009" in s_keys:
            self._tag["value"] = ""
            self._sync_merchant_trade_form()
            return
        cur = str(self._tag.get("value") or "")
        new_val = cur + s_keys
        self._tag["value"] = new_val
        self._sync_plan_ship_input(new_val)
        self._sync_merchant_trade_form()

    def _sync_merchant_trade_form(self) -> None:
        form = self._tag.find_parent("form")
        if form is None or str(form.get("id") or "") != "tradeForm":
            return
        from_inp = form.find(id="fromRes")
        to_inp = form.find(id="toRes")
        amt_inp = form.find(id="amountInput")
        hid_amt = form.find(id="amountInputHidden")
        from_disp = form.find(id="fromAmount")
        to_disp = form.find(id="toAmount")
        submit = form.find(id="tradeSubmit")
        ttype_inp = form.find(id="ttype")
        rates = self._driver.server._merchant_rates()
        raw_from = str(from_inp.get("value") or "").strip() if from_inp else ""
        raw_to = str(to_inp.get("value") or "").strip() if to_inp else ""
        raw_amt = str(amt_inp.get("value") or "").strip() if amt_inp else ""
        from_id = int(raw_from) if raw_from.isdigit() else 0
        to_id = int(raw_to) if raw_to.isdigit() else 0
        amt = int(raw_amt) if raw_amt.isdigit() else 0
        if hid_amt is not None:
            hid_amt["value"] = str(amt) if amt > 0 else ""
        recv = (
            math.floor(float(amt) * (rates[to_id] / rates[from_id]))
            if (from_id in rates and to_id in rates and from_id != to_id and amt > 0)
            else 0
        )
        if from_disp is not None:
            from_disp.string = f"{amt:,}" if amt > 0 else "—"
        if to_disp is not None:
            to_disp.string = f"{recv:,}" if recv > 0 else "—"
        if submit is not None:
            if from_id in rates and to_id in rates and from_id != to_id and amt > 0 and recv > 0:
                if "disabled" in submit.attrs:
                    del submit.attrs["disabled"]
            else:
                submit["disabled"] = ""
        tamper = (self._driver.server.merchant or {}).get("readback_tamper")
        if isinstance(tamper, dict):
            if "fromAmount" in tamper and from_disp is not None:
                from_disp.string = str(tamper["fromAmount"])
            if "toAmount" in tamper and to_disp is not None:
                to_disp.string = str(tamper["toAmount"])
            if "ttype" in tamper and ttype_inp is not None:
                ttype_inp["value"] = str(tamper["ttype"])
            if "fromRes" in tamper and from_inp is not None:
                from_inp["value"] = str(tamper["fromRes"])
            if "toRes" in tamper and to_inp is not None:
                to_inp["value"] = str(tamper["toRes"])
            if "amountInputHidden" in tamper and hid_amt is not None:
                hid_amt["value"] = str(tamper["amountInputHidden"])

    def _sync_plan_ship_input(self, raw_val: str) -> None:
        el_id = str(self._tag.get("id") or "")
        if not el_id.startswith("plan-ship-") or self._frame_id is None:
            return
        frame = self._driver._frames[self._frame_id]
        sid = el_id.removeprefix("plan-ship-")
        plan_ships = frame.window_vars.setdefault("__siPlanShips", {})
        if isinstance(plan_ships, dict):
            s = raw_val.strip()
            plan_ships[sid] = int(s) if s.isdigit() else 0

    def click(self) -> None:
        self._assert_fresh()
        if self._driver.server.inject_stale_clicks > 0 and self._frame_id == "F_Hauptframe":
            self._driver.server.inject_stale_clicks -= 1
            if self._frame_id is not None:
                self._driver._frames[self._frame_id].gen_id += 1
            raise StaleElementReferenceException("Simulated stale click from countdown auto-reload")
        if self._driver.server.inject_intercepted_clicks > 0 and self._frame_id == "F_Hauptframe":
            self._driver.server.inject_intercepted_clicks -= 1
            raise ElementClickInterceptedException("Simulated rahmen border click interception")
        label = str(self._tag.get("id") or self._tag.get("onclick") or self._tag.name or "")
        self._driver.native_click_log.append(label)
        self._perform_click()

    def _js_click(self) -> None:
        self._assert_fresh()
        label = str(self._tag.get("id") or self._tag.get("onclick") or self._tag.name or "")
        self._driver.js_click_log.append(label)
        self._perform_click()

    def _perform_click(self) -> None:
        frame = self._assert_fresh()
        tag_name = str(self._tag.name or "").lower()

        if self._frame_id is None and self._driver._pending_abort_url:
            act_str = f"{self._tag.get('onclick') or ''} {self._tag.get('href') or ''}"
            if "abortCallback(true)" in act_str or "abortCallback(1)" in act_str:
                pending = self._driver._pending_abort_url
                self._driver._pending_abort_url = None
                self._driver._top_abort_layer_html = '<div id="si.abortwarn" style="display: none;"></div>'
                self._driver._navigate_frame("F_Hauptframe", pending)
                return

        if tag_name == "option":
            parent_sel = self._tag.find_parent("select")
            if parent_sel is not None:
                for opt in parent_sel.find_all("option"):
                    if "selected" in opt.attrs:
                        del opt.attrs["selected"]
            self._tag["selected"] = "selected"
            opt_val = str(self._tag.get("value") or "")
            if parent_sel is not None:
                parent_sel["value"] = opt_val
            if parent_sel is not None and parent_sel.get("name") == "planet":
                if "newPlanet=" in opt_val:
                    self._driver._navigate_frame("F_Hauptframe", opt_val)
                else:
                    # Target favourites dropdown: populate gal/sun/pla in nearest/sibling dispatch form
                    m = re.fullmatch(r"(\d{1,2}):(\d{1,3}):(\d{1,2})", opt_val.strip())
                    if m and frame is not None:
                        for fname, fval in (("gal", m.group(1)), ("sun", m.group(2)), ("pla", m.group(3))):
                            inp = frame.soup.find("input", attrs={"name": fname})
                            if inp is not None:
                                inp["value"] = str(int(fval))
            return

        if tag_name == "label" and self._tag.has_attr("data-res"):
            form = self._tag.find_parent("form")
            if form is not None and str(form.get("id") or "") == "tradeForm":
                res_val = str(self._tag.get("data-res") or "").strip()
                if self._tag.find_parent(id="step1Tiles") is not None:
                    inp = form.find(id="fromRes")
                    if inp is not None:
                        inp["value"] = res_val
                elif self._tag.find_parent(id="step2Tiles") is not None:
                    inp = form.find(id="toRes")
                    if inp is not None:
                        inp["value"] = res_val
                self._sync_merchant_trade_form()
                return

        if tag_name == "input" and str(self._tag.get("type") or "").lower() == "radio":
            rname = self._tag.get("name")
            form = self._tag.find_parent("form")
            scope = form or (frame.soup if frame else None)
            if scope is not None and rname:
                for r in scope.find_all("input", attrs={"type": "radio", "name": rname}):
                    if "checked" in r.attrs:
                        del r.attrs["checked"]
            self._tag["checked"] = "checked"
            if form is not None and str(form.get("id") or "") == "tradeForm" and rname == "mode":
                ttype_inp = form.find(id="ttype")
                if ttype_inp is not None:
                    ttype_inp["value"] = str(self._tag.get("value") or "1")
                self._sync_merchant_trade_form()
            return

        if tag_name == "input" and str(self._tag.get("type") or "").lower() == "checkbox":
            if str(self._tag.get("id") or "") == "plan-hidden" and frame is not None:
                if not self._driver.server.alien_force_hidden_checkbox_stick:
                    frame.window_vars["__siPlanHidden"] = not bool(frame.window_vars.get("__siPlanHidden"))
                self._driver._render_bh_plan_start(frame)
                return
            if self._tag.has_attr("checked"):
                del self._tag.attrs["checked"]
            else:
                self._tag["checked"] = "checked"
            return

        onclick_str = str(self._tag.get("onclick") or "")
        m_loc_href = re.search(r"location\.href\s*=\s*['\"]([^'\"]+)['\"]", onclick_str)
        if m_loc_href and self._tag.find_parent(id="planet-chooser") is not None:
            self._driver._navigate_frame("F_Hauptframe", m_loc_href.group(1))
            return

        m_cp = re.search(r"clickPlanet\(\s*(\d+)\s*", onclick_str)
        if frame is not None and m_cp:
            clicked_pid = int(m_cp.group(1))
            je = frame.soup.find(id="json-element")
            raw_j = (je.string if je is not None and je.string is not None else je.get_text()) if je is not None else ""
            if raw_j.strip().startswith("{"):
                jobj = json.loads(raw_j)
                for row in (jobj.get("planets") or {}).values():
                    if isinstance(row, dict) and int(row.get("id", 0)) == clicked_pid:
                        pla_inp = frame.soup.find(id="fa-pla")
                        if pla_inp is not None:
                            pla_inp["value"] = str(int(row.get("position", 1)))
                        self._driver._sync_frame_dom(frame)
                        break
            return

        if frame is not None and "startFlight('spy'" in onclick_str:
            self._driver._handle_2d_spy_click(frame)
            return

        if frame is not None and "clickBlackHole" in onclick_str:
            ctx_div = frame.soup.find(id="blackhole-context")
            if ctx_div is not None:
                ctx_div.clear()
                ctx_div.append(
                    BeautifulSoup(
                        '<a href="#" onclick="si.planBlackHoleAttack(); return false;">Attack</a>', "html.parser"
                    )
                )
            return

        if frame is not None and "planBlackHoleAttack" in onclick_str:
            self._driver._open_bh_plan_panel(frame)
            return

        if frame is not None and "startPlanFlight" in onclick_str:
            self._driver._dispatch_bh_plan_flight(frame)
            return

        sq = self._driver.server.sid_query()
        sq_amp = f"&{sq}" if sq else ""
        el_onclick = str(self._tag.get("onclick") or "")
        el_confirm = self._tag.get("data-confirm-text")
        el_sp_url = str(self._tag.get("data-spacepass-url") or "")
        if "boosttask(" in el_onclick.lower():
            self._driver.server.action_log.append({"action": "space_pass_boost_FORBIDDEN", "onclick": el_onclick})
            return
        if "completeachievement=" in el_onclick.lower() or str(self._tag.get("id") or "") == "tradeAllSubmit":
            self._driver.server.action_log.append(
                {"action": "merchant_FORBIDDEN", "id": str(self._tag.get("id") or "")}
            )
            return
        m_bp = re.search(r"collectBattlePassReward\(\s*(\d+)\s*,\s*(\d+)\s*\)", el_onclick)
        bp_target = ""
        if m_bp:
            bp_target = f"indexInternal.es?action=internalSpacePass&getReward={m_bp.group(1)}&v={m_bp.group(2)}{sq_amp}"
        elif el_sp_url:
            bp_target = el_sp_url
        elif tag_name == "a" and el_confirm:
            raw_href = str(self._tag.get("href") or "")
            if raw_href and raw_href != "#" and not raw_href.startswith("javascript:"):
                bp_target = raw_href
        if bp_target:
            if el_confirm:

                def _on_sp_accept(target: str = bp_target) -> None:
                    self._driver._navigate_frame("F_Hauptframe", target)

                self._driver._pending_alert = FakeAlert(self._driver, str(el_confirm), _on_sp_accept)
            else:
                self._driver._navigate_frame("F_Hauptframe", bp_target)
            return

        if tag_name == "a":
            if str(self._tag.get("id") or "") == "tutorial.show" and frame is not None:
                frame.hidden_ids.discard("tutorial.text")
                return
            onclick = str(self._tag.get("onclick") or "")
            if "p_galaxy" in onclick:
                if self._driver.server.p_galaxy_mode == "in_frame":
                    sq = self._driver.server.sid_query()
                    sq_amp = f"&{sq}" if sq else ""
                    self._driver._navigate_frame("F_Hauptframe", f"indexInternal.es?action=internalGalaxy{sq_amp}")
                return
            href = str(self._tag.get("href") or "")
            if href.startswith("javascript:handleAbortRequest("):
                m_abort = re.search(r"handleAbortRequest\(\s*['\"][^'\"]+['\"]\s*,\s*['\"]([^'\"]+)['\"]", href)
                abort_url = m_abort.group(1) if m_abort else ""
                mode = self._driver.server.abort_confirm_mode
                if mode == "confirm" and abort_url:

                    def _on_accept() -> None:
                        self._driver._navigate_frame("F_Hauptframe", abort_url)

                    self._driver._pending_alert = FakeAlert(
                        self._driver,
                        "Do you really want to cancel this research?",
                        _on_accept,
                    )
                elif mode == "direct" and abort_url:
                    self._driver._navigate_frame("F_Hauptframe", abort_url)
                elif mode == "layer" and frame is not None and abort_url:
                    layer = BeautifulSoup(
                        f'<div id="abort-confirm-layer" role="dialog">'
                        f'<button type="button" data-action="confirm" data-abort-url="{abort_url}">Confirm cancel</button>'
                        f'<button type="button" data-action="close">Close</button></div>',
                        "html.parser",
                    )
                    if frame.soup.body is not None:
                        frame.soup.body.append(layer)
                    else:
                        frame.soup.append(layer)
                elif mode == "ambiguous_layer" and frame is not None and abort_url:
                    layer = BeautifulSoup(
                        f'<div id="abort-confirm-layer" role="dialog">'
                        f'<button type="button" data-action="confirm" data-abort-url="{abort_url}">Confirm 1</button>'
                        f'<button type="button" data-action="confirm" data-abort-url="{abort_url}">Confirm 2</button></div>',
                        "html.parser",
                    )
                    if frame.soup.body is not None:
                        frame.soup.body.append(layer)
                    else:
                        frame.soup.append(layer)
                elif mode == "unknown_layer" and frame is not None:
                    layer = BeautifulSoup(
                        '<div id="custom-popup"><span class="prompt">Really stop?</span>'
                        '<button type="button" class="mystery-ok">Yes</button></div>',
                        "html.parser",
                    )
                    if frame.soup.body is not None:
                        frame.soup.body.append(layer)
                    else:
                        frame.soup.append(layer)
                elif mode == "top_layer" and abort_url:
                    self._driver._top_extra_html.append(
                        f'<div id="top-abort-dialog" role="dialog" class="modal">'
                        f"<p>Really cancel research?</p>"
                        f'<button type="button" data-action="confirm" data-abort-url="{abort_url}">Confirm top</button>'
                        f'<button type="button" data-action="close">Close</button></div>'
                    )
                elif mode == "top_unknown_layer":
                    sid_val = self._driver.server.sid
                    self._driver._top_extra_html.append(
                        '<div id="top-framework-modal" class="fw-popup">'
                        "<p>Cancel research now?</p>"
                        f'<a href="indexInternal.es?action=internalBuildItem&amp;ResearchAbort=1&amp;sid={sid_val}" '
                        f"onclick=\"top.framework.doAbort('?action=internalBuildItem&amp;sid={sid_val}')\" "
                        'class="fw-yes">Yes, cancel</a></div>'
                    )
                elif mode == "top_ambiguous_layer" and abort_url:
                    self._driver._top_extra_html.append(
                        f'<div id="top-abort-dialog" role="dialog">'
                        f'<button type="button" data-action="confirm" data-abort-url="{abort_url}">Yes 1</button>'
                        f'<button type="button" data-action="confirm" data-abort-url="{abort_url}">Yes 2</button></div>'
                    )
                elif mode == "top_show_confirm" and abort_url:
                    self._driver._pending_abort_url = abort_url
                    if not self._driver.server.abort_layer_never_opens:
                        q_txt = self._driver.server.abort_layer_question
                        btns_html = self._driver.server.abort_layer_buttons_html or (
                            '<button type="button" onclick="abortCallback(true)">Yes</button>'
                            '<button type="button" onclick="abortCallback(false)">No</button>'
                        )
                        self._driver._top_abort_layer_html = (
                            '<div id="si.abortwarn" style="display: block;">'
                            f'<span id="si.abortwarn-span"><table><tr><td>{q_txt}</td></tr>'
                            f"<tr><td>{btns_html}</td></tr></table></span></div>"
                        )
                elif mode == "other_frame_unknown_layer":
                    navi = self._driver._frames.get("F_Navi")
                    if navi is not None:
                        sid_val = self._driver.server.sid
                        layer = BeautifulSoup(
                            '<div id="navi-confirm-layer" class="navi-popup">'
                            f'<button type="button" class="navi-ok" onclick="doCancel(\'&amp;sid={sid_val}\')">'
                            "Confirm in Navi</button></div>",
                            "html.parser",
                        )
                        if navi.soup.body is not None:
                            navi.soup.body.append(layer)
                        else:
                            navi.soup.append(layer)
                return
            if href and href != "#" and not href.startswith("javascript:"):
                target_frame = (
                    "F_Hauptframe"
                    if self._frame_id in ("F_Navi", "F_Hauptframe")
                    else (self._frame_id or "F_Hauptframe")
                )
                self._driver._navigate_frame(target_frame, href)
            return

        if (
            tag_name == "input"
            and str(self._tag.get("type") or "").lower() == "button"
            and self._tag.find_parent(id="setting-multi") is not None
        ):
            onclick_raw = str(self._tag.get("onclick") or "")
            m_href = re.search(r"location\.href\s*=\s*['\"]([^'\"]+)['\"]", onclick_raw)
            if m_href and frame is not None:
                self._driver._navigate_frame("F_Hauptframe", m_href.group(1))
                return

        is_start_fleet_btn = (
            tag_name == "input"
            and str(self._tag.get("type") or "").lower() == "button"
            and "startfleet" in str(self._tag.get("onclick") or "").lower()
        )
        if (
            (tag_name == "input" and str(self._tag.get("type") or "").lower() == "submit")
            or (tag_name == "button")
            or is_start_fleet_btn
        ):
            abort_btn_url = str(self._tag.get("data-abort-url") or "")
            if abort_btn_url:
                self._driver._top_extra_html.clear()
                self._driver._navigate_frame("F_Hauptframe", abort_btn_url)
                return
            if tag_name == "button" and str(self._tag.get("data-sec") or "") == "angebote" and frame is not None:
                for sec in frame.soup.select("section.se-sec"):
                    cls = [str(c) for c in (sec.get("class") or []) if str(c) != "se-on"]
                    if sec.get("data-sec") == "angebote":
                        cls.append("se-on")
                    sec["class"] = " ".join(cls)
                self._driver._sync_frame_dom(frame)
                return
            if (
                tag_name == "button"
                and str(self._tag.get("data-targetid") or "") == "uni-tab-missions"
                and frame is not None
            ):
                quests = frame.soup.find(id="uni-quests")
                if quests is not None:
                    sq = self._driver.server.sid
                    loaded_inner = self._driver.server.universe_missions_loaded_html or (
                        '<div class="bmu-me-missions">'
                        '<div class="bmu-q-bar">Choose a mission! · 250 Bits</div>'
                        f'<div class="bmu-q-card" data-token="bmuTokGolden123" data-b64="QWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXoxMjM0NTY=">'
                        f'<a href="https://bmu.example/quests?sid={sq}&amp;key=GOLDEN_KEY_77&amp;token=GOLDEN_TOK_88&amp;auth=GOLDEN_AUTH_99">'
                        "Debris Harvest 20 Bits</a></div></div>"
                    )
                    quests.clear()
                    quests.append(BeautifulSoup(loaded_inner, "html.parser"))
                    self._driver._sync_frame_dom(frame)
                return
            if (
                tag_name == "button"
                and str(self._tag.get("data-targetid") or "") == "setting-multi"
                and frame is not None
            ):
                nav = frame.soup.select_one("#spaceinvasion-menu")
                if nav is not None:
                    for nb in nav.select("button.menu__item"):
                        raw_nb_cls = nb.get("class")
                        nb_cls = (
                            raw_nb_cls.split() if isinstance(raw_nb_cls, str) else [str(c) for c in (raw_nb_cls or [])]
                        )
                        nb["class"] = " ".join(c for c in nb_cls if c != "is-active")
                raw_b_cls = self._tag.get("class")
                b_cls = raw_b_cls.split() if isinstance(raw_b_cls, str) else [str(c) for c in (raw_b_cls or [])]
                self._tag["class"] = " ".join([*(c for c in b_cls if c != "is-active"), "is-active"])
                panel = frame.soup.find(id="setting-multi")
                if panel is not None:
                    panel["style"] = "display: block;"
                    raw_p_cls = panel.get("class")
                    p_cls = raw_p_cls.split() if isinstance(raw_p_cls, str) else [str(c) for c in (raw_p_cls or [])]
                    panel["class"] = " ".join(
                        [*(c for c in p_cls if c not in ("is-open", "is-visible")), "is-open", "is-visible"]
                    )
                    loaded_inv = self._driver.server.economy_inventory_loaded_html
                    if loaded_inv is not None:
                        panel.clear()
                        panel.append(BeautifulSoup(loaded_inv, "html.parser"))
                self._driver._sync_frame_dom(frame)
                return
            if tag_name == "button" and str(self._tag.get("id") or "") == "tab-upgrades" and frame is not None:
                for tb in frame.soup.select(".synth-tab"):
                    cls_t = [str(c) for c in (tb.get("class") or []) if str(c) != "is-active"]
                    tb["class"] = " ".join(cls_t)
                b_cls = [str(c) for c in (self._tag.get("class") or []) if str(c) != "is-active"]
                self._tag["class"] = " ".join([*b_cls, "is-active"])
                p_net = frame.soup.find(id="panel-network")
                if p_net is not None:
                    p_net["class"] = " ".join([str(c) for c in (p_net.get("class") or []) if str(c) != "show"])
                    p_net["style"] = "display:none;"
                    frame.hidden_ids.add("panel-network")
                p_upg = frame.soup.find(id="panel-upgrades")
                if p_upg is not None:
                    u_cls = [str(c) for c in (p_upg.get("class") or []) if str(c) != "show"]
                    p_upg["class"] = " ".join([*u_cls, "show"])
                    p_upg["style"] = "display:block;"
                    frame.hidden_ids.discard("panel-upgrades")
                self._driver._sync_frame_dom(frame)
                return
            if tag_name == "button" and str(self._tag.get("id") or "") == "save-path-center" and frame is not None:
                raw_pend = frame.window_vars.get("__siSynthPending")
                pending_nodes = [int(x) for x in raw_pend] if isinstance(raw_pend, list) else []
                self._driver.server._apply_synth_save(pending_nodes)
                frame.window_vars.pop("__siSynthPending", None)
                sq_s = self._driver.server.sid_query()
                sq_a = f"&{sq_s}" if sq_s else ""
                self._driver._navigate_frame("F_Hauptframe", f"indexInternal.es?action=internalSynth{sq_a}")
                return
            if tag_name == "button" and self._tag.find_parent("form") is None:
                m_loc = re.search(
                    r"""location\.href\s*=\s*['"]([^'"]+)['"]""",
                    str(self._tag.get("onclick") or ""),
                )
                if m_loc:
                    self._driver._navigate_frame("F_Hauptframe", m_loc.group(1))
                    return
            form = self._tag.find_parent("form")
            if form is not None:
                form_action = str(
                    form.get("action") or (frame.url if frame else "indexInternal.es?action=internalHome")
                )
                data: dict[str, Any] = {}
                for inp in form.find_all("input"):
                    itype = str(inp.get("type") or "text").lower()
                    iname = str(inp.get("name") or "")
                    if not iname:
                        continue
                    if itype in ("radio", "checkbox"):
                        if inp.has_attr("checked"):
                            data[iname] = str(inp.get("value") or "on")
                    elif itype != "submit":
                        data[iname] = str(inp.get("value") or "")
                for sel in form.find_all("select"):
                    sname = str(sel.get("name") or "")
                    if not sname:
                        continue
                    s_opt = sel.find("option", selected=True) or sel.find("option")
                    if s_opt is not None:
                        data[sname] = str(s_opt.get("value") or s_opt.get_text(strip=True))
                self._driver._navigate_frame("F_Hauptframe", form_action, form_data=data)
            return


class FakeAlert:
    """Minimal Selenium Alert implementation for simulated `window.confirm()` dialogs."""

    def __init__(self, driver: FakeDriver, text: str, on_accept: Any = None) -> None:
        self._driver = driver
        self._text = text
        self._on_accept = on_accept

    @property
    def text(self) -> str:
        return self._text

    def accept(self) -> None:
        self._driver._pending_alert = None
        if callable(self._on_accept):
            self._on_accept()

    def dismiss(self) -> None:
        self._driver._pending_alert = None


class FakeSwitchTo:
    def __init__(self, driver: FakeDriver) -> None:
        self._driver = driver

    @property
    def alert(self) -> FakeAlert:
        if self._driver._pending_alert is None:
            raise NoAlertPresentException("No alert is present")
        return self._driver._pending_alert

    def default_content(self) -> None:
        self._driver._current_frame = None

    def frame(self, frame_ref: FakeWebElement | str) -> None:
        if isinstance(frame_ref, FakeWebElement):
            fid = str(frame_ref._tag.get("id") or frame_ref._tag.get("name") or "")
        else:
            fid = str(frame_ref)
        if fid not in self._driver._frames:
            raise NoSuchElementException(f"Frame {fid!r} not found")
        self._driver._current_frame = fid

    def window(self, handle: str) -> None:
        if handle not in self._driver.window_handles:
            raise ValueError(f"Unknown window handle {handle!r}")
        self._driver.current_window_handle = handle


def _normalize_fake_url(url: str) -> str:
    raw = str(url or "").strip()
    if raw.startswith(("http://", "https://")):
        return raw
    return f"https://spaceinvasion.bitmeup.com/{raw.lstrip('/')}"


class FakeDriver:
    """3-iframe Selenium-compatible driver wired to `FakeSpaceInvasionServer`."""

    def __init__(self, server: FakeSpaceInvasionServer) -> None:
        self.server = server
        self.switch_to = FakeSwitchTo(self)
        self._pending_alert: Optional[FakeAlert] = None
        self.window_handles = ["game_tab"]
        self.current_window_handle = "game_tab"
        self._current_frame: Optional[str] = None
        self._top_extra_html: list[str] = []
        self._top_abort_layer_html: str = server.top_abort_layer_html or ""
        self._pending_abort_url: Optional[str] = None
        self.native_click_log: list[str] = []
        self.js_click_log: list[str] = []
        self.native_hover_log: list[str] = []
        self._cached_top_source: Optional[str] = None
        self._cached_top_soup: Optional[BeautifulSoup] = None
        sq = server.sid_query()
        sq_amp = f"&{sq}" if sq else ""
        self._frames: dict[str, _FrameState] = {}
        for fid, action in (
            ("F_Navi", "internalMenu"),
            ("F_planets", "internalPlanetsOverview"),
            ("F_Hauptframe", "internalHome"),
        ):
            url = _normalize_fake_url(f"indexInternal.es?action={action}{sq_amp}")
            r_url, r_html = server.render_frame(fid, url)
            self._frames[fid] = _FrameState(fid, _normalize_fake_url(r_url), r_html)

    @property
    def current_url(self) -> str:
        sq = self.server.sid_query()
        q = f"?{sq}" if sq else ""
        return f"https://spaceinvasion.bitmeup.com/indexGame.es{q}"

    def frame_url(self, frame_id: str) -> str:
        """Return current URL of iframe `frame_id`."""
        return self._frames[frame_id].url

    def frame_html(self, frame_id: str) -> str:
        """Return current HTML of iframe `frame_id`."""
        return self._frames[frame_id].html

    @property
    def page_source(self) -> str:
        if self._current_frame is None:
            sq = self.server.sid_query()
            sq_amp = f"&{sq}" if sq else ""
            extra_top = "".join(self._top_extra_html) + self._top_abort_layer_html
            return (
                "<html><body>"
                f'<iframe id="F_Navi" src="indexInternal.es?action=internalMenu{sq_amp}"></iframe>'
                f'<iframe id="F_planets" src="indexInternal.es?action=internalPlanetsOverview{sq_amp}"></iframe>'
                f'<iframe id="F_Hauptframe" src="indexInternal.es?action=internalHome{sq_amp}"></iframe>'
                f"{extra_top}"
                "</body></html>"
            )
        return self._frames[self._current_frame].html

    def _sync_frame_dom(self, frame: _FrameState) -> None:
        frame.html = str(frame.soup)

    def execute(self, driver_command: str, params: Optional[dict[str, Any]] = None) -> Any:
        if driver_command == "moveToElement" and isinstance(params, dict):
            el = params.get("element")
            if isinstance(el, FakeWebElement):
                frame = el._assert_fresh()
                cls_txt = " ".join(str(c) for c in (el._tag.get("class") or []))
                self.native_hover_log.append(
                    str(el._tag.get("id") or cls_txt or el._tag.get("onmouseover") or el._tag.name or "")
                )
                node: Any = el._tag
                while isinstance(node, Tag) and frame is not None:
                    omo = str(node.get("onmouseover") or "")
                    if "planet-chooser" in omo:
                        pc = frame.soup.find(id="planet-chooser")
                        if pc is not None:
                            pc["style"] = "position:absolute;z-index:99;display:block;"
                            frame.hidden_ids.discard("planet-chooser")
                            self._sync_frame_dom(frame)
                    if "overSpionage" in omo:
                        st = frame.soup.find(id="spionage-target")
                        if st is not None:
                            st["style"] = "display:block;"
                            frame.hidden_ids.discard("spionage-target")
                            self._sync_frame_dom(frame)
                    node = node.parent
        return None

    def _handle_2d_spy_click(self, frame: _FrameState) -> None:
        ap = self.server._active_planet()
        g_el = frame.soup.find(id="fa-gal")
        s_el = frame.soup.find(id="fa-sun")
        p_el = frame.soup.find(id="fa-pla")
        q_el = frame.soup.find(id="fleet-spy")
        t_el = frame.soup.find(id="flight-spy-target")
        gal = int(str(g_el.get("value") or "1")) if g_el is not None else 1
        sys_num = int(str(s_el.get("value") or "1")) if s_el is not None else 1
        pos = int(str(p_el.get("value") or "1")) if p_el is not None else 1
        raw_qty = str(q_el.get("value") or "1") if q_el is not None else "1"
        qty = max(1, int(raw_qty)) if raw_qty.isdigit() else 1
        is_ast = False
        if t_el is not None:
            sel_opt = t_el.find("option", selected=True) or t_el.find("option")
            if sel_opt is not None:
                is_ast = str(sel_opt.get("value") or "0") == "1"

        fault = self.server._record_server_view("F_Hauptframe", "internalGalaxy", frame.url)
        if fault is not None and "page views" in fault[1].lower():
            pv_err = frame.soup.find(id="pageview-error")
            pv_amt = frame.soup.find(id="pageview-amount")
            if pv_err is not None and pv_amt is not None:
                pv_err["style"] = "display:block;"
                frame.hidden_ids.discard("pageview-error")
                pv_amt.string = "30"
                self._sync_frame_dom(frame)
            return

        gm = frame.soup.find(id="galaxy-message")
        ms1 = frame.soup.find(id="message-fleetstart")
        ms2 = frame.soup.find(id="message-fleetstart-2")
        me = frame.soup.find(id="message-error")
        met = frame.soup.find(id="message-error-text")
        for box in (ms1, ms2, me):
            if box is not None:
                box["style"] = "display:none;"
                if box.get("id"):
                    frame.hidden_ids.add(str(box["id"]))

        if self.server.galaxy_spy_unconfirmed:
            self._sync_frame_dom(frame)
            return

        max_slots = max(1, int(ap.get("fleet_slots_max", 1 + int((ap.get("buildings") or {}).get("b10", 0)))))
        used_before = len(
            [f for f in self.server.launched_fleets if int(f.get("origin_planet_id", -1)) == int(ap["planet_id"])]
        )
        avail_s10 = max(0, int((ap.get("ships") or {}).get("s10", 0)))
        err_msg = self.server.galaxy_spy_error
        if not err_msg and used_before >= max_slots:
            err_msg = "No free fleet slot."
        elif not err_msg and avail_s10 < qty:
            err_msg = "Not enough spy probes."
        if err_msg:
            if gm is not None:
                gm["style"] = "display:block;"
                frame.hidden_ids.discard("galaxy-message")
            if me is not None and met is not None:
                me["style"] = "display:inline-block;"
                frame.hidden_ids.discard("message-error")
                met.string = err_msg
            self._sync_frame_dom(frame)
            return

        target_coords = f"{gal:02d}:{sys_num:03d}:{pos:02d}"
        if self.server.deduct_dispatched_ships:
            ap.setdefault("ships", {})["s10"] = max(0, avail_s10 - qty)
        self.server._execute_spy_mission(ap, target_coords, probe_count=qty)
        if is_ast:
            self.server.launched_fleets[-1]["is_asteroid"] = True
        used_after = len(
            [f for f in self.server.launched_fleets if int(f.get("origin_planet_id", -1)) == int(ap["planet_id"])]
        )
        rem_ships = max(0, avail_s10 - qty)
        slots_el = frame.soup.find(id="planet-slots")
        if slots_el is not None:
            slots_el.string = f"{used_after} / {max_slots}"
        ships_el = frame.soup.find(id="flight-spy-ships")
        if ships_el is not None:
            ships_el.string = str(rem_ships)
        if used_after >= max_slots or rem_ships <= 0:
            fs_bar = frame.soup.find(id="flight-spy")
            if fs_bar is not None:
                fs_bar["style"] = "display:none;"
                frame.hidden_ids.add("flight-spy")
        if gm is not None:
            gm["style"] = "display:block;"
            frame.hidden_ids.discard("galaxy-message")
        if ms1 is not None:
            ms1["style"] = "display:inline-block;"
            frame.hidden_ids.discard("message-fleetstart")
        self._sync_frame_dom(frame)

    def _galaxy_2d_step_in_place(self, frame: _FrameState, gal: int, sys_num: int) -> None:
        sq = self.server.sid_query()
        sq_amp = f"&{sq}" if sq else ""
        step_url = _normalize_fake_url(f"indexInternal.es?action=internalGalaxy&galaxy={gal}&system={sys_num}{sq_amp}")
        r_url, r_html = self.server.render_frame("F_Hauptframe", step_url)
        frame.commit_now(_normalize_fake_url(r_url), r_html)

    def _active_soup(self) -> BeautifulSoup:
        if self._current_frame is None:
            src = self.page_source
            if self._cached_top_soup is None or self._cached_top_source != src:
                self._cached_top_source = src
                self._cached_top_soup = BeautifulSoup(src, "html.parser")
            return self._cached_top_soup
        return self._frames[self._current_frame].soup

    def _active_gen_id(self) -> int:
        if self._current_frame is None:
            return 1
        return self._frames[self._current_frame].gen_id

    def find_element(self, by: str, value: str) -> FakeWebElement:
        if self._pending_alert is not None:
            raise UnexpectedAlertPresentException(alert_text=self._pending_alert.text)
        hits = _find_tags(self._active_soup(), by, value)
        if not hits:
            raise NoSuchElementException(f"No element {by}={value!r} in frame={self._current_frame}")
        return FakeWebElement(self, self._current_frame, self._active_gen_id(), hits[0])

    def find_elements(self, by: str, value: str) -> list[FakeWebElement]:
        if self._pending_alert is not None:
            raise UnexpectedAlertPresentException(alert_text=self._pending_alert.text)
        return [
            FakeWebElement(self, self._current_frame, self._active_gen_id(), t)
            for t in _find_tags(self._active_soup(), by, value)
        ]

    def _navigate_frame(
        self,
        frame_id: str,
        url: str,
        *,
        form_data: Optional[dict[str, Any]] = None,
    ) -> None:
        frame = self._frames[frame_id]
        new_url, new_html = self.server.render_frame(frame_id, _normalize_fake_url(url), form_data=form_data)
        norm_url = _normalize_fake_url(new_url)
        if self.server.async_nav_polls > 0:
            if self.server.async_intermediate_ready_state == "interactive":
                inter_html = (
                    self.server.async_interactive_html_transform(norm_url, new_html)
                    if self.server.async_interactive_html_transform is not None
                    else new_html
                )
                frame.commit_now(norm_url, inter_html)
            frame.start_async(norm_url, new_html, self.server.async_nav_polls)
        else:
            frame.commit_now(norm_url, new_html)

    def execute_script(self, script: str, *args: Any) -> Any:
        if self._pending_alert is not None:
            raise UnexpectedAlertPresentException(alert_text=self._pending_alert.text)
        text = " ".join(script.split())
        frame = self._frames[self._current_frame] if self._current_frame else None

        # Handle element helpers passed in args
        if args and isinstance(args[0], FakeWebElement):
            el = args[0]
            if ".scrollIntoView" in text:
                return None
            if ".click(" in text:
                el._js_click()
                return None
            if ".submit(" in text:
                form_tag = el._tag if el._tag.name == "form" else el._tag.find_parent("form")
                if form_tag is not None:
                    form_action = str(
                        form_tag.get("action") or (frame.url if frame else "indexInternal.es?action=internalHome")
                    )
                    data: dict[str, Any] = {}
                    for inp in form_tag.find_all("input"):
                        iname = str(inp.get("name") or "")
                        if iname:
                            data[iname] = str(inp.get("value") or "")
                    self._navigate_frame("F_Hauptframe", form_action, form_data=data)
                return None
            if ".style.display" in text and "block" in text:
                el_id = str(el._tag.get("id") or "")
                if frame is not None and el_id:
                    frame.hidden_ids.discard(el_id)
                el._tag["style"] = "display:block"
                return None

        if "handleAbortRequest" in text and "MAX_CALLEES" in text:
            if self.server.abort_handler_js is not None:
                return dict(self.server.abort_handler_js)
            return {"where": "missing", "source": None, "callees": {}}

        if "top.showConfirm" in text and "typeof" in text:
            return bool(self.server.top_show_confirm)

        if "si.abortwarn" in text and "outerHTML" in text:
            hit_tag = self._active_soup().find(id="si.abortwarn")
            if hit_tag is None:
                return {"exists": False, "visible": False, "html": None}
            st = str(hit_tag.get("style") or "").replace(" ", "").lower()
            vis = "display:none" not in st and "visibility:hidden" not in st
            return {"exists": True, "visible": vis, "html": str(hit_tag)[:4000]}

        # Handle P0 escape-fast batched JS DOM fill & readback against `frame.soup`
        for p0_tag in (
            "__SI_P0_STEP1_FILL__",
            "__SI_P0_STEP1_READBACK__",
            "__SI_P0_STEP2_FILL__",
            "__SI_P0_STEP2_READBACK__",
        ):
            if p0_tag in script and frame is not None:
                spec_arg = dict(args[0]) if (args and isinstance(args[0], dict)) else {}
                return self._execute_p0_fast_batch_js(p0_tag, spec_arg, frame)

        # Handle compound ready/href/token probe from `_wait_frame_ready`
        if "return {" in text and "document.readyState" in text and "location.href" in text:
            if frame is None:
                return {"ready": "complete", "href": self.current_url, "token": None}
            if frame.ready_polls_remaining > 0:
                frame.maybe_advance_poll()
                if frame.ready_polls_remaining > 0:
                    ready_val = (
                        "complete"
                        if self.server.async_href_lag
                        else str(self.server.async_intermediate_ready_state or "loading")
                    )
                    href_val = frame.url
                    token_val = frame.window_vars.get("__siNavToken")
                    return {"ready": ready_val, "href": href_val, "token": token_val}
            return {
                "ready": "complete",
                "href": frame.url,
                "token": frame.window_vars.get("__siNavToken"),
            }

        # Handle window.<var> = <literal> statements before navigation or return
        for m in re.finditer(r"window\.([A-Za-z0-9_$]+)\s*=\s*([^;]+);", text):
            var_name = m.group(1)
            raw_val = m.group(2).strip()
            if raw_val.startswith("arguments["):
                idx_m = re.match(r"arguments\[(\d+)\]", raw_val)
                val: Any = args[int(idx_m.group(1))] if idx_m else None
            elif (raw_val.startswith("'") and raw_val.endswith("'")) or (
                raw_val.startswith('"') and raw_val.endswith('"')
            ):
                val = raw_val[1:-1]
            elif raw_val.isdigit():
                val = int(raw_val)
            elif raw_val == "true":
                val = True
            elif raw_val == "false":
                val = False
            else:
                val = raw_val
            if frame is not None:
                frame.window_vars[var_name] = val

        for m in re.finditer(r"delete\s+window\.([A-Za-z0-9_$]+)", text):
            if frame is not None:
                frame.window_vars.pop(m.group(1), None)

        # Navigation commands
        if "location.reload()" in text and frame is not None:
            sq = self.server.sid_query()
            sq_amp = f"&{sq}" if sq else ""
            reload_url = frame.url or f"indexInternal.es?action=internalPlanetsOverview{sq_amp}"
            self._navigate_frame(frame.frame_id, reload_url)
            return None

        m_rep = re.search(r"location\.replace\(\s*arguments\[(\d+)\]\s*\)", text)
        if m_rep and frame is not None:
            target_url = str(args[int(m_rep.group(1))])
            self._navigate_frame(frame.frame_id, target_url)
            return None

        m_href = re.search(r"location\.href\s*=\s*arguments\[(\d+)\]", text)
        if m_href and frame is not None:
            target_url = str(args[int(m_href.group(1))])
            self._navigate_frame(frame.frame_id, target_url)
            return None

        # Query commands
        if "document.readyState" in text:
            if frame is None:
                return "complete"
            if frame.ready_polls_remaining > 0:
                frame.maybe_advance_poll()
                return (
                    "complete"
                    if self.server.async_href_lag
                    else str(self.server.async_intermediate_ready_state or "loading")
                )
            return "complete"

        if ("return location.href" in text or "window.location.href" in text) or (
            "location.href" in text and text.startswith("return ")
        ):
            if frame is None:
                return self.current_url
            if frame.ready_polls_remaining > 0 and self.server.async_href_lag:
                return frame.url
            return frame.url

        m_set_ship = re.search(r"app\.setShip\(\s*(\d+)\s*,\s*(-?\d+)\s*\)", text)
        if m_set_ship and frame is not None:
            sid_num = int(m_set_ship.group(1))
            req_cnt = max(0, int(m_set_ship.group(2)))
            inp = frame.soup.find(id=f"ship-{sid_num}")
            if inp is not None:
                inp["value"] = str(req_cnt)
            return None

        if "app.setup()" in text and frame is not None:
            m_pow = re.search(r"mypower\s*:\s*([0-9]+(?:\.[0-9]+)?)", frame.html)
            mypower_val = float(m_pow.group(1)) if m_pow else 0.0
            used_val = 0
            for entry in re.finditer(r"\[(\d+)\s*,\s*\{([^}]*)\}\]", frame.html):
                esid = int(entry.group(1))
                pm = re.search(r'"p"\s*:\s*(\d+)', entry.group(2))
                pwr = int(pm.group(1)) if pm else 0
                einp = frame.soup.find(id=f"ship-{esid}")
                ecnt = (
                    int(str(einp.get("value") or "0"))
                    if einp is not None and str(einp.get("value") or "").isdigit()
                    else 0
                )
                used_val += ecnt * pwr
            confirm_tag = frame.soup.find(id="setup-confirm")
            miss_tag = frame.soup.find(id="miss-dmg")
            if miss_tag is not None:
                miss_tag.string = str(math.floor(max(0.0, mypower_val - used_val)))
            if confirm_tag is not None and mypower_val >= used_val:
                frame.hidden_ids.discard("setup-confirm")
                confirm_tag["style"] = "display:block"
            return None

        if "app.send()" in text and frame is not None:
            form_tag = frame.soup.find(id="fleet-create")
            if form_tag is not None:
                form_action = str(form_tag.get("action") or frame.url)
                fdata: dict[str, Any] = {}
                for inp in form_tag.find_all("input"):
                    iname = str(inp.get("name") or "")
                    if iname:
                        fdata[iname] = str(inp.get("value") or "")
                self._navigate_frame("F_Hauptframe", form_action, form_data=fdata)
            return None

        if "getBlackHoleIssue" in text and "shipdata" in text and frame is not None:
            bh_g, bh_s = self._frame_bh_coords(frame)
            snap = dict(self.server._galaxy_blackhole_snapshot(bh_g, bh_s))
            snap.setdefault("ready", True)
            snap.setdefault("hasResult", True)
            snap.setdefault("hasPosition", True)
            snap.setdefault("hasStartTime", True)
            snap.setdefault("resultType", "object")
            snap.setdefault(
                "resultKeys",
                ["position", "planets", "my", "hole", "sun"]
                if snap.get("hasHole")
                else ["position", "planets", "my", "sun"],
            )
            hole_obj = snap.get("hole")
            snap.setdefault("holeKeys", sorted(str(k) for k in hole_obj) if isinstance(hole_obj, dict) else [])
            snap.setdefault("holeType", "object" if isinstance(hole_obj, dict) else "boolean")
            snap.setdefault("siHoleJson", json.dumps(hole_obj if hole_obj is not None else False)[:1500])
            snap.setdefault("resultHoleJson", json.dumps(hole_obj if hole_obj is not None else False)[:1500])
            snap.setdefault("siGalaxy", bh_g)
            snap.setdefault("siSun", bh_s)
            snap.setdefault("resultGalaxy", bh_g)
            snap.setdefault("resultSun", bh_s)
            snap.setdefault("holeContainerDisplayed", bool(snap.get("hasHole")))
            return snap

        if "planShips" in text and "planHiddenFlight" in text and frame is not None:
            plan_ships = dict(frame.window_vars.get("__siPlanShips") or {})
            if self.server.alien_force_plan_ships_mismatch is not None:
                plan_ships = dict(self.server.alien_force_plan_ships_mismatch)
            return {
                "planShips": plan_ships,
                "planHiddenFlight": bool(frame.window_vars.get("__siPlanHidden")),
            }

        if "lastAlienFlightError" in text and "playerPlanAttack" in text and frame is not None:
            bh_g, bh_s = self._frame_bh_coords(frame)
            hole = self.server.alien_holes.get((bh_g, bh_s)) or {}
            blk = frame.soup.find(id="blackhole-attack")
            blk_style = str(blk.get("style") or "").replace(" ", "").lower() if blk is not None else ""
            visible = bool(blk is not None and blk.decode_contents() != "" and "display:none" not in blk_style)
            return {
                "err": str(frame.window_vars.get("__siLastAlienFlightError") or ""),
                "att": hole.get("att", False),
                "playerPlanAttack": bool(frame.window_vars.get("__siPlayerPlanAttack")),
                "planVisible": visible,
                "loading": False,
            }

        if "SI_TPL.menu.sid" in text:
            return self.server.menu_sid_js_value()

        if frame is not None and (
            frame.soup.find(id="flight-spy") is not None or frame.soup.find(id="galaxy-bar") is not None
        ):
            cur_g_el = frame.soup.find(id="fa-gal")
            cur_s_el = frame.soup.find(id="fa-sun")
            cur_g = int(str(cur_g_el.get("value") or "1")) if cur_g_el is not None else 1
            cur_s = int(str(cur_s_el.get("value") or "1")) if cur_s_el is not None else 1
            if "window.si.navigate === 'function'" in text and "maxGalaxies" in text:
                return {"ok": True, "maxG": 5, "maxS": 400}
            if "window.si.navigate === 'function'" in text and "maxSystem" in text:
                return {"ok": True, "g": cur_g, "s": cur_s, "maxS": 400, "maxG": 5, "busy": False}
            if "window.si.result && window.si.result.position" in text and "resG" in text:
                return {"busy": False, "animating": False, "g": cur_g, "s": cur_s, "resG": cur_g, "resS": cur_s}
            if "window.si._getStatus" in text and "window.si.galaxy = rg" in text:
                return {"busy": False, "g": cur_g, "s": cur_s}
            if "window.si.result.position && window.si.result.planets" in text:
                return True
            if "window.si.navigate(targetG, targetS)" in text and len(args) >= 2:
                self._galaxy_2d_step_in_place(frame, max(1, int(args[0])), max(1, int(args[1])))
                return None
            if ("navigateSystem" in text or "navigateGalaxy" in text) and args:
                delta = int(args[0])
                if "navigateSystem" in text:
                    self._galaxy_2d_step_in_place(frame, cur_g, max(1, min(400, cur_s + delta)))
                else:
                    self._galaxy_2d_step_in_place(frame, max(1, min(5, cur_g + delta)), cur_s)
                return {"clicked": "fn"}
            if "json-element" in text and "window.si.result.planets" in text:
                return None

        if "path.pendingOrder" in text and "save-path-center" in text and frame is not None:
            pend = [int(x) for x in (frame.window_vars.get("__siSynthPending") or [])]
            return {"ok": True, "pending_order": pend, "pending_set": pend, "save_ready": True}
        if "path.handleLeftClick" in text and "arguments[0]" in text and frame is not None:
            if "preexisting_pending" in text:
                pend = list(frame.window_vars.get("__siSynthPending") or [])
                if pend:
                    return {"ok": False, "reason": "preexisting_pending", "pending": pend}
                return {"ok": True}
            if "path.handleLeftClick(nid)" in text and args and isinstance(args[0], (int, str)):
                nid = int(args[0])
                active = set(self.server.synth_active_nodes)
                if nid <= 0 or nid in active:
                    return {"ok": False, "reason": "already_active_or_root", "node_id": nid}
                pend = list(frame.window_vars.get("__siSynthPending") or [])
                if nid not in pend:
                    pend.append(nid)
                frame.window_vars["__siSynthPending"] = pend
                return {"ok": True}

        m_id_chk = re.search(r"document\.getElementById\(\s*['\"]([^'\"]+)['\"]\s*\)", text)
        if m_id_chk:
            hit = self._active_soup().find(id=m_id_chk.group(1)) is not None
            return bool(hit) if "Boolean(" in text else hit

        m_bool_win = re.search(r"return\s+Boolean\(\s*window\.([A-Za-z0-9_$]+)\s*\)", text)
        if m_bool_win:
            if frame is None:
                return False
            return bool(frame.window_vars.get(m_bool_win.group(1)))

        m_ret_win = re.search(
            r"return\s+(?:\(\s*)?window\.([A-Za-z0-9_$]+)(?:\s*\|\|\s*['\"]([^'\"]*)['\"])?\s*\)?", text
        )
        if m_ret_win:
            if frame is None:
                return m_ret_win.group(2) if m_ret_win.group(2) is not None else None
            default_val = m_ret_win.group(2) if m_ret_win.group(2) is not None else None
            return frame.window_vars.get(m_ret_win.group(1), default_val)

        return None

    def _execute_p0_fast_batch_js(self, tag: str, spec: dict[str, Any], frame: _FrameState) -> Any:
        form_css = str(spec.get("form_css") or "").strip()
        root: Any = frame.soup.select_one(form_css) if form_css else frame.soup
        if root is None:
            out: Any = {"ok": False, "reason": "no_form"}
        elif tag == "__SI_P0_STEP1_FILL__":

            def _find_by_names(names: Sequence[str]) -> Any:
                for nm in names:
                    hit = root.find(attrs={"name": nm})
                    if hit is not None:
                        return hit
                return None

            filled_names: dict[str, str] = {}
            for s in spec.get("ships") or ():
                cands = [s["name"]] if s.get("name") else list(s.get("candidates") or ())
                el = _find_by_names(cands)
                if el is not None:
                    el["value"] = str(s["value"])
                    filled_names[str(s["key"])] = str(el.get("name") or cands[0])
            if not filled_names:
                out = {"ok": False, "reason": "no_ships"}
            else:
                tgt = spec.get("targets") or {}
                missing_t = next((tk for tk in ("gal", "sun", "pla") if _find_by_names([tk]) is None), None)
                if missing_t is not None:
                    out = {"ok": False, "reason": "missing_target", "field": missing_t}
                else:
                    for tk in ("gal", "sun", "pla"):
                        _find_by_names([tk])["value"] = str(tgt.get(tk, ""))
                    if spec.get("want_astro"):
                        a_el = _find_by_names(["astro"])
                        if a_el is None:
                            out = {"ok": False, "reason": "missing_astro"}
                        else:
                            a_el["checked"] = "checked"
                            out = {"ok": True, "filled_names": filled_names}
                    else:
                        out = {"ok": True, "filled_names": filled_names}
        elif tag == "__SI_P0_STEP1_READBACK__":
            ships_rb: dict[str, Any] = {}
            for sk, sname in (spec.get("ship_names") or {}).items():
                el = root.find(attrs={"name": sname})
                ships_rb[str(sk)] = str(el.get("value") or "") if el is not None else None
            tgts_rb = {
                tk: (str(el.get("value") or "") if (el := root.find(attrs={"name": tk})) is not None else None)
                for tk in ("gal", "sun", "pla")
            }
            a_el = root.find(attrs={"name": "astro"}) if spec.get("want_astro") else None
            out = {
                "ok": True,
                "ships": ships_rb,
                "targets": tgts_rb,
                "astro": bool(a_el is not None and a_el.has_attr("checked")),
            }
        elif tag in ("__SI_P0_STEP2_FILL__", "__SI_P0_STEP2_READBACK__"):

            def _find_radio(rsel: Mapping[str, Any]) -> Any:
                rid = str(rsel.get("id") or "")
                if rid:
                    hit = root.find(id=rid)
                    if hit is not None:
                        return hit
                for r in root.find_all("input", attrs={"type": "radio"}):
                    if str(r.get("name") or "") == str(rsel.get("name") or "") and str(r.get("value") or "") == str(
                        rsel.get("value") or ""
                    ):
                        return r
                return None

            r_el = _find_radio(spec.get("radio") or {})
            spd = spec.get("speed")
            if tag == "__SI_P0_STEP2_FILL__":
                if r_el is None:
                    out = {"ok": False, "reason": "no_radio"}
                else:
                    rname = str(r_el.get("name") or "")
                    if rname:
                        for sib in root.find_all("input", attrs={"type": "radio", "name": rname}):
                            if "checked" in sib.attrs:
                                del sib.attrs["checked"]
                    r_el["checked"] = "checked"
                    spd_ok = True
                    if isinstance(spd, Mapping):
                        if spd.get("kind") == "select":
                            sel_tag = root.find("select", attrs={"name": "speed"}) or frame.soup.find(
                                "select", attrs={"name": "speed"}
                            )
                            if sel_tag is None:
                                spd_ok = False
                            else:
                                for opt in sel_tag.find_all("option"):
                                    if str(opt.get("value") or "").strip() == str(spd.get("value") or ""):
                                        opt["selected"] = "selected"
                                    elif "selected" in opt.attrs:
                                        del opt.attrs["selected"]
                                sel_tag["value"] = str(spd.get("value") or "")
                        else:
                            sr = _find_radio({"name": "speed", "value": spd.get("value", ""), "id": spd.get("id", "")})
                            if sr is None:
                                spd_ok = False
                            else:
                                for sib in root.find_all("input", attrs={"type": "radio", "name": "speed"}):
                                    if "checked" in sib.attrs:
                                        del sib.attrs["checked"]
                                sr["checked"] = "checked"
                    if not spd_ok:
                        out = {"ok": False, "reason": "no_speed"}
                    else:
                        missing_c = None
                        for rk, ce in (spec.get("cargo") or {}).items():
                            c_el = root.find(attrs={"name": ce["name"]})
                            if c_el is None:
                                missing_c = rk
                                break
                            c_el["value"] = str(ce["value"])
                        out = (
                            {"ok": False, "reason": "no_cargo_input", "resource": missing_c}
                            if missing_c
                            else {"ok": True}
                        )
            else:
                spd_val = None
                if isinstance(spd, Mapping):
                    if spd.get("kind") == "select":
                        sel_tag = root.find("select", attrs={"name": "speed"}) or frame.soup.find(
                            "select", attrs={"name": "speed"}
                        )
                        if sel_tag is not None:
                            spd_val = str(sel_tag.get("value") or "")
                            if not spd_val:
                                sel_opt = next((o for o in sel_tag.find_all("option") if o.has_attr("selected")), None)
                                spd_val = str(sel_opt.get("value") or "") if sel_opt is not None else ""
                    else:
                        sr = _find_radio({"name": "speed", "value": spd.get("value", ""), "id": spd.get("id", "")})
                        spd_val = str(sr.get("value") or "") if (sr is not None and sr.has_attr("checked")) else None
                cargo_rb = {
                    str(rk): (
                        str(el.get("value") or "")
                        if (el := root.find(attrs={"name": ce["name"]})) is not None
                        else None
                    )
                    for rk, ce in (spec.get("cargo") or {}).items()
                }
                out = {
                    "ok": True,
                    "radio_checked": bool(r_el is not None and r_el.has_attr("checked")),
                    "speed_value": spd_val,
                    "cargo": cargo_rb,
                }
        else:
            out = None
        if self.server.p0_fast_batch_js_hook is not None:
            return self.server.p0_fast_batch_js_hook(tag, spec, frame, out)
        return out

    def _frame_bh_coords(self, frame: _FrameState) -> tuple[int, int]:
        holder = frame.soup.find(id="hole-container")
        if holder is not None:
            g_raw = str(holder.get("data-bh-gal") or "")
            s_raw = str(holder.get("data-bh-sys") or "")
            if g_raw.isdigit() and s_raw.isdigit():
                return (int(g_raw), int(s_raw))
        m_hdr = re.search(r"Galaxy\s*\[(\d+):(\d+)\]", frame.html)
        if m_hdr:
            return (int(m_hdr.group(1)), int(m_hdr.group(2)))
        return (0, 0)

    def _render_bh_plan_start(self, frame: _FrameState) -> None:
        start_div = frame.soup.find(id="plan-start")
        if start_div is None:
            return
        start_div.clear()
        checked = ' checked="checked"' if frame.window_vars.get("__siPlanHidden") else ""
        ha_lbl = (
            f"Invisible attack ({self.server.alien_ha_left} / {self.server.alien_ha_max})"
            if self.server.alien_ha_left > 0
            else "Invisible attack (pay 5 Urplasma)"
        )
        bad_marker = self.server.alien_forbidden_start_marker
        btn_attr = (
            f' data-bad="{bad_marker}" onclick="si.startPlanFlight();"'
            if bad_marker
            else ' onclick="si.startPlanFlight();"'
        )
        btn_txt = f"Start ({bad_marker})" if bad_marker else "Start attack"
        start_div.append(
            BeautifulSoup(
                f'<table><tr><td><input id="plan-hidden" type="checkbox" onclick="si.togglePlanAttackVisibility();"{checked}></td>'
                f"<td>{ha_lbl}</td></tr></table>"
                f"<div{btn_attr}>{btn_txt}</div>",
                "html.parser",
            )
        )

    def _open_bh_plan_panel(self, frame: _FrameState) -> None:
        bh_g, bh_s = self._frame_bh_coords(frame)
        snap = self.server._galaxy_blackhole_snapshot(bh_g, bh_s)
        hole = snap.get("hole") or {}
        req_s = ((hole.get("t") or {}).get("s") or {}) if isinstance(hole, dict) else {}
        init_ships: dict[str, int] = {}
        rows_html: list[str] = []
        for sk in self.server.alien_plan_ships:
            req_entry = req_s.get(sk)
            prefill = int(req_entry.get("a", 0)) if isinstance(req_entry, dict) else int(req_entry or 0)
            init_ships[sk] = prefill
            rows_html.append(f'<input type="text" id="plan-ship-{sk}" value="{prefill}">')
        frame.window_vars["__siPlanShips"] = init_ships
        frame.window_vars["__siPlanHidden"] = self.server.alien_ha_left > 0
        frame.window_vars["__siPlayerPlanAttack"] = True
        frame.window_vars["__siLastAlienFlightError"] = ""
        blk = frame.soup.find(id="blackhole-attack")
        if blk is not None:
            blk.clear()
            blk.append(BeautifulSoup("".join(rows_html) + '<div id="plan-start"></div>', "html.parser"))
            blk["style"] = "display:block;"
            frame.hidden_ids.discard("blackhole-attack")
            self._render_bh_plan_start(frame)

    def _dispatch_bh_plan_flight(self, frame: _FrameState) -> None:
        bh_g, bh_s = self._frame_bh_coords(frame)
        hole = self.server.alien_holes.get((bh_g, bh_s))
        if self.server.alien_flight_error:
            frame.window_vars["__siLastAlienFlightError"] = self.server.alien_flight_error
            return
        plan_ships = dict(frame.window_vars.get("__siPlanShips") or {})
        hidden = bool(frame.window_vars.get("__siPlanHidden"))
        if hole is not None:
            hole["att"] = True
            hole["al"] = max(0, int(hole.get("al", 0)) - 1)
        for sk, qty in plan_ships.items():
            if int(qty) > 0:
                self.server.alien_plan_ships[sk] = max(0, int(self.server.alien_plan_ships.get(sk, 0)) - int(qty))
        if hidden and self.server.alien_ha_left > 0:
            self.server.alien_ha_left -= 1
        ap = self.server._active_planet()
        self.server.launched_fleets.append(
            {
                "ts": self.server.clock.time(),
                "origin_planet_id": ap["planet_id"],
                "origin_coords": ap["coords"],
                "target_coords": f"{bh_g:02d}:{bh_s:03d}:00",
                "mission": "alien_attack",
                "hidden": hidden,
                "ships": {f"s{k}": int(v) for k, v in plan_ships.items() if int(v) > 0},
            }
        )
        self.server.action_log.append(
            {
                "action": "alien_attack",
                "hole_id": int((hole or {}).get("id", 0)),
                "galaxy": bh_g,
                "system": bh_s,
                "hidden": hidden,
                "ships": dict(plan_ships),
            }
        )
        frame.window_vars["__siPlayerPlanAttack"] = False
        frame.window_vars["__siLastAlienFlightError"] = ""
        blk = frame.soup.find(id="blackhole-attack")
        if blk is not None:
            blk.clear()
            blk["style"] = "display:none;"
            frame.hidden_ids.add("blackhole-attack")


class E2ETestHarness:
    """Isolated temporary runtime with ephemeral HTTP API server, SQLite DB, config.json, and FakeBrowserShell."""

    def __init__(
        self,
        *,
        config: Optional[StrategyConfig] = None,
        raw_config_text: Optional[str] = None,
        server: Optional[FakeSpaceInvasionServer] = None,
        clock: Optional[FakeClock] = None,
        debug_port_open: bool = True,
        min_nav_delay: tuple[float, float] = (0.0, 0.0),
        client_timeout: float = 5.0,
        http_timeout: float = 15.0,
        max_actions_per_hour: Optional[int] = None,
        patch_clocks: bool = True,
        executor_max_limiter_wait: Optional[float] = None,
    ) -> None:
        self.clock = clock or (server.clock if server is not None else FakeClock())
        self.server = server or FakeSpaceInvasionServer(clock=self.clock)
        self.driver = FakeDriver(self.server)
        self.initial_config = config or StrategyConfig()
        self.raw_config_text = raw_config_text
        self.debug_port_open = debug_port_open
        self.min_nav_delay = min_nav_delay
        self.client_timeout = client_timeout
        self.http_timeout = http_timeout
        self.max_actions_per_hour = max_actions_per_hour
        self.patch_clocks = patch_clocks
        self.executor_max_limiter_wait: Optional[float] = (
            float(executor_max_limiter_wait)
            if isinstance(executor_max_limiter_wait, (int, float)) and not isinstance(executor_max_limiter_wait, bool)
            else None
        )

        self.tmp_dir: Optional[Path] = None
        self.config_path: Optional[Path] = None
        self.log_dir: Optional[Path] = None
        self.db_path: Optional[Path] = None
        self.env_file: Optional[Path] = None
        self.bridge: Optional[GameApiBridge] = None
        self.http_server: Optional[Any] = None
        self.server_thread: Optional[threading.Thread] = None
        self.port: int = 0
        self.base_url: str = ""
        self.api: Optional[GameApiClient] = None
        self.ensure_session_calls: list[float] = []
        self._patches: list[Any] = []
        self._created_clients: list[GameBrowserClient] = []
        self.page_limiter: Optional[Any] = None

    def _make_client(self, _port: int) -> GameBrowserClient:
        kwargs: dict[str, Any] = {
            "detach_on_close": True,
            "min_nav_delay": self.min_nav_delay,
            "timeout": self.client_timeout,
        }
        chosen_limiter = self.page_limiter
        if self.bridge is not None:
            for attr_name in (
                "limiter",
                "_limiter",
                "page_view_limiter",
                "_page_view_limiter",
                "page_limiter",
                "_page_limiter",
                "rate_limiter",
            ):
                lim = getattr(self.bridge, attr_name, None)
                if lim is not None:
                    chosen_limiter = lim
                    break
        if chosen_limiter is not None:
            for param_name in ("page_limiter", "limiter", "page_view_limiter", "rate_limiter"):
                if param_name in _GAME_BROWSER_CLIENT_PARAMS:
                    kwargs[param_name] = chosen_limiter
                    break
        if "max_limiter_wait" in _GAME_BROWSER_CLIENT_PARAMS:
            kwargs["max_limiter_wait"] = None
        client = GameBrowserClient(self.driver, **kwargs)
        self._created_clients.append(client)
        return client

    def _ensure_session(self) -> None:
        self.ensure_session_calls.append(self.clock.monotonic())

    def _sync_bridge_limiter_clock(self) -> None:
        if self.bridge is None or not self.patch_clocks:
            return
        for attr_name in (
            "limiter",
            "_limiter",
            "page_view_limiter",
            "_page_view_limiter",
            "page_limiter",
            "_page_limiter",
            "rate_limiter",
        ):
            lim = getattr(self.bridge, attr_name, None)
            if lim is not None and hasattr(lim, "_clock"):
                lim._clock = self.clock.monotonic
                lim._sleeper = self.clock.sleep

    def get_dashboard(self, refresh: int = 0) -> dict[str, Any]:
        """Fetch `/dashboard?refresh=<0|1>` over HTTP from the ephemeral API server."""
        import requests

        resp = requests.get(
            f"{self.base_url}/dashboard?refresh={int(refresh)}",
            timeout=self.http_timeout,
        )
        resp.raise_for_status()
        return dict(resp.json())

    def _start_bridge_and_server(self) -> None:
        assert (
            self.config_path is not None
            and self.log_dir is not None
            and self.db_path is not None
            and self.env_file is not None
        )
        bridge_kwargs: dict[str, Any] = {
            "debug_port": 0,
            "env_file": self.env_file,
            "account": "e2e_test",
            "config_path": self.config_path,
            "max_actions_per_hour": self.max_actions_per_hour,
            "log_dir": self.log_dir,
            "db_path": self.db_path,
            "client_factory": self._make_client,
            "ensure_session_fn": self._ensure_session,
        }
        if self.page_limiter is not None and ("page_limiter" in _GAME_API_BRIDGE_PARAMS or _GAME_API_BRIDGE_HAS_VAR_KW):
            bridge_kwargs["page_limiter"] = self.page_limiter
        if "executor_max_limiter_wait" in _GAME_API_BRIDGE_PARAMS:
            bridge_kwargs["executor_max_limiter_wait"] = self.executor_max_limiter_wait
        elif self.executor_max_limiter_wait is not None and "max_limiter_wait" in _GAME_API_BRIDGE_PARAMS:
            bridge_kwargs["max_limiter_wait"] = self.executor_max_limiter_wait
        self.bridge = GameApiBridge(**bridge_kwargs)
        self._sync_bridge_limiter_clock()
        self.bridge._live_executor.action_delay_range = (0.0, 0.0)
        self.bridge._dry_executor.action_delay_range = (0.0, 0.0)
        self.bridge._live_executor.max_limiter_wait = self.executor_max_limiter_wait
        self.bridge._dry_executor.max_limiter_wait = self.executor_max_limiter_wait
        self.http_server = create_api_server(self.bridge, host="127.0.0.1", port=0)
        self.port = int(self.http_server.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.server_thread = threading.Thread(
            target=self.http_server.serve_forever,
            kwargs={"poll_interval": 0.002},
            daemon=True,
        )
        self.server_thread.start()
        self.api = GameApiClient(base_url=self.base_url, timeout=self.http_timeout)

    def _stop_bridge_and_server(self) -> None:
        if self.api is not None:
            try:
                self.api.close()
            except Exception:
                pass
            self.api = None
        if self.http_server is not None:
            try:
                self.http_server.shutdown()
            except Exception:
                pass
            try:
                self.http_server.server_close()
            except Exception:
                pass
            self.http_server = None
        if self.server_thread is not None:
            self.server_thread.join(timeout=2.0)
            self.server_thread = None
        if self.bridge is not None:
            close_fn = getattr(self.bridge, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
            elif self.bridge._db is not None:
                try:
                    self.bridge._db.close()
                except Exception:
                    pass
        self.bridge = None

    def restart_bridge(self) -> None:
        """Shut down the current API bridge/server and boot a fresh instance against the same temp state."""
        self._stop_bridge_and_server()
        self._start_bridge_and_server()

    def __enter__(self) -> E2ETestHarness:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="si_e2e_"))
        try:
            self.config_path = self.tmp_dir / "config.json"
            self.log_dir = self.tmp_dir / "logs"
            self.db_path = self.tmp_dir / "state" / "backend.db"
            self.env_file = self.tmp_dir / ".env"
            self.env_file.write_text("# isolated e2e dummy env\n", encoding="utf-8")

            if self.raw_config_text is not None:
                self.config_path.write_text(self.raw_config_text, encoding="utf-8")
            else:
                save_strategy_config(self.initial_config, self.config_path)

            p_dbg = patch.object(
                browser_mod,
                "is_debug_port_open",
                side_effect=lambda *_a, **_kw: self.debug_port_open,
            )
            p_dbg.start()
            self._patches.append(p_dbg)

            if self.patch_clocks:
                proxy = _ClockTimeProxy(self.clock)
                for mod in _get_clock_patch_modules():
                    p_time = patch.object(mod, "time", proxy)
                    p_time.start()
                    self._patches.append(p_time)

            if hasattr(client_mod, "PageViewLimiter"):
                limiter_kwargs: dict[str, Any] = {"min_delay_range": self.min_nav_delay}
                if self.patch_clocks:
                    limiter_kwargs["clock"] = self.clock.monotonic
                    limiter_kwargs["sleeper"] = self.clock.sleep
                self.page_limiter = client_mod.PageViewLimiter(**limiter_kwargs)
                if hasattr(client_mod, "_DEFAULT_PAGE_VIEW_LIMITER"):
                    p_lim = patch.object(client_mod, "_DEFAULT_PAGE_VIEW_LIMITER", self.page_limiter)
                    p_lim.start()
                    self._patches.append(p_lim)
                if hasattr(GameBrowserClient, "page_limiter"):
                    p_cls_lim = patch.object(GameBrowserClient, "page_limiter", self.page_limiter)
                    p_cls_lim.start()
                    self._patches.append(p_cls_lim)

            self._start_bridge_and_server()
            return self
        except Exception:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_exc: Any) -> None:
        self._stop_bridge_and_server()
        for p in reversed(self._patches):
            try:
                p.stop()
            except Exception:
                pass
        self._patches.clear()
        self._created_clients.clear()
        self.page_limiter = None
        if self.tmp_dir is not None:
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
            self.tmp_dir = None
