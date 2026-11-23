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
)

__all__ = ["CONVOY_SPECS"]
