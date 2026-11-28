"""Hulls that carry cargo between the player's own colonies, and the order they are loaded in.

Raid income is limited by cargo space: the scouted Spacia planets hold far more than the whole
transport fleet can carry (2026-11-21: eight of them hold 10.8M to 58.9M each), and a Spacia can be attacked
only three times in 24 hours, so every Large transport and Transmitter is worth most on a raid. A
transport between own colonies therefore loads the hulls raids do not want first: Small transports,
which are too slow for a raid fleet, then Recyclers, which never raid, carry 25,000 each and sit docked
by the hundred. Large transports and Transmitters are loaded only when the others cannot carry the load.

Each colony keeps a reserve of Recyclers for its own recycling runs. A run takes 3 to 8 Recyclers and
a colony flies up to five at a time, so the reserve is 20: colonies that hold only a handful keep
recycling, and the colonies that hold Recyclers by the hundred do the shipping. With a reserve of 4
the planner took the Recyclers of small colonies for transports and their recycling runs fell back to
farther colonies at a lower yield (replay of the sanitized live state, 2026-11-21).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from backend.core.coercion import coerce_int
from backend.core.event_rules import resolve_rubblefields_event_state

RECYCLER_KEY: str = "s11"
RAID_HAULER_KEYS: frozenset[str] = frozenset({"s2", "s3"})
TRANSPORT_HULL_ORDER: tuple[str, ...] = ("s1", "s11", "s2", "s3")
HUB_CONVOY_HULL_ORDER: tuple[str, ...] = ("s3", "s2", "s1")
# A transport's hulls are named largest first in its reason text; they are loaded in the order above.
TRANSPORT_HULL_NAMING_ORDER: tuple[str, ...] = ("s3", "s2", "s1", "s11")
RECYCLER_TRANSPORT_RESERVE: int = 20


def transport_hulls_available(
    stationed: Mapping[str, object] | None,
    *,
    reserved_s3: int = 0,
    recycler_reserve: int = RECYCLER_TRANSPORT_RESERVE,
    disallow_recycler: bool = False,
) -> dict[str, int]:
    """Return the hulls a colony may load for a transport, in loading order.

    Recyclers keep `recycler_reserve` (or none when `disallow_recycler=True`), and Transmitters keep `reserved_s3`.
    """
    out: dict[str, int] = {}
    if not isinstance(stationed, Mapping):
        return out
    res_s3 = max(0, coerce_int(reserved_s3, 0))
    res_rec = max(0, coerce_int(recycler_reserve, RECYCLER_TRANSPORT_RESERVE))
    for key in TRANSPORT_HULL_ORDER:
        count = max(0, coerce_int(stationed.get(key, 0), 0))
        if key == RECYCLER_KEY:
            if disallow_recycler:
                continue
            count = max(0, count - res_rec)
        elif key == "s3" and res_s3 > 0:
            count = max(0, count - res_s3)
        if count > 0:
            out[key] = count
    return out


def _load_in_order(
    stationed: Mapping[str, object],
    cargo_units: int,
    cap_of: Callable[[str], int],
    order: Sequence[str],
) -> tuple[dict[str, int], int]:
    """Load hulls in `order` until `cargo_units` fit; return the hulls and the cargo left without room."""
    left = cargo_units
    chosen: dict[str, int] = {}
    for key in order:
        docked = max(0, coerce_int(stationed.get(key, 0), 0))
        cap_one = cap_of(key) if docked > 0 and left > 0 else 0
        if cap_one <= 0:
            continue
        chosen[key] = min(docked, -(-left // cap_one))
        left = max(0, left - chosen[key] * cap_one)
    return chosen, left


def load_transport_hulls(
    stationed: Mapping[str, object],
    cargo_units: int,
    cap_of: Callable[[str], int],
) -> dict[str, int]:
    """Return the smallest hull mix able to carry `cargo_units`, loaded in `TRANSPORT_HULL_ORDER`.

    `cap_of` gives the cargo room of one hull of a type. When the load is too big for Small transports
    and Recyclers, raid haulers have to fly, and the fleet flies at the speed of its slowest hull. If
    the Recyclers would then carry less than the raid haulers, they stay behind whenever the faster
    hulls alone can carry the load: a few Recyclers must not hold the raid haulers away for longer.
    """
    chosen, _left = _load_in_order(stationed, cargo_units, cap_of, TRANSPORT_HULL_ORDER)
    recycler_load = chosen.get(RECYCLER_KEY, 0) * cap_of(RECYCLER_KEY) if RECYCLER_KEY in chosen else 0
    hauler_load = sum(count * cap_of(key) for key, count in chosen.items() if key in RAID_HAULER_KEYS)
    if 0 < recycler_load < hauler_load:
        faster_order = tuple(key for key in TRANSPORT_HULL_ORDER if key != RECYCLER_KEY)
        faster, left = _load_in_order(stationed, cargo_units, cap_of, faster_order)
        if left <= 0:
            return faster
    return chosen


def spare_fill_hulls(chosen: Mapping[str, int], docked_rest: Mapping[str, int]) -> dict[str, int]:
    """Return the hulls a planned trip may fly once spare fill is added, in loading order.

    Spare fill tops a trip up with surplus the destination can store. It may load more Small
    transports and Recyclers when the trip already flies that type, so it never slows the trip down,
    and it never takes another raid hauler: those carry only what the trip needs.
    """
    out: dict[str, int] = {}
    for key in TRANSPORT_HULL_ORDER:
        count = max(0, coerce_int(chosen.get(key, 0), 0))
        if count > 0:
            rest = 0 if key in RAID_HAULER_KEYS else max(0, coerce_int(docked_rest.get(key, 0), 0))
            out[key] = count + rest
    return out


def hub_convoy_hulls_available(
    uncommitted: Mapping[str, object] | None,
    docked: Mapping[str, object] | None = None,
    *,
    rubble_week: bool = False,
    min_primary_capacity: int = 0,
    cap_of: Callable[[str], int] | None = None,
    reserved_s3: int = 0,
    recycler_reserve: int = RECYCLER_TRANSPORT_RESERVE,
    disallow_recycler: bool = False,
) -> dict[str, int]:
    """Return hulls usable for a Hub convoy (`s3 -> s2 -> s1`, plus `s11` above reserve when primary hulls fall short).

    Excludes ``reserved_s3`` colony escape-reserve Transmitters from ``s3`` counts on both uncommitted
    and docked references. When unreserved primary hulls (`s3/s2/s1`) alone reach `min_primary_capacity`
    (or when `min_primary_capacity <= 0` and unreserved primary hulls exist), only primary hulls are returned
    so fast haulers are not slowed by Recyclers. Otherwise uncommitted Recyclers above
    `recycler_reserve` (or 0 when `disallow_recycler=True`, or all uncommitted Recyclers when no unreserved
    primary hulls are docked outside a Rubblefields week) are included.
    """
    if not isinstance(uncommitted, Mapping):
        return {}
    res_s3 = max(0, coerce_int(reserved_s3, 0))
    res_rec = max(0, coerce_int(recycler_reserve, RECYCLER_TRANSPORT_RESERVE))
    ref_docked = docked if isinstance(docked, Mapping) else uncommitted
    primary: dict[str, int] = {}
    for key in HUB_CONVOY_HULL_ORDER:
        cnt = max(0, coerce_int(uncommitted.get(key, 0), 0)) - (res_s3 if key == "s3" else 0)
        if cnt > 0:
            primary[key] = cnt
    has_docked_primary = any(
        max(0, coerce_int(ref_docked.get(k, 0), 0) - (res_s3 if k == "s3" else 0)) > 0 for k in HUB_CONVOY_HULL_ORDER
    )
    if primary:
        if min_primary_capacity <= 0 or cap_of is None:
            return primary
        primary_cap = sum(cnt * max(0, int(cap_of(k))) for k, cnt in primary.items())
        if primary_cap >= min_primary_capacity:
            return primary
    rec_uncommitted = max(0, coerce_int(uncommitted.get(RECYCLER_KEY, 0), 0))
    if disallow_recycler:
        rec_cnt = 0
    elif rubble_week or has_docked_primary:
        docked_rec = max(0, coerce_int(ref_docked.get(RECYCLER_KEY, 0), 0))
        rec_cnt = min(rec_uncommitted, max(0, docked_rec - res_rec))
    else:
        rec_cnt = rec_uncommitted
    out = dict(primary)
    if rec_cnt > 0:
        out[RECYCLER_KEY] = rec_cnt
    return out


def load_hub_convoy_hulls(
    available: Mapping[str, object],
    cargo_units: int,
    cap_of: Callable[[str], int],
) -> dict[str, int]:
    """Select the fewest docked cargo hulls for `cargo_units` (`s3 -> s2 -> s1`, then `s11`)."""
    if not isinstance(available, Mapping) or cargo_units <= 0:
        return {}
    chosen, _left = _load_in_order(available, int(cargo_units), cap_of, (*HUB_CONVOY_HULL_ORDER, RECYCLER_KEY))
    return chosen


def resolve_transport_exec_recycler_flags(
    state: object,
    cfg: object | None,
    *,
    priority: str,
    reason: str,
) -> tuple[int, bool]:
    """Return `(recycler_reserve, disallow_recycler)` for live transport execution."""
    cfg_resv = (
        max(
            0,
            coerce_int(
                getattr(cfg, "recycler_transport_reserve", RECYCLER_TRANSPORT_RESERVE), RECYCLER_TRANSPORT_RESERVE
            ),
        )
        if cfg is not None
        else RECYCLER_TRANSPORT_RESERVE
    )
    rubble_active = bool(cfg is not None and resolve_rubblefields_event_state(state, cfg).get("event_active"))
    has_s11 = "s11" in reason.lower()
    eff_resv = 0 if (rubble_active and priority in ("P0", "P1") and has_s11) else cfg_resv
    disallow = bool(rubble_active and priority not in ("P0", "P1") and not has_s11)
    return eff_resv, disallow


__all__ = [
    "HUB_CONVOY_HULL_ORDER",
    "RAID_HAULER_KEYS",
    "RECYCLER_KEY",
    "RECYCLER_TRANSPORT_RESERVE",
    "TRANSPORT_HULL_NAMING_ORDER",
    "TRANSPORT_HULL_ORDER",
    "hub_convoy_hulls_available",
    "load_hub_convoy_hulls",
    "load_transport_hulls",
    "resolve_transport_exec_recycler_flags",
    "spare_fill_hulls",
    "transport_hulls_available",
]
