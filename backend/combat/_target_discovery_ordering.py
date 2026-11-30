"""System-clustered discovery spy ordering, quiet hours, and hourly budget helpers."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timezone
from typing import TypeVar

from backend.core.model import PlannedAction
from backend.core.quiet_hours import is_quiet_hours_utc

_T = TypeVar("_T")


def order_spy_actions_with_budget(
    unspied: Sequence[_T],
    respy: Sequence[_T],
    *,
    recent_unspied_24h: int = 0,
    recent_respy_24h: int = 0,
) -> list[_T]:
    """Order spy actions so never-spied targets receive at least half of spy launches while in reach."""
    if not unspied:
        return list(respy)
    if not respy:
        return list(unspied)

    out: list[_T] = []
    u_idx = 0
    r_idx = 0
    u_len = len(unspied)
    r_len = len(respy)

    deficit = max(0, int(recent_respy_24h) - int(recent_unspied_24h))
    lead = min(u_len, deficit)
    while u_idx < lead:
        out.append(unspied[u_idx])
        u_idx += 1

    while u_idx < u_len and r_idx < r_len:
        out.append(unspied[u_idx])
        u_idx += 1
        out.append(respy[r_idx])
        r_idx += 1

    if u_idx < u_len:
        out.extend(unspied[u_idx:])
    if r_idx < r_len:
        out.extend(respy[r_idx:])
    return out


def is_in_quiet_hours_utc(now_ts: float, quiet_hours_utc: str) -> bool:
    """Return True when UTC clock minute at `now_ts` falls inside `'HH:MM-HH:MM'` (wraps midnight cleanly)."""
    return is_quiet_hours_utc(quiet_hours_utc, now_ts=now_ts)


def order_discovery_targets_by_system(
    items: Sequence[tuple[int, int, int, float, float, str, _T]],
) -> list[tuple[int, int, int, float, float, str, _T]]:
    """Group unspied discovery targets by `(galaxy, system)` nearest-by-s10-system first.

    Each input tuple is `(hold_rank, galaxy, system, s10_rt_s, exp_rph, coords, payload)`.
    Targets sharing a solar system sit contiguously so consecutive galaxy-bar spies reuse the view.
    """
    sys_best: dict[tuple[int, int, int], tuple[float, float]] = {}
    for hold_rank, gal, sys_num, s10_s, exp_rph, _coords, _payload in items:
        key = (hold_rank, gal, sys_num)
        cur = sys_best.get(key)
        if cur is None:
            sys_best[key] = (s10_s, exp_rph)
        else:
            sys_best[key] = (min(cur[0], s10_s), max(cur[1], exp_rph))
    return sorted(
        items,
        key=lambda item: (
            item[0],
            sys_best[(item[0], item[1], item[2])][0],
            -sys_best[(item[0], item[1], item[2])][1],
            item[1],
            item[2],
            -item[4],
            item[5],
        ),
    )


def order_spy_system_clusters_with_budget(
    unspied_items: Sequence[tuple[int, int, int, float, float, str, _T]],
    respy: Sequence[_T],
    *,
    recent_unspied_24h: int = 0,
    recent_respy_24h: int = 0,
) -> list[_T]:
    """Order unspied clusters (grouped by system) vs respy so >=50% launches go to unspied without splitting systems."""
    if not unspied_items:
        return list(respy)
    grouped: list[list[_T]] = []
    cur_gs: tuple[int, int] | None = None
    for item in unspied_items:
        gs = (item[1], item[2])
        if cur_gs != gs:
            grouped.append([])
            cur_gs = gs
        grouped[-1].append(item[6])
    if not respy:
        return [act for grp in grouped for act in grp]

    out: list[_T] = []
    g_idx = 0
    r_idx = 0
    g_len = len(grouped)
    r_len = len(respy)
    balance = max(0, int(recent_unspied_24h)) - max(0, int(recent_respy_24h))
    while g_idx < g_len or r_idx < r_len:
        if g_idx < g_len and (balance <= 0 or r_idx >= r_len):
            grp = grouped[g_idx]
            out.extend(grp)
            balance += len(grp)
            g_idx += 1
        elif r_idx < r_len:
            out.append(respy[r_idx])
            balance -= 1
            r_idx += 1
    return out


def apply_discovery_cap_and_quiet(
    ordered_unspied: Sequence[tuple[int, int, int, float, float, str, PlannedAction]],
    *,
    spies_used_1h: int,
    spies_cap: int,
    quiet_active: bool,
    tutorial_spy_pending: bool,
    paused_refusals: bool = False,
    paused_until_ts: float = 0.0,
    consecutive_refusals: int = 0,
) -> tuple[
    list[tuple[int, int, int, float, float, str, PlannedAction]],
    list[tuple[int, int, int, float, float, str, PlannedAction]],
]:
    """Apply quiet-hours pause, consecutive-refusal pause, and rolling 1h discovery spy cap."""
    exec_out: list[tuple[int, int, int, float, float, str, PlannedAction]] = []
    hold_out: list[tuple[int, int, int, float, float, str, PlannedAction]] = []
    for entry in ordered_unspied:
        hold_rank, gal, sys_num, s10_s, exp_rph, nc, act = entry
        if hold_rank != 0 or not act.executable_now:
            hold_out.append(entry)
            continue
        if tutorial_spy_pending:
            exec_out.append(entry)
            continue
        if quiet_active:
            hold_out.append(
                (
                    1,
                    gal,
                    sys_num,
                    s10_s,
                    exp_rph,
                    nc,
                    replace(act, executable_now=False, reason=f"{act.reason} [Hold: Quiet hours]"),
                )
            )
            continue
        if paused_refusals:
            until_lbl = ""
            if paused_until_ts > 0.0:
                dt_until = datetime.fromtimestamp(float(paused_until_ts), tz=timezone.utc)
                until_lbl = f" until {dt_until:%H:%M} UTC"
            cnt_lbl = (
                f"{max(3, int(consecutive_refusals))} consecutive refusals"
                if consecutive_refusals > 0
                else "consecutive refusals"
            )
            hold_out.append(
                (
                    1,
                    gal,
                    sys_num,
                    s10_s,
                    exp_rph,
                    nc,
                    replace(
                        act,
                        executable_now=False,
                        reason=f"{act.reason} [Hold: Discovery paused after {cnt_lbl}{until_lbl}]",
                    ),
                )
            )
            continue
        if spies_cap == 0 or spies_used_1h + len(exec_out) + 1 > spies_cap:
            hold_tag = (
                "[Hold: discovery_spies_per_hour=0]"
                if spies_cap == 0
                else f"[Hold: Discovery cap ({spies_used_1h}/{spies_cap} spies/1h)]"
            )
            hold_out.append(
                (
                    1,
                    gal,
                    sys_num,
                    s10_s,
                    exp_rph,
                    nc,
                    replace(act, executable_now=False, reason=f"{act.reason} {hold_tag}"),
                )
            )
            continue
        exec_out.append(entry)
    return exec_out, hold_out


__all__ = [
    "apply_discovery_cap_and_quiet",
    "is_in_quiet_hours_utc",
    "order_discovery_targets_by_system",
    "order_spy_actions_with_budget",
    "order_spy_system_clusters_with_budget",
]
