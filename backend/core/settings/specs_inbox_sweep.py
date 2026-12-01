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
    SettingSpec(
        key="christmas_gift_o_mat_auto",
        title="Auto-Run Christmas Gift-O-Mat (Free)",
        group="runtime",
        kind="bool",
        default=True,
        control="checkbox",
        bounds_label="default: On",
        summary="Automatically start and collect free Gift-O-Mat gift hauls on internalEventShop (zero Urplasma).",
        mechanics_help=(
            "Runs the 100% free Gift-O-Mat cycle in internalEventShop (2h/8h/12h), collecting finished hauls "
            "and restarting based on christmas_gift_o_mat_hours. Rate-limited by ready ETA in PostgreSQL meta "
            "(never polls internalEventShop every tick), yields to hostile/P0/P1/probation/login-bonus gates, "
            "and never touches buy_pack or Urplasma links. Boolean toggle."
        ),
    ),
    SettingSpec(
        key="christmas_gift_o_mat_hours",
        title="Gift-O-Mat Cycle Duration (Hours)",
        group="runtime",
        kind="int",
        default=2,
        min_value=2,
        max_value=12,
        step=2,
        unit="hours",
        control="number",
        bounds_label="default: 2 · valid: 2, 8, or 12 hours",
        summary="Cycle duration (2, 8, or 12 hours) selected in Gift-O-Mat htime dropdown.",
        mechanics_help=(
            "Selects the Gift-O-Mat run length on internalEventShop (2h -> value '1', 8h -> value '2', "
            "12h -> value '3'). Shorter 2h cycles maximize free gift output during active hours; 8h/12h suit "
            "overnight unattended runs. Accepts 2, 8, or 12."
        ),
    ),
    SettingSpec(
        key="christmas_auto_spend_auto",
        title="Auto-Spend Christmas Gifts (EV-Optimal)",
        group="runtime",
        kind="bool",
        default=False,
        control="checkbox",
        bounds_label="default: Off",
        summary="Automatically spend free Event Shop gifts on EV-optimal boosts (faster flights, Inactive Farmer, research cuts, Transmitter Free-Game).",
        mechanics_help=(
            "When On, Commander runs an EV-optimal free-gift policy against cached internalEventShop offers "
            "(1 buy_christmas_offer call per >= 5 min cooldown; zero Urplasma, cash, #santa, or Gift-Counter traps): "
            "(1) 20% faster flights (24h) before expiry, (2) Inactive Farmer (+50% steal) (24h) when allow_raids is On, "
            "(3) active research time cuts (48h/10h/4h) while keeping 12h buff renewal reserves, "
            "(4) surplus Int. Transmitter Free-Game (150B/250G) when no research qualifies for a cut, and "
            "(5) Multi-Production only when speedup_factor < 10. Yields to pause, gates, probation, quiet hours, and hostiles. Boolean toggle."
        ),
    ),
)

__all__ = ["INBOX_SWEEP_SPECS"]
