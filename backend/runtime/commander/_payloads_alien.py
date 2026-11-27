"""Commander `/command` payload builder for Alien wave attack and probe actions."""

from __future__ import annotations

import re

from backend.runtime.commander._types import PlannedActionCmdLike

_GAL_SYS_RE = re.compile(r"(\d{1,2}):(\d{1,3})", re.ASCII)
_ALIEN_COORDS_RE = re.compile(r"g=(\d+),s=(\d+)", re.ASCII)
_ALIEN_SHIP_PAIR_RE = re.compile(r"s?(\d+)\s*[:=]\s*(\d+)", re.ASCII)


def build_alien_action_payload(action: PlannedActionCmdLike, pid: int, *, dry_run: bool) -> dict[str, object]:
    """Convert an `ALIEN_ATTACK` or `ALIEN_PROBE` planned action into a `POST /command` payload."""
    raw_t = str(action.target_name or "").strip()
    m_al = _ALIEN_COORDS_RE.search(raw_t) or _GAL_SYS_RE.search(raw_t)
    if not m_al:
        raise ValueError(f"{action.kind} action missing valid g=,s= coordinates: {raw_t!r}")
    is_probe = action.kind == "ALIEN_PROBE"
    payload_al: dict[str, object] = {
        "command": "alien_attack",
        "galaxy": int(m_al.group(1)),
        "system": int(m_al.group(2)),
        "dry_run": True if is_probe else dry_run,
    }
    if is_probe:
        payload_al["probe"] = True
        return payload_al
    if pid > 0:
        payload_al["planet_id"] = pid
    if ";" in raw_t:
        _, ship_part = raw_t.split(";", 1)
        ships_al = {
            str(int(m_sp.group(1))): int(m_sp.group(2))
            for m_sp in _ALIEN_SHIP_PAIR_RE.finditer(ship_part)
            if int(m_sp.group(1)) > 0 and int(m_sp.group(2)) > 0
        }
        if ships_al:
            payload_al["ships"] = ships_al
    return payload_al


__all__ = ["build_alien_action_payload"]
