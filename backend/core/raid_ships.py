"""Hulls that may fly a raid, and the note that tells the executor which of them to send.

Recyclers never raid (operator's rule, 2026-11-21). They are not in `RAID_HULL_KEYS`, so no code that
picks raid ships from this list, or reads a fleet note, can send one.
"""

from __future__ import annotations

from collections.abc import Mapping
import re

from backend.core.coercion import coerce_int

RAID_COMBAT_HULL_KEYS: tuple[str, ...] = ("s4", "s5", "s6", "s7", "s13", "s14", "s15", "s16")
RAID_CARGO_HULL_KEYS: tuple[str, ...] = ("s1", "s2", "s3")
RAID_HULL_KEYS: tuple[str, ...] = RAID_COMBAT_HULL_KEYS + RAID_CARGO_HULL_KEYS

_MAX_HULLS: int = 2**53
_FLEET_NOTE_RE = re.compile(r"\[Fleet: ([^\]]*)\]", re.ASCII)
_HULL_TOKEN_RE = re.compile(r"\b(\d{1,9})x (s\d{1,3})\b", re.ASCII)


def raid_hulls_docked(ships: Mapping[str, object] | None) -> dict[str, int]:
    """Return the docked hulls that may fly a raid, in `RAID_HULL_KEYS` order."""
    if not isinstance(ships, Mapping):
        return {}
    return {key: count for key in RAID_HULL_KEYS if (count := min(_MAX_HULLS, coerce_int(ships.get(key, 0), 0))) > 0}


def format_raid_fleet_note(ships: Mapping[str, object] | None) -> str:
    """Return `[Fleet: 24x s2, 2x s3]` for the raid hulls in `ships`, or an empty string for none."""
    hulls = raid_hulls_docked(ships)
    if not hulls:
        return ""
    return "[Fleet: " + ", ".join(f"{count}x {key}" for key, count in hulls.items()) + "]"


def parse_raid_fleet_note(text: object) -> dict[str, int]:
    """Read the hulls named in a `[Fleet: ...]` note; anything that is not a raid hull is ignored."""
    match = _FLEET_NOTE_RE.search(text) if isinstance(text, str) else None
    if match is None:
        return {}
    named: dict[str, int] = {}
    for count, key in _HULL_TOKEN_RE.findall(match.group(1)):
        named[key] = named.get(key, 0) + int(count)
    return raid_hulls_docked(named)


def raid_hulls_to_send(docked: Mapping[str, object] | None, wanted: Mapping[str, int] | None) -> dict[str, int]:
    """Return the docked raid hulls to launch: every one, or the `wanted` ones that are docked."""
    hulls = raid_hulls_docked(docked)
    if not wanted:
        return hulls
    return {key: min(count, wanted[key]) for key, count in hulls.items() if wanted.get(key, 0) > 0}


__all__ = [
    "RAID_CARGO_HULL_KEYS",
    "RAID_COMBAT_HULL_KEYS",
    "RAID_HULL_KEYS",
    "format_raid_fleet_note",
    "parse_raid_fleet_note",
    "raid_hulls_docked",
    "raid_hulls_to_send",
]
