"""Canonical setting specs for the `economy` group (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import (
    DEFAULT_FLEET_RESEARCH_TARGETS,
    DEFAULT_SHIPYARD_TARGETS,
    SettingSpec,
)
from backend.core.settings.specs_boost import BOOST_PREP_SPECS
from backend.core.settings.specs_research import RESEARCH_SPECS
from backend.core.settings.specs_transmitter import TRANSMITTER_SPECS

ECONOMY_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="auto_throttle_blast_furnace",
        title="Auto-Throttle Blast Furnace (b2)",
        group="economy",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Automatically toggle Blast furnace (b2) 0%/100% to avoid Pig iron starvation.",
        mechanics_help=(
            "Automatically throttles Blast furnace (b2) to 0% via P1 THROTTLE_BUILDING when 2:1 Pig "
            "iron smelting starves frontier Pig iron upgrades or when Metal storage is 98%+ full "
            "while Pig iron storage has headroom, then restores 100% when Metal is needed. In "
            "SpaceInvasion Classic, b2 consumes 2 Pig iron per 1 Metal and is not boosted by Mining "
            "technology (r1)."
        ),
    ),
    SettingSpec(
        key="blast_pig_iron_max_share",
        title="Max Blast Furnace Pig Iron Share",
        group="economy",
        kind="float",
        default=0.70,
        min_value=0.1,
        max_value=1.0,
        step=0.05,
        control="number",
        bounds_label="default: 0.70 · 0.10–1.00",
        summary="Maximum share of gross Pig iron output that Blast furnace (b2) may smelt.",
        mechanics_help=(
            "Maximum share of gross Pig iron mine (b1) hourly output that Blast furnace (b2) may "
            "consume through its 2:1 smelting ratio before the planner holds further b2 levels or "
            "pauses smelting to preserve positive net Pig iron income. Accepts float ratios from 0.10 to 1.00."
        ),
    ),
    SettingSpec(
        key="merchant_mode",
        title="Merchant Exchange Mode (Skip b2)",
        group="economy",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Score mine payback with NPC Merchant ratios (6:2.5:3:1) and skip Blast furnace.",
        mechanics_help=(
            "Evaluates mine payback ROI using NPC Merchant trade ratios (6 : 2.5 : 3 : 1 Pig iron / "
            "Metal / Kryptonite / Spice) instead of standard player ratios (4 : 2 : 2 : 1) and skips "
            "Blast furnace (b2) construction when Metal is sourced via trader swaps. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="forbid_planetary_solar",
        title="Forbid Solar Power on Normal Planets",
        group="economy",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Rely exclusively on Fusion plant (b5) on normal planets (Asteroids exempt).",
        mechanics_help=(
            "Forbids Thermosolar plant (b6) and combat-destructible orbital Solar cells (s9) on "
            "normal planets—relying exclusively on Fusion plant (b5) scaled by Energy technology (r2) "
            "and scheduling P1 step-down DEMOLISH_BUILDING of existing b6 levels when spare energy "
            "covers the loss. Asteroids remain exempt because SpaceInvasion Classic restricts "
            "Asteroids to solar power only."
        ),
    ),
    SettingSpec(
        key="hot_planet_solar_temp_threshold",
        title="Hot Planet Solar Temperature Threshold (°C)",
        group="economy",
        kind="int",
        default=40,
        min_value=-273,
        max_value=1000,
        step=5,
        unit="°C",
        control="number",
        bounds_label="default: 40 · -273 to 1000 °C",
        summary="Minimum planet temperature before emergency power considers orbital Solar cells.",
        mechanics_help=(
            "Minimum colony temperature in °C required before emergency power recovery considers "
            "orbital Solar cells (s9) on tight-field normal planets when forbid_planetary_solar is "
            "disabled; hot inner-orbit slots boost solar yield whereas cold outer slots boost Spice "
            "mine (b4) output. Accepts integers from -273 to 1000 °C."
        ),
    ),
    SettingSpec(
        key="storage_warn_ratio",
        title="Warehouse Overflow Warning Ratio",
        group="economy",
        kind="float",
        default=0.85,
        min_value=0.1,
        max_value=0.99,
        step=0.05,
        control="number",
        bounds_label="default: 0.85 · 0.10–0.99",
        summary="Warehouse fill fraction triggering P1 storage upgrades (b11-b14).",
        mechanics_help=(
            "Schedules P1 warehouse upgrades (b11–b14: Pig iron, Metal, Kryptonite, or Spice "
            "warehouse) as soon as stored stock divided by warehouse capacity reaches this threshold, "
            "preventing SpaceInvasion mines from halting extraction at 100% cap. Accepts float ratios "
            "from 0.10 to 0.99."
        ),
    ),
    SettingSpec(
        key="allow_research",
        title="Autonomous Research Queue",
        group="economy",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Enable P2 account-wide RESEARCH starts from the highest Research lab.",
        mechanics_help=(
            "Queues P2 account-wide RESEARCH upgrades (r1–r15) from the colony with the highest "
            "Research lab (b8) level whenever the global research slot is idle; research duration "
            "scales with max(1, b8) * speedup when base duration <= 100 days (8,640,000 s), or "
            "max(1, b8) without speedup above 100 days, and is unaffected by Microsystem (b17). "
            "Boolean toggle."
        ),
    ),
    SettingSpec(
        key="allow_fleet_research",
        title="Fleet & Ship Unlock Research (Spare Budget)",
        group="economy",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Spend spare Fleet Planner budget on ship unlock prerequisites and r3-r15 targets.",
        mechanics_help=(
            "Spends Fleet Planner soft spare resources (ai_resource_spare_pct, after reserving the "
            "next waiting P1 AI-Planner step) on P2 RESEARCH upgrades to auto-unlock recursive "
            "prerequisites for configured shipyard_targets hulls and reach fleet_research_targets "
            "levels (r3–r15). Holds the Research lab whenever AI-Planner has a ready or next-waiting "
            "P1 research step; requires allow_research enabled."
        ),
    ),
    *RESEARCH_SPECS,
    SettingSpec(
        key="allow_shipyard",
        title="Autonomous Shipyard Construction",
        group="economy",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Enable P2 Weapons factory (b9) ship builds toward shipyard_targets quotas.",
        mechanics_help=(
            "Enables P2 BUILD_SHIP orders at Weapons factory (b9) to maintain configured "
            "shipyard_targets quotas (Spy probe s10, Transports, Recycler s11, Colony ship s8, and "
            "combat hulls), where per-unit build time divides by b9 * 2^b17 * speedup. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="allow_transmitter",
        title="Daily Free Interdimensional Transmitter Spin",
        group="economy",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Claim the daily login bonus and free IDT spins (10/day normal, 40/day on best-multiplier days, <=15/h).",
        mechanics_help=(
            "Schedules P2 ACTIVATE_TRANSMITTER to collect the daily login bonus and spin available "
            "free Interdimensional Transmitter charges (up to 10 spins per Europe/Berlin server day, "
            "or 40/day at <=15/hour when today's last reward matches the best 14-day multiplier or "
            "within 24h of expiry), strictly guarded against paid Urplasma spins."
        ),
    ),
    *TRANSMITTER_SPECS,
    *BOOST_PREP_SPECS,
    SettingSpec(
        key="allow_free_building_upgrades",
        title="Free Building Upgrades (+3% Output)",
        group="economy",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Activate free +3% slots whenever Industry offers a free slot; stops for the day on failure.",
        mechanics_help=(
            "Schedules P2 ACTIVATE_BUILDING_UPGRADE across both modes whenever Industry offers a free "
            "(o=0) slot (max 5/day Europe/Berlin), in priority order (Kryptonite, Spice, Blast furnace, "
            "Fusion, Pig iron up to 5 each); only clicks o=0 links with ': 0' confirm, stops on failure."
        ),
    ),
    SettingSpec(
        key="allow_synth_nodes",
        title="Automatic Synth Network Node Placement",
        group="economy",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Check the Synth network daily and automatically spend free Synth points on best economy nodes.",
        mechanics_help=(
            "Refreshes the Synth network once per Europe/Berlin day and schedules P2 SYNTH_PLACE_NODES "
            "whenever free Synth points are available, picking the highest weighted daily Spice-equivalent "
            "connected extension. Never triggers resets, node upgrades, or core exchanges. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="shipyard_targets",
        title="Shipyard Hull Quotas",
        group="economy",
        kind="int_map",
        default=DEFAULT_SHIPYARD_TARGETS,
        min_value=0,
        max_value=1_000_000_000,
        step=1,
        unit="ships",
        control="map",
        show_in_config_page=False,
        bounds_label="default: baseline fleet quotas · 0–1,000,000,000 per hull",
        summary="Per-ship-slug target hull counts maintained by autonomous shipyard queues.",
        mechanics_help=(
            "Mapping of canonical hyphenated ship slugs (for example 'spy-probe', 'recycler', "
            "'colony-ship', 'battleship') to desired empire hull counts. Accepts integer values from "
            "0 to 1,000,000,000 per ship slug."
        ),
    ),
    SettingSpec(
        key="fleet_research_targets",
        title="Fleet Research Target Levels",
        group="economy",
        kind="int_map",
        default=DEFAULT_FLEET_RESEARCH_TARGETS,
        min_value=0,
        max_value=100,
        step=1,
        unit="level",
        control="map",
        show_in_config_page=False,
        bounds_label="default: {} · 0–100 per research key",
        summary="Per-research-key target levels pursued using Fleet Planner spare resources.",
        mechanics_help=(
            "Mapping of research keys (r3–r15) to desired minimum levels pursued when "
            "allow_fleet_research is enabled. Setting a key to 0 removes its target. Accepts integer "
            "levels from 0 to 100."
        ),
    ),
    SettingSpec(
        key="starbase_program_enabled",
        title="Imperial Starbase Program",
        group="economy",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Enable the ordered Weapons factory L13, first squadron, and surplus sink Imperial starbase program.",
        mechanics_help=(
            "Activates once normal planets reach max_planets and the research program is active or complete: "
            "raises the research hub's Weapons factory to starbase_min_weapons_factory_level at P1 (ranked "
            "right after the research program step), builds the starbase_first_squadron garrison at P1 with "
            "inter-planet transport support, and optionally converts hub surplus into additional starbases at P2."
        ),
    ),
    SettingSpec(
        key="starbase_min_weapons_factory_level",
        title="Starbase Hub Weapons Factory Level",
        group="economy",
        kind="int",
        default=13,
        min_value=1,
        max_value=50,
        step=1,
        unit="level",
        control="number",
        bounds_label="default: 13 · level 1–50",
        summary="Minimum Weapons factory (b9) level built at the hub before Imperial starbase production begins.",
        mechanics_help=(
            "Target Weapons factory (b9) level on the hub planet (and prerequisite buildings such as "
            "Development center 3) built at P1 by the Imperial starbase program. Imperial starbases require "
            "at least level 13."
        ),
    ),
    SettingSpec(
        key="starbase_first_squadron",
        title="Imperial Starbase First Squadron",
        group="economy",
        kind="int",
        default=3,
        min_value=0,
        max_value=1000,
        step=1,
        unit="ships",
        control="number",
        bounds_label="default: 3 · 0–1,000 ships",
        summary="Initial Imperial starbase (s16) garrison target prioritized at P1 once r15 >= 2 and b9 >= target.",
        mechanics_help=(
            "Number of Imperial starbases (s16) counted across docked, in-flight, and Weapons factory queued "
            "ships before leaving P1 squadron build mode. Accepts integers from 0 to 1,000."
        ),
    ),
    SettingSpec(
        key="starbase_sink_enabled",
        title="Imperial Starbase Surplus Sink",
        group="economy",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Build extra P2 Imperial starbases at the hub when own stock covers a full ship above next-step reserves.",
        mechanics_help=(
            "After starbase_first_squadron is met, emits a P2 BUILD_SHIP s16 x1 order at the hub whenever "
            "the hub's own stock covers one Imperial starbase above the cost reserved for the hub's next build "
            "and research steps. Never requests inter-planet transports."
        ),
    ),
    SettingSpec(
        key="starbase_colony_shipyards_enabled",
        title="Colony Starbase Shipyards",
        group="economy",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Allow non-hub colonies with Weapons factory >= threshold to build P2 Imperial starbases locally.",
        mechanics_help=(
            "Enables P2 BUILD_SHIP s16 x1 orders on non-hub colonies whose Weapons factory reaches "
            "starbase_min_weapons_factory_level, and unlocks colony b9 1->13 capacity expansion under Starbase payback "
            "when empire demand (income + 3-day stock backlog) exceeds hub shipyard capacity."
        ),
    ),
    SettingSpec(
        key="starbase_station_to_hub_enabled",
        title="Gather Colony Starbases to Hub",
        group="economy",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Automatically STATION newly built Imperial starbases from colonies to the hub.",
        mechanics_help=(
            "Emits P2 STATION flights carrying only Imperial starbases (s16) from colonies back to the hub once "
            "a colony has no starbase queued, at most once every 2 hours per colony. Leaves starbases_fly_missions "
            "false for raids and generic ship stationing."
        ),
    ),
    SettingSpec(
        key="starbase_shipyard_max_planets",
        title="Max Starbase Shipyard Planets",
        group="economy",
        kind="int",
        default=0,
        min_value=0,
        max_value=50,
        step=1,
        unit="planets",
        control="number",
        bounds_label="default: 0 · 0 = automatic (0–50)",
        summary="Maximum number of planets allowed to expand Weapons factory to build Imperial starbases (0 = auto).",
        mechanics_help=(
            "When 0, additional colony shipyards are unlocked automatically whenever capacity payback justifies them "
            "against hub Microsystem accelerator (b17). Values > 0 cap total active/expanded b9 >= threshold planets."
        ),
    ),
    SettingSpec(
        key="starbase_queue_horizon_hours",
        title="Starbase Shipyard Queue Horizon",
        group="economy",
        kind="float",
        default=12.0,
        min_value=0.0,
        max_value=48.0,
        step=1.0,
        unit="h",
        control="number",
        bounds_label="default: 12.0 · 0 = single ship when idle (0–48 h)",
        summary="Hours of Imperial starbase work to keep queued per eligible shipyard before topping up.",
        mechanics_help=(
            "When > 0 and queued starbase work falls below horizon/2 hours, emits one P2 BUILD_SHIP s16 batch "
            "topping the shipyard queue up to horizon hours from local stock above P0/P1 reserves (clamped to "
            "the 48 h package limit and capped before any planned/active b9 or b17 capacity upgrade). Set 0 for "
            "legacy single-ship idle ordering."
        ),
    ),
)
