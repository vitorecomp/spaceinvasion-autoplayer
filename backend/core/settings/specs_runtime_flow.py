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
        key="full_boost_enabled",
        title="Full Boost Mode (Operator Online at Screen)",
        group="runtime",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: off · on | off",
        summary=(
            "Remove anti-bot click pacing, post-gate/post-boot probation holds, post-resume slow ramp, "
            "quiet-hours click throttling, and sweep/action caps while you are at the screen ready to solve CAPTCHAs."
        ),
        mechanics_help=(
            "Signals that the operator is online at the screen and ready to solve any CAPTCHA manually. "
            "When enabled, lifts page-view rate caps (min 600/min, zero pacing delay), clears cautious startup and "
            "post-resume slow ramp, bypasses post-gate and post-boot probation holds, lifts quiet-hours click throttling, "
            "and raises sweep and Commander per-tick/hourly action caps. CAPTCHA/login/2FA auto-pause, HTTP 429 "
            "cooldowns, P0 hostile defense, standing starbase saves, bash 3/24h limits, allow_galaxy_scan, and "
            "zero-Urplasma rules remain strictly enforced."
        ),
    ),
    SettingSpec(
        key="full_events_mode",
        title="Full Events Mode (Complete Fleet Priority to Events)",
        group="runtime",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: off · on | off",
        summary=(
            "Give complete fleet slot and dispatch priority to all fleet-dependent events: weekly rotation "
            "(Treasure Hunt, Recycle Day / Rubblefields, Spacia Attacks, Alien waves) and active special/seasonal "
            "events (such as Christmas gifts/flights)."
        ),
        mechanics_help=(
            "Dedicates fleet slots, docked hulls, spy queues, galaxy sweep priority, and Commander dispatch order "
            "to all fleet-dependent events — weekly rotation events (Treasure Chests / Treasure Hunt, Recycle Day / "
            "Rubblefields past the 100-clear goal, Spacia raids and re-spies, Alien attacks and probes) as well as "
            "active special/seasonal events (such as Christmas Event rubble/Spacia/gift flights). Non-event fleet "
            "missions wait whenever event fleets need slots. P0 hostile escapes, standing starbase saves, P1 colony "
            "escape reserve stationing, Bash 3+extra/24h limits, safe combat (>=1.4x), no-Recycler attacks, "
            "shot-down/lost-battle raid blocks, CAPTCHA auto-pause, and zero-Urplasma rules remain strictly enforced."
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
