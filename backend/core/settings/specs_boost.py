"""Canonical Boost-Day preparation setting specs for the `economy` group (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import SettingSpec

BOOST_PREP_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="boost_day_start_utc",
        title="Boost Day Start (UTC)",
        group="economy",
        kind="str",
        default="",
        control="text",
        bounds_label="default: empty (disabled) · ISO UTC",
        summary=(
            "Optional ISO-8601 UTC timestamp for a planned x5 24 h multi-production boost day "
            "(readiness forecast T-48h, 1.5x-ROI warehouses T-24h, furnace 100% lock T-30m..T+24h; never auto-activates)."
        ),
        mechanics_help=(
            "ISO-8601 UTC timestamp (empty disables scheduled prep) for a planned x5 24-hour multi-production "
            "activation. At T-48h..T-24h surfaces a read-only readiness forecast; at T-24h..T-4h queues dynamic "
            "1.5x one-day-ROI warehouses completing before T (Prep-A or Prep-B from stacking-check verdict; "
            "suppressed on Outcome 2); at T-30m..T+24h locks Blast furnaces at 100% (released early after T+1h "
            "if post-T+15m economy reads confirm no active timer) and posts one bell-only T-30m readiness notice. "
            "Auto-expires at T+24h and never activates any Bonus Inventory item."
        ),
    ),
)
