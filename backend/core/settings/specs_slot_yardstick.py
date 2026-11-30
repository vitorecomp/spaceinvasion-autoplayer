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
            "ceil(L_hi + sigma * sqrt(L_hi)), capping below-median RECYCLE flights at low_cap = "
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
    SettingSpec(
        key="harvest_floor_r_hi_share",
        title="Harvest Floor (Colony High-Yield Share)",
        group="combat",
        kind="float",
        default=0.0,
        min_value=0.0,
        max_value=5.0,
        step=0.05,
        unit="share",
        control="number",
        bounds_label="default: 0.0 (off) · >= 0 share",
        summary="Optional RECYCLE res/h floor as a share of R_hi for slot-bound regimes (0 disables).",
        mechanics_help=(
            "For a slot-bound regime: derives a per-colony RECYCLE floor equal to harvest_floor_r_hi_share * "
            "R_hi(colony) (falling back to empire R_hi), where R_hi is median res/h of recent ATTACK/TRANSPORT "
            "flights. Default 0.0 (replay rejected 138/139 recycles at 0.10 under R_hi=297,847 when pages, not slots, "
            "were scarce)."
        ),
    ),
    SettingSpec(
        key="flight_page_cost_enabled",
        title="Flight Page-Cost Guard (Recycles)",
        group="combat",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Skip non-event known-amount RECYCLE fields worth less than measured pages * page_price_res.",
        mechanics_help=(
            "Prices 1 browser page from rolling 7-day anti-bot gate downtime * fleet income / pages per gate "
            "(clamped 1,500–12,000 res/page; 4,000 default when < 3 gates) and multiplies by rolling measured pages "
            "per RECYCLE flight. Rejects known-amount non-event debris hauls worth less than that page cost; "
            "leaves Rubblefields event clears, unknown-amount debris, P0 escapes, ATTACK, TRANSPORT, and SPY untouched."
        ),
    ),
    SettingSpec(
        key="recycle_hit_price_enabled",
        title="Galaxy-Hit Price Gate (Day/Night Recycles)",
        group="combat",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Hold non-event RECYCLE below the day (4,000 res) or quiet-night (150,000 res) galaxy-hit price.",
        mechanics_help=(
            "Enforces the per-hit internalGalaxy cost threshold on non-event RECYCLE dispatches (~4,000 resources "
            "during normal hours, rising to ~150,000 resources inside operator_quiet_hours_utc where blind/unmeasured "
            "debris is also deferred because median debris haul is below the night price). Leaves Rubblefields event "
            "clears and P0 escapes untouched."
        ),
    ),
    SettingSpec(
        key="open_price_night_pricing",
        title="Open-Price Night Tiering (23:00–06:00 UTC)",
        group="combat",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Enable higher 23:00–06:00 UTC open-price thresholds (default false keeps day pricing at night).",
        mechanics_help=(
            "When disabled (default), open-price gating evaluates all scheduled ATTACK, RECYCLE, SPY, TRANSPORT, "
            "and STATION opens against the measured daytime price at all hours so night plans match daytime rules. "
            "When enabled, opens inside 23:00–06:00 UTC use the measured night stop duration and night hazard rate."
        ),
    ),
    SettingSpec(
        key="event_calendar_enabled",
        title="Weekly Event Calendar Dispatch",
        group="combat",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Read weekly events from internalUniverse and expose event rules on raid_stats/dashboard.",
        mechanics_help=(
            "Parses the Event Rotation block during the existing daily internalUniverse read and maps "
            "the active event week to rule overrides without extra page requests."
        ),
    ),
    SettingSpec(
        key="rubble_event_enabled",
        title="Rubblefields Event Week Optimization",
        group="combat",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Prioritize value-ranked single-flight full rubblefield clears during Rubblefields event weeks.",
        mechanics_help=(
            "When Rubblefields week is active and the Space Pass 'Recycle 100 full rubblefields' task is "
            "below goal, qualifies fields worth >= 100k or <= 6h RT, ranks by value per slot-hour first "
            "(re-enabling short cheap clears when pace falls behind 36h before end), counts finished clears "
            "from recycle reports, and reverts automatically once the goal is reached."
        ),
    ),
    SettingSpec(
        key="rubble_event_bypass_low_cap",
        title="Rubblefields Event Bypasses Low Cap",
        group="combat",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Let Space-Pass-qualifying single-shot Rubblefields clears bypass low_cap during the event.",
        mechanics_help=(
            "When true during an active Rubblefields week below Space Pass goal, single-flight full "
            "rubble clears up to the remaining goal bypass the colony low-value slot cap and harvest floor."
        ),
    ),
    SettingSpec(
        key="rubble_event_max_concurrent_slots",
        title="Rubblefields Event Max Concurrent Slots",
        group="combat",
        kind="int",
        default=0,
        min_value=0,
        max_value=100,
        step=1,
        unit="slots",
        control="number",
        bounds_label="default: 0 (auto) · 0–100 slots",
        summary="Maximum simultaneous single-shot Rubblefields event flights across the empire (0 = remaining goal).",
        mechanics_help=(
            "Caps concurrent Rubblefields event harvests across all colonies when > 0. Default 0 allows up to "
            "the remaining Space Pass goal within free colony fleet slots."
        ),
    ),
    SettingSpec(
        key="recycler_transport_reserve",
        title="Recycler Transport Reserve",
        group="combat",
        kind="int",
        default=20,
        min_value=0,
        max_value=10_000,
        step=1,
        unit="ships",
        control="number",
        bounds_label="default: 20 · 0–10,000 ships",
        summary="Docked Recyclers (s11) kept out of routine cargo transports and convoys.",
        mechanics_help=(
            "Keeps up to this many docked Recyclers (s11) per colony out of routine TRANSPORT and Hub convoy "
            "hull pools. During an active Rubblefields event, the effective reserve drops to 0 on planets "
            "with a ready rubble flight while non-P0/P1 transports, stations, and convoys still withhold s11 "
            "whenever a ready rubble flight yields higher resources per slot-hour."
        ),
    ),
)

__all__ = ["SLOT_YARDSTICK_SPECS"]
