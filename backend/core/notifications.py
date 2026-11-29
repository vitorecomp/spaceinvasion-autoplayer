"""Pure notification classification, actionability, and deduplication helpers."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
import re

ACTION_REQUIRED_CATEGORIES: frozenset[str] = frozenset(
    {
        "captcha_gate",
        "antibot",
        "login_gate",
    }
)
ACTION_ABORTED_DEDUPE_WINDOW_SECONDS: float = 6.0 * 3600.0

_SEVERITY_RANKS: dict[str, int] = {
    "info": 0,
    "warning": 1,
    "error": 2,
    "critical": 3,
}

_ABORT_REASON_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "no_cargo_hulls",
        ("no cargo hulls", "cargo hull", "no transporter", "no cargo ship", "insufficient cargo"),
    ),
    (
        "insufficient_resources",
        (
            "insufficient resource",
            "not enough resource",
            "not enough pig",
            "not enough metal",
            "not enough krypton",
            "not enough spice",
        ),
    ),
    (
        "insufficient_fuel",
        ("not enough spice for flight", "insufficient fuel", "no fuel", "fuel short"),
    ),
    (
        "fleet_slots_full",
        ("no free fleet slot", "fleet slots full", "max fleet", "all fleet slots"),
    ),
    (
        "planet_switch_failed",
        ("switch planet", "planet switch", "select planet", "wrong planet"),
    ),
    (
        "server_timeout",
        ("timed out", "timeout", "stale", "connection reset", "temporarily unavailable"),
    ),
    (
        "cooldown_or_bash_block",
        ("bash", "cooldown", "attack limit", "wait before"),
    ),
    (
        "queue_full",
        ("queue full", "building queue", "research already"),
    ),
)

_NUMBERS_AND_COORDS_RE = re.compile(r"\d+(?:[.,:]\d+)*")
_NON_WORD_RE = re.compile(r"[^a-z]+")
_SLUG_RE = re.compile(r"[^a-z0-9_]+")
_MAX_DEDUPE_KEY_LEN = 180


def notification_severity_rank(severity: object) -> int:
    """Return numeric ordering rank for notification severity."""
    sev = str(severity or "").strip().lower()
    return _SEVERITY_RANKS.get(sev, 1)


def merge_notification_details_requires_action(
    details: Mapping[str, object] | None,
    requires_action: bool | None,
) -> dict[str, object]:
    """Copy `details` and optionally set the explicit `requires_action` bool override."""
    merged: dict[str, object] = dict(details) if details is not None else {}
    if requires_action is not None:
        merged["requires_action"] = bool(requires_action)
    return merged


def _parse_details_json(details_json: str | None) -> dict[str, object]:
    raw = str(details_json or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def notification_requires_action(
    category: object,
    details: Mapping[str, object] | None = None,
    *,
    details_json: str | None = None,
) -> bool:
    """Return True when operator action is required (gate stops or explicit bool flag)."""
    cat = str(category or "").strip().lower()
    if cat in ACTION_REQUIRED_CATEGORIES:
        return True
    detail_map: Mapping[str, object] = details if details is not None else _parse_details_json(details_json)
    return detail_map.get("requires_action") is True


def classify_action_abort_reason(message: object, validation_error: object = "") -> str:
    """Normalize an aborted/validation failure message into a stable reason class slug."""
    text = f"{validation_error or ''} {message or ''}".strip().lower()
    if not text:
        return "unknown"
    for reason_class, markers in _ABORT_REASON_RULES:
        if any(marker in text for marker in markers):
            return reason_class
    without_nums = _NUMBERS_AND_COORDS_RE.sub(" ", text)
    slug = _NON_WORD_RE.sub("_", without_nums).strip("_")
    return slug[:48].rstrip("_") or "other"


def build_action_validation_dedupe_key(
    prefix: str,
    action_kind: object,
    planet_coords: object,
    target_name: object,
    reason_class: object,
) -> str:
    """Build a bounded `dedupe_key` scoped to `(prefix, kind, planet, target, reason_class)`."""
    pref = _SLUG_RE.sub("", str(prefix or "abort").strip().lower()) or "abort"
    kind = str(action_kind or "").strip().upper()[:32]
    planet = str(planet_coords or "").strip()[:32]
    full_target = str(target_name or "").strip()
    reason = _SLUG_RE.sub("_", str(reason_class or "unknown").strip().lower()).strip("_")[:48] or "unknown"
    full_raw = f"{pref}:{kind}:{planet}:{full_target}:{reason}"
    if len(full_raw) <= _MAX_DEDUPE_KEY_LEN:
        return full_raw
    digest = hashlib.sha1(full_raw.encode("utf-8")).hexdigest()[:8]
    keep = _MAX_DEDUPE_KEY_LEN - len(reason) - len(digest) - 2
    head = f"{pref}:{kind}:{planet}:{full_target}"[: max(1, keep)].rstrip(":")
    return f"{head}:{reason}:{digest}"[:_MAX_DEDUPE_KEY_LEN]


def build_action_validation_notification_payload(
    *,
    cmd: str,
    kind: str,
    planet_coords: str,
    target_name: str,
    message: str,
    validation_error: str,
    executed: bool,
    validated: bool,
) -> dict[str, object]:
    """Build title, message, help_prompt, severity, category, dedupe_key, and details for an abort/valfail alert."""
    loc_hint = planet_coords or "active colony"
    reason_cls = classify_action_abort_reason(message, validation_error)
    if executed and not validated:
        pref, sev, cat = "valfail", "error", "action_validation"
        title = f"Validation failed after {kind}: {target_name}"
        help_p = (
            f"{validation_error or message} Please inspect [{loc_hint}] in the game browser "
            "to verify whether the action took effect or needs manual intervention."
        )
    else:
        pref, sev, cat = "abort", "warning", "action_aborted"
        title = f"{kind} could not execute: {target_name}"
        help_p = (
            f"{message} Please check [{loc_hint}] in the game browser "
            "if operator action is needed, or acknowledge to dismiss."
        )
    return {
        "title": title,
        "message": message or validation_error or "Action did not pass post-execution validation.",
        "help_prompt": help_p,
        "severity": sev,
        "category": cat,
        "action_kind": kind,
        "planet_coords": planet_coords,
        "target_name": target_name,
        "dedupe_key": build_action_validation_dedupe_key(pref, kind, planet_coords, target_name, reason_cls),
        "details": {
            "command": cmd,
            "executed": executed,
            "validated": validated,
            "validation_error": validation_error or None,
            "reason_class": reason_cls,
        },
        "dedupe_window_seconds": ACTION_ABORTED_DEDUPE_WINDOW_SECONDS,
    }


__all__ = [
    "ACTION_ABORTED_DEDUPE_WINDOW_SECONDS",
    "ACTION_REQUIRED_CATEGORIES",
    "build_action_validation_dedupe_key",
    "build_action_validation_notification_payload",
    "classify_action_abort_reason",
    "merge_notification_details_requires_action",
    "notification_requires_action",
    "notification_severity_rank",
]
