"""Pure schedule, caps, state serialization, wave-window guard, and bell formatting for `inbox_sweep`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import datetime as dt
import time

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.model import GameState
from backend.core.wave_predict import WAVE_AVOID_MARGIN_SECONDS, predict_next_hostile_wave_timestamps

INBOX_SWEEP_META_KEY: str = "inbox_sweep_state"
INBOX_SWEEP_EVENT_KIND: str = "inbox_sweep_done"
INBOX_SWEEP_PAGE_PURPOSE: str = "inbox_sweep"
INBOX_SWEEP_ACTION_FOLDERS: tuple[str, ...] = ("spio", "battle", "fleet")
INBOX_SWEEP_PERSONAL_FOLDERS: tuple[str, ...] = ("normal", "alliance", "admin")
INBOX_SWEEP_ALL_FOLDERS: tuple[str, ...] = ("spio", "battle", "fleet", "normal", "alliance", "admin")

INBOX_SWEEP_PRE_WAVE_BLOCK_SECONDS: float = 720.0
INBOX_SWEEP_SLICE_MAX_SECONDS: float = 45.0
INBOX_SWEEP_MIN_PAGE_BUDGET_SECONDS: float = 24.0
INBOX_SWEEP_DRY_OPEN_MIN_BUDGET_SECONDS: float = 12.0
INBOX_SWEEP_WATCH_HOME_OBS_START_MAX_SECONDS: float = 20.0
INBOX_SWEEP_WATCH_HOME_OBS_CEILING_SECONDS: float = 50.0
INBOX_SWEEP_WATCH_SLICE_MAX_SECONDS: float = 40.0
INBOX_SWEEP_SLICE_MAX_PAGES: int = 8
INBOX_SWEEP_TARGET_PAGE_SIZE: int = 100
INBOX_SWEEP_RUN_MAX_PAGES: int = 120
INBOX_SWEEP_RUN_MAX_DELETES: int = 5000
INBOX_SWEEP_RUN_MAX_MINUTES: float = 15.0
INBOX_SWEEP_ERROR_RETRY_COOLDOWN_SECONDS: float = 900.0
_MAX_BELL_PREVIEW_CHARS: int = 300


@dataclass
class InboxSweepRunState:
    """Resumable persistent state for the once-daily / manual multi-slice `inbox_sweep`."""

    day_utc: str = ""
    run_id: int = 0
    active: bool = False
    done_day_utc: str = ""
    event_emitted: bool = False
    folder_index: int = 0
    current_start: int = 0
    pages: int = 0
    stored: int = 0
    deleted: int = 0
    seconds: float = 0.0
    folders_touched: list[str] = field(default_factory=list)
    folder_totals: dict[str, int] = field(default_factory=dict)
    last_slice_ts: float = 0.0
    last_error: str = ""
    last_error_ts: float = 0.0


def utc_day_and_hour(now_ts: float | None = None) -> tuple[str, int]:
    """Return `(YYYY-MM-DD, utc_hour)` in UTC for `now_ts`."""
    eff = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    stamp = dt.datetime.fromtimestamp(eff, dt.timezone.utc)
    return stamp.strftime("%Y-%m-%d"), int(stamp.hour)


def sweep_state_from_dict(raw: object) -> InboxSweepRunState:
    """Hydrate `InboxSweepRunState` defensively from a stored JSON mapping."""
    if not isinstance(raw, Mapping):
        return InboxSweepRunState()
    raw_folders = raw.get("folders_touched")
    folders = (
        [str(x).strip().lower() for x in raw_folders if str(x).strip()]
        if isinstance(raw_folders, Sequence) and not isinstance(raw_folders, (str, bytes, bytearray))
        else []
    )
    raw_totals = raw.get("folder_totals")
    totals: dict[str, int] = {}
    if isinstance(raw_totals, Mapping):
        for k, v in raw_totals.items():
            fk = str(k).strip().lower()
            if fk:
                totals[fk] = max(0, coerce_int(v, 0))
    return InboxSweepRunState(
        day_utc=str(raw.get("day_utc") or "").strip(),
        run_id=max(0, coerce_int(raw.get("run_id"), 0)),
        active=bool(raw.get("active", False)),
        done_day_utc=str(raw.get("done_day_utc") or "").strip(),
        event_emitted=bool(raw.get("event_emitted", False)),
        folder_index=max(0, min(len(INBOX_SWEEP_ALL_FOLDERS), coerce_int(raw.get("folder_index"), 0))),
        current_start=max(0, coerce_int(raw.get("current_start"), 0)),
        pages=max(0, coerce_int(raw.get("pages"), 0)),
        stored=max(0, coerce_int(raw.get("stored"), 0)),
        deleted=max(0, coerce_int(raw.get("deleted"), 0)),
        seconds=max(0.0, coerce_finite_float(raw.get("seconds"), 0.0)),
        folders_touched=folders,
        folder_totals=totals,
        last_slice_ts=max(0.0, coerce_finite_float(raw.get("last_slice_ts"), 0.0)),
        last_error=str(raw.get("last_error") or "")[:240],
        last_error_ts=max(0.0, coerce_finite_float(raw.get("last_error_ts"), 0.0)),
    )


def sweep_state_to_dict(state: InboxSweepRunState) -> dict[str, object]:
    """Serialize `InboxSweepRunState` for `meta['inbox_sweep_state']`."""
    return {
        "day_utc": state.day_utc,
        "run_id": int(state.run_id),
        "active": bool(state.active),
        "done_day_utc": state.done_day_utc,
        "event_emitted": bool(state.event_emitted),
        "folder_index": int(state.folder_index),
        "current_start": int(state.current_start),
        "pages": int(state.pages),
        "stored": int(state.stored),
        "deleted": int(state.deleted),
        "seconds": round(max(0.0, float(state.seconds)), 3),
        "folders_touched": list(state.folders_touched),
        "folder_totals": {str(k): int(v) for k, v in state.folder_totals.items()},
        "last_slice_ts": round(max(0.0, float(state.last_slice_ts)), 3),
        "last_error": str(state.last_error)[:240],
        "last_error_ts": round(max(0.0, float(state.last_error_ts)), 3),
    }


def start_fresh_run(prev: InboxSweepRunState, *, day_utc: str, carry_error: bool = False) -> InboxSweepRunState:
    """Begin a fresh multi-slice sweep run for `day_utc`, preserving daily completion flag cleanly."""
    return InboxSweepRunState(
        day_utc=day_utc,
        run_id=int(prev.run_id) + 1,
        active=True,
        done_day_utc=prev.done_day_utc if prev.done_day_utc == day_utc else "",
        event_emitted=False,
        folder_index=0,
        current_start=0,
        pages=0,
        stored=0,
        deleted=0,
        seconds=0.0,
        folders_touched=[],
        folder_totals={},
        last_slice_ts=0.0,
        last_error=prev.last_error if carry_error else "",
        last_error_ts=prev.last_error_ts if carry_error else 0.0,
    )


def is_scheduled_inbox_sweep_due(
    sweep_state: InboxSweepRunState,
    *,
    hour_utc: int,
    now_ts: float | None = None,
    full_boost: bool = False,
    backlog_count: int = 0,
) -> tuple[bool, str]:
    """Return `(due, reason)` checking UTC hour setting, daily completion, active resume, boost backlog, and error backoff."""
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    eff_hour = coerce_int(hour_utc, 15)
    if eff_hour < 0 or eff_hour > 23:
        return False, "disabled"
    today_utc, cur_hour = utc_day_and_hour(eff_now)
    has_boost_work = bool(full_boost) and (bool(sweep_state.active) or int(backlog_count) > 0)
    if sweep_state.done_day_utc == today_utc and not sweep_state.active and not has_boost_work:
        return False, "already_done_today"
    if (
        sweep_state.last_error_ts > 0.0
        and 0.0 <= (eff_now - sweep_state.last_error_ts) < INBOX_SWEEP_ERROR_RETRY_COOLDOWN_SECONDS
    ):
        return False, "error_cooldown"
    if sweep_state.active and (sweep_state.day_utc == today_utc or bool(full_boost)):
        return True, "resume_slice"
    if bool(full_boost) and int(backlog_count) > 0:
        return True, "boost_backlog"
    if cur_hour < eff_hour:
        return False, "before_scheduled_hour"
    return True, "scheduled_due"


def has_hit_daily_sweep_cap(
    sweep_state: InboxSweepRunState,
    *,
    max_pages: int = INBOX_SWEEP_RUN_MAX_PAGES,
    max_deletes: int = INBOX_SWEEP_RUN_MAX_DELETES,
    max_minutes: float = INBOX_SWEEP_RUN_MAX_MINUTES,
    full_boost: bool = False,
) -> str | None:
    """Return the name of any exhausted daily run cap, or None when uncapped (`full_boost`) or work can continue."""
    if full_boost:
        return None
    if max_pages > 0 and sweep_state.pages >= max_pages:
        return "run_max_pages"
    if max_deletes > 0 and sweep_state.deleted >= max_deletes:
        return "run_max_deletes"
    if max_minutes > 0.0 and sweep_state.seconds >= (max_minutes * 60.0):
        return "run_max_minutes"
    return None


def _sweep_tracked_folders(delete_personal: bool) -> frozenset[str]:
    if delete_personal:
        return frozenset(INBOX_SWEEP_ALL_FOLDERS)
    return frozenset(INBOX_SWEEP_ACTION_FOLDERS)


def compute_remaining_sweep_messages(
    sweep_state: InboxSweepRunState,
    *,
    delete_personal: bool = False,
) -> int:
    """Estimate remaining messages across sweepable folders from latest observed header totals."""
    tracked = _sweep_tracked_folders(delete_personal)
    return sum(max(0, int(v)) for f, v in sweep_state.folder_totals.items() if f in tracked)


def compute_inbox_sweep_backlog(
    sweep_state: InboxSweepRunState,
    *,
    unread_messages: Mapping[str, int] | None,
    delete_personal: bool = False,
    state_ts: float = 0.0,
) -> int:
    """Return live unread backlog across sweepable folders (`max` with persisted remaining when active)."""
    tracked = _sweep_tracked_folders(delete_personal)
    clamp_stale = (
        (not sweep_state.active)
        and sweep_state.last_slice_ts > 0.0
        and float(state_ts) >= 0.0
        and sweep_state.last_slice_ts >= float(state_ts)
    )
    live_unread = 0
    if isinstance(unread_messages, Mapping):
        for raw_f, raw_v in unread_messages.items():
            f = str(raw_f).strip().lower()
            if f not in tracked:
                continue
            val = max(0, coerce_int(raw_v, 0))
            if clamp_stale and f in sweep_state.folder_totals:
                val = min(val, max(0, int(sweep_state.folder_totals[f])))
            live_unread += val
    if sweep_state.active:
        return max(live_unread, compute_remaining_sweep_messages(sweep_state, delete_personal=delete_personal))
    return live_unread


def is_in_pre_wave_window(
    state: GameState | None,
    *,
    now_ts: float | None = None,
    block_seconds: float = INBOX_SWEEP_PRE_WAVE_BLOCK_SECONDS,
) -> tuple[bool, float | None]:
    """Return `(blocked, seconds_until_wave)` when within `12` minutes before a predicted hostile wave."""
    eff_now = float(now_ts) if (now_ts is not None and now_ts > 0.0) else time.time()
    waves, _cadence = predict_next_hostile_wave_timestamps(state, now_ts=eff_now)
    nearest: float | None = None
    for wave_ts in waves:
        delta = float(wave_ts) - eff_now
        if -WAVE_AVOID_MARGIN_SECONDS <= delta <= float(block_seconds):
            if nearest is None or delta < nearest:
                nearest = round(delta, 1)
    return (nearest is not None), nearest


def build_personal_inbox_notification_spec(
    *,
    folder_type: str,
    msg_uid: str,
    server_msg_id: str,
    sender: str,
    subject: str,
    body_text: str,
) -> dict[str, object]:
    """Format one `ui_notifications` payload for a new `normal`, `alliance`, or `admin` message."""
    norm_f = str(folder_type or "normal").strip().lower() or "normal"
    clean_sender = str(sender or "").strip() or "System"
    clean_subj = str(subject or "").strip() or "(no subject)"
    preview = " ".join(str(body_text or "").split())[:_MAX_BELL_PREVIEW_CHARS]
    uid_key = str(msg_uid or server_msg_id or "").strip() or f"{norm_f}:{clean_sender}:{clean_subj}"[:64]
    severity = "warning" if norm_f == "admin" else "info"
    title = f"[{norm_f}] {clean_sender}: {clean_subj}"[:180]
    body = f"From {clean_sender} | {clean_subj}: {preview}" if preview else f"From {clean_sender} | {clean_subj}"
    return {
        "title": title,
        "message": body,
        "help_prompt": "Open Messages in the browser if a reply or manual check is needed.",
        "severity": severity,
        "category": "inbox_message",
        "target_name": clean_sender[:80],
        "dedupe_key": f"inbox_msg:{uid_key}",
        "requires_action": False,
        "details": {
            "folder_type": norm_f,
            "msg_uid": str(msg_uid or ""),
            "server_msg_id": str(server_msg_id or ""),
            "sender": clean_sender[:120],
            "subject": clean_subj[:240],
            "body_preview": preview,
        },
    }


def advance_past_known_empty_folders(
    run_state: InboxSweepRunState,
    *,
    unread_messages: Mapping[str, int] | None,
    cached_folder_totals: Mapping[str, int] | None,
) -> bool:
    """Advance cursor past folders whose known header total is 0 unless `unread_messages > 0`."""
    unread = unread_messages or {}
    cached = cached_folder_totals or {}
    advanced = False
    while run_state.folder_index < len(INBOX_SWEEP_ALL_FOLDERS):
        folder = INBOX_SWEEP_ALL_FOLDERS[run_state.folder_index]
        if int(unread.get(folder, 0)) > 0:
            break
        total = run_state.folder_totals.get(folder)
        if total is None and folder in cached:
            total = int(cached[folder])
            run_state.folder_totals[folder] = total
        if total is None or int(total) > 0:
            break
        if folder not in run_state.folders_touched:
            run_state.folders_touched.append(folder)
        run_state.folder_index += 1
        run_state.current_start = 0
        advanced = True
    return advanced


def resolve_inbox_sweep_slice_budget_seconds(
    *,
    watch_active: bool,
    obs_age_seconds: float | None,
) -> float:
    """Return slice monotonic budget: 45s normal, or up to 40s under watch keeping home-obs age under 50s."""
    if not watch_active:
        return INBOX_SWEEP_SLICE_MAX_SECONDS
    if obs_age_seconds is None:
        return 0.0
    obs_headroom = max(0.0, INBOX_SWEEP_WATCH_HOME_OBS_CEILING_SECONDS - max(0.0, float(obs_age_seconds)))
    return min(INBOX_SWEEP_WATCH_SLICE_MAX_SECONDS, obs_headroom)


__all__ = [
    "INBOX_SWEEP_ACTION_FOLDERS",
    "INBOX_SWEEP_ALL_FOLDERS",
    "INBOX_SWEEP_ERROR_RETRY_COOLDOWN_SECONDS",
    "INBOX_SWEEP_EVENT_KIND",
    "INBOX_SWEEP_META_KEY",
    "INBOX_SWEEP_MIN_PAGE_BUDGET_SECONDS",
    "INBOX_SWEEP_PAGE_PURPOSE",
    "INBOX_SWEEP_PERSONAL_FOLDERS",
    "INBOX_SWEEP_PRE_WAVE_BLOCK_SECONDS",
    "INBOX_SWEEP_RUN_MAX_DELETES",
    "INBOX_SWEEP_RUN_MAX_MINUTES",
    "INBOX_SWEEP_RUN_MAX_PAGES",
    "INBOX_SWEEP_SLICE_MAX_PAGES",
    "INBOX_SWEEP_SLICE_MAX_SECONDS",
    "INBOX_SWEEP_TARGET_PAGE_SIZE",
    "INBOX_SWEEP_WATCH_HOME_OBS_CEILING_SECONDS",
    "INBOX_SWEEP_WATCH_HOME_OBS_START_MAX_SECONDS",
    "INBOX_SWEEP_WATCH_SLICE_MAX_SECONDS",
    "InboxSweepRunState",
    "advance_past_known_empty_folders",
    "build_personal_inbox_notification_spec",
    "compute_inbox_sweep_backlog",
    "compute_remaining_sweep_messages",
    "has_hit_daily_sweep_cap",
    "is_in_pre_wave_window",
    "is_scheduled_inbox_sweep_due",
    "resolve_inbox_sweep_slice_budget_seconds",
    "start_fresh_run",
    "sweep_state_from_dict",
    "sweep_state_to_dict",
    "utc_day_and_hour",
]
