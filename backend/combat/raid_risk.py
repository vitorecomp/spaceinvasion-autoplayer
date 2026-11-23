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

_LIFTED_BY = "no raid until a report names them or a battle here is won"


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

    `last_battle_ts` is zero for a target that was never fought. A battle is lost when it was not won
    or cost a ship, and it met a defence when the defender lost units. `shows_defence` says that the
    target's row names a fleet or a defence, and `defence_hidden` that its last spy report read neither.

    A lost battle blocks a target whose row names no fleet and no defence: the row is wrong, and the
    next fleet would be picked on the same wrong row. A report made after the battle that read both
    lifts the block. A lost battle does not block a target whose row names its defence; the combat
    simulator decides there, as it did before this rule.

    A report that hides the defence blocks a target until a battle there is won with nothing destroyed
    on either side: only that shows there was nothing to shoot at the transports. A battle that
    destroyed defender units was won by combat hulls, which the next raid would not bring.
    """
    day = f" on {last_battle_date}" if last_battle_date else ""
    if last_battle_lost:
        read_since = last_spy_ts > last_battle_ts and not defence_hidden
        if shows_defence or read_since:
            return ""
        return f"Battle lost here{day} and the spy report shows no fleet and no defence: {_LIFTED_BY}"
    if not defence_hidden:
        return ""
    if last_battle_ts <= 0.0:
        return f"The spy report hides the fleet and defence of this planet (probe shot down): {_LIFTED_BY}"
    if last_battle_met_defence:
        return (
            f"The spy report hides the fleet and defence of this planet and the battle here{day} "
            f"destroyed defender units: {_LIFTED_BY} with nothing destroyed"
        )
    return ""


__all__ = ["RAID_RISK_BLOCK_SECONDS", "raid_risk_reason"]
