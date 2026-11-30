"""Canonical setting specs for the `economy_focus` switch and companion growth parameters."""

from __future__ import annotations

from backend.core.settings.schema import VALID_ECONOMY_FOCUS_MODES, SettingOption, SettingSpec

ECONOMY_FOCUS_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="economy_focus",
        title="Economy Focus (Starbases vs Growth)",
        group="runtime",
        kind="enum",
        default="starbases",
        enum_values=VALID_ECONOMY_FOCUS_MODES,
        enum_options=(
            SettingOption("starbases", "Starbases (payback_window_days, sink first)"),
            SettingOption("growth", "Growth (30d payback, lender first, leftovers -> Starbases)"),
        ),
        control="select",
        bounds_label="default: starbases · starbases / growth",
        summary="Top-level empire focus switch derived at plan time without overwriting payback or sink toggles.",
        mechanics_help=(
            "Selects the empire's resource priority without mutating your saved payback_window_days or "
            "starbase_sink_enabled settings. 'starbases' (default) preserves today's Starbase-first Hub sink "
            "and payback_window_days identically. 'growth' derives the effective AI-Planner payback window from "
            "economy_focus_growth_payback_days (default 30d), lets Hub lender fund colony growth steps before "
            "P2 Starbase sink orders, spends hourly Hub leftovers on Imperial starbases, and activates a single "
            "FIFO-1 Hub sink reserve when a funded colony step stays Hub-loan-short past "
            "economy_focus_loan_starvation_hours (default 168h). Blast furnace duty rules are unaffected."
        ),
    ),
    SettingSpec(
        key="economy_focus_growth_payback_days",
        title="Growth Focus Payback Window (days)",
        group="runtime",
        kind="float",
        default=30.0,
        min_value=0.0,
        max_value=365.0,
        step=1.0,
        unit="d",
        control="number",
        bounds_label="default: 30.0 · 0–365 d",
        summary="Effective AI-Planner economy payback window used while economy_focus='growth'.",
        mechanics_help=(
            "Effective economy payback window in days derived by the AI-Planner and late-game transport policy "
            "whenever economy_focus is set to 'growth'. Leaving payback_window_days untouched ensures switching "
            "back to 'starbases' restores your exact Starbases-mode payback window immediately."
        ),
    ),
    SettingSpec(
        key="economy_focus_loan_starvation_hours",
        title="Growth Focus Colony Loan Starvation Bound (h)",
        group="runtime",
        kind="float",
        default=168.0,
        min_value=0.0,
        max_value=720.0,
        step=6.0,
        unit="h",
        control="number",
        bounds_label="default: 168.0 · 0–720 h (0 = off)",
        summary="Hours a funded colony step may sit Hub-loan-short in 'growth' mode before FIFO-1 sink reserve activates.",
        mechanics_help=(
            "In economy_focus='growth', Hub lender funds colony steps before P2 Starbase sink orders and the sink "
            "converts hourly leftovers into Starbases without a continuous 12h colony reserve. If a funded colony "
            "step (builder ready, local Pig ready, Hub loan M/K/S short) remains unserved for at least this many "
            "hours (default 168h / 7d), the Hub reserves the shortfall for that single oldest starved step (FIFO-1) "
            "ahead of Starbase sink orders and releases the reserve the moment the loan is dispatched. Set to 0 to "
            "disable the starvation reserve."
        ),
    ),
)

__all__ = ["ECONOMY_FOCUS_SPECS"]
