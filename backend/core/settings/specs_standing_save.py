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
            "matches starbase_save_round_trip_hours (or clears operator_quiet_hours_utc end) while avoiding returning "
            "within +/-10 minutes of the next expected hostile alert wave (taking the step furthest away if none "
            "avoids it). Uses a normal fleet "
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
    SettingSpec(
        key="colony_escape_reserve_max_per_planet",
        title="Max Colony Escape Reserve Transmitters per Planet",
        group="combat",
        kind="int",
        default=25,
        min_value=0,
        max_value=500,
        step=1,
        unit="ships",
        control="number",
        bounds_label="default: 25 · 0–500 ships",
        summary=(
            "Maximum Transmitters (s3) reserved per non-hub colony for P0 hostile escape, sized from its "
            "24h peak Metal + Kryptonite + Spice stock (0 disables)."
        ),
        mechanics_help=(
            "Per non-hub normal planet, reserves N = min(cap, ceil(max(current_MKS, max_24h_MKS) / s3_cargo)) "
            "Transmitters (s3) that never fly on raids, transports, Hub convoys, lender loans, or non-reserve "
            "stationings and never count against raid_cargo_max_transmitters. Only P0 ESCAPE_FLIGHT launches all "
            "docked s3 and returns home. Paced on the Hub above starbase stock reserves (0 disables; hub uses "
            "starbases). Accepts 0 to 500."
        ),
    ),
)

ESCAPE_FUEL_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="escape_fuel_pad_floor_spice",
        title="Planetary Escape Pad Fuel Floor",
        group="combat",
        kind="int",
        default=500,
        min_value=0,
        max_value=1_000_000_000_000,
        step=500,
        unit="Spice",
        control="number",
        bounds_label="default: 500 · >= 0 Spice",
        summary="Hard minimum Spice left on every planet before any flight loads Spice cargo.",
        mechanics_help=(
            "Hard minimum Spice floor kept on the origin planet whenever any cargo-loading flight (P0 escape, "
            "standing starbase save, hub convoy, transport, or loan) packs Spice. Effective pad floor is "
            "`max(escape_fuel_pad_floor_spice, ceil(1.5 * escape_fuel))` across all docked ships and own "
            "fleets due to land within `escape_fuel_lookahead_minutes`. Accepts integers >= 0."
        ),
    ),
    SettingSpec(
        key="escape_fuel_lookahead_minutes",
        title="Escape Fuel Landing Lookahead (min)",
        group="combat",
        kind="int",
        default=60,
        min_value=0,
        max_value=720,
        step=5,
        unit="min",
        control="number",
        bounds_label="default: 60 · 0–720 min",
        summary="Minutes ahead that arriving own fleets are included in a planet's 1.5x escape fuel floor.",
        mechanics_help=(
            "Lookahead window (minutes) for own fleets due to land on a planet (returning saves, raids, harvests, "
            "and incoming convoys/stationings) whose 100%-speed escape fuel x 1.5 is reserved on the pad "
            "alongside docked ships. Accepts integers 0 to 720."
        ),
    ),
)

__all__ = ["ESCAPE_FUEL_SPECS", "STANDING_SAVE_SPECS"]
