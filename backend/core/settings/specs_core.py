"""Canonical setting specs for the `doctrine` group and `ECONOMY_SPECS` re-export (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import (
    VALID_AUTONOMY_PROFILES,
    VALID_PLANNER_MODES,
    VALID_PLAYSTYLES,
    SettingOption,
    SettingSpec,
)
from backend.core.settings.specs_economy import ECONOMY_SPECS

DOCTRINE_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="autonomy_profile",
        title="Autonomy Profile",
        group="doctrine",
        kind="enum",
        default="safe",
        enum_values=VALID_AUTONOMY_PROFILES,
        enum_options=(
            SettingOption("autonomous", "autonomous — Full Unattended Play"),
            SettingOption("new_account", "new_account — Day-1 Cold-Start Profile"),
            SettingOption("safe", "safe — Conservative Defaults"),
            SettingOption("custom", "custom — Manual Overrides"),
        ),
        control="select",
        show_in_config_page=False,
        bounds_label="default: safe (fresh DB boots autonomous) · safe | autonomous | new_account | custom",
        summary="Named automation capability preset ('safe', 'autonomous', 'new_account', or 'custom').",
        mechanics_help=(
            "Tracks whether strategy toggles follow a built-in profile ('autonomous' for full "
            "unattended play, 'new_account' for Day-1 cold starts without combat hull traps, or "
            "'safe' for conservative code defaults) or manual edits ('custom'). A fresh PostgreSQL "
            "database boots as 'autonomous'; existing stored databases without this field load as "
            "'custom'. Switch via 'apply_profile'; manual 'update_config' changes on profiled keys "
            "flip this label to 'custom' while keeping values."
        ),
    ),
    SettingSpec(
        key="planner_mode",
        title="Planner Mode",
        group="doctrine",
        kind="enum",
        default="priority",
        enum_values=VALID_PLANNER_MODES,
        enum_options=(
            SettingOption("priority", "priority — Rule-Based Heuristic"),
            SettingOption("ai_planner", "ai_planner — AI-Planner (Full Horizon)"),
        ),
        control="select",
        bounds_label="default: priority · priority | ai_planner",
        summary="Active autonomous planner engine (rule-based P0-P3 vs full-horizon AI-Planner).",
        mechanics_help=(
            "Selects between the deterministic rule-based P0–P3 heuristic pipeline (priority) "
            "and the full-horizon sequential rollout optimizer (ai_planner, auto-unlocks for live "
            "bot execution at 11/11 colonies). Legacy 'ga_nn' profiles normalize to 'priority' on load."
        ),
        legacy_aliases=(("ga_nn", "priority"),),
    ),
    SettingSpec(
        key="ai_adaptive_execution",
        title="Adaptive AI-Planner Execution",
        group="doctrine",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · Boolean toggle",
        summary="Enable Plan v2 adaptive smelting, remote lab starts, and drift re-tuning.",
        mechanics_help=(
            "Enables Plan v2 adaptive execution: per-colony Blast furnace (b2) 2:1 smelting control, "
            "immediate remote Research lab starts across colonies, in-flight ship hull ownership "
            "accounting, plan-sized transport fleet scaling up to 25% of hourly Metal and Kryptonite "
            "income, and drift-triggered background path re-tuning. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="ai_resource_spare_pct",
        title="AI-Planner Spare Resource Budget (%)",
        group="doctrine",
        kind="float",
        default=10.0,
        min_value=0.0,
        max_value=100.0,
        step=1.0,
        unit="%",
        control="number",
        show_in_config_page=False,
        bounds_label="default: 10.0% · 0.0–100.0%",
        summary="Soft spare resource share allocated to Fleet Planner hulls and tech unlocks.",
        mechanics_help=(
            "Percentage of surplus planetary resources (after reserving the next waiting P1 "
            "AI-Planner build or research step) that Fleet Planner may spend on shipyard hulls "
            "and fleet unlock research. Accepts floats from 0.0 to 100.0."
        ),
    ),
    SettingSpec(
        key="playstyle",
        title="Playstyle Doctrine",
        group="doctrine",
        kind="enum",
        default="fleeter",
        enum_values=VALID_PLAYSTYLES,
        enum_options=(
            SettingOption("fleeter", "fleeter — Combat & Techs"),
            SettingOption("hybrid", "hybrid — Balanced"),
            SettingOption("miner", "miner — Economy ROI"),
        ),
        control="select",
        bounds_label="default: fleeter · fleeter | hybrid | miner",
        summary="Doctrine weighting for research ordering and shipyard hull quotas.",
        mechanics_help=(
            "Weights P2 research ordering and shipyard hull quotas toward offensive warships and "
            "combat/drive technologies (fleeter), compound mine ROI payback (miner), or a balanced "
            "empire progression (hybrid). Applies whenever research or shipyard automation is enabled."
        ),
    ),
    SettingSpec(
        key="allow_multi_planet",
        title="Multi-Planet Empire Planning",
        group="doctrine",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Schedule buildings, power, warehouses, and fleets across all owned colonies.",
        mechanics_help=(
            "Evaluates construction queues, energy balance, warehouse caps, and fleet dispatch "
            "across every owned colony and Asteroid instead of restricting planning to the currently "
            "active planet. Respects SpaceInvasion Classic slot rules for normal planets, solar-only "
            "Asteroids (1 build slot), and isolated [RK] raid colonies."
        ),
    ),
    SettingSpec(
        key="max_planets",
        title="Max Empire Planets Cap",
        group="doctrine",
        kind="int",
        default=11,
        min_value=1,
        max_value=50,
        step=1,
        unit="planets",
        control="number",
        bounds_label="default: 11 · 1–50 planets",
        summary="Upper cap on normal colonies before halting autonomous colonization.",
        mechanics_help=(
            "Caps total normal planets (owned colonies plus outbound COLONIZE flights) before halting "
            "autonomous Colony ship (s8) dispatches; SpaceInvasion Classic permits 1 homeworld plus "
            "up to 10 normal colonies (11 total, excluding Asteroids and [RK] raid colonies). "
            "Accepts integers from 1 to 50."
        ),
    ),
    SettingSpec(
        key="planet_limit_from_universe",
        title="Read Planet Limit from Universe Page",
        group="doctrine",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Read max normal planets daily from internalUniverse; fallback to max_planets, capped on refusals.",
        mechanics_help=(
            "Reads the universe base planet limit once per Europe/Berlin day from internalUniverse "
            "and falls back to max_planets when unknown, capped for 7 days after two consecutive "
            "refused colonization arrivals. Disable to use max_planets directly."
        ),
    ),
    SettingSpec(
        key="min_colony_fields",
        title="Minimum Colony Fields Target",
        group="doctrine",
        kind="int",
        default=300,
        min_value=50,
        max_value=600,
        step=10,
        unit="fields",
        control="number",
        bounds_label="default: 300 · 50–600 fields",
        summary="Minimum buildable field count required by the colony grader and COLONIZE selector.",
        mechanics_help=(
            "Minimum buildable planet size required by the colony grader and P2 COLONIZE selector, "
            "favoring Prime Mid-Orbit positions 7–12 capable of rolling 300+ fields so late-game "
            "mines and Fusion plants never stall on slot exhaustion. Accepts integers from 50 to 600 fields."
        ),
    ),
    SettingSpec(
        key="min_free_fields_warning",
        title="Low Free Fields Advisory Threshold",
        group="doctrine",
        kind="int",
        default=20,
        min_value=1,
        max_value=1000,
        step=1,
        unit="fields",
        control="number",
        bounds_label="default: 20 · 1–1000 fields",
        summary="Free-field buffer below which a non-executable colony space advisory fires.",
        mechanics_help=(
            "Raises a P3 non-executable colony space advisory (executable_now=False) and steers power "
            "upgrades toward compact Fusion plant levels once remaining buildable slots "
            "(fields_max - fields_used) drop at or below this buffer. Accepts integers from 1 to 1000 fields."
        ),
    ),
    SettingSpec(
        key="opening_table_enabled",
        title="Opening Table Priority Schedule",
        group="doctrine",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · replay-calibrated",
        summary="Promote replay-calibrated opening_table.json milestones to P1 before planet-limit handoff.",
        mechanics_help=(
            "Steers pre-planet-limit heuristic priority decisions (tutorial and early expansion) toward "
            "the offline search milestone sequence in backend/planner/opening/opening_table.json, "
            "falling back cleanly when prerequisites, offers, or energy reserves prevent starting. "
            "Stops once normal planets reach the effective planet cap or AI-Planner latches."
        ),
    ),
)

__all__ = ["DOCTRINE_SPECS", "ECONOMY_SPECS"]
