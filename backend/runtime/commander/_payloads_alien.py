"""Commander `/command` payload builder for Alien wave attack and probe actions."""

from __future__ import annotations

import re

from backend.runtime.commander._types import PlannedActionCmdLike, ResourcesCmdLike
from backend.runtime.commander.errors import safe_cmd_int, safe_cmd_opt_int, safe_cmd_str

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


def attach_fleet_action_provenance(payload: dict[str, object], action: PlannedActionCmdLike) -> dict[str, object]:
    """Attach planner `reason`, `priority`, and `manual_queue_id` onto fleet HTTP payloads."""
    reason = safe_cmd_str(action.reason).strip()
    if reason:
        payload["reason"] = reason
    prio = safe_cmd_str(action.priority).strip().upper()
    if prio in ("P0", "P1", "P2", "P3"):
        payload["priority"] = prio
    mq_id = safe_cmd_opt_int(action.manual_queue_id)
    if mq_id is not None and mq_id > 0:
        payload["manual_queue_id"] = mq_id
    return payload


def resources_cmd_dict(cost_obj: ResourcesCmdLike) -> dict[str, int]:
    """Serialize `Resources` cargo fields as non-negative integer counts for fleet `/command`."""
    return {
        "pig_iron": max(0, safe_cmd_int(cost_obj.pig_iron, 0)),
        "metal": max(0, safe_cmd_int(cost_obj.metal, 0)),
        "kryptonite": max(0, safe_cmd_int(cost_obj.kryptonite, 0)),
        "spice": max(0, safe_cmd_int(cost_obj.spice, 0)),
    }


__all__ = ["attach_fleet_action_provenance", "build_alien_action_payload", "resources_cmd_dict"]
