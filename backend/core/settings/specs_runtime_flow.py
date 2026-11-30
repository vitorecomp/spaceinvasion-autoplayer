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
    SettingSpec(
        key="gate_probation_minutes",
        title="Post-Gate Probation Window (Minutes After Clear)",
        group="runtime",
        kind="int",
        default=45,
        min_value=0,
        max_value=240,
        step=5,
        unit="min",
        control="number",
        bounds_label="default: 45 · 0–240 min (0 = off)",
        summary="Minutes after clearing a gate during which optional sweeps, spying, attacks, harvests, transports, loans, convoys, throttles, and message hygiene wait (0 = off).",
        mechanics_help=(
            "After gate_cleared, keep automation in quiet probation for this many minutes so P0 escapes and recalls, "
            "standing starbase saves, due research starts, and already-payable builds still run as usual while "
            "optional loops (galaxy sweeps, spying, raids, debris harvests, routine transports, loans, convoys, "
            "furnace throttles, and message hygiene) wait and filler wake uses the quiet-hours interval (300s). "
            "An open hostile attack alert overrides probation for that planet. Accepts integers 0 to 240 (0 disables)."
        ),
    ),
    SettingSpec(
        key="fleet_direct_planet_open",
        title="Open Fleet Page Directly on Origin Planet",
        group="runtime",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: On",
        summary="When off-fleet, open internalFleet&newPlanet=<id> once instead of opening internalFleet and clicking the header switcher.",
        mechanics_help=(
            "When enabled (default), off-fleet fleet missions open indexInternal.es?action=internalFleet&newPlanet=<id> "
            "directly in a single page load when a valid sid token is available, cutting duplicate internalFleet loads "
            "in half. Set to false to revert to menu navigation plus header planet switching. Boolean toggle."
        ),
    ),
)

__all__ = ["COMMANDER_FLOW_SPECS"]
