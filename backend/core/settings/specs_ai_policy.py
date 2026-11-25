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

__all__ = ["AI_POLICY_SPECS"]
