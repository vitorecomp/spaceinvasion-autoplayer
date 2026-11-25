"""Canonical setting specs for the `galaxy` group (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import SettingSpec

GALAXY_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="allow_galaxy_scan",
        title="Autonomous Galaxy Scanner & Background Sweep",
        group="galaxy",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Enable scheduled Home Galaxy sweeps and Strategic Spacia sector refreshes.",
        mechanics_help=(
            "Enables the background 3-mode Galaxy Scanner worker: Type 1 full-arrow sweeps of "
            "your Homeworld galaxy (1–400) N times per day and Type 2 Strategic Sector refreshes "
            "of out-of-galaxy Spacia-dense systems within your configured budget and cooldown. "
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
        key="home_galaxy_sweeps_per_day",
        title="Current Galaxy Sweep Frequency (Runs / Day)",
        group="galaxy",
        kind="int",
        default=2,
        min_value=0,
        max_value=24,
        step=1,
        unit="runs/day",
        control="number",
        bounds_label="default: 2 · 0–24 runs/day",
        summary="Scheduled full 1–400 sequential arrow sweeps of the Homeworld galaxy per 24 hours.",
        mechanics_help=(
            "Type 1 (Current Galaxy Sweep): number of times per 24 hours the background scanner "
            "walks all 400 systems (1–400) of your Homeworld galaxy sequentially via single-click "
            "arrows (spaced evenly every 86400 / N seconds). Set to 0 to disable scheduled Home "
            "Galaxy sweeps while keeping manual triggers active. Accepts integers from 0 to 24."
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
        key="galaxy_block_max_age_minutes",
        title="Galaxy System Max Age Before Refresh (min)",
        group="galaxy",
        kind="int",
        default=4320,
        min_value=5,
        max_value=10080,
        step=60,
        unit="min",
        control="number",
        bounds_label="default: 4320 · 5–10080 min",
        summary="Minimum reading age in minutes before an automatic Home Galaxy sweep refreshes a system (default 3 days).",
        mechanics_help=(
            "Need-based staleness threshold for automatic Home Galaxy sweeps: runs as a P2 filler "
            "(at most 10 systems per block, at most one block per home_galaxy_block_interval_minutes, "
            "never inside operator_quiet_hours_utc, never two blocks in a row while work is ready, and "
            "never preempting P0, builder-unblocking P1, or ready raids/pre-raid spies). When the oldest "
            "scanned system exceeds 1.5x galaxy_block_max_age_minutes, one block may go ahead of other "
            "fillers. Systems whose only fresh debris comes from our own battle reports are skipped. "
            "Accepts integers from 5 to 10080 minutes (7 days)."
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
        default=2,
        min_value=1,
        max_value=16,
        step=1,
        unit="Spacia",
        control="number",
        bounds_label="default: 2 · 1–16 Spacia",
        summary="Minimum Spacia NPC planets in an out-of-galaxy system to qualify for Strategic Sweep.",
        mechanics_help=(
            "Minimum number of Spacia NPC planets observed in a solar system outside your "
            "Homeworld galaxy for that sector to enter the Type 2 Strategic Sector Sweep pool. "
            "Accepts integers from 1 to 16."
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
    SettingSpec(
        key="galaxy_sweep_pages",
        title="Legacy Galaxy Sweep Pages per Cycle",
        group="galaxy",
        kind="int",
        default=100,
        min_value=1,
        max_value=400,
        step=10,
        unit="pages",
        control="number",
        bounds_label="default: 100 · 1–400 pages",
        summary="Legacy fallback page count for explicit custom galaxy_sweep calls.",
        mechanics_help="Retained for backward compatibility when custom explicit-page sweeps omit `mode`.",
        show_in_config_page=False,
    ),
    SettingSpec(
        key="galaxy_sweep_interval_seconds",
        title="Legacy Max Background Galaxy Sweep Interval (s)",
        group="galaxy",
        kind="int",
        default=270,
        min_value=30,
        max_value=86400,
        step=15,
        unit="s",
        control="number",
        bounds_label="default: 270 · 30–86400 s",
        summary="Legacy interval retained for backward-compatible profile loading.",
        mechanics_help="Superseded by `home_galaxy_sweeps_per_day` and `strategic_sweep_min_interval_minutes`.",
        show_in_config_page=False,
    ),
    SettingSpec(
        key="galaxy_scan_explore_first",
        title="Legacy Smart Scan Explore First",
        group="galaxy",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: true · boolean",
        summary="Legacy Phase-1 explore flag retained for tutorial/custom batch compatibility.",
        mechanics_help="Superseded by the 3-mode Galaxy Scanner (`home`, `strategic`, `universe`).",
        show_in_config_page=False,
    ),
    SettingSpec(
        key="galaxy_scan_refresh_pct",
        title="Legacy Smart Scan Refresh Split (%)",
        group="galaxy",
        kind="int",
        default=0,
        min_value=0,
        max_value=100,
        step=5,
        unit="%",
        control="number",
        bounds_label="default: 0% · 0–100%",
        summary="Legacy refresh/discovery split retained for backward compatibility.",
        mechanics_help="Superseded by the 3-mode Galaxy Scanner (`home`, `strategic`, `universe`).",
        show_in_config_page=False,
    ),
    SettingSpec(
        key="galaxy_scan_all_galaxies",
        title="Legacy Smart Scan All Galaxies Scope",
        group="galaxy",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: false · boolean",
        summary="Legacy all-galaxy flag retained for backward compatibility.",
        mechanics_help="Superseded by Type 2 Strategic Sector Sweep and Type 3 Manual Full Universe Scan.",
        show_in_config_page=False,
    ),
    SettingSpec(
        key="galaxy_scan_near_weight",
        title="Legacy Smart Scan Proximity Weight",
        group="galaxy",
        kind="float",
        default=2.0,
        min_value=0.0,
        max_value=20.0,
        step=0.5,
        control="number",
        bounds_label="default: 2.0 · 0.0–20.0",
        summary="Legacy sector-scoring proximity weight.",
        mechanics_help="Retained for sector table distance/affinity scoring and backward compatibility.",
        show_in_config_page=False,
    ),
    SettingSpec(
        key="galaxy_scan_attack_weight",
        title="Legacy Smart Scan Attack Affinity Weight",
        group="galaxy",
        kind="float",
        default=3.0,
        min_value=0.0,
        max_value=20.0,
        step=0.5,
        control="number",
        bounds_label="default: 3.0 · 0.0–20.0",
        summary="Legacy sector-scoring raid-affinity weight.",
        mechanics_help="Retained for sector table raid-affinity scoring and backward compatibility.",
        show_in_config_page=False,
    ),
)
