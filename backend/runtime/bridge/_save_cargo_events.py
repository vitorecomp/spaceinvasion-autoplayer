"""`escape_left_behind` telemetry: what a P0 escape from the hub could not lift (`save-cargo`, #776(2))."""

from __future__ import annotations

from collections.abc import Mapping
import logging

from backend.core.coercion import coerce_int
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import resolve_starbase_hub_planet_id
from backend.core.model import GameState
from backend.core.standing_save import is_standing_save_reason
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.session.executor import ExecutionResult

_LOGGER = logging.getLogger(__name__)
_RES_KEYS: tuple[str, ...] = ("pig_iron", "metal", "kryptonite", "spice")


def _int_map(raw: object) -> dict[str, int]:
    src = raw if isinstance(raw, Mapping) else {}
    return {k: max(0, coerce_int(src.get(k, 0), 0)) for k in _RES_KEYS}


def build_escape_left_behind_details(state: GameState, res: ExecutionResult) -> dict[str, object] | None:
    """Per-resource stock left on the hub after a live P0 escape packed its hold; ``None`` if not applicable."""
    act = res.action
    if not (res.executed and not res.dry_run and act.kind == "ESCAPE_FLIGHT"):
        return None
    if is_standing_save_reason(act.reason):
        return None
    hub_id = resolve_starbase_hub_planet_id(state)
    pid = coerce_int(act.planet_id, 0)
    if hub_id is None or pid != int(hub_id):
        return None
    det = res.details if isinstance(res.details, Mapping) else {}
    esc = det.get("escape_cargo")
    esc_map: Mapping[str, object] = esc if isinstance(esc, Mapping) else {}
    cargo = _int_map(esc_map.get("cargo"))
    stock = _int_map(esc_map.get("stock_before"))
    if not any(stock.values()):
        planet = next((p for p in state.planets if int(p.planet_id) == pid), None)
        if planet is not None:
            stock = _int_map(
                {
                    "pig_iron": planet.resources.pig_iron,
                    "metal": planet.resources.metal,
                    "kryptonite": planet.resources.kryptonite,
                    "spice": planet.resources.spice,
                }
            )
    fuel = max(0, coerce_int(esc_map.get("fuel", 0), 0))
    left = {k: max(0, stock[k] - cargo[k] - (fuel if k == "spice" else 0)) for k in _RES_KEYS}
    return {
        "planet_id": pid,
        "planet_coords": normalize_coords(str(act.planet_coords or "")) or None,
        "left_behind": left,
        "left_behind_mks": left["metal"] + left["kryptonite"] + left["spice"],
        "cargo": cargo,
        "stock_before": stock,
        "capacity": max(0, coerce_int(esc_map.get("capacity", 0), 0)),
        "fuel": fuel,
    }


def record_escape_left_behind(
    ctx: BridgeContext,
    state: GameState,
    res: ExecutionResult,
    *,
    now_ts: float | None = None,
) -> None:
    """Append one `escape_left_behind` row per live P0 escape from the hub (counting the uncovered tail)."""
    details = build_escape_left_behind_details(state, res)
    if details is None:
        return
    left = details["left_behind"]
    left_map = left if isinstance(left, Mapping) else {}
    msg = (
        f"Hub escape left behind M={left_map.get('metal', 0):,} K={left_map.get('kryptonite', 0):,} "
        f"S={left_map.get('spice', 0):,} Pig={left_map.get('pig_iron', 0):,}"
    )
    eff_ts = resolve_bridge_now_wall(ctx, state, now_ts)
    try:
        from backend.runtime.bridge._ledgers_plan_eval import record_runtime_event

        record_runtime_event(ctx, "escape_left_behind", source="save_cargo", message=msg, details=details, ts=eff_ts)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to record escape_left_behind runtime event", exc_info=True)


__all__ = ["build_escape_left_behind_details", "record_escape_left_behind"]
