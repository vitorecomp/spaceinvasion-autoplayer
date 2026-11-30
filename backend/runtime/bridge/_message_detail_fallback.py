"""Failed-expand counter persistence and missing-detail fallback ingestion for inbox messages."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
import threading
from typing import Protocol, runtime_checkable
from weakref import WeakKeyDictionary

from backend.core.battle_loot_fallback import (
    DETAIL_EXPAND_MAX_FAILURES,
    format_detail_missing_note,
    split_spice_eq_into_resources,
)
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.parsing.inbox import inbox_message_requires_detail
from backend.parsing.models import InboxMessage, JsonValue
from backend.runtime.bridge._context import BridgeContext
from backend.session.client import GameBrowserClient
from backend.session.client._messages_plan import plan_message_expansions

DETAIL_EXPAND_FAILURES_STATE_KEY: str = "detail_expand_failures"
_MAX_TRACKED_FAIL_IDS: int = 500
_FAIL_LOCK = threading.Lock()
_FAIL_BY_CTX: WeakKeyDictionary[BridgeContext, dict[str, int]] = WeakKeyDictionary()


@runtime_checkable
class _HasExpandFetchCount(Protocol):
    @property
    def last_expand_fetch_count(self) -> int: ...


@runtime_checkable
class _HasAttemptedExpandIds(Protocol):
    @property
    def last_expand_attempted_server_msg_ids(self) -> Sequence[str]: ...


@runtime_checkable
class _HasFailedExpandIds(Protocol):
    @property
    def last_expand_failed_server_msg_ids(self) -> Sequence[str]: ...


def _fail_map_unlocked(ctx: BridgeContext) -> dict[str, int]:
    cur = _FAIL_BY_CTX.get(ctx)
    if cur is None:
        cur = {}
        _FAIL_BY_CTX[ctx] = cur
    return cur


def _trim_fail_map_unlocked(fmap: dict[str, int]) -> None:
    while len(fmap) > _MAX_TRACKED_FAIL_IDS:
        oldest_key = next(iter(fmap))
        fmap.pop(oldest_key, None)


def get_detail_expand_failure_count(ctx: BridgeContext, server_msg_id: str) -> int:
    """Return tracked consecutive failed expand reads for `server_msg_id`."""
    sid = str(server_msg_id or "").strip()
    if not sid:
        return 0
    with _FAIL_LOCK:
        return max(0, int(_fail_map_unlocked(ctx).get(sid, 0)))


def note_detail_expand_failure(ctx: BridgeContext, server_msg_id: str) -> int:
    """Increment failed detail-expand counter for `server_msg_id` and return updated count."""
    sid = str(server_msg_id or "").strip()
    if not sid:
        return 0
    with _FAIL_LOCK:
        fmap = _fail_map_unlocked(ctx)
        nxt = max(0, int(fmap.get(sid, 0))) + 1
        fmap.pop(sid, None)
        fmap[sid] = nxt
        _trim_fail_map_unlocked(fmap)
        return nxt


def clear_detail_expand_failure(ctx: BridgeContext, server_msg_id: str) -> None:
    """Clear tracked failure counter once a row expands cleanly or falls back."""
    sid = str(server_msg_id or "").strip()
    if not sid:
        return
    with _FAIL_LOCK:
        _fail_map_unlocked(ctx).pop(sid, None)


def serialize_detail_expand_failures(ctx: BridgeContext) -> dict[str, object]:
    """Serialize failure counters into the persisted runtime-hygiene JSON blob."""
    with _FAIL_LOCK:
        snap = {str(k): int(v) for k, v in _fail_map_unlocked(ctx).items() if k and v > 0}
    return {DETAIL_EXPAND_FAILURES_STATE_KEY: snap}


def hydrate_detail_expand_failures(ctx: BridgeContext, rt_data: Mapping[str, object]) -> None:
    """Restore per-message failed-expand counts from persisted `runtime_state`."""
    raw = rt_data.get(DETAIL_EXPAND_FAILURES_STATE_KEY)
    if not isinstance(raw, Mapping):
        return
    restored: dict[str, int] = {}
    for rk, rv in list(raw.items())[-_MAX_TRACKED_FAIL_IDS:]:
        sid = str(rk or "").strip()[:64]
        cnt = coerce_int(rv, 0)
        if sid and cnt > 0:
            restored[sid] = cnt
    with _FAIL_LOCK:
        _FAIL_BY_CTX[ctx] = restored


def _read_client_sid_sequence(client: GameBrowserClient | None, attr_name: str) -> tuple[str, ...] | None:
    if client is None:
        return None
    raw: object = None
    try:
        if attr_name == "last_expand_attempted_server_msg_ids" and isinstance(client, _HasAttemptedExpandIds):
            raw = client.last_expand_attempted_server_msg_ids
        elif attr_name == "last_expand_failed_server_msg_ids" and isinstance(client, _HasFailedExpandIds):
            raw = client.last_expand_failed_server_msg_ids
        else:
            return None
    except AttributeError:
        return None
    if isinstance(raw, (tuple, list)):
        return tuple(s for x in raw if (s := str(x or "").strip()))
    return None


def _read_client_expand_count(client: GameBrowserClient | None) -> int:
    if client is None or not isinstance(client, _HasExpandFetchCount):
        return 0
    try:
        return max(0, coerce_int(client.last_expand_fetch_count, 0))
    except (AttributeError, TypeError, ValueError):
        return 0


def _collect_failed_sids(
    client: GameBrowserClient | None,
    *,
    post_messages: Sequence[InboxMessage],
    folder_type: str,
    known_ids: Collection[str],
    pre_html: str,
    had_expand_room: bool,
) -> tuple[set[str], set[str]]:
    attempted = _read_client_sid_sequence(client, "last_expand_attempted_server_msg_ids")
    explicit_failed = _read_client_sid_sequence(client, "last_expand_failed_server_msg_ids")
    if explicit_failed is not None:
        fail_set = set(explicit_failed)
        succ_set = set(attempted or ()) - fail_set
        return fail_set, succ_set

    expand_cnt = _read_client_expand_count(client)
    if expand_cnt <= 0 or not had_expand_room or not pre_html.strip():
        return set(), set()

    post_by_sid = {
        (m.server_msg_id or m.msg_uid or "").strip(): m for m in post_messages if m.server_msg_id or m.msg_uid
    }
    planned = plan_message_expansions(
        pre_html,
        folder_type=folder_type,
        known_server_msg_ids=known_ids,
        max_reads=expand_cnt,
    )
    fail_set = set()
    succ_set = set()
    for task in planned[:expand_cnt]:
        sid = (task.server_msg_id or task.target_id or "").strip()
        if not sid:
            continue
        msg = post_by_sid.get(sid)
        if msg is not None and (not msg.body_complete) and inbox_message_requires_detail(msg, folder_type=folder_type):
            fail_set.add(sid)
        elif msg is not None:
            succ_set.add(sid)
    return fail_set, succ_set


def _build_fallback_message(ctx: BridgeContext, msg: InboxMessage, *, fail_count: int) -> InboxMessage:
    pdata: dict[str, JsonValue] = dict(msg.parsed_data) if isinstance(msg.parsed_data, Mapping) else {}
    pdata["detail_missing"] = True
    pdata["detail_missing_failures"] = int(fail_count)
    if msg.category == "battle_report":
        speq = max(0.0, coerce_finite_float(pdata.get("loot_spice_eq"), 0.0))
        ref_counts = (
            ctx.db.get_latest_target_full_battle_loot(msg.coords)
            if (ctx.db is not None and msg.coords.strip())
            else None
        )
        sp, sm, sk, ss = split_spice_eq_into_resources(speq, reference_counts=ref_counts)
        pdata["loot_spice_eq"] = speq
        pdata["detail_missing_mix"] = "target_last_full" if ref_counts is not None else "spacia_default"
        pdata["fallback_loot"] = {"pig_iron": sp, "metal": sm, "kryptonite": sk, "spice": ss}
        note = format_detail_missing_note(loot_spice_eq=speq, target_reference_used=ref_counts is not None)
    else:
        note = "[detail_missing: fallback after failed detail reads]"
    new_body = f"{msg.body_text.strip()} {note}".strip() if msg.body_text.strip() else note
    return replace(msg, body_text=new_body[:8000], parsed_data=pdata, body_complete=True)


def reconcile_messages_with_detail_fallback(
    ctx: BridgeContext,
    client: GameBrowserClient | None,
    *,
    post_messages: Sequence[InboxMessage],
    folder_type: str,
    known_ids: Collection[str],
    pre_html: str,
    had_expand_room: bool,
    max_failures: int = DETAIL_EXPAND_MAX_FAILURES,
) -> tuple[list[InboxMessage], list[InboxMessage], set[str]]:
    """Gate incomplete detail rows while tracking failed reads and applying N-retry fallback."""
    failed_sids, succeeded_sids = _collect_failed_sids(
        client,
        post_messages=post_messages,
        folder_type=folder_type,
        known_ids=known_ids,
        pre_html=pre_html,
        had_expand_room=had_expand_room,
    )
    for sid in succeeded_sids:
        clear_detail_expand_failure(ctx, sid)

    resolved: list[InboxMessage] = []
    persistable: list[InboxMessage] = []
    fallback_ready_ids: set[str] = set()
    threshold = max(1, int(max_failures))

    for m in post_messages:
        sid = (m.server_msg_id or m.msg_uid or "").strip()
        needs_detail = inbox_message_requires_detail(m, folder_type=folder_type)
        if bool(m.body_complete) or not needs_detail:
            if sid:
                clear_detail_expand_failure(ctx, sid)
            resolved.append(m)
            persistable.append(m)
            continue

        fails = (
            note_detail_expand_failure(ctx, sid)
            if (sid and sid in failed_sids)
            else get_detail_expand_failure_count(ctx, sid)
        )
        if fails >= threshold:
            fb_msg = _build_fallback_message(ctx, m, fail_count=fails)
            if sid:
                clear_detail_expand_failure(ctx, sid)
                fallback_ready_ids.add(sid)
            resolved.append(fb_msg)
            persistable.append(fb_msg)
            continue

        # Incomplete detail row stays out of DB and out of deletion until read or N-failure fallback.
        resolved.append(m)
    return resolved, persistable, fallback_ready_ids


__all__ = [
    "DETAIL_EXPAND_FAILURES_STATE_KEY",
    "clear_detail_expand_failure",
    "get_detail_expand_failure_count",
    "hydrate_detail_expand_failures",
    "note_detail_expand_failure",
    "reconcile_messages_with_detail_fallback",
    "serialize_detail_expand_failures",
]
