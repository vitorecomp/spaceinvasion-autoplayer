"""Canonical operator webhook alert setting specs for the `runtime` group (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import VALID_OPERATOR_ALERT_HOSTILE_MODES, SettingOption, SettingSpec

OPERATOR_ALERT_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="operator_alerts_enabled",
        title="Enable Outbound Operator Alert Webhooks",
        group="runtime",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: on · on | off",
        summary="Master kill-switch for all outbound operator webhook POSTs (zero HTTP alerts when off; console notifications stay active).",
        mechanics_help=(
            "Controls whether any outbound webhook POSTs (gate, idle, recovery, hostile fleet, "
            "defense loss, speed-bonus, special-event, or test alerts) are sent to "
            "SPACEINVASION_ALERT_WEBHOOK_URL. Turn Off from the Config console to halt all outbound "
            "webhook requests immediately without editing .env or restarting containers. Internal "
            "console notifications and PostgreSQL runtime_events remain active, and switching "
            "autonomy profiles never re-enables webhooks silently. Boolean toggle."
        ),
    ),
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
            SettingOption(value="landed", label="landed — Defense loss alerts above threshold only (default)"),
            SettingOption(value="all", label="all — Spies, attacks, <5m no-escape, reminders & defense losses"),
            SettingOption(value="off", label="off — Suppress all hostile-fleet & defense-loss phone alerts"),
        ),
        control="select",
        bounds_label="default: landed · all | landed | off",
        summary=(
            "Controls which enemy-fleet and defense-loss phone webhook notifications are sent; "
            "escape dispatch, console notifications, and runtime_events stay active."
        ),
        mechanics_help=(
            "'landed' suppresses enemy spy, attack detection, reminder, harmless enemy, recalled-attack, "
            "and <5m no-escape phone alerts, sending ONLY a low-priority phone alert when a defense battle "
            "steals more than 'operator_alert_loss_min_resources' (or if the stolen amount cannot be parsed). "
            "'all' sends immediate enemy spy, attack detection, repeat reminders, <5m no-escape urgent alerts, "
            "and defense-loss phone alerts. 'off' disables all hostile-fleet and defense-loss phone webhooks. "
            "Never affects P0 escape execution, console notifications, runtime_events (failed escapes, "
            "attack_loss), gate/idle alerts, or speed-bonus alerts."
        ),
    ),
    SettingSpec(
        key="operator_alert_loss_min_resources",
        title="Defense Loss Phone Alert Min Resources",
        group="runtime",
        kind="int",
        default=1_000_000,
        min_value=0,
        max_value=1_000_000_000_000,
        step=50_000,
        control="number",
        bounds_label="default: 1,000,000 · >= 0",
        summary=(
            "Minimum total stolen resources (Pig iron + Metal + Kryptonite + Spice) from a defense "
            "battle required to send a low-priority phone alert."
        ),
        mechanics_help=(
            "When a battle report in which we are the defender shows a total sum of stolen Pig iron, Metal, "
            "Kryptonite, and Spice strictly greater than this threshold, the bot sends one low-priority phone "
            "webhook alert under 'landed' or 'all' hostile modes (or 'amount unknown' if stolen resources cannot "
            "be parsed). Below or equal to this threshold, no phone alert is sent. Every defense battle still "
            "writes one 'attack_loss' runtime_events row and one console notification regardless of threshold "
            "or mode."
        ),
    ),
)

__all__ = ["OPERATOR_ALERT_SPECS"]
