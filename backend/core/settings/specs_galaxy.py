"""Canonical setting specs for the `galaxy` group (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import SettingSpec
from backend.core.settings.specs_galaxy_legacy import LEGACY_GALAXY_SETTINGS

GALAXY_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="allow_galaxy_scan",
        title="Autonomous Galaxy Scanner & Background Sweep",
        group="galaxy",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Enable self-tuning Home Galaxy sweeps and Strategic Spacia sector refreshes.",
        mechanics_help=(
            "Enables the background 3-mode Galaxy Scanner worker using the self-tuning sweep-value rule: "
            "nearest-to-colonies stale Homeworld galaxy blocks first, paused automatically whenever known "
            "unharvested debris covers >= 2.5 days of Recycler capacity or galaxy_views_since_gate reaches 300, "
            "with a 72h age floor when Rubblefields is off and zero automatic sweeps during quiet hours or "
            "post-gate probation, plus Type 2 Strategic Sector refreshes within your configured budget and cooldown. "
            "Manual sweeps (including Type 3 Full Universe Scan) remain available on demand. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="galaxy_scan_block_other_actions",
        title="Block Other Browser Actions During Galaxy Scan",
        group="galaxy",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Keep Chrome exclusively on internalGalaxy during multi-page sweeps (P0 SAVE exempt).",
        mechanics_help=(
            "Keeps Chrome exclusively on internalGalaxy during multi-page Galaxy sweeps so "
            "step_galaxy_system arrow chains are never interrupted by Commander ticks, economy syncs, "
            "or manual live page jumps. Defers autonomous ticks until the sweep finishes, warns on "
            "manual live browser actions mid-scan, and still lets Pause, disabling Galaxy Scan, or P0 "
            "emergency Escape Flights (SAVE) interrupt immediately. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="home_galaxy_min_page_delay_seconds",
        title="Current Galaxy Sweep Min Time Between Pages (s)",
        group="galaxy",
        kind="float",
        default=0.15,
        min_value=0.0,
        max_value=60.0,
        step=0.05,
        unit="s",
        control="number",
        bounds_label="default: 0.15 · 0.0–60.0 s",
        summary="Minimum elapsed seconds between consecutive arrow steps during Current Galaxy Sweep.",
        mechanics_help=(
            "Type 1 (Current Galaxy Sweep): minimum elapsed wall-clock seconds between consecutive "
            "in-place arrow steps across systems 1–400 (measured from the start of the previous "
            "page step so AJAX and DB time is already subtracted, reusing a single attached "
            "ChromeDriver session across the entire sweep). Set to 0.0 for unthrottled arrow speed "
            "(server rate-limit guards remain active). Accepts floats from 0.0 to 60.0 seconds."
        ),
    ),
    SettingSpec(
        key="home_galaxy_block_size",
        title="Galaxy Scan Block Size (Systems / Block)",
        group="galaxy",
        kind="int",
        default=50,
        min_value=1,
        max_value=400,
        step=10,
        unit="systems",
        control="number",
        bounds_label="default: 50 · 1–400 systems",
        summary="Maximum solar systems scanned per block before pausing to avoid anti-bot triggers.",
        mechanics_help=(
            "Chunk size X (systems per block) for sequential arrow scans (Current Galaxy Sweep "
            "1–400 and Full Universe Scan). After scanning X systems, the scanner releases Chrome "
            "and waits home_galaxy_block_interval_minutes before resuming at the saved cursor. "
            "Set to 400 to scan an entire galaxy in a single block. Accepts integers from 1 to 400."
        ),
    ),
    SettingSpec(
        key="home_galaxy_block_interval_minutes",
        title="Galaxy Scan Interval Between Blocks (min)",
        group="galaxy",
        kind="float",
        default=5.0,
        min_value=0.0,
        max_value=1440.0,
        step=1.0,
        unit="min",
        control="number",
        bounds_label="default: 5 · 0–1440 min",
        summary="Cooldown interval in minutes between consecutive X-system scan blocks.",
        mechanics_help=(
            "Cooldown interval Y (in minutes) waited between consecutive blocks of "
            "home_galaxy_block_size systems during Current Galaxy Sweep and Full Universe Scan so "
            "rapid arrow bursts never trigger server anti-bot gates. Normal bot actions continue "
            "freely during the interval. Set to 0 to disable inter-block cooldowns. Accepts "
            "numbers from 0 to 1440 minutes."
        ),
    ),
    SettingSpec(
        key="strategic_sweep_budget",
        title="Strategic Sector Sweep Budget (Systems / Run)",
        group="galaxy",
        kind="int",
        default=50,
        min_value=0,
        max_value=400,
        step=10,
        unit="systems",
        control="number",
        bounds_label="default: 50 · 0–400 systems",
        summary="Maximum out-of-galaxy Spacia-rich systems refreshed per Strategic Sweep batch.",
        mechanics_help=(
            "Type 2 (Strategic Sector Sweep): maximum number of previously scanned solar systems "
            "outside your Homeworld galaxy with high Spacia concentration refreshed per batch, "
            "ranked by Spacia count × staleness and ordered along a smooth walk. Set to 0 to "
            "disable automatic Strategic Sweeps. Accepts integers from 0 to 400 systems."
        ),
    ),
    SettingSpec(
        key="strategic_sweep_min_interval_minutes",
        title="Strategic Sweep Min Interval & Sector Cooldown (min)",
        group="galaxy",
        kind="int",
        default=60,
        min_value=5,
        max_value=1440,
        step=5,
        unit="min",
        control="number",
        bounds_label="default: 60 · 5–1440 min",
        summary="Minimum minutes between Strategic Sweep runs and minimum age per refreshed sector.",
        mechanics_help=(
            "Type 2 cooldown in minutes enforced on both the minimum interval between consecutive "
            "Strategic Sector Sweep batches and the minimum staleness age required before any "
            "individual out-of-galaxy Spacia sector is eligible for refresh again. Accepts "
            "integers from 5 to 1440 minutes."
        ),
    ),
    SettingSpec(
        key="strategic_sweep_min_spacia",
        title="Strategic Sweep Min Spacia Planets per System",
        group="galaxy",
        kind="int",
        default=1,
        min_value=1,
        max_value=16,
        step=1,
        unit="Spacia",
        control="number",
        bounds_label="default: 1 · 1–16 Spacia",
        summary="Minimum Spacia NPC planets in an out-of-galaxy system to qualify for Strategic Sweep.",
        mechanics_help=(
            "Minimum number of Spacia NPC planets observed in a solar system outside your "
            "Homeworld galaxy for that sector to enter the Type 2 Strategic Sector Sweep pool. "
            "Accepts integers from 1 to 16."
        ),
    ),
    SettingSpec(
        key="targeted_spacia_sweep_max_views_per_hour",
        title="Targeted Spacia Galaxy Views / Hour Cap",
        group="galaxy",
        kind="int",
        default=12,
        min_value=0,
        max_value=120,
        step=1,
        unit="views/h",
        control="number",
        bounds_label="default: 12 · 0–120 views/h",
        summary="Rolling 60-minute cap on targeted known-Spacia internalGalaxy views.",
        mechanics_help=(
            "Hard rolling 1-hour limit on targeted internalGalaxy page views against known Spacia systems "
            "(separate from blind home sweeps; zero views in quiet hours, gate/boot probation, or with an "
            "open hostile alert). Set to 0 to pause targeted Spacia views."
        ),
    ),
    SettingSpec(
        key="targeted_spacia_sweep_max_views_per_day",
        title="Targeted Spacia Galaxy Views / Day Cap",
        group="galaxy",
        kind="int",
        default=120,
        min_value=0,
        max_value=600,
        step=10,
        unit="views/d",
        control="number",
        bounds_label="default: 120 · 0–600 views/d",
        summary="Rolling 24-hour cap on targeted known-Spacia internalGalaxy views.",
        mechanics_help=(
            "Hard rolling 24-hour limit on targeted internalGalaxy page views against known Spacia systems. "
            "Set to 0 to pause targeted Spacia views."
        ),
    ),
    SettingSpec(
        key="targeted_spacia_max_galaxy_delta",
        title="Targeted Spacia Max Neighbour Galaxy Distance",
        group="galaxy",
        kind="int",
        default=1,
        min_value=0,
        max_value=13,
        step=1,
        unit="galaxies",
        control="number",
        bounds_label="default: 1 · 0–13 galaxies",
        summary="Maximum |galaxy - home_galaxy| distance for out-of-home targeted Spacia sweeps.",
        mechanics_help=(
            "Limits out-of-home targeted known-Spacia refreshes to galaxies within this delta from Home "
            "(1 targets G1+G3 around Home G2; 0 disables out-of-home targeted sweeps; 13 covers G1–G14). "
            "Never emits blind non-Spacia sweeps."
        ),
    ),
    SettingSpec(
        key="inactive_refresh_daily_page_cap",
        title="Stage-0 Inactive Galaxy Refresh Daily Cap",
        group="galaxy",
        kind="int",
        default=42,
        min_value=0,
        max_value=400,
        step=1,
        unit="pages/d",
        control="number",
        bounds_label="default: 42 · 0–400 pages/d",
        summary="Maximum rolling 24h galaxy page views spent by targeted Stage-0 inactive system refreshes.",
        mechanics_help=(
            "Daily rolling 24h galaxy page budget for Stage-0 targeted refreshes of known home-galaxy "
            "inactive systems (counted under PAGE_LEDGER purpose inactive_galaxy_refresh). Default 42 "
            "(2 passes/day across ~21 home-galaxy inactive systems at a 12h refresh interval). Set 0 to disable."
        ),
    ),
    SettingSpec(
        key="inactive_refresh_interval_hours",
        title="Stage-0 Inactive System Refresh Interval (h)",
        group="galaxy",
        kind="int",
        default=12,
        min_value=1,
        max_value=168,
        step=1,
        unit="h",
        control="number",
        bounds_label="default: 12 · 1–168 h",
        summary="Minimum hours before a home-galaxy inactive system is queued for targeted Stage-0 refresh.",
        mechanics_help=(
            "Minimum age in hours before a scanned home-galaxy system containing yellow inactive "
            "planets becomes due in the Stage-0 targeted system-refresh queue. Accepts 1 to 168 hours."
        ),
    ),
    SettingSpec(
        key="discovery_spies_per_hour",
        title="Max Never-Spied Discovery Spies / Hour",
        group="galaxy",
        kind="int",
        default=10,
        min_value=0,
        max_value=200,
        step=1,
        unit="spies/h",
        control="number",
        bounds_label="default: 10 · 0–200 spies/h",
        summary="Maximum never-spied discovery SPY launches per rolling hour.",
        mechanics_help=(
            "Caps new never-spied raid discovery SPY launches per rolling hour "
            "(discovery runs on the fleet-page path at 0 galaxy hits). "
            "Paused automatically during quiet hours. Set to 0 to pause autonomous discovery."
        ),
    ),
    SettingSpec(
        key="discovery_max_scan_age_hours",
        title="Max Galaxy Scan Age for Discovery (h)",
        group="galaxy",
        kind="int",
        default=24,
        min_value=0,
        max_value=720,
        step=1,
        unit="h",
        control="number",
        bounds_label="default: 24 · 0–720 h",
        summary="Maximum age (hours) of a slot's latest galaxy scan for never-spied discovery SPY targets.",
        mechanics_help=(
            "Discovery skips never-spied slots whose latest galaxy scan is older than this many hours "
            "until background sweeps refresh the system (measured DB Spacia SPY refusal rate jumps from "
            "2.42% at <=24h to 57.1% at 1-3d and 100% >48h). Set to 0 to disable the scan-age filter."
        ),
    ),
    SettingSpec(
        key="galaxy_scan_click_delay_seconds",
        title="Time Between Galaxy Scan Clicks (s)",
        group="galaxy",
        kind="float",
        default=1.5,
        min_value=0.2,
        max_value=60.0,
        step=0.1,
        unit="s",
        control="number",
        bounds_label="default: 1.5 · 0.2–60.0 s",
        summary="Base delay in seconds between consecutive Galaxy page navigation clicks.",
        mechanics_help=(
            "Base delay in seconds waited between consecutive step_galaxy_system / si.navigate page "
            "clicks during multi-page Galaxy sweeps to stay safely under SpaceInvasion's 30-page-view "
            "rate-limit cooldown. Accepts floats from 0.2 to 60.0 seconds."
        ),
    ),
    SettingSpec(
        key="galaxy_scan_click_jitter_seconds",
        title="Random Jitter Between Galaxy Scan Pages (s)",
        group="galaxy",
        kind="float",
        default=0.6,
        min_value=0.0,
        max_value=30.0,
        step=0.1,
        unit="s",
        control="number",
        bounds_label="default: 0.6 · 0.0–30.0 s",
        summary="Uniform +/- jitter offset around the base Galaxy click delay.",
        mechanics_help=(
            "Uniform random +/-jitter offset in seconds added around galaxy_scan_click_delay_seconds "
            "on each Galaxy sweep page step (floored at 0.2s total wait) so page navigation cadence "
            "stays organic rather than fixed-interval. Accepts floats from 0.0 to 30.0 seconds."
        ),
    ),
    SettingSpec(
        key="allow_colonize",
        title="Autonomous Free-Slot Colonization",
        group="galaxy",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Launch Colony ships (s8) on verified 300+-field candidates up to max_planets.",
        mechanics_help=(
            "Probes non-discarded free slots (Prime Mid-Orbit 7–12 first) until qualified 300+-field "
            "candidates cover max_planets minus allocated colonies, then launches stationed Colony "
            "ships (s8) on verified 300+-field candidates when 1 + b10 fleet slots permit. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="spy_via_galaxy_bar",
        title="Spy via 2D Galaxy Bar (#flight-spy)",
        group="galaxy",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Route SPY probes through 2D internalGalaxy quick-spy instead of direct internalFleet dispatch.",
        mechanics_help=(
            "Disabled by default to eliminate internalGalaxy page hits during SPY dispatches: probes go directly "
            "through internalFleet using in-place #planet-chooser switching (0 galaxy hits). Enable only to restore "
            "2D Galaxy #galaxy-bar -> #flight-spy dispatching."
        ),
    ),
    *LEGACY_GALAXY_SETTINGS,
)
