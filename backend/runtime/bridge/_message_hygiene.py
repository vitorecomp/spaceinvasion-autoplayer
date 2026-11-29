"""Per-folder unread-only gating, differentiated cooldowns, and batched-delete policy for messages."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import math
import threading
import time
from weakref import WeakKeyDictionary

from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge._hostile_battle_events import has_due_hostile_battle_sync
from backend.runtime.bridge._message_budget import normalize_folder_key_simple, order_due_message_folders

MESSAGE_FOLDER_COOLDOWN_SECONDS: float = 300.0
FLEET_FOLDER_COOLDOWN_RUBBLE_OPEN_SECONDS: float = 1800.0
FLEET_FOLDER_COOLDOWN_DEFAULT_SECONDS: float = 3600.0
BATCH_DELETE_MIN_ROWS: int = 10
BATCH_DELETE_MAX_AGE_SECONDS: float = 1800.0
PENDING_REPORT_MIN_DELAY_SECONDS: float = 8.0
HEADER_ONLY_MESSAGE_FOLDERS: frozenset[str] = frozenset({"normal", "alliance", "admin"})
_KNOWN_FOLDER_ORDER: tuple[str, ...] = ("spio", "battle", "fleet", "normal", "alliance", "admin")


@dataclass
class _MessageHygieneRuntime:
    folder_last_read_at: dict[str, float] = field(default_factory=dict)
    folder_last_delete_at: dict[str, float] = field(default_factory=dict)
    folder_last_synced_unread: dict[str, int] = field(default_factory=dict)
    pending_battle_sync: bool = False
    last_attack_dispatched_at: float = 0.0


_MSG_LOCK = threading.Lock()
_MSG_BY_CTX: WeakKeyDictionary[BridgeContext, _MessageHygieneRuntime] = WeakKeyDictionary()


def _msg_rt_unlocked(ctx: BridgeContext) -> _MessageHygieneRuntime:
    rt = _MSG_BY_CTX.get(ctx)
    if rt is None:
        rt = _MessageHygieneRuntime()
        _MSG_BY_CTX[ctx] = rt
    return rt


def _msg_rt(ctx: BridgeContext) -> _MessageHygieneRuntime:
    with _MSG_LOCK:
        return _msg_rt_unlocked(ctx)


def normalize_message_folder(folder: str) -> str:
    """Normalize a SpaceInvasion message folder key (`''` / `'all'` -> `'inbox'`)."""
    return normalize_folder_key_simple(folder)


def is_header_only_folder(folder: str) -> bool:
    """Return True for folders (`normal`, `alliance`, `admin`) tracked by header counter only."""
    return normalize_message_folder(folder) in HEADER_ONLY_MESSAGE_FOLDERS


def folder_cooldown_seconds(folder: str, *, rubble_goal_open: bool = False) -> float:
    """Return per-folder automatic open cooldown (`fleet` 30m w/ Rubblefields else 60m; `spio`/`battle` 5m)."""
    key = normalize_message_folder(folder)
    if key == "fleet":
        return FLEET_FOLDER_COOLDOWN_RUBBLE_OPEN_SECONDS if rubble_goal_open else FLEET_FOLDER_COOLDOWN_DEFAULT_SECONDS
    return MESSAGE_FOLDER_COOLDOWN_SECONDS


def note_folder_read(ctx: BridgeContext, folder: str, *, now_mono: float | None = None) -> None:
    """Record monotonic timestamp when `folder` was opened/read."""
    key = normalize_message_folder(folder)
    now = time.monotonic() if now_mono is None else float(now_mono)
    with _MSG_LOCK:
        _msg_rt_unlocked(ctx).folder_last_read_at[key] = now


def note_folder_deleted(ctx: BridgeContext, folder: str, *, now_mono: float | None = None) -> None:
    """Record monotonic timestamp when `folder` executed a batched delete and reset synced unread count."""
    key = normalize_message_folder(folder)
    now = time.monotonic() if now_mono is None else float(now_mono)
    with _MSG_LOCK:
        rt = _msg_rt_unlocked(ctx)
        rt.folder_last_delete_at[key] = now
        rt.folder_last_synced_unread[key] = 0


def note_folder_synced_unread(ctx: BridgeContext, folder: str, unread_count: int) -> None:
    """Record how many unread rows were already synced in `folder` when delete was deferred."""
    key = normalize_message_folder(folder)
    with _MSG_LOCK:
        _msg_rt_unlocked(ctx).folder_last_synced_unread[key] = max(0, int(unread_count))


def folder_last_read_at(ctx: BridgeContext, folder: str) -> float:
    """Return last monotonic read timestamp for `folder`, or 0.0 if unread in this session."""
    key = normalize_message_folder(folder)
    with _MSG_LOCK:
        return float(_msg_rt_unlocked(ctx).folder_last_read_at.get(key, 0.0))


def folder_last_delete_at(ctx: BridgeContext, folder: str) -> float:
    """Return last monotonic batched-delete timestamp for `folder`, or 0.0 if never deleted yet."""
    key = normalize_message_folder(folder)
    with _MSG_LOCK:
        return float(_msg_rt_unlocked(ctx).folder_last_delete_at.get(key, 0.0))


def folder_last_synced_unread(ctx: BridgeContext, folder: str) -> int:
    """Return last synced unread count for `folder` (0 after delete or empty header)."""
    key = normalize_message_folder(folder)
    with _MSG_LOCK:
        return int(_msg_rt_unlocked(ctx).folder_last_synced_unread.get(key, 0))


def sync_lowered_unread_counters(ctx: BridgeContext, explicit_unread: Mapping[str, int]) -> None:
    """Lower `folder_last_synced_unread` whenever header counters dropped (e.g. popup marked read)."""
    rt = _msg_rt(ctx)
    with _MSG_LOCK:
        for raw_k, raw_v in explicit_unread.items():
            key = normalize_message_folder(raw_k)
            cnt = max(0, safe_api_int(raw_v, 0))
            if cnt < rt.folder_last_synced_unread.get(key, 0):
                rt.folder_last_synced_unread[key] = cnt


def folder_cooldown_elapsed(
    ctx: BridgeContext,
    folder: str,
    *,
    now_mono: float | None = None,
    cooldown_seconds: float | None = None,
    rubble_goal_open: bool = False,
) -> bool:
    """Return True when `folder` has not been read within its effective cooldown."""
    now = time.monotonic() if now_mono is None else float(now_mono)
    eff_cd = (
        folder_cooldown_seconds(folder, rubble_goal_open=rubble_goal_open)
        if cooldown_seconds is None
        else float(cooldown_seconds)
    )
    last_ts = folder_last_read_at(ctx, folder)
    return last_ts <= 0.0 or (now - last_ts) >= eff_cd


def should_batch_delete_folder(
    ctx: BridgeContext, folder: str, *, row_count: int, now_mono: float | None = None, force: bool = False
) -> bool:
    """Return True when a folder should submit a batched delete (>=10 rows, >=30m, first sync, or forced)."""
    if force or row_count >= BATCH_DELETE_MIN_ROWS:
        return True
    now = time.monotonic() if now_mono is None else float(now_mono)
    last_del = folder_last_delete_at(ctx, folder)
    return last_del <= 0.0 or (now - last_del) >= BATCH_DELETE_MAX_AGE_SECONDS


def note_attack_dispatched_for_messages(ctx: BridgeContext, *, now_mono: float | None = None) -> None:
    """Record attack dispatch timestamp for diagnostics (does not bypass battle 5-min cadence)."""
    now = time.monotonic() if now_mono is None else float(now_mono)
    with _MSG_LOCK:
        _msg_rt_unlocked(ctx).last_attack_dispatched_at = now


def clear_pending_battle_sync(ctx: BridgeContext) -> None:
    """Clear legacy pending-battle flag."""
    with _MSG_LOCK:
        _msg_rt_unlocked(ctx).pending_battle_sync = False


def is_pending_spy_sync_ready(ctx: BridgeContext, *, now_mono: float | None = None) -> bool:
    """Return True when a recent SPY dispatch is waiting on an espionage report for a planned raid."""
    now = time.monotonic() if now_mono is None else float(now_mono)
    return bool(ctx.pending_spy_sync and (now - ctx.last_spy_dispatched_at) >= PENDING_REPORT_MIN_DELAY_SECONDS)


def is_pending_battle_sync_ready(ctx: BridgeContext, *, now_mono: float | None = None) -> bool:
    """Blind 8s-after-ATTACK bypass is disabled; battle reads follow the 5-min header-unread cadence."""
    _ = (ctx, now_mono)
    return False


def _folder_is_due(
    ctx: BridgeContext,
    folder: str,
    unread_cnt: int,
    *,
    now_mono: float,
    spio_urgent: bool,
    rubble_goal_open: bool,
) -> bool:
    if unread_cnt <= 0 or is_header_only_folder(folder):
        return False
    cd = folder_cooldown_seconds(folder, rubble_goal_open=rubble_goal_open)
    prev_synced = folder_last_synced_unread(ctx, folder)
    batch_due = should_batch_delete_folder(ctx, folder, row_count=unread_cnt, now_mono=now_mono)
    if folder == "spio":
        return spio_urgent or (
            batch_due and folder_cooldown_elapsed(ctx, "spio", now_mono=now_mono, cooldown_seconds=cd)
        )
    if folder == "battle":
        if not folder_cooldown_elapsed(ctx, "battle", now_mono=now_mono, cooldown_seconds=cd):
            return False
        return unread_cnt > prev_synced or batch_due
    return folder_cooldown_elapsed(ctx, folder, now_mono=now_mono, cooldown_seconds=cd)


def select_due_message_folders(
    ctx: BridgeContext,
    unread_map: Mapping[str, int] | None,
    *,
    now_mono: float,
    force: bool = False,
    rubble_goal_open: bool = False,
    probation_active: bool = False,
) -> tuple[list[str], bool, bool]:
    """Select eligible folders based on per-folder cadence, new spy urgency, and batch windows."""
    if probation_active and not force:
        return [], False, False
    umap = unread_map or {}
    explicit = {
        k: max(0, safe_api_int(raw_v, 0))
        for raw_k, raw_v in umap.items()
        if (k := str(raw_k or "").strip().lower()) and k != "total"
    }
    sync_lowered_unread_counters(ctx, explicit)
    unread_total = max(0, safe_api_int(umap.get("total", 0), 0))
    unread_spio = explicit.get("spio", 0)

    spio_new_unread = unread_spio > folder_last_synced_unread(ctx, "spio")
    spio_urgent = bool(
        spio_new_unread
        or (
            is_pending_spy_sync_ready(ctx, now_mono=now_mono)
            and (unread_spio > 0 or (unread_total > 0 and "spio" not in explicit))
        )
    )
    battle_urgent = has_due_hostile_battle_sync(ctx)
    unread_bat = explicit.get("battle", 0)
    battle_priority = unread_bat > folder_last_synced_unread(ctx, "battle") or (
        unread_bat > 0 and folder_last_read_at(ctx, "battle") <= 0.0
    )

    if force:
        ordered = [ft for ft in _KNOWN_FOLDER_ORDER if explicit.get(ft, 0) > 0]
        ordered.extend(ft for ft, cnt in explicit.items() if cnt > 0 and ft not in ordered)
        if not ordered:
            ordered = ["spio"]
        if battle_urgent and "battle" not in ordered:
            ordered.append("battle")
        return ordered, spio_urgent, battle_urgent

    chosen: list[str] = [
        ft
        for ft in (list(_KNOWN_FOLDER_ORDER) + [k for k in explicit if k not in _KNOWN_FOLDER_ORDER])
        if _folder_is_due(
            ctx, ft, explicit.get(ft, 0), now_mono=now_mono, spio_urgent=spio_urgent, rubble_goal_open=rubble_goal_open
        )
    ]
    if battle_urgent and "battle" not in chosen:
        chosen.insert(0, "battle")
    chosen = order_due_message_folders(
        chosen,
        all_folders=_KNOWN_FOLDER_ORDER,
        spio_urgent=spio_urgent,
        battle_urgent=battle_urgent,
        battle_priority=battle_priority,
        last_read_at_fn=lambda ft: folder_last_read_at(ctx, ft),
    )

    accounted = sum(v for v in explicit.values() if v > 0)
    if unread_total > accounted:
        if spio_urgent and "spio" not in explicit and "spio" not in chosen:
            chosen.append("spio")
        elif folder_cooldown_elapsed(ctx, "inbox", now_mono=now_mono):
            chosen.append("inbox")

    return chosen, spio_urgent, battle_urgent


def can_open_secondary_folder(
    ctx: BridgeContext,
    folder: str,
    unread_count: int,
    *,
    now_mono: float,
    spio_urgent: bool,
    battle_urgent: bool = False,
    force: bool = False,
    rubble_goal_open: bool = False,
) -> bool:
    """Return True when a folder link discovered on a messages page is eligible to open."""
    _ = battle_urgent
    key = normalize_message_folder(folder)
    if unread_count <= 0:
        return False
    if force:
        return True
    if is_header_only_folder(key):
        return False
    spio_u = key == "spio" and spio_urgent
    return _folder_is_due(
        ctx, key, unread_count, now_mono=now_mono, spio_urgent=spio_u, rubble_goal_open=rubble_goal_open
    )


def _serialize_mono_map(src: Mapping[str, float], now_wall: float, now_mono: float) -> dict[str, float]:
    return {
        str(k): round(now_wall - max(0.0, now_mono - v), 3)
        for k, v in src.items()
        if math.isfinite(v) and v > 0.0 and max(0.0, now_mono - v) <= 86400.0
    }


def _hydrate_mono_map(raw_map: object, now_wall: float, now_mono: float) -> dict[str, float]:
    if not isinstance(raw_map, Mapping):
        return {}
    return {
        normalize_message_folder(str(raw_k or "")): max(0.001, now_mono - (now_wall - wv))
        for raw_k, raw_v in raw_map.items()
        if (wv := safe_api_float(raw_v, 0.0)) > 0.0 and 0.0 <= (now_wall - wv) <= 86400.0
    }


def serialize_message_hygiene_state(ctx: BridgeContext, *, now_wall: float, now_mono: float) -> dict[str, object]:
    """Serialize per-folder cooldowns, batch-delete timers, and synced unread counts for DB persistence."""
    rt = _msg_rt(ctx)
    with _MSG_LOCK:
        atk_wall = (
            round(now_wall - max(0.0, now_mono - rt.last_attack_dispatched_at), 3)
            if math.isfinite(rt.last_attack_dispatched_at) and rt.last_attack_dispatched_at > 0.0
            else 0.0
        )
        return {
            "message_folder_last_read_wall": _serialize_mono_map(rt.folder_last_read_at, now_wall, now_mono),
            "message_folder_last_delete_wall": _serialize_mono_map(rt.folder_last_delete_at, now_wall, now_mono),
            "message_folder_last_synced_unread": {
                str(k): max(0, int(v)) for k, v in rt.folder_last_synced_unread.items() if int(v) > 0
            },
            "pending_battle_sync": False,
            "attack_dispatched_at_wall": atk_wall,
        }


def hydrate_message_hygiene_state(
    ctx: BridgeContext, rt_data: Mapping[str, object], *, now_wall: float, now_mono: float
) -> None:
    """Restore persisted per-folder message cooldowns, batch-delete timers, and synced unread counts."""
    rt = _msg_rt(ctx)
    loaded_read = _hydrate_mono_map(rt_data.get("message_folder_last_read_wall"), now_wall, now_mono)
    loaded_del = _hydrate_mono_map(rt_data.get("message_folder_last_delete_wall"), now_wall, now_mono)
    raw_synced = rt_data.get("message_folder_last_synced_unread")
    items = raw_synced.items() if isinstance(raw_synced, Mapping) else ()
    loaded_synced = {
        normalize_message_folder(str(k or "")): cnt for k, v in items if (cnt := max(0, safe_api_int(v, 0))) > 0
    }
    atk_wv = safe_api_float(rt_data.get("attack_dispatched_at_wall"), 0.0)
    atk_mono = (
        max(0.001, now_mono - (now_wall - atk_wv)) if (atk_wv > 0.0 and 0.0 <= now_wall - atk_wv <= 86400.0) else 0.0
    )
    with _MSG_LOCK:
        rt.folder_last_read_at.update(loaded_read)
        rt.folder_last_delete_at.update(loaded_del)
        rt.folder_last_synced_unread.update(loaded_synced)
        rt.pending_battle_sync = False
        rt.last_attack_dispatched_at = atk_mono


__all__ = [
    "BATCH_DELETE_MAX_AGE_SECONDS",
    "BATCH_DELETE_MIN_ROWS",
    "FLEET_FOLDER_COOLDOWN_DEFAULT_SECONDS",
    "FLEET_FOLDER_COOLDOWN_RUBBLE_OPEN_SECONDS",
    "HEADER_ONLY_MESSAGE_FOLDERS",
    "MESSAGE_FOLDER_COOLDOWN_SECONDS",
    "PENDING_REPORT_MIN_DELAY_SECONDS",
    "can_open_secondary_folder",
    "clear_pending_battle_sync",
    "folder_cooldown_elapsed",
    "folder_cooldown_seconds",
    "folder_last_delete_at",
    "folder_last_read_at",
    "folder_last_synced_unread",
    "hydrate_message_hygiene_state",
    "is_header_only_folder",
    "is_pending_battle_sync_ready",
    "is_pending_spy_sync_ready",
    "normalize_message_folder",
    "note_attack_dispatched_for_messages",
    "note_folder_deleted",
    "note_folder_read",
    "note_folder_synced_unread",
    "select_due_message_folders",
    "serialize_message_hygiene_state",
    "should_batch_delete_folder",
    "sync_lowered_unread_counters",
]
