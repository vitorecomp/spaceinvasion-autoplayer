"""Canonical setting specs for staged inactive plundering rollouts (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import VALID_INACTIVE_RAID_STAGES, SettingOption, SettingSpec

INACTIVE_RAID_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="inactive_raid_stage",
        title="Inactive Plundering Rollout Stage",
        group="combat",
        kind="enum",
        default="off",
        enum_values=VALID_INACTIVE_RAID_STAGES,
        enum_options=(
            SettingOption(value="off", label="Off (Legacy Rule)"),
            SettingOption(value="stage0", label="Stage 0 (Home Gal Undefended Only)"),
        ),
        control="select",
        bounds_label="default: off · off | stage0",
        summary=(
            "Staged inactive-raid gate: 'stage0' enables home-galaxy undefended yellow raids with docked s3 on idle slots."
        ),
        mechanics_help=(
            "Staged rollout control for yellow inactive raids. 'off' keeps legacy raid scoring. "
            "'stage0' restricts yellow non-Spacia raids strictly to the home galaxy and strictly "
            "to clean reports with zero fleet and zero defence, dispatched only using docked "
            "Transmitters (s3) on remaining idle slots after harvests (RECYCLE) and Spacia raids "
            "above a net floor of page price + fuel."
        ),
    ),
)

__all__ = ["INACTIVE_RAID_SPECS"]
