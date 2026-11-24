"""Pure Alien Wave Black Hole eligibility classification, verdict tracking, and 3/day probe pacing."""

from __future__ import annotations

from collections.abc import Mapping
import time

from backend.core.alien_status import (
    apply_alien_class_block_to_status,
    blocked_class_is_active,
    clone_alien_status,
    is_attack_zone_issue_text,
    normalize_alien_status,
)

ALIEN_PROBE_MAX_PER_DAY: int = 3
_OK_ZONE_ISSUE_TOKENS: tuple[str, ...] = (
    "attackpower",
    "attack power",
    "not enough power",
    "fleets not available",
    "missing required ships",
    "no fleet compilation",
    "not been set",
    "not setted",
    "angriffskraft",
    "keine flotten",
)


def classify_blackhole_verdict(
    issue: object,
    *,
    has_hole: bool = True,
    raw_t: object = True,
) -> str:
    """Classify galaxy `si.getBlackHoleIssue()` into `'ok'`, `'blocked_zone'`, or `'blocked_other'`."""
    if not has_hole or raw_t is False:
        return "blocked_other"
    if issue is True:
        return "ok"
    if is_attack_zone_issue_text(issue):
        return "blocked_zone"
    if isinstance(issue, str):
        low = issue.strip().lower()
        if low and any(tok in low for tok in _OK_ZONE_ISSUE_TOKENS):
            return "ok"
    return "blocked_other"


def class_has_ok_verdict(class_verdicts: Mapping[str, object] | None, level_class: int | None) -> bool:
    """Return True when `level_class` has a persisted `'ok'` eligibility verdict."""
    if level_class is None or not isinstance(class_verdicts, Mapping):
        return False
    entry = class_verdicts.get(str(int(level_class)))
    return isinstance(entry, Mapping) and str(entry.get("verdict") or "") == "ok"


def _opt_nonneg_int(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, str):
        s = raw.strip()
        if s.isascii() and s.isdigit():
            return int(s)
    return None


def scanned_hole_classes(status: Mapping[str, object] | None) -> list[int]:
    """Return sorted unique `level_class` ints seen in `status['holes']`."""
    if not isinstance(status, Mapping):
        return []
    holes_raw = status.get("holes")
    if not isinstance(holes_raw, list):
        return []
    seen: set[int] = set()
    for hole in holes_raw:
        if not isinstance(hole, Mapping):
            continue
        lvl = _opt_nonneg_int(hole.get("level_class"))
        if lvl is not None:
            seen.add(lvl)
    return sorted(seen)


def has_all_scanned_classes_blocked(
    status: Mapping[str, object] | None,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True when scanned holes exist, all classes have verdicts, and none is `'ok'`."""
    classes = scanned_hole_classes(status)
    if not classes or not isinstance(status, Mapping):
        return False
    verdicts_raw = status.get("class_verdicts")
    verdicts = verdicts_raw if isinstance(verdicts_raw, Mapping) else {}
    blocked_raw = status.get("blocked_classes")
    blocked = blocked_raw if isinstance(blocked_raw, Mapping) else {}
    for cls in classes:
        cls_key = str(cls)
        entry = verdicts.get(cls_key)
        if isinstance(entry, Mapping):
            if str(entry.get("verdict") or "") == "ok" and not blocked_class_is_active(blocked, cls, now_ts=now_ts):
                return False
            continue
        if not blocked_class_is_active(blocked, cls, now_ts=now_ts):
            return False
    return True


def probes_used_last_24h(status: Mapping[str, object] | None, *, now_ts: float | None = None) -> int:
    """Count `ALIEN_PROBE` calls recorded within the trailing 24 hours."""
    if not isinstance(status, Mapping):
        return 0
    norm = normalize_alien_status({"probe_timestamps": status.get("probe_timestamps")}, now_ts=now_ts)
    ts_raw = norm.get("probe_timestamps")
    return len(ts_raw) if isinstance(ts_raw, list) else 0


def alien_setup_block_reason(status: Mapping[str, object] | None, *, now_ts: float | None = None) -> str | None:
    """Return refusal message if scanned classes have no `'ok'` eligibility verdict (or `None`)."""
    classes = scanned_hole_classes(status)
    if not classes or not isinstance(status, Mapping):
        return None
    verdicts_raw = status.get("class_verdicts")
    verdicts = verdicts_raw if isinstance(verdicts_raw, Mapping) else {}
    blocked_raw = status.get("blocked_classes")
    blocked = blocked_raw if isinstance(blocked_raw, Mapping) else {}
    if any(
        class_has_ok_verdict(verdicts, cls) and not blocked_class_is_active(blocked, cls, now_ts=now_ts)
        for cls in classes
    ):
        return None
    if has_all_scanned_classes_blocked(status, now_ts=now_ts):
        return "Refused: no attackable black hole class for this account — all scanned classes blocked (no setup)."
    return "Refused: alien class eligibility not probed yet — wait for ALIEN_PROBE verdict (no setup)."


def apply_alien_probe_to_status(
    prev_status: Mapping[str, object] | None,
    *,
    level_class: int | None,
    verdict: str,
    issue: object,
    hole_level: int | None,
    now_ts: float | None = None,
    record_attempt: bool = True,
) -> dict[str, object]:
    """Record one class eligibility probe verdict and trailing-24h attempt timestamp."""
    now = time.time() if now_ts is None else float(now_ts)
    cur = clone_alien_status(prev_status, now_ts=now)
    if record_attempt:
        ts_raw = cur.get("probe_timestamps")
        ts_list = list(ts_raw) if isinstance(ts_raw, list) else []
        ts_list.append(round(now, 3))
        cur["probe_timestamps"] = ts_list
    if level_class is not None and int(level_class) >= 0:
        clean_v = str(verdict or "").strip().lower()
        if clean_v not in ("ok", "blocked_zone", "blocked_other"):
            clean_v = "blocked_other"
        cv_raw = cur.get("class_verdicts")
        verdicts: dict[str, dict[str, object]] = (
            {str(k): dict(v) for k, v in cv_raw.items() if isinstance(v, Mapping)}
            if isinstance(cv_raw, Mapping)
            else {}
        )
        verdicts[str(int(level_class))] = {
            "verdict": clean_v,
            "issue": issue,
            "hole_level": hole_level,
            "ts": round(now, 3),
        }
        cur["class_verdicts"] = verdicts
        if clean_v == "blocked_zone":
            cur = apply_alien_class_block_to_status(cur, level_class=int(level_class), now_ts=now)
    return normalize_alien_status(cur, now_ts=now)


def apply_alien_class_verdict_to_status(
    prev_status: Mapping[str, object] | None,
    *,
    level_class: int,
    verdict: str = "ok",
    issue: object = True,
    hole_level: int | None = None,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Seed or update `class_verdicts[class]` without consuming a probe rate-limit attempt."""
    return apply_alien_probe_to_status(
        prev_status,
        level_class=level_class,
        verdict=verdict,
        issue=issue,
        hole_level=level_class if hole_level is None else hole_level,
        now_ts=now_ts,
        record_attempt=False,
    )


__all__ = [
    "ALIEN_PROBE_MAX_PER_DAY",
    "alien_setup_block_reason",
    "apply_alien_class_verdict_to_status",
    "apply_alien_probe_to_status",
    "class_has_ok_verdict",
    "classify_blackhole_verdict",
    "has_all_scanned_classes_blocked",
    "probes_used_last_24h",
    "scanned_hole_classes",
]
