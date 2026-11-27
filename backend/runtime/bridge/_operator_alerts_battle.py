"""Defense battle report operator phone alert helpers (delegating to ``_loss_alert``)."""

from __future__ import annotations

from backend.core.model import GameState
from backend.parsing import InboxMessage
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._hostile_lifecycle import WatchedAttackRecord
from backend.runtime.bridge._loss_alert import notify_defense_battle_loss_report


def notify_defense_battle_report(
    ctx: BridgeContext,
    *,
    msg: InboxMessage,
    defense_coords: str,
    state: GameState | None = None,
    now_ts: float | None = None,
    matched_attack: WatchedAttackRecord | None = None,
) -> int:
    """Record ``attack_loss`` event/notification and dispatch a ``low``-priority alert when due."""
    return notify_defense_battle_loss_report(
        ctx,
        msg=msg,
        defense_coords=defense_coords,
        state=state,
        now_ts=now_ts,
        matched_attack=matched_attack,
    )


__all__ = ["notify_defense_battle_report"]
