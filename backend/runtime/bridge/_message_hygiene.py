"""Per-folder unread-only gating and 5-minute cooldowns for automatic message syncing."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import math
import threading
import time
from weakref import WeakKeyDictionary

from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int

MESSAGE_FOLDER_COOLDOWN_SECONDS: float = 300.0
PENDING_REPORT_MIN_DELAY_SECONDS: float = 8.0
_KNOWN_FOLDER_ORDER: tuple[str, ...] = ("spio", "battle", "fleet", "normal", "alliance", "admin")


@dataclass
class _MessageHygieneRuntime:
    folder_last_read_at: dict[str, float] = field(default_factory=dict)
    pending_battle_sync: bool = False
    last_attack_dispatched_at: float = 0.0


_MSG_LOCK = threading.Lock()
_MSG_BY_CTX: WeakKeyDictionary[BridgeContext, _MessageHygieneRuntime] = WeakKeyDictionary()


def _msg_rt(ctx: BridgeContext) -> _MessageHygieneRuntime:
    with _MSG_LOCK:
        rt = _MSG_BY_CTX.get(ctx)
        if rt is None:
            rt = _MessageHygieneRuntime()
            _MSG_BY_CTX[ctx] = rt
        return rt


def normalize_message_folder(folder: str) -> str:
    """Normalize a SpaceInvasion message folder key (`''` / `'all'` -> `'inbox'`)."""
    cleaned = str(folder or "").strip().lower()
    if not cleaned or cleaned == "all":
        return "inbox"
    return cleaned


def note_folder_read(ctx: BridgeContext, folder: str, *, now_mono: float | None = None) -> None:
    """Record monotonic timestamp when `folder` was opened/read."""
    key = normalize_message_folder(folder)
    now = time.monotonic() if now_mono is None else float(now_mono)
    rt = _msg_rt(ctx)
    with _MSG_LOCK:
        rt.folder_last_read_at[key] = now


def folder_last_read_at(ctx: BridgeContext, folder: str) -> float:
    """Return last monotonic read timestamp for `folder`, or 0.0 if unread in this session."""
    key = normalize_message_folder(folder)
    rt = _msg_rt(ctx)
    with _MSG_LOCK:
        return float(rt.folder_last_read_at.get(key, 0.0))


def folder_cooldown_elapsed(
    ctx: BridgeContext,
    folder: str,
    *,
    now_mono: float | None = None,
    cooldown_seconds: float = MESSAGE_FOLDER_COOLDOWN_SECONDS,
) -> bool:
    """Return True when `folder` has not been read within `cooldown_seconds` (default 5 min)."""
    now = time.monotonic() if now_mono is None else float(now_mono)
    last_ts = folder_last_read_at(ctx, folder)
    return last_ts <= 0.0 or (now - last_ts) >= cooldown_seconds


def note_attack_dispatched_for_messages(ctx: BridgeContext, *, now_mono: float | None = None) -> None:
    """Mark that an attack was dispatched so an unread battle report can be read immediately."""
    now = time.monotonic() if now_mono is None else float(now_mono)
    rt = _msg_rt(ctx)
    with _MSG_LOCK:
        rt.pending_battle_sync = True
        rt.last_attack_dispatched_at = now


def clear_pending_battle_sync(ctx: BridgeContext) -> None:
    """Clear the pending battle-report flag after battle reports have been read."""
    rt = _msg_rt(ctx)
    with _MSG_LOCK:
        rt.pending_battle_sync = False


def is_pending_spy_sync_ready(ctx: BridgeContext, *, now_mono: float | None = None) -> bool:
    """Return True when a recent SPY dispatch is waiting on an espionage report for a planned raid."""
    now = time.monotonic() if now_mono is None else float(now_mono)
    return bool(ctx.pending_spy_sync and (now - ctx.last_spy_dispatched_at) >= PENDING_REPORT_MIN_DELAY_SECONDS)


def is_pending_battle_sync_ready(ctx: BridgeContext, *, now_mono: float | None = None) -> bool:
    """Return True when a recent ATTACK dispatch is waiting on a battle report for the raid ledger."""
    now = time.monotonic() if now_mono is None else float(now_mono)
    rt = _msg_rt(ctx)
    with _MSG_LOCK:
        return bool(rt.pending_battle_sync and (now - rt.last_attack_dispatched_at) >= PENDING_REPORT_MIN_DELAY_SECONDS)


def select_due_message_folders(
    ctx: BridgeContext,
    unread_map: Mapping[str, int] | None,
    *,
    now_mono: float,
    force: bool = False,
) -> tuple[list[str], bool, bool]:
    """Select which folders may be opened based on header unread counts, 5-min cooldowns, and urgent decisions."""
    umap = unread_map or {}
    explicit: dict[str, int] = {}
    for raw_k, raw_v in umap.items():
        k = str(raw_k or "").strip().lower()
        if k and k != "total":
            explicit[k] = max(0, safe_api_int(raw_v, 0))
    unread_total = max(0, safe_api_int(umap.get("total", 0), 0))
    unread_spio = explicit.get("spio", 0)
    unread_battle = explicit.get("battle", 0)

    spio_urgent = bool(
        is_pending_spy_sync_ready(ctx, now_mono=now_mono)
        and (unread_spio > 0 or (unread_total > 0 and "spio" not in explicit))
    )
    battle_urgent = bool(
        is_pending_battle_sync_ready(ctx, now_mono=now_mono)
        and (unread_battle > 0 or (unread_total > 0 and "battle" not in explicit))
    )
    if force:
        ordered = [ft for ft in _KNOWN_FOLDER_ORDER if explicit.get(ft, 0) > 0]
        for ft, cnt in explicit.items():
            if cnt > 0 and ft not in ordered:
                ordered.append(ft)
        if not ordered:
            ordered = ["spio"]
        return ordered, spio_urgent, battle_urgent

    chosen: list[str] = []
    # 1. Explicit per-folder counters from header/menu: read ONLY if counter > 0 and cooldown/urgent allows.
    explicit_keys = list(_KNOWN_FOLDER_ORDER) + [k for k in explicit if k not in _KNOWN_FOLDER_ORDER]
    for ft in explicit_keys:
        if explicit.get(ft, 0) <= 0:
            continue
        is_urgent = (ft == "spio" and spio_urgent) or (ft == "battle" and battle_urgent)
        if is_urgent or folder_cooldown_elapsed(ctx, ft, now_mono=now_mono):
            chosen.append(ft)

    # 2. Unaccounted aggregate banner count (when header only exposes `total` or partial folder keys).
    accounted = sum(v for v in explicit.values() if v > 0)
    has_unaccounted_total = unread_total > accounted
    if has_unaccounted_total:
        if spio_urgent and "spio" not in explicit and "spio" not in chosen:
            chosen.append("spio")
        elif battle_urgent and "battle" not in explicit and "battle" not in chosen:
            chosen.append("battle")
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
    battle_urgent: bool,
    force: bool = False,
) -> bool:
    """Return True when a folder link discovered on a messages page is eligible to open."""
    if unread_count <= 0:
        return False
    key = normalize_message_folder(folder)
    if force:
        return True
    if key == "spio" and spio_urgent:
        return True
    if key == "battle" and battle_urgent:
        return True
    return folder_cooldown_elapsed(ctx, key, now_mono=now_mono)


def serialize_message_hygiene_state(
    ctx: BridgeContext,
    *,
    now_wall: float,
    now_mono: float,
) -> dict[str, object]:
    """Serialize per-folder message cooldown timestamps and pending-battle state for DB persistence."""
    rt = _msg_rt(ctx)
    with _MSG_LOCK:
        folder_wall: dict[str, float] = {}
        for fkey, m_ts in rt.folder_last_read_at.items():
            if math.isfinite(m_ts) and m_ts > 0.0:
                age = max(0.0, now_mono - m_ts)
                if age <= 86400.0:
                    folder_wall[str(fkey)] = round(now_wall - age, 3)
        atk_wall = 0.0
        if math.isfinite(rt.last_attack_dispatched_at) and rt.last_attack_dispatched_at > 0.0:
            atk_wall = round(now_wall - max(0.0, now_mono - rt.last_attack_dispatched_at), 3)
        return {
            "message_folder_last_read_wall": folder_wall,
            "pending_battle_sync": bool(rt.pending_battle_sync),
            "attack_dispatched_at_wall": atk_wall,
        }


def hydrate_message_hygiene_state(
    ctx: BridgeContext,
    rt_data: Mapping[str, object],
    *,
    now_wall: float,
    now_mono: float,
) -> None:
    """Restore persisted per-folder message cooldown timestamps and pending-battle state."""
    rt = _msg_rt(ctx)
    raw_map = rt_data.get("message_folder_last_read_wall")
    loaded: dict[str, float] = {}
    if isinstance(raw_map, Mapping):
        for raw_k, raw_v in raw_map.items():
            fkey = normalize_message_folder(str(raw_k or ""))
            wv = safe_api_float(raw_v, 0.0)
            age = now_wall - wv
            if wv > 0.0 and 0.0 <= age <= 86400.0:
                loaded[fkey] = max(0.001, now_mono - age)
    atk_wv = safe_api_float(rt_data.get("attack_dispatched_at_wall"), 0.0)
    atk_age = now_wall - atk_wv
    atk_mono = max(0.001, now_mono - atk_age) if (atk_wv > 0.0 and 0.0 <= atk_age <= 86400.0) else 0.0
    with _MSG_LOCK:
        rt.folder_last_read_at.update(loaded)
        rt.pending_battle_sync = bool(rt_data.get("pending_battle_sync", False))
        rt.last_attack_dispatched_at = atk_mono


__all__ = [
    "MESSAGE_FOLDER_COOLDOWN_SECONDS",
    "PENDING_REPORT_MIN_DELAY_SECONDS",
    "can_open_secondary_folder",
    "clear_pending_battle_sync",
    "folder_cooldown_elapsed",
    "folder_last_read_at",
    "hydrate_message_hygiene_state",
    "is_pending_battle_sync_ready",
    "is_pending_spy_sync_ready",
    "normalize_message_folder",
    "note_attack_dispatched_for_messages",
    "note_folder_read",
    "select_due_message_folders",
    "serialize_message_hygiene_state",
]
