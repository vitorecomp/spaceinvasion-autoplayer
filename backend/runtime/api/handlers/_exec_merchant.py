"""Guarded operator `merchant_trade` API command handler."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import time

from backend.core.merchant_status import is_merchant_window_closed
from backend.core.model import GameState, PlannedAction, Resources
from backend.parsing.trade import (
    TRADE_RES_ID_TO_KEY,
    TRADE_RES_LABELS,
    encode_merchant_target_id,
    parse_trade_resource_id,
)
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._helpers import sanitize_json_dict
from backend.runtime.bridge.merchant_status import get_merchant_public_status, get_merchant_status

_PROMOTED_MERCHANT_KEYS: tuple[str, ...] = (
    "planet_id",
    "expected_receive",
    "rates",
    "stocks",
    "key_present",
    "fee_detected",
    "given",
    "received",
    "verify_note",
)


@dataclass(frozen=True)
class MerchantTradeParams:
    """Parameters for `merchant_trade` (`dry_run=True` by default)."""

    planet_id: int = field(
        metadata={
            "bounds": FieldBounds(
                min_val=1,
                max_val=2**63 - 1,
                description="Target planet ID on which to inspect or execute the Merchant trade.",
            )
        }
    )
    from_resource: int | str = field(
        metadata={
            "alias": "from",
            "bounds": FieldBounds(
                description="Source resource to offer (1..4 or pig_iron/metal/kryptonite/spice).",
            ),
        }
    )
    to: int | str = field(
        metadata={
            "bounds": FieldBounds(
                description="Destination resource to receive (1..4 or pig_iron/metal/kryptonite/spice).",
            )
        }
    )
    amount: int = field(
        metadata={
            "bounds": FieldBounds(
                min_val=1,
                max_val=10**12,
                description="Integer units of the source resource to offer.",
            )
        }
    )
    dry_run: bool = True


def _cost_for_resource(res_key: str, amount: int) -> Resources:
    if res_key == "pig_iron":
        return Resources(pig_iron=amount)
    if res_key == "metal":
        return Resources(metal=amount)
    if res_key == "kryptonite":
        return Resources(kryptonite=amount)
    return Resources(spice=amount)


def _validate_resource_pair(raw_from: object, raw_to: object) -> tuple[int, int]:
    from_id = parse_trade_resource_id(raw_from)
    if from_id is None:
        raise ApiRequestError(
            "Command parameter 'from' must be 1..4 or pig_iron/metal/kryptonite/spice.",
            field="from",
        )
    to_id = parse_trade_resource_id(raw_to)
    if to_id is None:
        raise ApiRequestError(
            "Command parameter 'to' must be 1..4 or pig_iron/metal/kryptonite/spice.",
            field="to",
        )
    if from_id == to_id:
        raise ApiRequestError(
            "Command parameters 'from' and 'to' must refer to different resources.",
            field="to",
        )
    return from_id, to_id


def _build_merchant_action(
    bridge: BrowserBridgeFacade,
    state: GameState,
    *,
    planet_id: int,
    from_id: int,
    to_id: int,
    amount: int,
) -> PlannedAction:
    planet = bridge.ctx.resolve_planet(state, planet_id)
    from_key = TRADE_RES_ID_TO_KEY[from_id]
    from_lbl = TRADE_RES_LABELS[from_id]
    to_lbl = TRADE_RES_LABELS[to_id]
    return PlannedAction(
        priority="P1",
        kind="MERCHANT_TRADE",
        planet_id=planet.planet_id,
        planet_coords=planet.coords,
        target_id=encode_merchant_target_id(from_id, to_id),
        target_name=f"{from_lbl} -> {to_lbl}",
        target_level=amount,
        cost=_cost_for_resource(from_key, amount),
        reason=f"Operator merchant_trade {amount:,} {from_lbl} -> {to_lbl} at [{planet.coords}]",
        executable_now=True,
    )


def _build_cold_window_closed_response(
    bridge: BrowserBridgeFacade,
    *,
    planet_id: int,
    from_id: int,
    to_id: int,
    amount: int,
    dry_run: bool,
) -> dict[str, object]:
    from_key = TRADE_RES_ID_TO_KEY[from_id]
    from_lbl = TRADE_RES_LABELS[from_id]
    to_lbl = TRADE_RES_LABELS[to_id]
    planned = PlannedAction(
        priority="P1",
        kind="MERCHANT_TRADE",
        planet_id=planet_id,
        planet_coords="",
        target_id=encode_merchant_target_id(from_id, to_id),
        target_name=f"{from_lbl} -> {to_lbl}",
        target_level=amount,
        cost=_cost_for_resource(from_key, amount),
        reason=f"Operator merchant_trade {amount:,} {from_lbl} -> {to_lbl} on planet {planet_id}",
        executable_now=True,
    )
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "merchant_trade",
            "executed": False,
            "validated": False,
            "validation_error": "Merchant window closed",
            "dry_run": dry_run,
            "message": "Merchant window closed",
            "action": bridge.serialize_action(planned, None),
            "next_action": None,
            "inspection": {
                "window_closed": True,
                "planet_id": planet_id,
                "from": from_id,
                "from_key": from_key,
                "to": to_id,
                "to_key": TRADE_RES_ID_TO_KEY[to_id],
                "amount": amount,
            },
            "merchant_status": get_merchant_public_status(bridge.ctx),
        }
    )


def _cmd_merchant_trade(bridge: BrowserBridgeFacade, params: MerchantTradeParams) -> dict[str, object]:
    from_id, to_id = _validate_resource_pair(params.from_resource, params.to)

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        ctx = bridge.ctx
        if is_merchant_window_closed(get_merchant_status(ctx), now_ts=time.time()):
            if ctx.last_state is not None:
                planned_closed = _build_merchant_action(
                    bridge,
                    ctx.last_state,
                    planet_id=params.planet_id,
                    from_id=from_id,
                    to_id=to_id,
                    amount=params.amount,
                )
                return sanitize_json_dict(
                    bridge.execute_and_summarize_browser(
                        "merchant_trade",
                        None,
                        ctx.last_state,
                        planned_closed,
                        dry_run=params.dry_run,
                    )
                )
            return _build_cold_window_closed_response(
                bridge,
                planet_id=params.planet_id,
                from_id=from_id,
                to_id=to_id,
                amount=params.amount,
                dry_run=params.dry_run,
            )
        state = session.cached_or_fetch(
            include_buildings=False,
            include_research=False,
            include_shipyard=False,
            include_home=False,
        )
        planned = _build_merchant_action(
            bridge,
            state,
            planet_id=params.planet_id,
            from_id=from_id,
            to_id=to_id,
            amount=params.amount,
        )
        live_client = session.get_client()
        res_out = bridge.execute_and_summarize_browser(
            "merchant_trade",
            live_client,
            state,
            planned,
            dry_run=params.dry_run,
        )
        raw_insp = res_out.get("inspection")
        if isinstance(raw_insp, Mapping):
            for key in _PROMOTED_MERCHANT_KEYS:
                if key in raw_insp:
                    res_out[key] = raw_insp[key]
        return sanitize_json_dict(res_out)

    return run_browser_command(
        bridge,
        "merchant_trade",
        {
            "planet_id": params.planet_id,
            "from": from_id,
            "to": to_id,
            "amount": params.amount,
            "dry_run": params.dry_run,
        },
        _run,
    )


def register_merchant_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register guarded `merchant_trade` command on `registry`."""
    registry.command(
        "merchant_trade",
        needs_browser=True,
        mutates=True,
        summary=("Inspect (dry_run=true default) or execute one guarded Offer-mode Merchant trade on internalTrade."),
        params=MerchantTradeParams,
    )(_cmd_merchant_trade)


__all__ = ["MerchantTradeParams", "register_merchant_handlers"]
