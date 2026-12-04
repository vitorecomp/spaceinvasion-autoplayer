"""Canonical event calendar dispatch table and Rubblefields-week state helpers (stdlib only)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import time
from zoneinfo import ZoneInfo

from backend.core.coercion import coerce_finite_float, coerce_int

_BERLIN_TZ = ZoneInfo("Europe/Berlin")

EVENT_TREASURE_CHESTS: str = "treasure_chests"
EVENT_ALIEN_ATTACK: str = "alien_attack"
EVENT_SPACIA_RAID: str = "spacia_raid"
EVENT_RUBBLEFIELDS: str = "rubblefields"
RUBBLE_EVENT_PREFIX: str = "Rubblefields event:"
DEFAULT_RUBBLE_EVENT_GOAL: int = 100
SPECIAL_EVENT_RETENTION_SECONDS: float = 120.0 * 86400.0
SPECIAL_EVENT_MAX_TRACKED: int = 64

_RUBBLE_TASK_TOKENS: tuple[str, ...] = ("rubble", "trümmer", "truemmer", "debris")
_EVENT_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (EVENT_RUBBLEFIELDS, ("rubblefields", "rubblefield", "rubble", "trümmerfelder", "truemmerfelder")),
    (EVENT_SPACIA_RAID, ("spacia-raid", "spacia raid", "spacia")),
    (EVENT_ALIEN_ATTACK, ("alien-attack", "alien attack", "alien-angriff", "alien angriff")),
    (EVENT_TREASURE_CHESTS, ("treasure chests", "treasure chest", "schatztruhen", "gold chests")),
)


@dataclass(frozen=True)
class EventRuleSpec:
    """Rule adjustments enabled while a monthly rotation event week is active."""

    slug: str
    label: str
    rubble_event_mode: bool = False
    spacia_loot_boost: bool = False
    alien_bonus_mode: bool = False
    treasure_hunt_mode: bool = False
    summary: str = ""


EVENT_RULES: dict[str, EventRuleSpec] = {
    EVENT_TREASURE_CHESTS: EventRuleSpec(
        slug=EVENT_TREASURE_CHESTS,
        label="Treasure Chests",
        treasure_hunt_mode=True,
        summary="P1 event-flight & G2 hunt until 400 Gold chests Space Pass completes; tracks 1,400/week.",
    ),
    EVENT_ALIEN_ATTACK: EventRuleSpec(
        slug=EVENT_ALIEN_ATTACK,
        label="Alien-Attack",
        alien_bonus_mode=True,
        summary="Telemetry-only weekly tracking (live black hole wave caps apply).",
    ),
    EVENT_SPACIA_RAID: EventRuleSpec(
        slug=EVENT_SPACIA_RAID,
        label="Spacia-Raid",
        spacia_loot_boost=True,
        summary="Spacia loot event active (existing loot/bash rules govern raids).",
    ),
    EVENT_RUBBLEFIELDS: EventRuleSpec(
        slug=EVENT_RUBBLEFIELDS,
        label="Rubblefields",
        rubble_event_mode=True,
        summary="Prioritize highest value/slot-hour (>=100k or <=6h RT) single-flight rubblefield clears with Space Pass pace guard.",
    ),
}


def normalize_event_slug(name: object) -> str | None:
    """Map an event label from `internalUniverse` to a canonical slug, or `None` if unknown."""
    low = " ".join(str(name or "").strip().lower().split())
    if not low:
        return None
    for slug, needles in _EVENT_ALIASES:
        if low == slug or any(tok in low for tok in needles):
            return slug
    return None


def is_rubble_event_action(action: object) -> bool:
    """Return True when `action` is a `RECYCLE` action prioritized for the Rubblefields Space Pass task."""
    return str(getattr(action, "kind", "") or "").upper() == "RECYCLE" and str(
        getattr(action, "reason", "") or ""
    ).startswith(RUBBLE_EVENT_PREFIX)


def berlin_iso_date(ts: float | None = None) -> str:
    """Return `YYYY-MM-DD` date string in `Europe/Berlin` for `ts` (or now)."""
    eff = float(ts) if ts is not None and ts > 0.0 else time.time()
    return datetime.fromtimestamp(eff, tz=timezone.utc).astimezone(_BERLIN_TZ).date().isoformat()


def active_event_from_calendar(calendar: object, *, now_ts: float | None = None) -> dict[str, object]:
    """Resolve currently active event entry from `event_calendar` mapping (green mark first, else date span)."""
    if not isinstance(calendar, Mapping):
        return {"slug": None, "name": None, "start_date": None, "end_date": None, "has_boost": False}
    raw_entries = calendar.get("entries")
    entries = [e for e in raw_entries if isinstance(e, Mapping)] if isinstance(raw_entries, Sequence) else []
    for entry in entries:
        if bool(entry.get("active")):
            slug = str(entry.get("slug") or "") or normalize_event_slug(entry.get("name"))
            if slug:
                return {
                    "slug": slug,
                    "name": entry.get("name"),
                    "start_date": entry.get("start_date"),
                    "end_date": entry.get("end_date"),
                    "has_boost": bool(entry.get("boost", False)),
                }
    today_iso = berlin_iso_date(now_ts)
    for entry in entries:
        sd = str(entry.get("start_date") or "").strip()
        ed = str(entry.get("end_date") or "").strip()
        if sd and ed and sd <= today_iso <= ed:
            slug = str(entry.get("slug") or "") or normalize_event_slug(entry.get("name"))
            if slug:
                return {
                    "slug": slug,
                    "name": entry.get("name"),
                    "start_date": sd,
                    "end_date": ed,
                    "has_boost": bool(entry.get("boost", False)),
                }
    direct_slug = str(calendar.get("active_event") or "").strip() or None
    return {
        "slug": direct_slug,
        "name": calendar.get("active_name"),
        "start_date": calendar.get("active_start"),
        "end_date": calendar.get("active_end"),
        "has_boost": bool(calendar.get("has_boost", False)),
    }


def find_rubble_space_pass_task(space_pass_status: object) -> dict[str, object] | None:
    """Return the weekly Space Pass rubblefield task mapping if present."""
    if not isinstance(space_pass_status, Mapping):
        return None
    raw_tasks = space_pass_status.get("tasks")
    if not isinstance(raw_tasks, Sequence) or isinstance(raw_tasks, (str, bytes)):
        return None
    for task in raw_tasks:
        if not isinstance(task, Mapping):
            continue
        blob = f"{task.get('name') or ''} {task.get('description') or ''}".lower()
        if any(tok in blob for tok in _RUBBLE_TASK_TOKENS):
            return dict(task)
    return None


def resolve_rubblefields_event_state(
    state_or_stats: object,
    config: object | None = None,
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Compute effective Rubblefields week state, progress (`done`/`goal`), and remaining clears."""
    rs_obj = getattr(state_or_stats, "raid_stats", state_or_stats)
    rs = rs_obj if isinstance(rs_obj, Mapping) else {}
    cal_enabled = bool(getattr(config, "event_calendar_enabled", True)) if config is not None else True
    rub_enabled = bool(getattr(config, "rubble_event_enabled", True)) if config is not None else True
    full_events = bool(getattr(config, "full_events_mode", False)) if config is not None else False
    bypass_low = bool(getattr(config, "rubble_event_bypass_low_cap", True)) if config is not None else True
    max_conc = max(0, coerce_int(getattr(config, "rubble_event_max_concurrent_slots", 0), 0)) if config else 0

    cal_info = active_event_from_calendar(rs.get("event_calendar"), now_ts=now_ts)
    is_rubble_week = bool(cal_enabled and rub_enabled and cal_info.get("slug") == EVENT_RUBBLEFIELDS)
    full_events_override = bool(full_events and is_rubble_week)

    sp_status = rs.get("space_pass_status")
    sp_read_ts = coerce_finite_float(sp_status.get("read_ts"), 0.0) if isinstance(sp_status, Mapping) else 0.0
    sp_task = find_rubble_space_pass_task(sp_status)
    sp_done = max(0, coerce_int(sp_task.get("done"), 0)) if sp_task else 0
    goal = max(1, coerce_int(sp_task.get("goal"), DEFAULT_RUBBLE_EVENT_GOAL)) if sp_task else DEFAULT_RUBBLE_EVENT_GOAL
    sp_claimed = bool(sp_task.get("free_collected", False)) if sp_task else False

    raw_prog = rs.get("rubble_event_progress")
    prog = raw_prog if isinstance(raw_prog, Mapping) else {}
    report_count_since_sp = max(0, coerce_int(prog.get("clears_since_space_pass_read"), 0))
    report_count_window = max(0, coerce_int(prog.get("clears_in_window"), 0))
    if sp_read_ts > 0.0:
        effective_done = min(goal, sp_done + report_count_since_sp)
    else:
        effective_done = min(goal, max(sp_done, report_count_window))
    remaining = max(0, goal - effective_done) if not sp_claimed else 0
    active = bool(is_rubble_week and (full_events_override or (not sp_claimed and remaining > 0)))
    return {
        "calendar_enabled": cal_enabled,
        "enabled": rub_enabled,
        "event_active": is_rubble_week,
        "active": active,
        "full_events_override": full_events_override,
        "bypass_low_cap": True if full_events_override else bypass_low,
        "max_concurrent_slots": 0 if full_events_override else max_conc,
        "space_pass_done": sp_done,
        "clears_since_space_pass_read": report_count_since_sp,
        "clears_in_window": report_count_window,
        "effective_done": effective_done,
        "goal": goal,
        "remaining": remaining,
        "free_collected": sp_claimed,
        "event_start": cal_info.get("start_date"),
        "event_end": cal_info.get("end_date"),
    }


def summarize_event_rubble(
    state_or_stats: object,
    config: object | None = None,
    *,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Summarize active event week, dispatch rule state, and Rubblefields progress for dashboard/telemetry."""
    from backend.core.treasure_chests_rules import resolve_treasure_chests_event_state  # lazy import avoids cycle

    rs_obj = getattr(state_or_stats, "raid_stats", state_or_stats)
    rs = rs_obj if isinstance(rs_obj, Mapping) else {}
    cal_info = active_event_from_calendar(rs.get("event_calendar"), now_ts=now_ts)
    slug = str(cal_info.get("slug") or "") or None
    rule = EVENT_RULES.get(slug) if slug else None
    rubble_state = resolve_rubblefields_event_state(rs, config, now_ts=now_ts)
    treasure_state = resolve_treasure_chests_event_state(rs, config, now_ts=now_ts)
    return {
        "active_event": slug,
        "active_name": cal_info.get("name"),
        "active_start": cal_info.get("start_date"),
        "active_end": cal_info.get("end_date"),
        "has_boost": bool(cal_info.get("has_boost", False)),
        "rule_summary": rule.summary if rule is not None else "",
        "rubblefields": rubble_state,
        "treasure_chests": treasure_state,
    }


def canonical_special_event_key(
    name: object,
    start_date: object = None,
    end_date: object = None,
    dates_text: object = "",
) -> str:
    """Return a stable dedupe key for a non-rotation event `(name, dates)`."""
    norm_name = " ".join(str(name or "").strip().lower().split())
    if not norm_name:
        return ""
    sd = str(start_date or "").strip()
    ed = str(end_date or "").strip()
    if sd or ed:
        return f"{norm_name}|{sd}|{ed}"
    norm_dates = " ".join(str(dates_text or "").strip().lower().split())
    return f"{norm_name}|{norm_dates}"


def format_special_event_dates(
    start_date: object = None,
    end_date: object = None,
    dates_text: object = "",
) -> str:
    """Format a non-rotation event's date span cleanly for alerts and dashboard display."""
    sd = str(start_date or "").strip()
    ed = str(end_date or "").strip()
    if sd and ed:
        return sd if sd == ed else f"{sd} to {ed}"
    dt = " ".join(str(dates_text or "").strip().split())
    if dt:
        return dt
    return sd or "dates unknown"


def _is_iso_date_str(raw: str) -> bool:
    return (
        len(raw) == 10
        and raw[4] == "-"
        and raw[7] == "-"
        and raw[:4].isdigit()
        and raw[5:7].isdigit()
        and raw[8:].isdigit()
    )


def _normalize_special_event_item(
    raw: Mapping[str, object],
    *,
    today_iso: str,
) -> dict[str, object] | None:
    name = " ".join(str(raw.get("name") or "").strip().split())
    if not name or normalize_event_slug(name) is not None:
        return None
    sd_raw = str(raw.get("start_date") or "").strip()
    ed_raw = str(raw.get("end_date") or "").strip()
    sd = sd_raw if _is_iso_date_str(sd_raw) else None
    ed = ed_raw if _is_iso_date_str(ed_raw) else None
    dates_text = " ".join(str(raw.get("dates_text") or "").strip().split())
    key = str(raw.get("key") or "").strip() or canonical_special_event_key(name, sd, ed, dates_text)
    if not key:
        return None
    is_active = bool(raw.get("active", False)) or bool(sd and ed and sd <= today_iso <= ed)
    return {
        "key": key,
        "name": name[:120],
        "start_date": sd,
        "end_date": ed,
        "dates_text": dates_text[:80],
        "active": is_active,
        "boost": bool(raw.get("boost", False)),
    }


def extract_special_events(
    calendar: object,
    *,
    now_ts: float | None = None,
    include_past: bool = False,
) -> list[dict[str, object]]:
    """Return deduplicated non-rotation events from `event_calendar` (active/upcoming unless `include_past`)."""
    if not isinstance(calendar, Mapping):
        return []
    today_iso = berlin_iso_date(now_ts)
    candidates: list[dict[str, object]] = []
    raw_special = calendar.get("special_events")
    if isinstance(raw_special, Sequence) and not isinstance(raw_special, (str, bytes)):
        for item in raw_special:
            if isinstance(item, Mapping):
                norm = _normalize_special_event_item(item, today_iso=today_iso)
                if norm is not None:
                    candidates.append(norm)
    if not candidates:
        raw_unknown = calendar.get("unknown_rows")
        if isinstance(raw_unknown, Sequence) and not isinstance(raw_unknown, (str, bytes)):
            for raw_row in raw_unknown:
                row_s = " ".join(str(raw_row or "").strip().split())
                if not row_s or normalize_event_slug(row_s) is not None:
                    continue
                norm = _normalize_special_event_item({"name": row_s, "dates_text": ""}, today_iso=today_iso)
                if norm is not None:
                    candidates.append(norm)

    merged: dict[str, dict[str, object]] = {}
    for item in candidates:
        ed = item.get("end_date")
        if not include_past and isinstance(ed, str) and ed < today_iso and not bool(item.get("active")):
            continue
        k = str(item["key"])
        prev = merged.get(k)
        if prev is None:
            merged[k] = item
        else:
            prev["active"] = bool(prev.get("active")) or bool(item.get("active"))
            prev["boost"] = bool(prev.get("boost")) or bool(item.get("boost"))
            if not prev.get("start_date") and item.get("start_date"):
                prev["start_date"] = item["start_date"]
            if not prev.get("end_date") and item.get("end_date"):
                prev["end_date"] = item["end_date"]
            if not prev.get("dates_text") and item.get("dates_text"):
                prev["dates_text"] = item["dates_text"]
    return sorted(
        merged.values(),
        key=lambda e: (
            not bool(e.get("active")),
            str(e.get("start_date") or "9999-99-99"),
            str(e.get("name") or "").lower(),
            str(e.get("key") or ""),
        ),
    )


__all__ = [
    "DEFAULT_RUBBLE_EVENT_GOAL",
    "EVENT_ALIEN_ATTACK",
    "EVENT_RUBBLEFIELDS",
    "EVENT_RULES",
    "EVENT_SPACIA_RAID",
    "EVENT_TREASURE_CHESTS",
    "RUBBLE_EVENT_PREFIX",
    "SPECIAL_EVENT_MAX_TRACKED",
    "SPECIAL_EVENT_RETENTION_SECONDS",
    "EventRuleSpec",
    "active_event_from_calendar",
    "berlin_iso_date",
    "canonical_special_event_key",
    "extract_special_events",
    "find_rubble_space_pass_task",
    "format_special_event_dates",
    "is_rubble_event_action",
    "normalize_event_slug",
    "resolve_rubblefields_event_state",
    "summarize_event_rubble",
]
