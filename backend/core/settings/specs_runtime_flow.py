"""Commander-flow runtime setting specifications (quiet hours and optional galaxy hit budget)."""

from __future__ import annotations

from backend.core.settings.schema import SettingSpec

COMMANDER_FLOW_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="operator_quiet_hours_utc",
        title="Operator Quiet Hours (UTC)",
        group="runtime",
        kind="str",
        default="",
        control="text",
        bounds_label="default: off · HH:MM-HH:MM UTC",
        summary="Optional UTC window ('HH:MM-HH:MM') where filler wake slows to 300s and auto galaxy sweeps wait.",
        mechanics_help=(
            "Optional UTC quiet window in 'HH:MM-HH:MM' format (e.g. '01:00-07:00' or '23:00-06:00'; "
            "empty disables). Inside quiet hours, automatic galaxy sweeps wait, Commander filler "
            "wakes slow to 300s, and optional galaxy hits (recycle preflights) pause once "
            "galaxy_views_since_gate reaches quiet_hours_galaxy_hit_budget; raids and builders stay active."
        ),
    ),
    SettingSpec(
        key="quiet_hours_galaxy_hit_budget",
        title="Quiet-Hours Optional Galaxy Hit Guard (Hits Since Gate)",
        group="runtime",
        kind="int",
        default=300,
        min_value=0,
        max_value=2000,
        step=25,
        unit="hits",
        control="number",
        bounds_label="default: 300 · 0–2000 hits",
        summary="Inside operator_quiet_hours_utc, block optional galaxy hits (sweeps, recycle preflights) once galaxy hits since last gate reach this cap.",
        mechanics_help=(
            "Protects overnight runtime against triggering an unattended ~500-hit anti-bot check. "
            "Inside operator_quiet_hours_utc, once galaxy_views_since_gate reaches this threshold, "
            "optional galaxy hits (automatic sweep blocks and recycle live galaxy preflights) are "
            "deferred until quiet hours end or a check clears. Raid (ATTACK) preflights are always "
            "allowed. Accepts integers from 0 to 2000 hits."
        ),
    ),
)

__all__ = ["COMMANDER_FLOW_SPECS"]
