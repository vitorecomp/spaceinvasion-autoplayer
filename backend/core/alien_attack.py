"""Pure Alien Wave Black Hole ship-plan chooser and origin-planet selector."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from typing import Any, Protocol

from backend.core.catalog import SHIP_SLUG_BY_KEY, SHIPS
from backend.core.coercion import parse_game_int
from backend.core.coords import galaxy_sector_distance, parse_coords

_CARGO_HULL_PREFERENCE: tuple[int, ...] = (2, 1, 3)  # Large transport, Small transport, Transmitter


class HasPlanetCoords(Protocol):
    """Minimal structural protocol for planet origin selection."""

    @property
    def planet_id(self) -> int: ...

    @property
    def coords(self) -> str: ...


@dataclass(frozen=True)
class AlienAttackPlan:
    """Computed ship allocation and capability checks for attacking one Black Hole."""

    ships: dict[int, int]
    total_power: float
    total_capacity: int
    meets_required_ships: bool
    meets_required_power: bool
    meets_reward_cargo: bool
    missing_ships: dict[int, int]
    power_shortfall: float
    error: str | None = None


def _catalog_ship_stats(ship_id: int) -> tuple[float, int]:
    slug = SHIP_SLUG_BY_KEY.get(f"s{ship_id}", "")
    entry = SHIPS.get(slug)
    if not isinstance(entry, dict):
        return (0.0, 0)
    stats = entry.get("stats")
    if not isinstance(stats, dict):
        return (0.0, 0)
    dmg = float(max(0, parse_game_int(stats.get("attack", 0))))
    cap = max(0, parse_game_int(stats.get("cargo", 0)))
    return (dmg, cap)


def _finite_float(raw: object) -> float | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        v = float(raw)
        return v if math.isfinite(v) else None
    if isinstance(raw, str):
        s = raw.strip()
        if s:
            try:
                v = float(s)
                return v if math.isfinite(v) else None
            except ValueError:
                return None
    return None


def _ship_stats(ship_id: int, shipdata: Mapping[int, Mapping[str, object]]) -> tuple[float, int]:
    raw = shipdata.get(ship_id)
    if isinstance(raw, Mapping):
        raw_dmg = _finite_float(raw.get("damage"))
        raw_cap = _finite_float(raw.get("capacity"))
        cat_dmg, cat_cap = _catalog_ship_stats(ship_id)
        dmg = raw_dmg if raw_dmg is not None else cat_dmg
        cap = max(0, int(raw_cap)) if raw_cap is not None else cat_cap
        return (max(0.0, dmg), cap)
    return _catalog_ship_stats(ship_id)


def _normalize_shipdata(raw_shipdata: Mapping[Any, Any]) -> dict[int, Mapping[str, object]]:
    out: dict[int, Mapping[str, object]] = {}
    for raw_k, raw_v in raw_shipdata.items():
        if isinstance(raw_k, bool) or not isinstance(raw_v, Mapping):
            continue
        k_str = str(raw_k).strip().lstrip("s")
        if k_str.isascii() and k_str.isdigit():
            out[int(k_str)] = raw_v
    return out


def _normalize_int_counts(raw_counts: Mapping[Any, Any]) -> dict[int, int]:
    out: dict[int, int] = {}
    for raw_k, raw_v in raw_counts.items():
        if isinstance(raw_k, bool):
            continue
        k_str = str(raw_k).strip().lstrip("s")
        if not (k_str.isascii() and k_str.isdigit()):
            continue
        sid = int(k_str)
        cnt_val = raw_v.get("a", 0) if isinstance(raw_v, Mapping) else raw_v
        if isinstance(cnt_val, bool):
            continue
        if isinstance(cnt_val, (int, float)) and math.isfinite(float(cnt_val)):
            out[sid] = max(0, int(cnt_val))
        elif isinstance(cnt_val, str) and cnt_val.strip().isascii() and cnt_val.strip().isdigit():
            out[sid] = int(cnt_val.strip())
    return out


def _apply_explicit_ships(
    explicit_ships: Mapping[int, int],
    rem: Mapping[int, int],
    req: Mapping[int, int],
) -> tuple[dict[int, int], dict[int, int], str | None]:
    plan: dict[int, int] = {}
    err: str | None = None
    for sid, raw_cnt in sorted(explicit_ships.items()):
        cnt = int(raw_cnt)
        if cnt < 0:
            err = f"Aborted: negative count {cnt} for ship {sid}."
            break
        if cnt > rem.get(sid, 0):
            err = f"Aborted: requested {cnt} of ship {sid} exceeds remaining wave fleet {rem.get(sid, 0)}."
            break
        if cnt > 0:
            plan[sid] = cnt
    missing = {sid: need - plan.get(sid, 0) for sid, need in sorted(req.items()) if plan.get(sid, 0) < need}
    return (plan, missing, err)


def _fill_power_and_cargo(
    rem: Mapping[int, int],
    req: Mapping[int, int],
    sdata: Mapping[int, Mapping[str, object]],
    req_pow: float,
    want_spice: int,
) -> tuple[dict[int, int], dict[int, int]]:
    plan: dict[int, int] = {}
    missing: dict[int, int] = {}
    for sid, need in sorted(req.items()):
        if need <= 0:
            continue
        take = min(need, rem.get(sid, 0))
        if take > 0:
            plan[sid] = take
        if take < need:
            missing[sid] = need - take

    cur_pow = sum(cnt * _ship_stats(sid, sdata)[0] for sid, cnt in plan.items())
    while cur_pow + 1e-9 < req_pow:
        deficit = req_pow - cur_pow
        candidates: list[tuple[int, float, int, int]] = []
        for sid, avail_tot in rem.items():
            left = avail_tot - plan.get(sid, 0)
            if left <= 0:
                continue
            dmg, cap = _ship_stats(sid, sdata)
            if dmg > 0.0:
                candidates.append((sid, dmg, cap, left))
        if not candidates:
            break
        one_shot = [c for c in candidates if c[1] + 1e-9 >= deficit]
        if one_shot:
            chosen_sid, chosen_dmg, _, _ = min(one_shot, key=lambda c: (c[1], c[2], c[0]))
            add_cnt = 1
        else:
            chosen_sid, chosen_dmg, _, left = max(candidates, key=lambda c: (c[1], -c[2], -c[0]))
            add_cnt = max(1, min(left, int(deficit // chosen_dmg)))
        plan[chosen_sid] = plan.get(chosen_sid, 0) + add_cnt
        cur_pow += add_cnt * chosen_dmg

    cur_cap = sum(cnt * _ship_stats(sid, sdata)[1] for sid, cnt in plan.items())
    if cur_cap < want_spice:
        for cargo_sid in _CARGO_HULL_PREFERENCE:
            if cur_cap >= want_spice:
                break
            left = rem.get(cargo_sid, 0) - plan.get(cargo_sid, 0)
            if left <= 0:
                continue
            _, cap = _ship_stats(cargo_sid, sdata)
            if cap <= 0:
                continue
            take = min(left, math.ceil((want_spice - cur_cap) / cap))
            if take > 0:
                plan[cargo_sid] = plan.get(cargo_sid, 0) + take
                cur_cap += take * cap
    return (plan, missing)


def choose_alien_attack_ships(
    *,
    remaining_ships: Mapping[Any, Any],
    shipdata: Mapping[Any, Any],
    required_power: float,
    required_ships: Mapping[Any, Any],
    reward_spice: int,
    explicit_ships: Mapping[int, int] | None = None,
) -> AlienAttackPlan:
    """Choose minimum-ship wave allocation: required ships -> fewest-ship power -> cargo hulls."""
    rem = _normalize_int_counts(remaining_ships)
    req = _normalize_int_counts(required_ships)
    sdata = _normalize_shipdata(shipdata)
    req_pow = max(0.0, float(required_power))
    want_spice = max(0, int(reward_spice))

    if explicit_ships is not None:
        plan, missing, err = _apply_explicit_ships(explicit_ships, rem, req)
    else:
        plan, missing = _fill_power_and_cargo(rem, req, sdata, req_pow, want_spice)
        err = None

    total_power = round(sum(cnt * _ship_stats(sid, sdata)[0] for sid, cnt in plan.items()), 6)
    total_capacity = sum(cnt * _ship_stats(sid, sdata)[1] for sid, cnt in plan.items())
    power_shortfall = round(max(0.0, req_pow - total_power), 6)
    meets_ships = not missing
    meets_power = total_power + 1e-9 >= req_pow
    meets_cargo = total_capacity >= want_spice
    if err is None:
        if not plan:
            err = "Aborted: no ships available in wave fleet for attack."
        elif not meets_ships:
            err = f"Aborted: missing required wave ships {missing}."
        elif not meets_power:
            err = f"Aborted: wave fleet power {total_power} is below required {req_pow}."

    return AlienAttackPlan(
        ships={sid: cnt for sid, cnt in sorted(plan.items()) if cnt > 0},
        total_power=total_power,
        total_capacity=total_capacity,
        meets_required_ships=meets_ships,
        meets_required_power=meets_power,
        meets_reward_cargo=meets_cargo,
        missing_ships=missing,
        power_shortfall=power_shortfall,
        error=err,
    )


def pick_alien_origin_planet(
    planets: Sequence[HasPlanetCoords],
    *,
    target_galaxy: int,
    target_system: int,
    free_slots_by_pid: Mapping[int, int],
    active_planet_id: int | None = None,
    require_free_slot: bool = True,
) -> int | None:
    """Pick owned planet ID nearest to `(target_galaxy, target_system)` (requiring >= 1 free slot by default)."""
    ranked: list[tuple[int, float, int, int]] = []
    for p in planets:
        pid = int(p.planet_id or 0)
        if pid <= 0:
            continue
        has_free = free_slots_by_pid.get(pid, 0) > 0
        if require_free_slot and not has_free:
            continue
        coords = parse_coords(p.coords)
        dist = (
            float(galaxy_sector_distance(target_galaxy, target_system, [(coords.galaxy, coords.system)]))
            if coords is not None
            else float("inf")
        )
        active_tie = 0 if (active_planet_id is not None and pid == active_planet_id) else 1
        ranked.append((0 if has_free else 1, dist, active_tie, pid))
    if not ranked:
        return None
    ranked.sort()
    return ranked[0][3]


__all__ = [
    "AlienAttackPlan",
    "choose_alien_attack_ships",
    "pick_alien_origin_planet",
]
