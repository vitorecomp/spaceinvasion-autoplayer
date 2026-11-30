"""SQLAlchemy 2.0 ORM repository for persistent UI notifications (`ui_notifications`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.orm import Session

from backend.core.notifications import (
    INFO_NOTIFICATION_TTL_SECONDS,
    extract_notification_resolution,
    merge_notification_details_requires_action,
    merge_notification_resolution,
    notification_requires_action,
    notification_severity_rank,
    strip_notification_resolution,
)
from backend.db.dto import NotificationRecord
from backend.db.models import UiNotification
from backend.db.repos._helpers import dumps_json, round_ts, sanitize_text
from backend.db.repos._notifications_bulk import (
    bulk_update_notification_status,
    dismiss_aborted_notifications,
    dismiss_expired_info_notifications,
    dismiss_notifications_by_ids,
)

_NOTIF_CODE_RE = re.compile(r"#?(?:(?:ntf|notif|notification)[-_:\s#]*)?0*(\d{1,18})", re.IGNORECASE | re.ASCII)
_VALID_SEVERITIES: frozenset[str] = frozenset({"critical", "error", "warning", "info"})
_VALID_CREATE_STATUSES: frozenset[str] = frozenset({"unread", "read"})
_VALID_ACK_STATUSES: frozenset[str] = frozenset({"read", "dismissed", "unread"})
_VALID_ACK_SCOPES: frozenset[str] = frozenset({"unread", "read", "all"})
_MAX_NOTIF_ID = 2**62


def format_notification_code(notification_id: int) -> str:
    """Format a notification ID as `NTF-XXXX`."""
    nid = max(0, int(notification_id))
    return f"NTF-{nid:04d}" if nid > 0 else "NTF-0000"


def parse_notification_id(raw: int | str | None) -> int | None:
    """Parse an integer ID or `NTF-XXXX` notification code into a positive ID."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if 0 < raw <= _MAX_NOTIF_ID else None
    cleaned = raw.strip()
    if not cleaned:
        return None
    match = _NOTIF_CODE_RE.fullmatch(cleaned)
    if not match:
        return None
    val = int(match.group(1))
    return val if 0 < val <= _MAX_NOTIF_ID else None


def _to_dto(row: UiNotification) -> NotificationRecord:
    return NotificationRecord(
        id=row.id,
        notification_code=format_notification_code(row.id),
        created_ts=float(row.created_ts),
        updated_ts=float(row.updated_ts),
        severity=row.severity,
        category=row.category,
        title=row.title,
        message=row.message,
        help_prompt=row.help_prompt,
        action_kind=row.action_kind,
        planet_coords=row.planet_coords,
        target_name=row.target_name,
        dedupe_key=row.dedupe_key,
        occurrence_count=max(1, int(row.occurrence_count)),
        status=row.status,
        acknowledged_ts=float(row.acknowledged_ts) if row.acknowledged_ts is not None else None,
        details_json=row.details_json,
        requires_action=notification_requires_action(row.category, details_json=row.details_json),
    )


class NotificationsRepository:
    """SQLAlchemy ORM repository over `ui_notifications` bound to an active `Session`."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def _find_dedupe_candidate(
        self,
        dedupe_key: str,
        *,
        now_ts: float,
        dedupe_window_seconds: float | None,
    ) -> UiNotification | None:
        if dedupe_window_seconds is not None and float(dedupe_window_seconds) > 0.0:
            cutoff_ts = now_ts - float(dedupe_window_seconds)
            stmt = (
                select(UiNotification)
                .where(
                    UiNotification.dedupe_key == dedupe_key,
                    UiNotification.status.in_(("unread", "read")),
                    UiNotification.updated_ts >= cutoff_ts,
                )
                .order_by(UiNotification.updated_ts.desc(), UiNotification.id.desc())
                .limit(1)
            )
            return self._session.execute(stmt).scalar_one_or_none()
        stmt = (
            select(UiNotification)
            .where(UiNotification.dedupe_key == dedupe_key, UiNotification.status == "unread")
            .order_by(UiNotification.id.desc())
            .limit(1)
        )
        return self._session.execute(stmt).scalar_one_or_none()

    def create_or_bump(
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
    ) -> NotificationRecord:
        """Create a notification or increment `occurrence_count` on a matching active key."""
        now_ts = round_ts(ts)
        sev_s = sanitize_text(severity or "warning").lower()
        if sev_s not in _VALID_SEVERITIES:
            sev_s = "warning"
        init_status = sanitize_text(status or "unread").strip().lower()
        if init_status not in _VALID_CREATE_STATUSES:
            init_status = "unread"
        cat_s = sanitize_text(category or "action_validation", 48)
        title_s = sanitize_text(title or "Action Needs Review", 180)
        msg_s = sanitize_text(message, 1000)
        help_s = sanitize_text(help_prompt, 1000)
        kind_s = sanitize_text(action_kind).upper()[:32]
        pcoords_s = sanitize_text(planet_coords, 32)
        tname_s = sanitize_text(target_name, 120)
        dkey_s = sanitize_text(dedupe_key or f"{cat_s}:{kind_s}:{pcoords_s}:{tname_s}:{title_s}", 180)
        det_json = dumps_json(merge_notification_details_requires_action(details, requires_action))

        existing = self._find_dedupe_candidate(
            dkey_s,
            now_ts=now_ts,
            dedupe_window_seconds=dedupe_window_seconds,
        )

        if existing is not None:
            old_rank = notification_severity_rank(existing.severity)
            new_rank = notification_severity_rank(sev_s)
            existing.updated_ts = now_ts
            if new_rank >= old_rank:
                existing.severity = sev_s
            if existing.status == "read" and new_rank > old_rank:
                existing.status = "unread"
                existing.acknowledged_ts = None
            existing.title = title_s
            existing.message = msg_s
            existing.help_prompt = help_s
            existing.occurrence_count = max(1, int(existing.occurrence_count)) + 1
            existing.details_json = det_json
            self._session.flush()
            return _to_dto(existing)

        created = UiNotification(
            created_ts=now_ts,
            updated_ts=now_ts,
            severity=sev_s,
            category=cat_s,
            title=title_s,
            message=msg_s,
            help_prompt=help_s,
            action_kind=kind_s,
            planet_coords=pcoords_s,
            target_name=tname_s,
            dedupe_key=dkey_s,
            occurrence_count=1,
            status=init_status,
            acknowledged_ts=now_ts if init_status == "read" else None,
            details_json=det_json,
        )
        self._session.add(created)
        self._session.flush()
        return _to_dto(created)

    def get_by_id(self, notification_id: int | str) -> NotificationRecord | None:
        """Fetch a single notification by integer ID or `NTF-XXXX` code."""
        nid = parse_notification_id(notification_id)
        if nid is None:
            return None
        row = self._session.get(UiNotification, nid)
        return _to_dto(row) if row is not None else None

    def list_notifications(
        self,
        *,
        status: str | None = None,
        categories: Sequence[str] | None = None,
        dedupe_keys: Sequence[str] | None = None,
        limit: int = 50,
    ) -> tuple[NotificationRecord, ...]:
        """List notifications ordered newest first (`updated_ts DESC, id DESC`)."""
        lim = max(1, min(500, int(limit)))
        st_norm = sanitize_text(status).strip().lower()
        if st_norm == "history":
            st_norm = "dismissed"
        stmt = select(UiNotification)
        if st_norm in ("unread", "read", "dismissed"):
            stmt = stmt.where(UiNotification.status == st_norm)
        elif st_norm == "active":
            stmt = stmt.where(UiNotification.status != "dismissed")
        cats = tuple(dict.fromkeys(c for raw in (categories or ()) if (c := sanitize_text(raw, 64).strip())))
        dkeys = tuple(dict.fromkeys(k for raw in (dedupe_keys or ()) if (k := sanitize_text(raw, 128).strip())))
        if cats and dkeys:
            stmt = stmt.where(or_(UiNotification.category.in_(cats), UiNotification.dedupe_key.in_(dkeys)))
        elif cats:
            stmt = stmt.where(UiNotification.category.in_(cats))
        elif dkeys:
            stmt = stmt.where(UiNotification.dedupe_key.in_(dkeys))
        stmt = stmt.order_by(UiNotification.updated_ts.desc(), UiNotification.id.desc()).limit(lim)
        rows = self._session.execute(stmt).scalars().all()
        return tuple(_to_dto(row) for row in rows)

    def unread_count(self) -> int:
        """Count unread notifications in SQL."""
        cnt = self._session.execute(
            select(func.count()).select_from(UiNotification).where(UiNotification.status == "unread")
        ).scalar_one()
        return int(cnt)

    def acknowledge(
        self,
        notification_id: int | str,
        *,
        status: str = "read",
        note: str | None = None,
        who: str | None = None,
        ts: float | None = None,
    ) -> NotificationRecord | None:
        """Update one notification status, `acknowledged_ts`, and optional `details.resolution`."""
        nid = parse_notification_id(notification_id)
        if nid is None:
            return None
        row = self._session.get(UiNotification, nid)
        if row is None:
            return None
        st_norm = sanitize_text(status or "read").strip().lower()
        if st_norm not in _VALID_ACK_STATUSES:
            st_norm = "read"
        now_ts = round_ts(ts)
        ack_ts = None if st_norm == "unread" else now_ts
        clean_note = sanitize_text(note, 500).strip() if note is not None else ""
        clean_who = sanitize_text(who, 64).strip() if who is not None else ""
        resolver = clean_who or "operator"
        if clean_note:
            row.details_json = dumps_json(
                merge_notification_resolution(row.details_json, who=resolver, why=clean_note, when=now_ts)
            )
        elif st_norm == "dismissed" and extract_notification_resolution(row.details_json) is None:
            row.details_json = dumps_json(
                merge_notification_resolution(row.details_json, who=resolver, why="Dismissed by operator", when=now_ts)
            )
        elif st_norm == "unread":
            row.details_json = dumps_json(strip_notification_resolution(row.details_json))
        row.status = st_norm
        row.acknowledged_ts = ack_ts
        self._session.flush()
        return _to_dto(row)

    def acknowledge_all(
        self,
        *,
        status: str = "read",
        scope: str = "unread",
        note: str | None = None,
        who: str | None = None,
        ts: float | None = None,
    ) -> int:
        """Mark notifications in `scope` (`unread`, `read`, `all`) as `read` or `dismissed`."""
        st_norm = sanitize_text(status or "read").strip().lower()
        if st_norm not in ("read", "dismissed"):
            st_norm = "read"
        scope_norm = sanitize_text(scope or "unread").strip().lower()
        if scope_norm not in _VALID_ACK_SCOPES:
            scope_norm = "unread"
        now_ts = round_ts(ts)
        clean_note = sanitize_text(note, 500).strip() if note is not None else ""
        clean_who = sanitize_text(who, 64).strip() if who is not None else ""
        resolver = clean_who or "operator"
        if scope_norm == "unread":
            clauses: list[ColumnElement[bool]] = [UiNotification.status == "unread"]
        elif scope_norm == "read":
            if st_norm == "read" and not clean_note:
                return 0
            clauses = [UiNotification.status == "read"]
        else:
            clauses = (
                [UiNotification.status == "unread"]
                if (st_norm == "read" and not clean_note)
                else [UiNotification.status.in_(("unread", "read"))]
            )
        why_txt: str | None = clean_note or (f"Bulk dismissed ({scope_norm})" if st_norm == "dismissed" else None)
        return bulk_update_notification_status(
            self._session,
            clauses,
            status=st_norm,
            now_ts=now_ts,
            resolution_who=resolver if why_txt is not None else None,
            resolution_why=why_txt,
            preserve_existing_resolution=(not clean_note and st_norm == "dismissed"),
        )

    def dismiss_by_ids(
        self,
        ids: Sequence[int],
        *,
        who: str = "bot",
        why: str = "Resolved",
        ts: float | None = None,
    ) -> int:
        """Soft-delete active notifications matching `ids` with `details.resolution` (never hard delete)."""
        return dismiss_notifications_by_ids(self._session, ids, who=who, why=why, ts=ts)

    def dismiss_aborted(
        self,
        *,
        action_kind: str,
        planet_coords: str = "",
        who: str = "bot:executor",
        why: str = "Executed afterwards",
        ts: float | None = None,
    ) -> int:
        """Soft-delete active `action_aborted` rows matching `(action_kind, planet_coords)`."""
        return dismiss_aborted_notifications(
            self._session,
            action_kind=action_kind,
            planet_coords=planet_coords,
            who=who,
            why=why,
            ts=ts,
        )

    def dismiss_expired_info(
        self,
        *,
        now_ts: float | None = None,
        max_age_seconds: float = INFO_NOTIFICATION_TTL_SECONDS,
        who: str = "bot:info_ttl",
        why: str = "Auto-dismissed info notification after 24h",
    ) -> int:
        """Soft-delete active non-action `info` notifications older than `max_age_seconds`."""
        return dismiss_expired_info_notifications(
            self._session,
            now_ts=now_ts,
            max_age_seconds=max_age_seconds,
            who=who,
            why=why,
        )


__all__ = [
    "NotificationsRepository",
    "format_notification_code",
    "parse_notification_id",
]
