"""Setting specs for daily resumable `inbox_sweep` scheduling and deletion policy (stdlib only)."""

from __future__ import annotations

from backend.core.settings.schema import SettingSpec

INBOX_SWEEP_SPECS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="inbox_sweep_hour_utc",
        title="Daily Inbox Sweep Hour (UTC)",
        group="runtime",
        kind="int",
        default=15,
        min_value=-1,
        max_value=23,
        step=1,
        unit="UTC hour",
        control="number",
        bounds_label="default: 15 (12:00 BRT) · -1–23 (-1 = off)",
        summary="UTC hour when the once-daily full inbox sweep starts emptying spio/battle/fleet and checking personal folders.",
        mechanics_help=(
            "Scheduled UTC hour (0..23; default 15 UTC = 12:00 local) for the resumable once-daily "
            "inbox_sweep across spio, battle, fleet, normal, alliance, and admin folders. Set to -1 "
            "to disable automatic daily sweeps. Always defers to P0 escape, hostile alerts, standing "
            "saves, due research, anti-bot/gate/boot probation, and 12 minutes before predicted waves."
        ),
    ),
    SettingSpec(
        key="inbox_sweep_delete_personal",
        title="Delete Personal/Alliance/Admin Mail on Sweep",
        group="runtime",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: Off",
        summary="Allow daily inbox_sweep to delete stored normal, alliance, and admin messages in the game.",
        mechanics_help=(
            "When Off (default), inbox_sweep stores new normal, alliance, and admin messages into "
            "PostgreSQL and emits one UI bell notification per message while leaving them intact in "
            "the game. Turn On only if you want those folders cleaned in-game after archival."
        ),
    ),
    SettingSpec(
        key="advent_calendar_auto_open",
        title="Auto-Open Daily Advent Calendar Doors",
        group="runtime",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: On",
        summary="Automatically click free openable Advent Calendar doors on internalHome targeting the Hub or a planet with warehouse headroom.",
        mechanics_help=(
            "Detects clickable Advent Calendar doors (xmasCalender=<N>) during existing internalHome reads "
            "without extra page views. When On (default) and no hostile attack alert, gate, or probation is active, "
            "Commander opens the next unopened door targeting the empire Hub or another normal planet with "
            "warehouse headroom, records the reward, and emits a bell notification (zero Urplasma). Boolean toggle."
        ),
    ),
)

__all__ = ["INBOX_SWEEP_SPECS"]
