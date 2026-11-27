"""Canonical setting specs for standing Imperial starbase SAVE flights (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import SettingSpec

STANDING_SAVE_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="starbase_standing_save_enabled",
        title="Standing Imperial Starbase SAVE Flights",
        group="combat",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Keep docked Imperial starbases (s16) in continuous invisible SAVE flights using a normal fleet slot.",
        mechanics_help=(
            "Whenever Imperial starbases (s16) are docked on any planet and no emergency SAVE is being prepared "
            "there, emits a P1 ESCAPE_FLIGHT carrying only the docked s16 hulls (no other ships). From the hub "
            "the holds carry the surplus above a working reserve (starbase forecast x flight time x 1.25, plus "
            "planned hub builds and research inside the flight, plus a 500,000 Spice fuel buffer; Kryptonite, "
            "then Metal, then Spice; Pig iron never); elsewhere fuel only. Flies "
            "to the nearest other own planet at the visible speed step (100%..10%) whose round trip best "
            "matches starbase_save_round_trip_hours (or clears operator_quiet_hours_utc end). Uses a normal fleet "
            "slot so the reserved escape slot stays open for P0 emergency escape, and suppresses one-way colony-to-hub "
            "STATION gathers so colony-built starbases save in place. Active when the account owns >= 1 starbase. "
            "Boolean toggle."
        ),
    ),
    SettingSpec(
        key="starbase_save_round_trip_hours",
        title="Standing Starbase SAVE Target Round Trip (h)",
        group="combat",
        kind="float",
        default=8.0,
        min_value=1.0,
        max_value=48.0,
        step=0.5,
        unit="h",
        control="number",
        bounds_label="default: 8.0 · 1.0–48.0 h",
        summary="Target round-trip flight duration (hours) for standing s16 SAVE speed-step selection.",
        mechanics_help=(
            "Preferred round-trip duration in hours when selecting the visible speed step (100%..10%) for a "
            "standing starbase SAVE flight to the nearest own planet. During operator_quiet_hours_utc, the speed "
            "step is slowed enough to return after the quiet window ends (capped by the 10% step). Accepts 1.0 to 48.0."
        ),
    ),
    SettingSpec(
        key="starbase_save_min_docked",
        title="Standing Starbase SAVE Min Docked Batch",
        group="combat",
        kind="int",
        default=1,
        min_value=1,
        max_value=1000,
        step=1,
        unit="ships",
        control="number",
        bounds_label="default: 1 · 1–1000 ships",
        summary="Minimum docked Imperial starbases (s16) on a planet required to launch a standalone standing SAVE.",
        mechanics_help=(
            "Minimum number of docked Imperial starbases (s16) required on a planet to dispatch a standalone "
            "standing SAVE flight (default 1 launches newly delivered or returned starbases immediately; higher "
            "values hold newly delivered hulls until they meet the threshold or join the returning wave). "
            "Accepts integers 1 to 1000."
        ),
    ),
    SettingSpec(
        key="colony_escape_reserved_slots",
        title="Reserved Colony P0 Escape Fleet Slots",
        group="combat",
        kind="int",
        default=1,
        min_value=0,
        max_value=5,
        step=1,
        unit="slots",
        control="number",
        bounds_label="default: 1 · 0–5 slots",
        summary="Fleet slots kept free on every 2+-slot colony exclusively for P0 emergency escape.",
        mechanics_help=(
            "Number of concurrent fleet slots held back on every colony with at least 2 physical slots "
            "exclusively for P0 emergency escape flights (standing starbase saves and all other missions "
            "respect this reserve; only a P0 escape may take the reserved slot). Default 1 keeps 1 slot "
            "open everywhere; set 0 to let colonies without starbases use all physical slots while planets "
            "with docked starbases and the hub retain 1. Accepts integers 0 to 5."
        ),
    ),
)

__all__ = ["STANDING_SAVE_SPECS"]
