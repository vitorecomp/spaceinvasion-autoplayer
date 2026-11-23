"""Non-browser `@command("ship_ledger")` handler returning Built & Lost ship history."""

from __future__ import annotations

from dataclasses import dataclass, field
import time

from backend.core.catalog import cap_json_int
from backend.core.model import GameState
from backend.db.queries import build_empty_ship_ledger
from backend.runtime.api.handlers._bridge_proto import BridgeApiFacade
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import FieldBounds
from backend.runtime.bridge._helpers import safe_api_int, sanitize_json_dict


@dataclass(frozen=True)
class ShipLedgerParams:
    """Parameters for querying Built, Combat-Lost, and Settled ship events."""

    limit: int = field(default=500, metadata={"bounds": FieldBounds(min_val=1, max_val=2000)})


def _collect_owned_ships(state: GameState | None) -> dict[str, int]:
    """Sum currently stationed ships across all colonies (integer-safe for huge counts)."""
    if state is None:
        return {}
    totals: dict[str, int] = {}
    for planet in state.planets:
        for sk, raw_qty in planet.ships.items():
            qty = max(0, safe_api_int(raw_qty, 0))
            if qty > 0:
                totals[sk] = cap_json_int(totals.get(sk, 0) + qty)
    return totals


def _handle_ship_ledger(bridge: BridgeApiFacade, params: ShipLedgerParams) -> dict[str, object]:
    """Return chronological Built, Lost, and Settled ship events plus per-hull totals."""
    now_ts = round(time.time(), 3)
    with bridge.ctx.intel_read_lock:
        state_snap = bridge.ctx.last_state
        db_snap = bridge.ctx.db
        own_nick = str(state_snap.nickname or "") if state_snap is not None else ""
        owned_ships = _collect_owned_ships(state_snap)

    if db_snap is not None:
        ledger = db_snap.get_ship_ledger(
            own_nickname=own_nick,
            owned_ships_by_key=owned_ships,
            limit=params.limit,
            now_ts=now_ts,
        )
    else:
        ledger = build_empty_ship_ledger(owned_ships_by_key=owned_ships)

    return sanitize_json_dict(
        {
            "ok": True,
            "command": "ship_ledger",
            **ledger,
        }
    )


def register_ship_ledger_handlers(registry: CommandRegistry[BridgeApiFacade]) -> None:
    """Register the non-browser `ship_ledger` command."""
    registry.command(
        "ship_ledger",
        needs_browser=False,
        mutates=False,
        summary="List chronological Built, Combat-Lost, and Settled ships with per-hull totals.",
        params=ShipLedgerParams,
    )(_handle_ship_ledger)


__all__ = ["ShipLedgerParams", "register_ship_ledger_handlers"]
