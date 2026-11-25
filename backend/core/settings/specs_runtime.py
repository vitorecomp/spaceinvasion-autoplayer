"""Canonical setting specs for the `runtime` group (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import VALID_PLANNER_VALUATIONS, SettingOption, SettingSpec
from backend.core.settings.specs_ai_policy import ACCOUNT_END_SPECS, AI_POLICY_SPECS
from backend.core.settings.specs_runtime_flow import COMMANDER_FLOW_SPECS

RUNTIME_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="action_batch_interval_seconds",
        title="Minimum Batch & Snapshot Refresh Interval (s)",
        group="runtime",
        kind="int",
        default=120,
        min_value=5,
        max_value=86400,
        step=5,
        unit="s",
        control="number",
        bounds_label="default: 120 · 5–86400 s",
        summary="Minimum pause in seconds between autonomous Commander tick batches.",
        mechanics_help=(
            "Minimum pause in seconds between autonomous Commander execution batches and full Chrome "
            "DOM snapshot refreshes when no active building or fleet timer completes sooner, pacing "
            "navigation under SpaceInvasion page-view limits. Accepts integers from 5 to 86400 seconds."
        ),
    ),
    SettingSpec(
        key="max_actions_per_hour",
        title="Max Live Actions per Rolling Hour",
        group="runtime",
        kind="int",
        default=60,
        min_value=1,
        max_value=100_000,
        step=1,
        unit="ops/hr",
        control="number",
        bounds_label="default: 60 · 1–100000 ops/hr",
        summary="Rolling 60-minute cap on live browser mutations executed by GameApiBridge.",
        mechanics_help=(
            "Rolling 60-minute action cap limiting total live browser mutations (BUILD, RESEARCH, "
            "BUILD_SHIP, THROTTLE_BUILDING, and fleet dispatches) executed by GameApiBridge to "
            "prevent runaway click loops. Accepts integers from 1 to 100000 actions/hour."
        ),
    ),
    SettingSpec(
        key="tick_build_streak_max",
        title="Max Consecutive Builds Before Other Actions",
        group="runtime",
        kind="int",
        default=2,
        min_value=0,
        max_value=10,
        step=1,
        unit="builds",
        control="number",
        bounds_label="default: 2 · 0–10 builds (0 = off)",
        summary="Consecutive parallel builds per tick before prioritizing the best ready non-build action.",
        mechanics_help=(
            "Caps consecutive PARALLEL_BUILD_KINDS picks (BUILD, DEMOLISH_BUILDING) inside one Commander "
            "general tick batch when a ready non-build action (Merchant trade, transport, espionage, "
            "raid, recycle, or research) is waiting, preventing fast mine upgrades from starving fleet "
            "and trade actions. P0 actions keep precedence and are not counted. Set to 0 to disable "
            "rotation. Accepts integers from 0 to 10."
        ),
    ),
    SettingSpec(
        key="page_view_limit_per_minute",
        title="Max Page Views per Rolling Minute",
        group="runtime",
        kind="int",
        default=60,
        min_value=6,
        max_value=600,
        step=2,
        unit="views/min",
        control="number",
        bounds_label="default: 60 · 6–600 views/min",
        summary="Rolling 60-second local browser page-view budget enforced by PageViewLimiter.",
        mechanics_help=(
            "Rolling 60-second local browser page-view budget enforced by PageViewLimiter across "
            "Commander ticks and interactive commands (reserving up to 6 slots for interactive bursts "
            "and scaling inter-page pacing delay proportionally). BitMeUp's game server enforces its "
            "own server-side throttle around 30–35 views/min with a 45s cooldown if exceeded. "
            "Accepts integers from 6 to 600 views/minute."
        ),
    ),
    SettingSpec(
        key="operator_alert_repeat_minutes",
        title="Operator Alert Gate Reminder Interval (min)",
        group="runtime",
        kind="int",
        default=30,
        min_value=0,
        max_value=720,
        step=5,
        unit="min",
        control="number",
        bounds_label="default: 30 · 0–720 min (0 = off)",
        summary="Minutes between reminder webhooks while an anti-bot, login, or mismatch gate persists (0 disables reminders).",
        mechanics_help=(
            "Interval in minutes between repeat operator webhook notifications while an active "
            "anti-bot, login, or database universe-mismatch pause remains unresolved (when "
            "SPACEINVASION_ALERT_WEBHOOK_URL is set). Set to 0 to disable gate reminders. Accepts "
            "integers from 0 to 720 minutes."
        ),
    ),
    SettingSpec(
        key="operator_alert_idle_minutes",
        title="Operator Alert Idle Watchdog (min)",
        group="runtime",
        kind="int",
        default=60,
        min_value=0,
        max_value=1440,
        step=5,
        unit="min",
        control="number",
        bounds_label="default: 60 · 0–1440 min (0 = off)",
        summary="Minutes with no executed action and no active gate before sending one idle webhook alert (0 disables).",
        mechanics_help=(
            "Sends a single operator webhook alert if no live game action has executed and no gate "
            "has occurred for this many minutes while automation is not paused by the operator, plus "
            "a follow-up recovery alert when an action executes again. Set to 0 to disable. Accepts "
            "integers from 0 to 1440 minutes."
        ),
    ),
    *COMMANDER_FLOW_SPECS,
    SettingSpec(
        key="space_pass_status_enabled",
        title="Daily Space Pass Status Check",
        group="runtime",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Read internalSpacePass once per Europe/Berlin day (never more than once per 6h) for status and ready-reward alerts.",
        mechanics_help=(
            "Visits internalSpacePass read-only at normal priority once per Europe/Berlin calendar day "
            "(and never more than once every 6 hours) under page purpose 'space_pass' to track weekly "
            "Space Pass task progress and notify when a free reward is ready to claim. Never clicks "
            "any booster, VIP, or reward control automatically. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="space_pass_auto_claim",
        title="Auto-Claim Free Space Pass Rewards",
        group="runtime",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: On",
        summary="Automatically claim completed Space Pass tasks that have exactly one free, non-forbidden control.",
        mechanics_help=(
            "When enabled, emits a P2 SPACE_PASS_CLAIM action whenever a Space Pass task has "
            "done >= goal and exactly one free, non-forbidden control (at most one attempt per "
            "task per Europe/Berlin day), then refreshes the Navi menu frame once so newly "
            "unlocked entries such as the Merchant appear immediately. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="merchant_auto",
        title="Auto Merchant Trades",
        group="runtime",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: Off",
        summary="Enable autonomous Merchant Assistant trades when active and fee-free.",
        mechanics_help=(
            "When enabled and the Merchant Assistant is active in the navigation menu without fee "
            "or urplasma markers, emits P1 unblock trades and P2 bulk Pig iron splits into Metal "
            "and Kryptonite. Disabled by default so operators opt in explicitly. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="merchant_pig_floor",
        title="Merchant Pig Iron Reserve Floor",
        group="runtime",
        kind="int",
        default=500_000,
        min_value=0,
        max_value=1_000_000_000_000,
        step=100_000,
        unit="Pig iron",
        control="number",
        bounds_label="default: 500,000 · 0–1,000,000,000,000 Pig iron",
        summary="Minimum Pig iron kept per planet above P0/P1 needs during bulk Merchant trades.",
        mechanics_help=(
            "Minimum Pig iron stock reserved on each planet above its P0/P1 plan needs before bulk "
            "Merchant conversions to Metal and Kryptonite are scheduled. Accepts integers from 0 "
            "to 1,000,000,000,000."
        ),
    ),
    SettingSpec(
        key="merchant_min_trade",
        title="Merchant Minimum Bulk Trade",
        group="runtime",
        kind="int",
        default=3_000_000,
        min_value=1,
        max_value=1_000_000_000_000,
        step=100_000,
        unit="Pig iron",
        control="number",
        bounds_label="default: 3,000,000 · 1–1,000,000,000,000 Pig iron",
        summary="Minimum spare Pig iron (or Spice-value equivalent) before emitting a bulk/recipe Merchant trade.",
        mechanics_help=(
            "Minimum spare Pig iron above P0/P1 needs and the Pig iron floor (or equivalent Spice "
            "value on hub/shipyard recipe-balance trades, 500,000 Spice at default rates) required "
            "before emitting a bulk or recipe-balance Merchant conversion. Drops to 100,000 Pig-iron "
            "equivalent during the final-sweep window before expiry. Accepts integers from 1 to "
            "1,000,000,000,000."
        ),
    ),
    SettingSpec(
        key="merchant_recipe_balance",
        title="Merchant Starbase Recipe Balance",
        group="runtime",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: On",
        summary="Balance hub and qualified starbase shipyards toward the starbase recipe and unblock from any spare resource.",
        mechanics_help=(
            "When enabled alongside merchant_auto, balances the hub and any planet with a qualified "
            "starbase shipyard (b9 >= starbase_min_weapons_factory_level) toward the Imperial "
            "starbase recipe from any surplus resource above P0/P1 needs and floors whenever payable "
            "starbases rise by at least 1, and generalizes P1 unblock trades to use the largest spare "
            "resource when the step's builder, lab, or shipyard is free within 10 minutes. Turn Off "
            "to restore legacy Pig-iron-only Merchant behaviour. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="merchant_spice_reserve",
        title="Merchant Spice Reserve",
        group="runtime",
        kind="int",
        default=2_000_000,
        min_value=0,
        max_value=1_000_000_000_000,
        step=100_000,
        unit="Spice",
        control="number",
        bounds_label="default: 2,000,000 · 0–1,000,000,000,000 Spice",
        summary="Minimum Spice reserved for fuel and research at the hub and qualified starbase shipyards.",
        mechanics_help=(
            "Minimum Spice kept above P0/P1 plan needs on the hub and qualified starbase shipyards "
            "during starbase recipe-balance trades, and at the hub during multi-resource P1 unblock "
            "trades. Accepts integers from 0 to 1,000,000,000,000."
        ),
    ),
    SettingSpec(
        key="merchant_pig_keep_hours",
        title="Merchant Pig Iron Lookahead Keep",
        group="runtime",
        kind="float",
        default=24.0,
        min_value=0.0,
        max_value=168.0,
        step=1.0,
        unit="h",
        control="number",
        bounds_label="default: 24 · 0–168 h",
        summary="Hours of upcoming planned Pig iron needs kept per colony (net of smelting) during bulk trades.",
        mechanics_help=(
            "Before selling colony Pig iron in bulk (including during the final sweep), keeps the "
            "Pig iron required by planned steps starting within this horizon beyond the planet's "
            "net-of-smelting Pig iron output over the same hours (AI plan per-planet steps, or the "
            "next two listed steps in heuristic mode). Set 0 to keep only the current P0/P1 step "
            "plus merchant_pig_floor. Accepts 0–168 hours."
        ),
    ),
    SettingSpec(
        key="ga_population_size",
        title="Evolutionary Population Size",
        group="runtime",
        kind="int",
        default=24,
        min_value=4,
        max_value=200,
        step=1,
        unit="genomes",
        control="number",
        bounds_label="default: 24 · 4–200 genomes",
        summary="Candidate chromosomes maintained per evolutionary search generation.",
        mechanics_help=(
            "Number of candidate chromosomes maintained per evolutionary generation in offline/batch "
            "planner search; larger populations explore broader mine, Fusion power, and tech orders "
            "at higher CPU cost. Accepts integers from 4 to 200."
        ),
    ),
    SettingSpec(
        key="ga_generations",
        title="Evolutionary Generations",
        group="runtime",
        kind="int",
        default=12,
        min_value=1,
        max_value=200,
        step=1,
        unit="cycles",
        control="number",
        bounds_label="default: 12 · 1–200 cycles",
        summary="Number of selection, crossover, and mutation cycles per evolutionary search pass.",
        mechanics_help=(
            "Number of tournament-selection, crossover, and mutation cycles executed per evolutionary "
            "search pass to converge on lower-wait, higher-throughput build plans. Accepts integers "
            "from 1 to 200."
        ),
    ),
    SettingSpec(
        key="ga_mutation_rate",
        title="Evolutionary Genome Mutation Rate",
        group="runtime",
        kind="float",
        default=0.25,
        min_value=0.0,
        max_value=1.0,
        step=0.05,
        control="number",
        bounds_label="default: 0.25 · 0.00–1.00",
        summary="Per-gene mutation probability during evolutionary offspring reproduction.",
        mechanics_help=(
            "Per-gene mutation probability applied during evolutionary offspring reproduction to "
            "diversify build-order search and escape local optima such as warehouse or power "
            "bottlenecks. Accepts floats from 0.00 to 1.00."
        ),
    ),
    SettingSpec(
        key="planner_valuation",
        title="AI-Planner Resource Valuation",
        group="runtime",
        kind="enum",
        default="starbase",
        enum_values=VALID_PLANNER_VALUATIONS,
        enum_options=(
            SettingOption(value="starbase", label="Starbase scarcity (default)"),
            SettingOption(value="merchant", label="Merchant ratios"),
        ),
        control="select",
        bounds_label="default: starbase · starbase / merchant",
        summary="How the AI-Planner prices resources when ranking builds and payback.",
        mechanics_help=(
            "Controls how the AI-Planner values resources. 'starbase' prices Metal, Kryptonite, and Spice "
            "against the 3M / 2M / 500k Imperial Starbase bottleneck (with Pig iron headroom) and blends 50% "
            "with the previous run; 'merchant' keeps static Merchant trade ratios (6:4:3:1)."
        ),
    ),
    SettingSpec(
        key="payback_window_days",
        title="AI-Planner Economy Payback Window (days)",
        group="runtime",
        kind="float",
        default=14.0,
        min_value=0.0,
        max_value=365.0,
        step=0.5,
        unit="d",
        control="number",
        bounds_label="default: 14.0 · 0–365 d (0 = off)",
        summary="Maximum allowed payback from order time for AI-Planner economy upgrades (0 disables).",
        mechanics_help=(
            "Rejects mines, Blast furnaces, power plants, solar cells, warehouses, and Mining/Energy research "
            "whose payback (step duration + cost / marginal hourly value) exceeds this window in days. "
            "Set to 0 to disable the payback cutoff."
        ),
    ),
    *ACCOUNT_END_SPECS,
    SettingSpec(
        key="ai_use_measured_travel_law",
        title="AI-Planner Measured Travel Law",
        group="runtime",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · Boolean toggle",
        summary="Use the measured flight-time law (1000 * F / sqrt(speed)) in AI-Planner transport rollouts.",
        mechanics_help=(
            "When enabled (default), AI-Planner inter-planet transport rollouts and demand estimates use the "
            "measured SpaceInvasion flight-time law (1000 * F / sqrt(speed)) with drive technologies rebuilt "
            "when Rocket/Diffusion engine finishes. Turn off to restore the legacy linear formula "
            "(10 + 4765 * dist / speed)."
        ),
    ),
    *AI_POLICY_SPECS,
)

__all__ = ["RUNTIME_SPECS"]
