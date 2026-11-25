"""Canonical setting specs for hub surplus convoys (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import SettingSpec

CONVOY_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="hub_convoy_enabled",
        title="Hub Surplus Convoy",
        group="combat",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Send P2 TRANSPORT convoys of excess colony Metal/Kryptonite/Spice to the hub planet.",
        mechanics_help=(
            "Active once the starbase program unlocks. For each non-hub normal colony holding Metal, "
            "Kryptonite, and Spice above its P0/P1 plan reserve plus hub_convoy_spice_floor, dispatches "
            "one P2 TRANSPORT carrying what fits when that surplus reaches hub_convoy_min_load, preferring "
            "Transmitters, Large transports, Small transports, and Recyclers only when no other hull is docked. "
            "Pig iron is never shipped. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="hub_convoy_spice_floor",
        title="Hub Convoy Spice Floor",
        group="combat",
        kind="int",
        default=100_000,
        min_value=0,
        max_value=1_000_000_000_000,
        step=10_000,
        unit="Spice",
        control="number",
        bounds_label="default: 100000 · >= 0 Spice",
        summary="Minimum Spice retained for fleet fuel on a colony before computing hub convoy surplus.",
        mechanics_help=(
            "Extra Spice reserve kept on each non-hub colony on top of its P0/P1 action reserve so "
            "stationed fleets retain fuel after a hub convoy departs. Accepts integers >= 0."
        ),
    ),
    SettingSpec(
        key="hub_convoy_min_load",
        title="Hub Convoy Minimum Surplus",
        group="combat",
        kind="int",
        default=400_000,
        min_value=0,
        max_value=1_000_000_000_000,
        step=50_000,
        unit="res",
        control="number",
        bounds_label="default: 400000 · >= 0 res",
        summary="Minimum Metal + Kryptonite + Spice colony surplus required to plan a hub convoy.",
        mechanics_help=(
            "Threshold on spare colony Metal + Kryptonite + Spice above its P0/P1 build reserve and Spice "
            "floor before a P2 hub convoy TRANSPORT is scheduled. Accepts integers >= 0."
        ),
    ),
    SettingSpec(
        key="hub_lender_enabled",
        title="Hub Resource Lender",
        group="combat",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Lend hub surplus above the starbase queue horizon to waiting colony builds.",
        mechanics_help=(
            "Once the hub Weapons factory reaches starbase_min_weapons_factory_level, reserves one full "
            "starbase_queue_horizon_hours of ship production plus P0/P1 hub needs and lends excess Pig iron, "
            "Metal, Kryptonite, and Spice as P1 TRANSPORT flights to colonies whose builder is idle (or free "
            "within 10 minutes), prioritizing Starbase capacity steps then payback ascending when round-trip "
            "time is shorter than the wait removed. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="hub_lender_convoy_cooldown_seconds",
        title="Hub Lender Convoy Cooldown",
        group="combat",
        kind="int",
        default=3600,
        min_value=0,
        max_value=86_400,
        step=300,
        unit="s",
        control="number",
        bounds_label="default: 3600 · 0..86400 s",
        summary="Seconds after a hub loan lands during which the destination colony pauses hub convoys.",
        mechanics_help=(
            "Prevents P2 hub convoys from hauling lent resources back to the hub while a colony has an "
            "inbound hub loan, a P1 hub loan planned this tick, or received a hub loan within this many "
            "seconds. Set to 0 to disable the post-landing cooldown while keeping in-flight protection."
        ),
    ),
    SettingSpec(
        key="teleporter_pair_auto",
        title="Auto Teleporter Pair (L1)",
        group="economy",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Build one level-1 Teleporter (b18) pair on hub + first eligible colony once Teleportation >= 6.",
        mechanics_help=(
            "When enabled, once Teleportation (r14) >= 6 and at least two normal planets have Microsystem "
            "accelerator (b17) >= 2 and a free building field, builds Teleporter (b18) level 1 at P2 on the "
            "hub and on the first such colony from local stock above P0/P1 needs (no payback cutoff). Never "
            "builds more than this one pair or upgrades above level 1."
        ),
    ),
)

__all__ = ["CONVOY_SPECS"]
