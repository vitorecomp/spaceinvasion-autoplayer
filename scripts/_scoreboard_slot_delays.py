"""Delay metric helpers for `scripts/mission_scoreboard.py` (high-value flights delayed by low-value ones)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from scripts._plan_outcomes_metrics import Period

SlotDelayRow = tuple[float, Sequence[Mapping[str, object]], Mapping[str, Mapping[str, object]]]
_HIGH_VALUE_ACTION_KINDS: frozenset[str] = frozenset({"ATTACK", "TRANSPORT", "STATION"})


def _int0(val: object) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        return max(0, int(round(float(str(val)))))
    except ValueError:
        return 0


def _is_pure_slot_hold(holds: object) -> bool:
    if not isinstance(holds, Sequence) or isinstance(holds, (str, bytes)) or not holds:
        return False
    for h in holds:
        txt = str(h or "").strip().lower()
        if txt != "fleet slots full" and not txt.startswith("fleet slot reserved"):
            return False
    return True


def high_value_delayed_by_low_for_period(delay_rows: Sequence[SlotDelayRow], period: Period) -> dict[str, object]:
    """Count high-value (`ATTACK`/`TRANSPORT`/`STATION`) flights held on slots while `recycle > 0` on origin."""
    sample_count = 0
    action_samples = 0
    episodes = 0
    prev_keys: set[tuple[str, str, str]] = set()
    seen_keys: set[tuple[str, str, str]] = set()
    by_kind: dict[str, int] = {}
    for ts, fa_list, slots_by_coords in delay_rows:
        if not period.holds(ts):
            continue
        sample_count += 1
        now_keys: set[tuple[str, str, str]] = set()
        for item in fa_list:
            kind = str(item.get("kind") or "").upper()
            if kind not in _HIGH_VALUE_ACTION_KINDS or bool(item.get("ready")):
                continue
            if not _is_pure_slot_hold(item.get("holds")):
                continue
            origin = str(item.get("from") or "")
            sl = slots_by_coords.get(origin)
            missions = sl.get("missions") if isinstance(sl, Mapping) else None
            if _int0(missions.get("recycle") if isinstance(missions, Mapping) else 0) <= 0:
                continue
            action_samples += 1
            key = (kind, origin, str(item.get("to") or ""))
            now_keys.add(key)
            seen_keys.add(key)
            if key not in prev_keys:
                episodes += 1
                by_kind[kind] = by_kind.get(kind, 0) + 1
        prev_keys = now_keys
    if sample_count == 0:
        return {"samples": 0, "delayed_flights": None, "delayed_unique": None, "delayed_samples": None, "by_kind": {}}
    return {
        "samples": sample_count,
        "delayed_flights": episodes,
        "delayed_unique": len(seen_keys),
        "delayed_samples": action_samples,
        "by_kind": dict(sorted(by_kind.items())),
    }


__all__ = ["SlotDelayRow", "high_value_delayed_by_low_for_period"]
