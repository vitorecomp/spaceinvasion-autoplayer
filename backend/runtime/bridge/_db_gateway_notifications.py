"""UI notification repository mixin for `RuntimeDatabaseGateway`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core.coords import normalize_coords
from backend.core.notifications import INFO_NOTIFICATION_TTL_SECONDS
from backend.runtime.bridge._db_gateway_common import _GatewayCore, notification_to_dict


class _NotificationsGatewayMixin(_GatewayCore):
    """Notification persistence, acknowledgement, and auto-soft-delete gateway methods."""

    def create_or_bump_notification(
        self,
        *,
        title: str,
        message: str,
        help_prompt: str = "",
        severity: str = "warning",
        category: str = "action_validation",
        action_kind: str = "",
        planet_coords: str = "",
        target_name: str = "",
        dedupe_key: str = "",
        details: Mapping[str, object] | None = None,
        status: str = "unread",
        requires_action: bool | None = None,
        dedupe_window_seconds: float | None = None,
        ts: float | None = None,
    ) -> dict[str, object]:
        """Create a notification or increment `occurrence_count` on a matching active key."""
        with self._store.repositories() as repos:
            rec = repos.notifications.create_or_bump(
                title=title,
                message=message,
                help_prompt=help_prompt,
                severity=severity,
                category=category,
                action_kind=action_kind,
                planet_coords=normalize_coords(planet_coords) if planet_coords.strip() else "",
                target_name=target_name,
                dedupe_key=dedupe_key,
                details=details,
                status=status,
                requires_action=requires_action,
                dedupe_window_seconds=dedupe_window_seconds,
                ts=ts,
            )
            self._record_tx_own_xids(repos)
        self._bump_change(telemetry=False, raid_targets=False)
        return notification_to_dict(rec)

    def get_notification(self, notification_id: int | str) -> dict[str, object] | None:
        """Fetch one notification by integer ID or `NTF-XXXX` code."""
        with self._store.repositories() as repos:
            rec = repos.notifications.get_by_id(notification_id)
        return notification_to_dict(rec) if rec is not None else None

    def get_notifications(
        self,
        *,
        status: str | None = None,
        categories: Sequence[str] | None = None,
        dedupe_keys: Sequence[str] | None = None,
        limit: int = 50,
    ) -> list[dict[str, object]]:
        """List persistent notifications ordered newest first."""
        with self._store.repositories() as repos:
            rows = repos.notifications.list_notifications(
                status=status,
                categories=categories,
                dedupe_keys=dedupe_keys,
                limit=limit,
            )
        return [notification_to_dict(r) for r in rows]

    def unread_notification_count(self) -> int:
        """Return count of unread UI notifications."""
        with self._store.repositories() as repos:
            return repos.notifications.unread_count()

    def acknowledge_notification(
        self,
        notification_id: int | str,
        *,
        status: str = "read",
        note: str | None = None,
        who: str | None = None,
        ts: float | None = None,
    ) -> dict[str, object] | None:
        """Mark one notification `read`, `dismissed`, or `unread` with optional `details.resolution`."""
        with self._store.repositories() as repos:
            rec = repos.notifications.acknowledge(notification_id, status=status, note=note, who=who, ts=ts)
            if rec is not None:
                self._record_tx_own_xids(repos)
        if rec is not None:
            self._bump_change(telemetry=False, raid_targets=False)
            return notification_to_dict(rec)
        return None

    def acknowledge_all_notifications(
        self,
        *,
        status: str = "read",
        scope: str = "unread",
        note: str | None = None,
        who: str | None = None,
        ts: float | None = None,
    ) -> int:
        """Acknowledge notifications in `scope` (`unread`, `read`, `all`) and return the updated count."""
        with self._store.repositories() as repos:
            cnt = repos.notifications.acknowledge_all(status=status, scope=scope, note=note, who=who, ts=ts)
            if cnt > 0:
                self._record_tx_own_xids(repos)
        if cnt > 0:
            self._bump_change(telemetry=False, raid_targets=False)
        return cnt

    def dismiss_notifications_by_ids(
        self,
        ids: Sequence[int],
        *,
        who: str = "bot",
        why: str = "Resolved",
        ts: float | None = None,
    ) -> int:
        """Soft-delete active notifications matching `ids` with structured `details.resolution`."""
        with self._store.repositories() as repos:
            cnt = repos.notifications.dismiss_by_ids(ids, who=who, why=why, ts=ts)
            if cnt > 0:
                self._record_tx_own_xids(repos)
        if cnt > 0:
            self._bump_change(telemetry=False, raid_targets=False)
        return cnt

    def dismiss_aborted_notifications(
        self,
        *,
        action_kind: str,
        planet_coords: str = "",
        who: str = "bot:executor",
        why: str = "Executed afterwards",
        ts: float | None = None,
    ) -> int:
        """Soft-delete active `action_aborted` rows matching `(action_kind, planet_coords)`."""
        with self._store.repositories() as repos:
            cnt = repos.notifications.dismiss_aborted(
                action_kind=action_kind,
                planet_coords=planet_coords,
                who=who,
                why=why,
                ts=ts,
            )
            if cnt > 0:
                self._record_tx_own_xids(repos)
        if cnt > 0:
            self._bump_change(telemetry=False, raid_targets=False)
        return cnt

    def dismiss_expired_info_notifications(
        self,
        *,
        now_ts: float | None = None,
        max_age_seconds: float = INFO_NOTIFICATION_TTL_SECONDS,
        who: str = "bot:info_ttl",
        why: str = "Auto-dismissed info notification after 24h",
    ) -> int:
        """Soft-delete active non-action `info` notifications older than `max_age_seconds`."""
        with self._store.repositories() as repos:
            cnt = repos.notifications.dismiss_expired_info(
                now_ts=now_ts,
                max_age_seconds=max_age_seconds,
                who=who,
                why=why,
            )
            if cnt > 0:
                self._record_tx_own_xids(repos)
        if cnt > 0:
            self._bump_change(telemetry=False, raid_targets=False)
        return cnt


__all__ = ["_NotificationsGatewayMixin"]
