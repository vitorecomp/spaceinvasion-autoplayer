"""Canonical setting specs for fleet-slot yardstick & dynamic slot reserve (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import SettingSpec

SLOT_YARDSTICK_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="slot_yardstick_enabled",
        title="Fleet-Slot Yardstick & Reserve",
        group="combat",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Cap low-value slots per colony using 24h high-yield flight concurrency.",
        mechanics_help=(
            "Uses unified value per round-trip slot-hour (res/h) across ATTACK, RECYCLE, and TRANSPORT. "
            "Computes each colony's high-value concurrency L_hi = lambda_hi * H_hi and reserve peak_hi = "
            "ceil(L_hi + sigma * sqrt(L_hi)), capping RECYCLE and below-median P2 flights at low_cap = "
            "max(0, max_slots - reserved_spy_slots - peak_hi) unless their own res/h >= R_hi. Quiet colonies "
            "and colonies without >= 5 recent rows remain uncapped. Disable for exact legacy behavior."
        ),
    ),
    SettingSpec(
        key="slot_reserve_sigma",
        title="Fleet-Slot Reserve Sigma",
        group="combat",
        kind="float",
        default=2.0,
        min_value=0.0,
        max_value=5.0,
        step=0.25,
        unit="sigma",
        control="number",
        bounds_label="default: 2.0 · 0–5 sigma",
        summary="Poisson burst safety factor (sigma) for high-value fleet slot concurrency.",
        mechanics_help=(
            "Standard-deviation multiplier used in peak_hi = ceil(L_hi + slot_reserve_sigma * sqrt(L_hi)) "
            "to reserve burst headroom on active raid and transport colonies. Higher values keep more slots "
            "open for raids and convoys; 0 reserves only mean concurrency L_hi. Accepts 0 to 5."
        ),
    ),
    SettingSpec(
        key="harvest_floor_raid_share",
        title="Harvest Floor (Raid Yield Share)",
        group="combat",
        kind="float",
        default=0.0,
        min_value=0.0,
        max_value=5.0,
        step=0.05,
        unit="share",
        control="number",
        bounds_label="default: 0.0 (off) · >= 0 share",
        summary="Optional minimum RECYCLE res/h expressed as a fraction of recent raid yield (0 disables).",
        mechanics_help=(
            "When > 0, sets an effective harvest throughput floor of max(recycle_min_res_per_hour, "
            "harvest_floor_raid_share * raid_R_hi) from recent won/executed ATTACK value per slot-hour. "
            "Default 0.0 leaves uncontested harvest slots uncapped so free slots still collect rubble."
        ),
    ),
)

__all__ = ["SLOT_YARDSTICK_SPECS"]
