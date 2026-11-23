"""Transmitter and Building Upgrade delegation mixin for `LedgerTelemetryService`."""

from __future__ import annotations

from collections.abc import Mapping

from backend.runtime.bridge import (
    _ledgers_building_upgrades as _bu,
)
from backend.runtime.bridge import (
    _ledgers_transmitter as _tx,
)
from backend.runtime.bridge._context import BridgeContext


class _LedgersTxBuMixin:
    """Mixin keeping `ledgers.py` concise while preserving its exact public surface."""

    _ctx: BridgeContext

    def get_transmitter_status_locked(self, *, now_ts: float | None = None) -> dict[str, object]:
        return _tx.get_transmitter_status(self._ctx, now_ts=now_ts)

    def get_building_upgrade_status_locked(self, *, now_ts: float | None = None) -> dict[str, object]:
        return _bu.get_building_upgrade_status(self._ctx, now_ts=now_ts)

    def record_building_upgrades_observed_locked(
        self,
        upgrades: Mapping[str, object] | Mapping[int, dict[str, object]],
        *,
        ts: float | None = None,
    ) -> dict[str, object]:
        return _bu.record_building_upgrades_observed(self._ctx, upgrades, ts=ts)

    def record_building_upgrade_attempt_locked(
        self,
        *,
        succeeded: bool,
        building_id: int | None = None,
        reason: str = "",
        upgrades: Mapping[str, object] | Mapping[int, dict[str, object]] | None = None,
        ts: float | None = None,
    ) -> dict[str, object]:
        return _bu.record_building_upgrade_attempt(
            self._ctx,
            succeeded=succeeded,
            building_id=building_id,
            reason=reason,
            upgrades=upgrades,
            ts=ts,
        )

    def record_transmitter_state_locked(
        self,
        *,
        activated: bool,
        free_spins_remaining: int | None = None,
        reward: str = "",
        daily_bonus_checked: bool | None = None,
        daily_bonus_collected: bool | None = None,
        daily_bonus_available: bool | None = None,
        ts: float | None = None,
    ) -> dict[str, object]:
        return _tx.record_transmitter_state(
            self._ctx,
            activated=activated,
            free_spins_remaining=free_spins_remaining,
            reward=reward,
            daily_bonus_checked=daily_bonus_checked,
            daily_bonus_collected=daily_bonus_collected,
            daily_bonus_available=daily_bonus_available,
            ts=ts,
        )

    def note_daily_login_bonus_seen_locked(self, present: bool, *, ts: float | None = None) -> dict[str, object]:
        return _tx.note_daily_login_bonus_seen(self._ctx, present, ts=ts)

    def note_transmitter_activation_locked(
        self,
        *,
        reward: str = "",
        free_spins: int | None = None,
        daily_bonus_collected: bool = False,
        activated: bool = True,
        daily_bonus_checked: bool = True,
        ts: float | None = None,
    ) -> dict[str, object]:
        return _tx.record_transmitter_state(
            self._ctx,
            activated=activated,
            free_spins_remaining=free_spins,
            reward=reward,
            daily_bonus_checked=daily_bonus_checked,
            daily_bonus_collected=daily_bonus_collected,
            daily_bonus_available=False,
            ts=ts,
        )
