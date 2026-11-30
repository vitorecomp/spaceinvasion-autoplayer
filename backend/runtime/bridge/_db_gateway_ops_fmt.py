"""Pure DTO-to-dict serializers shared by `_OpsGatewayMixin`."""

from __future__ import annotations

from collections.abc import Sequence

from backend.core.catalog import cap_json_int
from backend.db.dto import (
    AiPlannerRunRecord,
    ConfigOptimizerActiveRecord,
    ConfigOptimizerRunRecord,
    FieldConflictPromptRecord,
    ManualQueueRecord,
)
from backend.db.queries import ColonyAttemptsSummary
from backend.db.repos import GameMessageInput, normalize_floors
from backend.parsing.models import InboxMessage
from backend.runtime.bridge._db_gateway_common import _clean_str, _loads_dict


def _queue_item_to_dict(rec: ManualQueueRecord) -> dict[str, object]:
    return {
        "id": cap_json_int(rec.id),
        "created_ts": rec.created_ts,
        "updated_ts": rec.updated_ts,
        "status": rec.status,
        "priority": rec.priority,
        "sort_rank": cap_json_int(rec.sort_rank),
        "kind": rec.kind,
        "planet_id": cap_json_int(rec.planet_id),
        "planet_coords": rec.planet_coords,
        "target_id": cap_json_int(rec.target_id) if rec.target_id is not None else None,
        "target_name": rec.target_name,
        "target_coords": rec.target_coords,
        "target_level": cap_json_int(rec.target_level) if rec.target_level is not None else None,
        "note": rec.note,
        "completed_ts": rec.completed_ts,
        "canceled_ts": rec.canceled_ts,
        "result_message": rec.result_message,
    }


def _active_co_to_dict(rec: ConfigOptimizerActiveRecord) -> dict[str, object]:
    return {
        "run_id": cap_json_int(rec.run_id) if rec.run_id is not None else None,
        "updated_ts": rec.updated_ts,
        "params": _loads_dict(rec.params_json),
        "reserved_floors": normalize_floors(_loads_dict(rec.reserved_floors_json)),
        "result": _loads_dict(rec.result_json),
    }


def _cfg_run_to_dict(rec: ConfigOptimizerRunRecord, *, include_result: bool = False) -> dict[str, object]:
    out: dict[str, object] = {
        "id": cap_json_int(rec.id),
        "created_ts": rec.created_ts,
        "trigger_source": rec.trigger_source,
        "elapsed_ms": rec.elapsed_ms,
        "target_ship_key": rec.target_ship_key,
        "ships_per_month": rec.ships_per_month,
        "limiting_factor": rec.limiting_factor,
        "params": _loads_dict(rec.params_json),
        "reserved_floors": normalize_floors(_loads_dict(rec.reserved_floors_json)),
    }
    if include_result:
        out["result"] = _loads_dict(rec.result_json)
    return out


def _ai_run_to_dict(rec: AiPlannerRunRecord) -> dict[str, object]:
    return {
        "id": cap_json_int(rec.id),
        "created_ts": rec.created_ts,
        "config_run_id": cap_json_int(rec.config_run_id) if rec.config_run_id is not None else None,
        "trigger_source": rec.trigger_source,
        "elapsed_ms": rec.elapsed_ms,
        "reward_weeks": cap_json_int(rec.reward_weeks),
        "weekly_discount": rec.weekly_discount,
        "discounted_reward_spice_eq": rec.discounted_reward_spice_eq,
        "total_net_spice_eq": rec.total_net_spice_eq,
        "actions_count": cap_json_int(rec.actions_count),
        "params": _loads_dict(rec.params_json),
        "summary": _loads_dict(rec.summary_json),
    }


def _conflict_to_dict(rec: FieldConflictPromptRecord) -> dict[str, object]:
    return {
        "conflict_key": rec.conflict_key,
        "planet_id": cap_json_int(rec.planet_id),
        "planet_coords": rec.planet_coords,
        "blocked_building_key": rec.blocked_building_key,
        "blocked_target_level": cap_json_int(rec.blocked_target_level),
        "candidate_building_key": rec.candidate_building_key,
        "candidate_level": cap_json_int(rec.candidate_level),
        "status": rec.status,
        "decision": rec.decision,
        "created_ts": rec.created_ts,
        "resolved_ts": rec.resolved_ts,
        "detail": _loads_dict(rec.detail_json),
    }


def _colony_attempts_summary_to_dict(s: ColonyAttemptsSummary) -> dict[str, object]:
    return {
        "total_events": cap_json_int(s.total_events),
        "unique_coords_tried": cap_json_int(s.unique_coords_tried),
        "dispatched_count": cap_json_int(s.dispatched_count),
        "deleted_undersized_count": cap_json_int(s.deleted_undersized_count),
        "kept_count": cap_json_int(s.kept_count),
        "failed_count": cap_json_int(s.failed_count),
        "by_coords": {
            nc: {
                "coords": it.coords,
                "attempts_count": cap_json_int(it.attempts_count),
                "events_count": cap_json_int(it.events_count),
                "dispatched_count": cap_json_int(it.dispatched_count),
                "deleted_count": cap_json_int(it.deleted_count),
                "kept_count": cap_json_int(it.kept_count),
                "failed_count": cap_json_int(it.failed_count),
                "last_event_type": it.last_event_type,
                "last_fields_rolled": cap_json_int(it.last_fields_rolled)
                if it.last_fields_rolled is not None
                else None,
                "last_temperature": cap_json_int(it.last_temperature) if it.last_temperature is not None else None,
                "last_origin_coords": it.last_origin_coords,
                "last_status_message": it.last_status_message,
                "last_ts": it.last_ts,
            }
            for nc, it in s.by_coords.items()
        },
    }


def _build_game_message_inputs(
    messages: Sequence[InboxMessage],
) -> tuple[dict[str, InboxMessage], list[GameMessageInput]]:
    by_uid: dict[str, InboxMessage] = {}
    inputs: list[GameMessageInput] = []
    for m in messages:
        uid = _clean_str(m.msg_uid, 120).strip()
        if uid and uid not in by_uid:
            by_uid[uid] = m
        inputs.append(
            GameMessageInput(
                msg_uid=m.msg_uid,
                server_msg_id=m.server_msg_id,
                folder_type=m.folder_type,
                category=m.category,
                msg_date_text=m.msg_date_text,
                sender=m.sender,
                subject=m.subject,
                coords=m.coords,
                body_text=m.body_text,
                raw_html=m.raw_html,
                parsed_data=m.parsed_data,
            )
        )
    return by_uid, inputs


__all__ = [
    "_active_co_to_dict",
    "_ai_run_to_dict",
    "_build_game_message_inputs",
    "_cfg_run_to_dict",
    "_colony_attempts_summary_to_dict",
    "_conflict_to_dict",
    "_queue_item_to_dict",
]
