"""When a raid target is left alone because a fleet sent there would be lost.

Two facts tell it: the last battle at the target was lost, or the last spy report of the target names
its resources and hides its fleet and its defence, because the probe was shot down before it read
them. The planner reads a hidden fleet and defence as none, and against a target with none it sends
transports alone.

On 2026-11-22 the inactive player at 02:266:08 was raided twelve times that way. Every report of the
planet hid its fleet and defence. The six fleets that had arrived by the end of the day, fourteen
Large transports, were destroyed in two rounds and brought nothing, and nothing in the plan changed:
the next fleet left an hour after a battle was lost. The other planet raided on such reports,
02:400:05, had by then been raided thirty times without one loss. A report cannot tell the two
planets apart. The battles can.
"""

from __future__ import annotations

# A planet at risk stays blocked this long from the moment its row is read. The row is read again
# every time the database changes, so the block lasts as long as the facts hold.
RAID_RISK_BLOCK_SECONDS: float = 30 * 86400.0
SPY_HIDDEN_COOLDOWN_SECONDS: float = 7 * 86400.0

_LIFTED_BY = "no raid until a newer clean spy report reads fleet and defence"
_RAID_RISK_MARKERS: tuple[str, ...] = (
    "hides the fleet and defence",
    "battle lost here",
)


def is_raid_risk_reason(reason: object) -> bool:
    """Return True when ``reason`` is a local `raid_risk` ATTACK block (distinct from server/bash blocks)."""
    low = str(reason or "").strip().lower()
    return any(tok in low for tok in _RAID_RISK_MARKERS)


def spy_cooldown_until_from_raid_risk(*, defence_hidden: bool, last_spy_ts: float) -> float:
    """Return SPY re-probe cooldown timestamp (7d from hidden report) independent of ATTACK blocking."""
    if defence_hidden and float(last_spy_ts) > 0.0:
        return round(float(last_spy_ts) + SPY_HIDDEN_COOLDOWN_SECONDS, 3)
    return 0.0


def raid_risk_reason(
    *,
    last_battle_lost: bool,
    last_battle_ts: float,
    last_battle_date: str,
    last_battle_met_defence: bool,
    defence_hidden: bool,
    last_spy_ts: float,
    shows_defence: bool,
) -> str:
    """Return why the target is not raided, or an empty string when nothing speaks against a raid.

    Any latest spy report that hides fleet or defence (`defence_hidden=True`) blocks `ATTACK`
    even if an earlier or subsequent battle won with zero losses (`last_battle_ts >= last_spy_ts`).
    Any lost battle (`last_battle_lost=True`) blocks `ATTACK` until a newer non-hidden spy report
    exists (`last_spy_ts > last_battle_ts and not defence_hidden`). `SPY` cooldowns are handled
    separately via `SPY_HIDDEN_COOLDOWN_SECONDS`.
    """
    _ = shows_defence
    day = f" on {last_battle_date}" if last_battle_date else ""
    if defence_hidden:
        if last_battle_lost:
            return (
                f"Battle lost here{day} and the latest spy report hides the fleet and defence "
                f"(probe shot down): {_LIFTED_BY}"
            )
        if last_battle_ts > 0.0 and last_battle_met_defence:
            return (
                f"The spy report hides the fleet and defence of this planet and the battle here{day} "
                f"destroyed defender units: {_LIFTED_BY}"
            )
        return f"The spy report hides the fleet and defence of this planet (probe shot down): {_LIFTED_BY}"
    if last_battle_lost:
        if last_spy_ts > last_battle_ts:
            return ""
        return f"Battle lost here{day} with no newer clean spy report: {_LIFTED_BY}"
    return ""


__all__ = [
    "RAID_RISK_BLOCK_SECONDS",
    "SPY_HIDDEN_COOLDOWN_SECONDS",
    "is_raid_risk_reason",
    "raid_risk_reason",
    "spy_cooldown_until_from_raid_risk",
]
