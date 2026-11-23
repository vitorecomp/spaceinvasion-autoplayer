"""Daily free Building Upgrade slot telemetry helpers."""

from __future__ import annotations

from collections.abc import Mapping
import time

from backend.runtime.bridge._building_upgrade_common import (
    build_building_upgrade_attempt_payload,
    build_building_upgrade_observed_payload,
    build_building_upgrade_status,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float


def get_building_upgrade_status(ctx: BridgeContext, *, now_ts: float | None = None) -> dict[str, object]:
    """Return free Building Upgrade slot telemetry and daily attempt status."""
    eff_now = safe_api_float(now_ts, time.time()) if now_ts is not None else time.time()
    if ctx.db is not None:
        return dict(ctx.db.get_building_upgrade_status(now_ts=eff_now))
    return build_building_upgrade_status(ctx.building_upgrade_state_mem, now_ts=eff_now)


def record_building_upgrades_observed(
    ctx: BridgeContext,
    upgrades: Mapping[str, object] | Mapping[int, dict[str, object]],
    *,
    ts: float | None = None,
) -> dict[str, object]:
    """Persist freshly parsed `internalEconomy` building upgrade slots into DB or memory."""
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    if ctx.db is not None:
        return dict(ctx.db.record_building_upgrades_observed(upgrades, ts=eff_now))
    _, payload = build_building_upgrade_observed_payload(ctx.building_upgrade_state_mem, upgrades, ts=eff_now)
    ctx.building_upgrade_state_mem.clear()
    ctx.building_upgrade_state_mem.update(payload)
    return build_building_upgrade_status(ctx.building_upgrade_state_mem, now_ts=eff_now)


def record_building_upgrade_attempt(
    ctx: BridgeContext,
    *,
    succeeded: bool,
    building_id: int | None = None,
    reason: str = "",
    upgrades: Mapping[str, object] | Mapping[int, dict[str, object]] | None = None,
    ts: float | None = None,
) -> dict[str, object]:
    """Persist an `ACTIVATE_BUILDING_UPGRADE` execution outcome into DB or memory."""
    eff_now = round(safe_api_float(ts, time.time()) if ts is not None else time.time(), 3)
    if ctx.db is not None:
        return dict(
            ctx.db.record_building_upgrade_attempt(
                succeeded=succeeded,
                building_id=building_id,
                reason=reason,
                upgrades=upgrades,
                ts=eff_now,
            )
        )
    _, payload = build_building_upgrade_attempt_payload(
        ctx.building_upgrade_state_mem,
        succeeded=succeeded,
        building_id=building_id,
        reason=reason,
        upgrades=upgrades,
        ts=eff_now,
    )
    ctx.building_upgrade_state_mem.clear()
    ctx.building_upgrade_state_mem.update(payload)
    return build_building_upgrade_status(ctx.building_upgrade_state_mem, now_ts=eff_now)
