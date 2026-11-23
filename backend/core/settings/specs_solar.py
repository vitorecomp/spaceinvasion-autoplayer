"""Canonical setting specs for orbital Solar cells (``s9``) economy optimization (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import VALID_SOLAR_CELLS_MODES, SettingOption, SettingSpec

SOLAR_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="solar_cells_mode",
        title="Solar Cells Power Mode",
        group="economy",
        kind="enum",
        default="off",
        enum_values=VALID_SOLAR_CELLS_MODES,
        enum_options=(
            SettingOption(value="off", label="off — Legacy Fusion / Asteroid Policy"),
            SettingOption(value="trial", label="trial — Trial Colony Cost Comparison"),
            SettingOption(value="all", label="all — All Colonies Cost Comparison"),
        ),
        control="select",
        bounds_label="default: off · off | trial | all",
        summary="Control whether cost-compared orbital Solar cells (s9) replace Fusion plant upgrades.",
        mechanics_help=(
            "Controls orbital Solar cells (s9) vs Fusion plant (b5) Merchant Spice-equivalent comparison "
            "(Pig iron 6 : Metal 2.5 : Kryptonite 3 : Spice 1). 'off' preserves legacy forbid_planetary_solar "
            "behavior; 'trial' enables Solar cells on solar_cells_trial_planet_id (overriding forbid_planetary_solar "
            "on that planet); 'all' enables cost-compared Solar cells across every colony. Updates take effect "
            "immediately in priority mode and trigger AI drift replanning when adaptive execution is active."
        ),
    ),
    SettingSpec(
        key="solar_cells_trial_planet_id",
        title="Solar Cells Trial Colony",
        group="economy",
        kind="planet_id",
        default=0,
        min_value=0,
        max_value=2**63 - 1,
        step=1,
        control="planet-select",
        bounds_label="default: 0 (None) · colony planet_id",
        summary="Target owned colony planet_id when solar_cells_mode is 'trial'.",
        mechanics_help=(
            "Selects the single owned colony planet_id allowed to use cost-compared orbital Solar cells (s9) "
            "when solar_cells_mode is 'trial' (0 leaves all colonies on legacy power policy). Takes precedence "
            "over forbid_planetary_solar on the selected colony while unselected colonies follow 'off'."
        ),
    ),
    SettingSpec(
        key="solar_vs_fusion_cost_ratio",
        title="Solar vs Fusion Cost Ratio Threshold",
        group="economy",
        kind="float",
        default=0.5,
        min_value=0.05,
        max_value=5.0,
        step=0.05,
        control="number",
        bounds_label="default: 0.5 · 0.05–5.0x",
        summary="Max Spice-eq ratio vs next Fusion plant before Solar cells (s9) win.",
        mechanics_help=(
            "Prefers orbital Solar cells (s9) over upgrading Fusion plant (b5) whenever the Spice-equivalent cost "
            "of cells supplying the Fusion energy delta (including Weapons factory level 1 once when b9 is 0) is "
            "at most this fraction of the Fusion upgrade cost. Accepts finite floats from 0.05 to 5.0."
        ),
    ),
    SettingSpec(
        key="solar_cells_max_per_planet",
        title="Max Solar Cells per Planet",
        group="economy",
        kind="int",
        default=1000,
        min_value=0,
        max_value=100_000,
        step=50,
        unit="cells",
        control="number",
        bounds_label="default: 1000 · 0–100,000 cells",
        summary="Maximum stationed plus queued Solar cells (s9) permitted on one planet.",
        mechanics_help=(
            "Hard per-planet ceiling on stationed plus queued orbital Solar cells (s9). Once a solar-enabled "
            "planet reaches this cap, further energy demand falls back to Fusion plant (b5). Accepts integers "
            "from 0 to 100,000."
        ),
    ),
)
