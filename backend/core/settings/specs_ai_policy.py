"""Canonical setting specs for AI-Planner Pig valuation & dispatch lead policy (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import SettingSpec

AI_POLICY_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="ai_pig_build_value_enabled",
        title="AI-Planner Pig Iron Building Valuation",
        group="runtime",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · Boolean toggle",
        summary="Value Pig iron from blocked building-hour demand alongside Blast furnace smelting headroom.",
        mechanics_help=(
            "When enabled (default), Starbase resource pricing assigns Pig iron marginal value w_0 from the "
            "builder-hours it unblocks across colonies, driving Pig iron mine (b1) payback, adaptive Blast "
            "furnace throttling when 2*w_0 >= w_1 (unless combat.hub_lender.horizon_reserve needs Metal), "
            "and Merchant Pig iron holds. Turn off to restore headroom-only Pig pricing (w_0 = 0 at full b2 load)."
        ),
    ),
    SettingSpec(
        key="starbase_value_enabled",
        title="Starbase Bottleneck Resource Valuation",
        group="runtime",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · Boolean toggle",
        summary="Value Metal, Kryptonite, Spice, and Pig iron by marginal Starbase output for furnaces and hub convoys.",
        mechanics_help=(
            "When enabled (default) and the Imperial starbase program is unlocked, derives Metal-normalized "
            "marginal Starbase weights (w_metal = 1.0, w_pig = 0.5 * smeltable_share) from hub stock, expected "
            "inflow, furnace saturation, and unmet colony P0/P1 needs. Keeps Blast furnaces running whenever "
            "marginal Pig is saturated and a colony covers its own next P0/P1 step Just-In-Time, packs hub "
            "convoys in descending weight order (M -> K -> S when Metal binds), and skips shipping Spice while "
            "hub Spice storage is >= 95% full. Turn off to restore neutral 1:1:1:1 valuation and legacy rules."
        ),
    ),
    SettingSpec(
        key="ai_slot_saturation_enabled",
        title="AI-Planner Fleet Slot Saturation Gate",
        group="runtime",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · Boolean toggle",
        summary="Only credit marginal raid/recycle yield for Fleet base (b10) upgrades on high-value saturated colonies.",
        mechanics_help=(
            "When enabled (default), base attack income stays fixed at realized loot rather than scaling linearly "
            "with sum(1 + b10). Colonies only earn measured marginal recycle/low-tier slot yield (+1 slot capped) "
            "when 24–48h high-value + P0/P1 concurrency reached their slot cap; Fleet base upgrades above P0/P1 or "
            "colony-opening needs are payback-gated in AI-Planner, live fill, Priority unlock rules, and Config "
            "Optimizer targets. Turn off to restore proportional per-slot attack income."
        ),
    ),
    SettingSpec(
        key="ai_accelerator_payback_enabled",
        title="AI-Planner Accelerator (b17/b7) Payback Gate",
        group="runtime",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · Boolean toggle",
        summary=(
            "Value Microsystem accelerator (b17) and Development center (b7) by measured shipyard binding and "
            "queue/funding-paced builder speed instead of unmeasured heuristics."
        ),
        mechanics_help=(
            "When enabled (default) in Starbase payback mode, Microsystem accelerator (b17) and Development center "
            "(b7) upgrades are admitted only when measured value within the payback window meets cost: (a) shipyard "
            "throughput gain only where the 72h order ledger + queue binds and demand exceeds planned capacity (b17), "
            "plus (b) causal builder-hours saved times accelerated hourly output across viable steps under queue and "
            "per-planet funding pacing. Also expands eligible b17=0..1 colonies toward L2 while each level passes, "
            "while keeping Starbase capacity and Teleporter pair (b17=2) prerequisites exempt. Turn off to restore "
            "legacy speed_weight prioritization."
        ),
    ),
    SettingSpec(
        key="transport_dispatch_delay_minutes",
        title="AI-Planner Transport Dispatch Delay (min)",
        group="runtime",
        kind="float",
        default=30.0,
        min_value=0.0,
        max_value=1440.0,
        step=5.0,
        unit="min",
        control="number",
        bounds_label="default: 30 · 0–1440 min",
        summary="Dispatch lead time added to measured one-way inter-planet transport flights in AI-Planner rollouts.",
        mechanics_help=(
            "Minutes of pre-dispatch queue/slot lead time added on top of coordinate travel time when "
            "scheduling inter-planet resource transfers in AI-Planner and live early pre-ships. With measured "
            "cross-system flight times accurate within ~5%, 30 minutes covers commander tick cadence, scan pauses, "
            "and normal slot contention without triggering transfers too early. Set to 120 to restore legacy lead."
        ),
    ),
)

ACCOUNT_END_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="account_end_utc",
        title="Account End Date (UTC)",
        group="runtime",
        kind="str",
        default="",
        control="text",
        bounds_label="default: off · ISO UTC (YYYY-MM-DD or YYYY-MM-DDTHH:MMZ)",
        summary="Optional universe/account end timestamp in UTC capping horizon, payback, and late builds.",
        mechanics_help=(
            "Optional ISO-8601 UTC date or timestamp (for example 2026-12-01 or 2026-12-01T00:00Z; empty disables). "
            "Caps the AI-Planner horizon and clock-shrinking payback cutoff at remaining time, ensures shipyard orders "
            "finish before the end date, pauses static shipyard quotas except payback-validated cargo and event recyclers, "
            "and leaves Teleporter experiments (b18 pair and r14) exempt."
        ),
    ),
)

__all__ = ["ACCOUNT_END_SPECS", "AI_POLICY_SPECS"]
