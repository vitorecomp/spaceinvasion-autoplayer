"""Bulk PostgreSQL soft-delete (`dismissed`) and resolution-metadata helpers for `ui_notifications`."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import ColumnElement, case, cast, func, literal, text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from backend.core.notifications import (
    ACTION_REQUIRED_CATEGORIES,
    INFO_NOTIFICATION_TTL_SECONDS,
    merge_notification_resolution,
)
from backend.db.models import UiNotification
from backend.db.repos._helpers import affected_rows, coord_query_variants, dumps_json, round_ts, sanitize_text


def bulk_update_notification_status(
    session: Session,
    clauses: Sequence[ColumnElement[bool]],
    *,
    status: str,
    now_ts: float,
    resolution_who: str | None = None,
    resolution_why: str | None = None,
    preserve_existing_resolution: bool = False,
) -> int:
    """Update status/acknowledged_ts and optionally merge `details.resolution` in one SQL statement."""
    values: dict[object, object] = {"status": status, "acknowledged_ts": now_ts}
    if resolution_why is not None:
        patch = dumps_json(
            merge_notification_resolution(
                None,
                who=sanitize_text(resolution_who or "bot", 64).strip() or "bot",
                why=sanitize_text(resolution_why, 500).strip() or "Resolved",
                when=now_ts,
            )
        )
        jsonb_col = func.coalesce(cast(UiNotification.details_json, JSONB), text("'{}'::jsonb"))
        merged_col = jsonb_col.op("||")(cast(literal(patch), JSONB))
        if preserve_existing_resolution:
            has_obj_res = func.coalesce(func.jsonb_typeof(jsonb_col.op("->")("resolution")), "") == "object"
            values["details_json"] = case((has_obj_res, jsonb_col), else_=merged_col)
        else:
            values["details_json"] = merged_col
    res = session.execute(update(UiNotification).where(*clauses).values(values))
    return affected_rows(res)


def dismiss_notifications_by_ids(
    session: Session,
    ids: Sequence[int],
    *,
    who: str = "bot",
    why: str = "Resolved",
    ts: float | None = None,
) -> int:
    """Soft-delete active notifications matching `ids` with `details.resolution` (never hard delete)."""
    clean_ids = sorted({int(nid) for nid in ids if isinstance(nid, int) and not isinstance(nid, bool) and nid > 0})
    if not clean_ids:
        return 0
    return bulk_update_notification_status(
        session,
        [UiNotification.id.in_(clean_ids), UiNotification.status.in_(("unread", "read"))],
        status="dismissed",
        now_ts=round_ts(ts),
        resolution_who=who,
        resolution_why=why,
    )


def dismiss_aborted_notifications(
    session: Session,
    *,
    action_kind: str,
    planet_coords: str = "",
    who: str = "bot:executor",
    why: str = "Executed afterwards",
    ts: float | None = None,
) -> int:
    """Soft-delete active `action_aborted` rows matching `(action_kind, planet_coords)`."""
    kind_u = sanitize_text(action_kind).strip().upper()[:32]
    if not kind_u:
        return 0
    variants = coord_query_variants(str(planet_coords or ""))
    coord_clause: ColumnElement[bool] = (
        UiNotification.planet_coords.in_(variants) if variants else (UiNotification.planet_coords == "")
    )
    return bulk_update_notification_status(
        session,
        [
            UiNotification.category == "action_aborted",
            func.upper(UiNotification.action_kind) == kind_u,
            coord_clause,
            UiNotification.status.in_(("unread", "read")),
        ],
        status="dismissed",
        now_ts=round_ts(ts),
        resolution_who=who,
        resolution_why=why,
    )


def dismiss_expired_info_notifications(
    session: Session,
    *,
    now_ts: float | None = None,
    max_age_seconds: float = INFO_NOTIFICATION_TTL_SECONDS,
    who: str = "bot:info_ttl",
    why: str = "Auto-dismissed info notification after 24h",
) -> int:
    """Soft-delete active non-action `info` notifications older than `max_age_seconds`."""
    eff_now = round_ts(now_ts)
    cutoff_ts = round_ts(eff_now - max(60.0, float(max_age_seconds)))
    req_act_text = cast(UiNotification.details_json, JSONB).op("->>")("requires_action")
    return bulk_update_notification_status(
        session,
        [
            UiNotification.severity == "info",
            UiNotification.status.in_(("unread", "read")),
            UiNotification.category.notin_(tuple(ACTION_REQUIRED_CATEGORIES)),
            func.coalesce(req_act_text, "") != "true",
            UiNotification.updated_ts <= cutoff_ts,
        ],
        status="dismissed",
        now_ts=eff_now,
        resolution_who=who,
        resolution_why=why,
    )


__all__ = [
    "bulk_update_notification_status",
    "dismiss_aborted_notifications",
    "dismiss_expired_info_notifications",
    "dismiss_notifications_by_ids",
]
