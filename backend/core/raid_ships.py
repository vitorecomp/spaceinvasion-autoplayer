"""Hulls that may fly a raid, and the note that tells the executor which of them to send.

Recyclers never raid (operator's rule, 2026-11-21), and Imperial starbases (`s16`) remain docked
as the hub garrison unless ``allow_starbases=True`` (driven by ``starbases_fly_missions``).
"""

from __future__ import annotations

from collections.abc import Mapping
import re

from backend.core.coercion import coerce_int

RAID_STARBASE_HULL_KEY: str = "s16"
RAID_COMBAT_HULL_KEYS: tuple[str, ...] = ("s4", "s5", "s6", "s7", "s13", "s14", "s15")
RAID_CARGO_HULL_KEYS: tuple[str, ...] = ("s1", "s2", "s3")
RAID_HULL_KEYS: tuple[str, ...] = RAID_COMBAT_HULL_KEYS + RAID_CARGO_HULL_KEYS
_ALL_ORDERED_HULL_KEYS: tuple[str, ...] = (*RAID_COMBAT_HULL_KEYS, RAID_STARBASE_HULL_KEY, *RAID_CARGO_HULL_KEYS)

_MAX_HULLS: int = 2**53
_FLEET_NOTE_RE = re.compile(r"\[Fleet: ([^\]]*)\]", re.ASCII)
_HULL_TOKEN_RE = re.compile(r"\b(\d{1,9})x (s\d{1,3})\b", re.ASCII)


def raid_hulls_docked(
    ships: Mapping[str, object] | None,
    *,
    allow_starbases: bool = False,
    reserved_s3: int = 0,
) -> dict[str, int]:
    """Return the docked hulls that may fly a raid, keeping `reserved_s3` Transmitters back."""
    if not isinstance(ships, Mapping):
        return {}
    res_s3 = max(0, coerce_int(reserved_s3, 0))
    keys = _ALL_ORDERED_HULL_KEYS if allow_starbases else RAID_HULL_KEYS
    out: dict[str, int] = {}
    for key in keys:
        count = min(_MAX_HULLS, coerce_int(ships.get(key, 0), 0))
        if key == "s3" and res_s3 > 0:
            count = max(0, count - res_s3)
        if count > 0:
            out[key] = count
    return out


def format_raid_fleet_note(ships: Mapping[str, object] | None) -> str:
    """Return `[Fleet: 24x s2, 2x s3]` for the raid hulls in `ships`, or an empty string for none."""
    hulls = raid_hulls_docked(ships, allow_starbases=True)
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
    return raid_hulls_docked(named, allow_starbases=True)


def raid_hulls_to_send(
    docked: Mapping[str, object] | None,
    wanted: Mapping[str, int] | None,
    *,
    allow_starbases: bool = False,
    reserved_s3: int = 0,
) -> dict[str, int]:
    """Return the docked raid hulls to launch: every unreserved one, or the `wanted` ones that are docked."""
    hulls = raid_hulls_docked(docked, allow_starbases=allow_starbases, reserved_s3=reserved_s3)
    if not wanted:
        return hulls
    return {key: min(count, wanted[key]) for key, count in hulls.items() if wanted.get(key, 0) > 0}


__all__ = [
    "RAID_CARGO_HULL_KEYS",
    "RAID_COMBAT_HULL_KEYS",
    "RAID_HULL_KEYS",
    "RAID_STARBASE_HULL_KEY",
    "format_raid_fleet_note",
    "parse_raid_fleet_note",
    "raid_hulls_docked",
    "raid_hulls_to_send",
]
