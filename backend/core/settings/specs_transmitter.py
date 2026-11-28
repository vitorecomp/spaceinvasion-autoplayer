"""Canonical Interdimensional Transmitter setting specs for the `economy` group (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import SettingSpec

TRANSMITTER_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="transmitter_hold_deadline_utc",
        title="Transmitter Gift Spin Hold Deadline (UTC)",
        group="economy",
        kind="str",
        default="2026-12-06T22:59Z",
        control="text",
        bounds_label="default: 2026-12-06T22:59Z · ISO UTC",
        summary="UTC deadline before which held gift Transmitter spins flush (<24h) if no matching multiplier occurred.",
        mechanics_help=(
            "ISO-8601 UTC timestamp (or empty to disable deadline flush) marking gift/event Transmitter expiry. "
            "On non-multiplier days (or below the 14-day best multiplier), only charges above the gift reserve "
            "are spun; while today's last reward matches the 14-day best multiplier (>=2x) or within 24 hours "
            "before this deadline (or an earlier page expiry), held gift spins release up to 40/day at <=15/hour."
        ),
    ),
)
