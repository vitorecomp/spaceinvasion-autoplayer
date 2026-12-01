"""Decomposed Selenium action executor package (`backend.session.executor`)."""

from __future__ import annotations

import time

from selenium.webdriver.support.ui import Select

from backend.parsing.fleet_page import extract_internal_fleet_planet_coords
from backend.session.client.reader import extract_selected_planet_id
from backend.session.executor._alien_attack import (
    execute_alien_attack_impl,
    format_alien_attack_spec,
    parse_alien_attack_spec,
    read_live_origin_fleet_slot_status,
)
from backend.session.executor._alien_explore import ALLOWED_ALIEN_EXPLORE_PAGES, execute_alien_explore_impl
from backend.session.executor._alien_scan import execute_alien_scan_impl, navi_has_alien_entry
from backend.session.executor._alien_setup import (
    execute_alien_wave_setup_impl,
    format_alien_ships_spec,
    parse_alien_ships_spec,
)
from backend.session.executor._build_cancel_research import (
    ABORT_CONFIRM_BUTTON_SELECTOR,
    resolve_research_planet_id_from_state,
)
from backend.session.executor._christmas_shop import execute_buy_christmas_offer_impl
from backend.session.executor._dom import find_newplanet_switch_target
from backend.session.executor._fleet_errors import pick_send_fleet_form_css
from backend.session.executor._fleet_radio import match_mission_radio
from backend.session.executor._merchant import (
    build_merchant_window_closed_result,
    execute_merchant_trade_impl,
    read_merchant_page_impl,
)
from backend.session.executor._merchant_dom import navi_has_merchant_entry
from backend.session.executor._protocols import ExecutorContext
from backend.session.executor._teleporter import execute_teleporter_action_impl
from backend.session.executor._teleporter_helpers import select_planet_for_teleporter_sync
from backend.session.executor._types import ExecutionResult, safe_str
from backend.session.executor.build import BuildOps
from backend.session.executor.colony import ColonyOps
from backend.session.executor.executor import ActionExecutor
from backend.session.executor.fleet_dispatch import (
    FleetMissionDispatcher,
    extract_fleet_server_error,
    extract_mission_forbidden_reason,
    is_unattackable_target_html,
)
from backend.session.executor.missions import MissionRunner
from backend.session.executor.planet_select import PlanetSelector
from backend.session.executor.settings_sync import SettingsSyncOps
from backend.session.executor.transmitter import TransmitterOps

_is_unattackable_target_html = is_unattackable_target_html
_extract_mission_forbidden_reason = extract_mission_forbidden_reason
_safe_str = safe_str

__all__ = [
    "ABORT_CONFIRM_BUTTON_SELECTOR",
    "ALLOWED_ALIEN_EXPLORE_PAGES",
    "ActionExecutor",
    "BuildOps",
    "ColonyOps",
    "ExecutionResult",
    "ExecutorContext",
    "FleetMissionDispatcher",
    "MissionRunner",
    "PlanetSelector",
    "Select",
    "SettingsSyncOps",
    "TransmitterOps",
    "_extract_mission_forbidden_reason",
    "_is_unattackable_target_html",
    "_safe_str",
    "build_merchant_window_closed_result",
    "execute_alien_attack_impl",
    "execute_alien_explore_impl",
    "execute_alien_scan_impl",
    "execute_alien_wave_setup_impl",
    "execute_buy_christmas_offer_impl",
    "execute_merchant_trade_impl",
    "execute_teleporter_action_impl",
    "extract_fleet_server_error",
    "extract_internal_fleet_planet_coords",
    "extract_mission_forbidden_reason",
    "extract_selected_planet_id",
    "find_newplanet_switch_target",
    "format_alien_attack_spec",
    "format_alien_ships_spec",
    "is_unattackable_target_html",
    "match_mission_radio",
    "navi_has_alien_entry",
    "navi_has_merchant_entry",
    "parse_alien_attack_spec",
    "parse_alien_ships_spec",
    "pick_send_fleet_form_css",
    "read_live_origin_fleet_slot_status",
    "read_merchant_page_impl",
    "resolve_research_planet_id_from_state",
    "safe_str",
    "select_planet_for_teleporter_sync",
    "time",
]
