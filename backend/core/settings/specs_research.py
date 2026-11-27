"""Canonical setting specs for research queue idle and Urplasma lab-share parameters (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import SettingSpec

RESEARCH_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="research_urplasma_lab_share",
        title="Urplasma Research Lab Share",
        group="economy",
        kind="float",
        default=0.30,
        min_value=0.0,
        max_value=1.0,
        step=0.05,
        control="number",
        bounds_label="default: 0.30 · 0.00–1.00",
        summary="Target fraction of cumulative lab busy time spent on Urplasma-extraction (0.00–1.00).",
        mechanics_help=(
            "Target share (0.00–1.00) of cumulative Research lab busy time allocated to "
            "Urplasma-extraction (research id 16, b8 >= 10, 0 resources, 10 Urplasma per 24–48 h run). "
            "Required unlock researches preempt first; remaining slots balance cumulative extraction "
            "time u against normal research time r (starts extraction when owed >= half of next run, "
            "or never-idle fallback while share > 0). 0 disables extraction; changing restarts the "
            "cumulative ledger. Never spends Urplasma."
        ),
    ),
    SettingSpec(
        key="research_max_idle_minutes",
        title="Max Research Lab Idle Wait (Minutes)",
        group="economy",
        kind="float",
        default=10.0,
        min_value=0.0,
        max_value=1440.0,
        step=1.0,
        unit="min",
        control="number",
        bounds_label="default: 10 · 0–1440 min",
        summary="Maximum minutes the Research lab may sit idle waiting for a higher-ranked entry's resources.",
        mechanics_help=(
            "Longest duration in minutes that an idle Research lab may wait for the next waiting_resources "
            "queue entry's resources to accumulate before starting a lower affordable queue entry (up to "
            "4x ETA, or any length when ETA is unknown or > 2 h) or falling back to free Urplasma-extraction."
        ),
    ),
)
