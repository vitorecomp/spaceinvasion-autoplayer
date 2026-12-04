"""Registration entrypoint for all browser execution API commands."""

from __future__ import annotations

from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._exec_advent import register_advent_handlers
from backend.runtime.api.handlers._exec_alien import register_alien_handlers
from backend.runtime.api.handlers._exec_alien_attack import register_alien_attack_handlers
from backend.runtime.api.handlers._exec_build import register_build_handlers
from backend.runtime.api.handlers._exec_christmas import register_christmas_handlers
from backend.runtime.api.handlers._exec_economy import register_economy_handlers
from backend.runtime.api.handlers._exec_event_flight import register_event_flight_handlers
from backend.runtime.api.handlers._exec_fleet import register_fleet_core_handlers
from backend.runtime.api.handlers._exec_fleet_attack import register_fleet_combat_handlers
from backend.runtime.api.handlers._exec_fleet_logistics import register_fleet_logistics_handlers
from backend.runtime.api.handlers._exec_fleet_recall import register_fleet_recall_handlers
from backend.runtime.api.handlers._exec_gold_shop import register_gold_shop_handlers
from backend.runtime.api.handlers._exec_inventory import register_inventory_handlers
from backend.runtime.api.handlers._exec_inventory_activate import register_inventory_activate_handlers
from backend.runtime.api.handlers._exec_merchant import register_merchant_handlers
from backend.runtime.api.handlers._exec_missions import register_missions_handlers
from backend.runtime.api.handlers._exec_nav import register_nav_handlers
from backend.runtime.api.handlers._exec_shop import register_shop_handlers
from backend.runtime.api.handlers._exec_shop_claim import register_shop_claim_handlers
from backend.runtime.api.handlers._exec_space_pass import register_space_pass_handlers
from backend.runtime.api.handlers._exec_synth import register_synth_handlers
from backend.runtime.api.handlers._exec_synth_upgrade import register_synth_upgrade_handlers
from backend.runtime.api.handlers._exec_teleporter import register_teleporter_handlers
from backend.runtime.api.handlers._exec_toplist import register_toplist_handlers
from backend.runtime.api.handlers.exec_specialization import register_specialization_handlers
from backend.runtime.api.registry import CommandRegistry


def register_execution_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register all browser execution commands onto `registry`."""
    register_nav_handlers(registry)
    register_advent_handlers(registry)
    register_christmas_handlers(registry)
    register_gold_shop_handlers(registry)
    register_alien_handlers(registry)
    register_alien_attack_handlers(registry)
    register_synth_handlers(registry)
    register_synth_upgrade_handlers(registry)
    register_build_handlers(registry)
    register_economy_handlers(registry)
    register_fleet_core_handlers(registry)
    register_event_flight_handlers(registry)
    register_fleet_logistics_handlers(registry)
    register_fleet_combat_handlers(registry)
    register_fleet_recall_handlers(registry)
    register_space_pass_handlers(registry)
    register_specialization_handlers(registry)
    register_merchant_handlers(registry)
    register_teleporter_handlers(registry)
    register_shop_handlers(registry)
    register_shop_claim_handlers(registry)
    register_missions_handlers(registry)
    register_inventory_handlers(registry)
    register_inventory_activate_handlers(registry)
    register_toplist_handlers(registry)
