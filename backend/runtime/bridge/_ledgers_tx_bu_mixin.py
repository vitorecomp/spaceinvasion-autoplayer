"""Transmitter and Building Upgrade delegation mixin for `LedgerTelemetryService`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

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
        activation_count: int = 1,
        free_spins_remaining: int | None = None,
        reward: str = "",
        latest_reward_day: str = "",
        history_entries: Sequence[tuple[str, str, int | None]] | None = None,
        history_rows: Sequence[tuple[str, float, str, str, bool]] | None = None,
        prizes: Sequence[str] | None = None,
        daily_bonus_checked: bool | None = None,
        daily_bonus_collected: bool | None = None,
        daily_bonus_available: bool | None = None,
        login_streak_day: int | None = None,
        yield_multiplier: int | None = None,
        expiry_ts: float | None = None,
        untracked_jump_added: int = 0,
        untracked_gift_pool_spins: int | None = None,
        untracked_gift_pool_src_id: int | None = None,
        gift_pool_note: str | None = None,
        ts: float | None = None,
    ) -> dict[str, object]:
        return _tx.record_transmitter_state(
            self._ctx,
            activated=activated,
            activation_count=activation_count,
            free_spins_remaining=free_spins_remaining,
            reward=reward,
            latest_reward_day=latest_reward_day,
            history_entries=history_entries,
            history_rows=history_rows,
            prizes=prizes,
            daily_bonus_checked=daily_bonus_checked,
            daily_bonus_collected=daily_bonus_collected,
            daily_bonus_available=daily_bonus_available,
            login_streak_day=login_streak_day,
            yield_multiplier=yield_multiplier,
            expiry_ts=expiry_ts,
            untracked_jump_added=untracked_jump_added,
            untracked_gift_pool_spins=untracked_gift_pool_spins,
            untracked_gift_pool_src_id=untracked_gift_pool_src_id,
            gift_pool_note=gift_pool_note,
            ts=ts,
        )

    def add_transmitter_hold_reserve_spins_locked(
        self,
        added_spins: int,
        *,
        expiry_ts: float | None = None,
        ts: float | None = None,
        source: str = "claim",
    ) -> dict[str, object]:
        _ = source
        return _tx.add_transmitter_hold_reserve_spins(self._ctx, added_spins, expiry_ts=expiry_ts, ts=ts)

    def note_daily_login_bonus_seen_locked(
        self,
        present: bool,
        *,
        daily_info: Mapping[str, object] | None = None,
        login_streak_day: int | None = None,
        yield_multiplier: int | None = None,
        ts: float | None = None,
    ) -> dict[str, object]:
        return _tx.note_daily_login_bonus_seen(
            self._ctx,
            present,
            daily_info=daily_info,
            login_streak_day=login_streak_day,
            yield_multiplier=yield_multiplier,
            ts=ts,
        )

    def note_transmitter_activation_locked(
        self,
        *,
        reward: str = "",
        free_spins: int | None = None,
        daily_bonus_collected: bool = False,
        activated: bool = True,
        daily_bonus_checked: bool = True,
        login_streak_day: int | None = None,
        yield_multiplier: int | None = None,
        expiry_ts: float | None = None,
        untracked_jump_added: int = 0,
        untracked_gift_pool_spins: int | None = None,
        untracked_gift_pool_src_id: int | None = None,
        gift_pool_note: str | None = None,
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
            login_streak_day=login_streak_day,
            yield_multiplier=yield_multiplier,
            expiry_ts=expiry_ts,
            untracked_jump_added=untracked_jump_added,
            untracked_gift_pool_spins=untracked_gift_pool_spins,
            untracked_gift_pool_src_id=untracked_gift_pool_src_id,
            gift_pool_note=gift_pool_note,
            ts=ts,
        )
