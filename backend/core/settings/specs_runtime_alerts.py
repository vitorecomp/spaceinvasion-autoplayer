"""Canonical operator webhook alert setting specs for the `runtime` group (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import VALID_OPERATOR_ALERT_HOSTILE_MODES, SettingOption, SettingSpec

OPERATOR_ALERT_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="operator_alert_repeat_minutes",
        title="Operator Alert Gate Reminder Interval (min)",
        group="runtime",
        kind="int",
        default=30,
        min_value=0,
        max_value=720,
        step=5,
        unit="min",
        control="number",
        bounds_label="default: 30 · 0–720 min (0 = off)",
        summary="Minutes between reminder webhooks while an anti-bot, login, or mismatch gate persists (0 disables reminders).",
        mechanics_help=(
            "Interval in minutes between repeat operator webhook notifications while an active "
            "anti-bot, login, or database universe-mismatch pause remains unresolved (when "
            "SPACEINVASION_ALERT_WEBHOOK_URL is set). Set to 0 to disable gate reminders. Accepts "
            "integers from 0 to 720 minutes."
        ),
    ),
    SettingSpec(
        key="operator_alert_idle_minutes",
        title="Operator Alert Idle Watchdog (min)",
        group="runtime",
        kind="int",
        default=60,
        min_value=0,
        max_value=1440,
        step=5,
        unit="min",
        control="number",
        bounds_label="default: 60 · 0–1440 min (0 = off)",
        summary="Minutes with no executed action and no active gate before sending one idle webhook alert (0 disables).",
        mechanics_help=(
            "Sends a single operator webhook alert if no live game action has executed and no gate "
            "has occurred for this many minutes while automation is not paused by the operator, plus "
            "a follow-up recovery alert when an action executes again. Set to 0 to disable. Accepts "
            "integers from 0 to 1440 minutes."
        ),
    ),
    SettingSpec(
        key="operator_alert_hostile_mode",
        title="Hostile Fleet Phone Alert Mode",
        group="runtime",
        kind="enum",
        default="landed",
        enum_values=VALID_OPERATOR_ALERT_HOSTILE_MODES,
        enum_options=(
            SettingOption(value="landed", label="landed — Defense battle & failed <5m escape only (default)"),
            SettingOption(value="all", label="all — Immediate enemy spy, attack detection & reminders"),
            SettingOption(value="off", label="off — Suppress all hostile-fleet & defense phone alerts"),
        ),
        control="select",
        bounds_label="default: landed · all | landed | off",
        summary=(
            "Controls which enemy-fleet phone webhook notifications are sent; escape dispatch and DB logs stay active."
        ),
        mechanics_help=(
            "'landed' suppresses enemy spy, attack detection, reminder, harmless enemy, and recalled-attack phone "
            "alerts, sending only one webhook when an attack actually lands (defense battle report) and one urgent "
            "webhook if a P0 escape could not launch while an attack is under 5 minutes from impact. 'all' restores "
            "full enemy detection and repeat reminders. 'off' disables all hostile-fleet and defense-battle phone "
            "webhooks. Never affects P0 escape execution, runtime_events, gate/idle alerts, or speed-bonus alerts."
        ),
    ),
)

__all__ = ["OPERATOR_ALERT_SPECS"]
