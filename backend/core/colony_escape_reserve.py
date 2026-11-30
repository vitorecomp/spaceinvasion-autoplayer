"""Per-colony P0 Escape Transmitter (`s3`) reserve sizing, staging, and pool deduction math."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import math
import time
from typing import Protocol

from backend.core import catalog
from backend.core._colony_escape_reserve_helpers import (
    COLONY_RESERVE_HUB_RAID_24H_META_KEY as COLONY_RESERVE_HUB_RAID_24H_META_KEY,
)
from backend.core._colony_escape_reserve_helpers import (
    COLONY_RESERVE_LEDGER_META_KEY as COLONY_RESERVE_LEDGER_META_KEY,
)
from backend.core._colony_escape_reserve_helpers import (
    HUB_RAID_KEEP_FLOOR_S3 as HUB_RAID_KEEP_FLOOR_S3,
)
from backend.core._colony_escape_reserve_helpers import (
    extract_hub_ledger_stats,
    extract_hub_raid_keep_s3,
    inflight_s3_maps,
)
from backend.core._model_helpers import normalize_planet_type
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import resolve_starbase_hub_planet_id
from backend.core.model import GameState, PlanetState, Resources, is_undersized_fresh_colony
from backend.core.shipyard_ledger import simulate_planet_shipyard_queue

COLONY_ESCAPE_RESERVE_TAG: str = "[Colony escape reserve]"
COLONY_PEAK_MKS_24H_META_KEY: str = "colony_peak_mks_24h"
COLONY_ESCAPE_RESERVE_DEFAULT_MAX: int = 25
COLONY_ESCAPE_RESERVE_MIN_WF: int = 8
COLONY_ESCAPE_RESERVE_DIFFUSION_KEY: str = "r5"
COLONY_ESCAPE_RESERVE_MIN_DIFFUSION: int = 8
COLONY_ESCAPE_RESERVE_BATCH_MAX: int = 10
COLONY_ESCAPE_RESERVE_KRYP_INFLOW_SHARE: float = 0.10
_TRANSMITTER_KEY: str = "s3"
_TRANSMITTER_SLUG: str = "transmitter"
_TRANSMITTER_DEFAULT_CARGO: int = 250_000
_TRANSMITTER_DEFAULT_COST: Resources = Resources(0, 25_000, 25_000, 0)


@dataclass(frozen=True)
class ColonyReserveEntry:
    """Computed Transmitter (`s3`) reserve status for one non-hub normal colony."""

    planet_id: int
    coords: str
    name: str
    cur_kryptonite: int
    cur_mks: int
    peak_mks: int
    target: int
    docked_s3: int
    inbound_station_s3: int
    escape_inflight_s3: int
    local_queued_s3: int
    reserved_docked_s3: int
    deficit: int


@dataclass(frozen=True)
class ColonyEscapeReservePlan:
    """Empire-wide per-colony escape reserve allocation and Hub staging state."""

    enabled: bool
    cap_per_planet: int
    cap_per_s3: int
    hub_planet_id: int | None
    entries: tuple[ColonyReserveEntry, ...]
    target_by_pid: dict[int, int]
    docked_reserved_by_pid: dict[int, int]
    deficit_by_pid: dict[int, int]
    hub_docked_s3: int
    hub_staged_s3: int
    hub_queued_reserve_s3: int
    local_queued_reserve_s3: int
    ordered_1h: int
    ordered_72h: int
    stationed_72h: int
    total_target: int
    total_deficit: int
    total_non_raid_s3: int
    total_non_raid_queued_s3: int
    ledger_staged_s3: int = 0
    hub_raid_keep_s3: int = 0
    hub_idle_surplus_s3: int = 0

    def reserved_docked_on(self, planet_id: int) -> int:
        """Return docked `s3` on `planet_id` hidden from raids, loans, transports, and non-reserve stationing."""
        if not self.enabled:
            return 0
        if self.hub_planet_id is not None and int(planet_id) == int(self.hub_planet_id):
            return self.hub_staged_s3
        return self.docked_reserved_by_pid.get(int(planet_id), 0)


def _resolve_now_ts(state: object, now_ts: float | None) -> float:
    if now_ts is not None and math.isfinite(now_ts) and now_ts > 0.0:
        return float(now_ts)
    st_ts = coerce_finite_float(getattr(state, "timestamp", 0.0), 0.0)
    return st_ts if st_ts > 0.0 else time.time()


def transmitter_cargo_capacity(state: object) -> int:
    """Return cargo capacity of a single `s3` Transmitter including Miner specialization bonus."""
    info = catalog.resolve_unit("ships", _TRANSMITTER_SLUG) or {}
    stats = info.get("stats") if isinstance(info, Mapping) else None
    base_cap = (
        max(1, coerce_int(stats.get("cargo"), _TRANSMITTER_DEFAULT_CARGO))
        if isinstance(stats, Mapping)
        else _TRANSMITTER_DEFAULT_CARGO
    )
    specs = getattr(state, "specs", None)
    miner = min(100_000, max(0, coerce_int(specs.get("miner", 0), 0))) if isinstance(specs, Mapping) else 0
    return max(1, (base_cap * (100 + 5 * miner)) // 100)


def transmitter_unit_cost(planet: object | None = None) -> Resources:
    """Return resource cost for one `s3` Transmitter from `planet.ship_offers` or canonical catalog."""
    for off in getattr(planet, "ship_offers", None) or ():
        if coerce_int(getattr(off, "unit_id", 0), 0) == 3:
            cost = getattr(off, "cost", None)
            if isinstance(cost, Resources) and not cost.is_zero():
                return cost
    info = catalog.resolve_unit("ships", _TRANSMITTER_SLUG) or {}
    raw_c = info.get("base_cost") if isinstance(info, Mapping) else None
    if isinstance(raw_c, Mapping):
        return Resources(
            *(max(0, coerce_int(raw_c.get(k, 0), 0)) for k in ("pig_iron", "metal", "kryptonite", "spice"))
        )
    return _TRANSMITTER_DEFAULT_COST


def resolve_colony_reserve_hub_planet_id(state: object) -> int | None:
    """Return hub planet ID matching `select_hub_planet` (`b8 >= 1`, active tiebreak) with WF fallback."""
    eligible = [
        p
        for p in (getattr(state, "planets", ()) or ())
        if normalize_planet_type(getattr(p, "planet_type", "normal")) != "raid"
        and "[rk]" not in str(getattr(p, "name", "") or "").lower()
    ]
    if not eligible:
        return None
    active_pid = getattr(state, "active_planet_id", None)
    best = max(
        eligible,
        key=lambda p: (
            p.building_level(8) if hasattr(p, "building_level") else 0,
            1 if (active_pid is not None and int(p.planet_id) == int(active_pid)) else 0,
        ),
    )
    if (best.building_level(8) if hasattr(best, "building_level") else 0) >= 1:
        return int(best.planet_id)
    if isinstance(state, GameState):
        return resolve_starbase_hub_planet_id(state)
    best_wf = max(eligible, key=lambda p: p.building_level(9) if hasattr(p, "building_level") else 0)
    return int(best_wf.planet_id)


def extract_colony_peak_mks(state: object, planet: object) -> int:
    """Return `max(cur_MKS, max_24h_MKS)` from live stock and `state.raid_stats['colony_peak_mks_24h']`."""
    res = getattr(planet, "resources", None)
    cur_mks = (
        max(0, coerce_int(getattr(res, "metal", 0), 0))
        + max(0, coerce_int(getattr(res, "kryptonite", 0), 0))
        + max(0, coerce_int(getattr(res, "spice", 0), 0))
    )
    rs = getattr(state, "raid_stats", None)
    raw_peaks = rs.get(COLONY_PEAK_MKS_24H_META_KEY) if isinstance(rs, Mapping) else None
    if not isinstance(raw_peaks, Mapping):
        return cur_mks
    pid = max(0, coerce_int(getattr(planet, "planet_id", 0), 0))
    coords = normalize_coords(str(getattr(planet, "coords", "") or ""))
    peak = cur_mks
    for key in (str(pid) if pid > 0 else "", coords):
        if key and key in raw_peaks:
            peak = max(peak, max(0, coerce_int(raw_peaks.get(key), 0)))
    return peak


def colony_reserve_target(peak_mks: int, *, cap_per_s3: int, cap_max: int) -> int:
    """Return `min(cap_max, ceil(peak_mks / cap_per_s3))` (`0` when `cap_max <= 0` or `peak_mks <= 0`)."""
    if cap_max <= 0 or peak_mks <= 0:
        return 0
    step = max(1, int(cap_per_s3))
    return min(int(cap_max), (int(peak_mks) + step - 1) // step)


def _collect_colony_entries(
    state: GameState, *, hub_pid: int | None, cap_max: int, cap_per_s3: int, min_fields: int, ref_now: float
) -> tuple[PlanetState | None, list[ColonyReserveEntry], int, int]:
    planets = getattr(state, "planets", ()) or ()
    hub_planet = next((p for p in planets if hub_pid is not None and int(p.planet_id) == int(hub_pid)), None)
    hub_coords = normalize_coords(str(getattr(hub_planet, "coords", "") or "")) if hub_planet is not None else ""
    inbound_map, esc_map, convoy_map = inflight_s3_maps(state, hub_coords=hub_coords)
    entries: list[ColonyReserveEntry] = []
    local_queued_total = owned_reserve_total = 0
    for planet in planets:
        if hub_planet is not None and int(planet.planet_id) == int(hub_planet.planet_id):
            continue
        ptype = normalize_planet_type(getattr(planet, "planet_type", "normal"))
        if (
            ptype in ("raid", "asteroid")
            or "[rk]" in str(getattr(planet, "name", "") or "").lower()
            or is_undersized_fresh_colony(planet, state, min_fields)
        ):
            continue
        cur_kryptonite = max(0, coerce_int(planet.resources.kryptonite, 0))
        cur_mks = (
            max(0, coerce_int(planet.resources.metal, 0))
            + cur_kryptonite
            + max(0, coerce_int(planet.resources.spice, 0))
        )
        peak_mks = extract_colony_peak_mks(state, planet)
        target = colony_reserve_target(peak_mks, cap_per_s3=cap_per_s3, cap_max=cap_max)
        norm_c = normalize_coords(str(getattr(planet, "coords", "") or ""))
        docked_s3 = max(0, coerce_int((planet.ships or {}).get(_TRANSMITTER_KEY, 0), 0))
        inbound_s3 = inbound_map.get(norm_c, 0) if norm_c else 0
        esc_s3 = (esc_map.get(norm_c, 0) + convoy_map.get(norm_c, 0)) if norm_c else 0
        local_q = int(simulate_planet_shipyard_queue(state, planet, now_ts=ref_now).unfinished_by_ship.get(3, 0))
        covered_owned = docked_s3 + inbound_s3 + esc_s3
        owned_reserve_total += min(target, covered_owned)
        local_queued_total += min(local_q, max(0, target - covered_owned))
        entries.append(
            ColonyReserveEntry(
                planet_id=int(planet.planet_id),
                coords=norm_c,
                name=str(getattr(planet, "name", "") or ""),
                cur_kryptonite=cur_kryptonite,
                cur_mks=cur_mks,
                peak_mks=peak_mks,
                target=target,
                docked_s3=docked_s3,
                inbound_station_s3=inbound_s3,
                escape_inflight_s3=esc_s3,
                local_queued_s3=local_q,
                reserved_docked_s3=min(docked_s3, target),
                deficit=max(0, target - covered_owned - local_q),
            )
        )
    return hub_planet, entries, owned_reserve_total, local_queued_total


def compute_colony_escape_reserves(
    state: GameState, config: object | None = None, *, now_ts: float | None = None
) -> ColonyEscapeReservePlan:
    """Compute per-colony escape Transmitter targets, Hub staged/queued counts, and fleet deductions."""
    cap_max = max(
        0,
        coerce_int(
            getattr(config, "colony_escape_reserve_max_per_planet", COLONY_ESCAPE_RESERVE_DEFAULT_MAX),
            COLONY_ESCAPE_RESERVE_DEFAULT_MAX,
        ),
    )
    cap_per_s3 = transmitter_cargo_capacity(state)
    hub_pid = resolve_colony_reserve_hub_planet_id(state)
    if cap_max <= 0:
        return ColonyEscapeReservePlan(False, 0, cap_per_s3, hub_pid, (), {}, {}, {}, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    ref_now = _resolve_now_ts(state, now_ts)
    min_fields = max(50, coerce_int(getattr(config, "min_colony_fields", 300), 300))
    hub_planet, entries, owned_col_s3, local_q_s3 = _collect_colony_entries(
        state, hub_pid=hub_pid, cap_max=cap_max, cap_per_s3=cap_per_s3, min_fields=min_fields, ref_now=ref_now
    )
    hub_docked_s3 = max(0, coerce_int((hub_planet.ships or {}).get(_TRANSMITTER_KEY, 0), 0)) if hub_planet else 0
    hub_unfinished_s3 = (
        int(simulate_planet_shipyard_queue(state, hub_planet, now_ts=ref_now).unfinished_by_ship.get(3, 0))
        if hub_planet is not None
        else 0
    )
    ord_1h, ord_72h, st_72h, hub_q_s3, staged_bal_72h = extract_hub_ledger_stats(
        state, hub_planet, hub_unfinished_s3=hub_unfinished_s3, ref_now=ref_now
    )
    ledger_staged_s3 = min(hub_docked_s3, max(0, staged_bal_72h - hub_q_s3))
    hub_raid_keep_s3, hub_idle_surplus_s3 = extract_hub_raid_keep_s3(
        state, hub_planet, ledger_staged_s3=ledger_staged_s3, hub_docked_s3=hub_docked_s3
    )
    untagged_above_floor = max(0, (hub_docked_s3 - ledger_staged_s3) - HUB_RAID_KEEP_FLOOR_S3)
    hub_escape_draw_s3 = ledger_staged_s3 + max(hub_idle_surplus_s3, untagged_above_floor)
    total_deficit = sum(e.deficit for e in entries)
    hub_staged_s3 = min(hub_docked_s3, total_deficit, hub_escape_draw_s3)
    return ColonyEscapeReservePlan(
        enabled=True,
        cap_per_planet=cap_max,
        cap_per_s3=cap_per_s3,
        hub_planet_id=hub_pid,
        entries=tuple(entries),
        target_by_pid={e.planet_id: e.target for e in entries},
        docked_reserved_by_pid={e.planet_id: e.reserved_docked_s3 for e in entries},
        deficit_by_pid={e.planet_id: e.deficit for e in entries},
        hub_docked_s3=hub_docked_s3,
        hub_staged_s3=hub_staged_s3,
        hub_queued_reserve_s3=hub_q_s3,
        local_queued_reserve_s3=local_q_s3,
        ordered_1h=ord_1h,
        ordered_72h=ord_72h,
        stationed_72h=st_72h,
        total_target=sum(e.target for e in entries),
        total_deficit=total_deficit,
        total_non_raid_s3=owned_col_s3 + hub_staged_s3,
        total_non_raid_queued_s3=local_q_s3 + hub_q_s3,
        ledger_staged_s3=ledger_staged_s3,
        hub_raid_keep_s3=hub_raid_keep_s3,
        hub_idle_surplus_s3=hub_idle_surplus_s3,
    )


def reserved_s3_for_planet(
    state: GameState | None, config: object | None, planet_id: int, *, now_ts: float | None = None
) -> int:
    """Return docked `s3` Transmitters reserved on `planet_id`."""
    return (
        0
        if state is None
        else compute_colony_escape_reserves(state, config, now_ts=now_ts).reserved_docked_on(planet_id)
    )


def compute_reserves_for_planets(
    state: GameState | None,
    planets: Iterable[PlanetState],
    config: object | None = None,
) -> ColonyEscapeReservePlan:
    """Compute colony escape reserves using `state` or a fallback synthesized from `planets`."""
    eff_state = (
        state
        if state is not None
        else GameState(universe_id=0, user_id=0, nickname="", timestamp=0.0, planets=tuple(planets))
    )
    return compute_colony_escape_reserves(eff_state, config)


def station_has_unreserved_hull(ships: Mapping[str, int], reason: object, reserved_s3: int) -> bool:
    """Return True when `ships` retains a stationable hull beyond `reserved_s3`."""
    is_resv_st = COLONY_ESCAPE_RESERVE_TAG in str(reason or "")
    return any(
        (coerce_int(v, 0) - (0 if is_resv_st or k != _TRANSMITTER_KEY else reserved_s3)) > 0
        for k, v in ships.items()
        if k != "s9"
    )


class _KindReasonLike(Protocol):
    @property
    def kind(self) -> str: ...

    @property
    def reason(self) -> str: ...


class _PriorityKindReasonLike(_KindReasonLike, Protocol):
    @property
    def priority(self) -> str: ...


def is_colony_escape_reserve_station(action: _KindReasonLike) -> bool:
    """Return True when `action` is a `[Colony escape reserve]` `STATION` deployment."""
    return str(action.kind or "").strip().upper() == "STATION" and COLONY_ESCAPE_RESERVE_TAG in str(action.reason or "")


def is_p1_colony_escape_reserve_station(action: _PriorityKindReasonLike) -> bool:
    """Return True when `action` is a `P1` deficit `[Colony escape reserve]` `STATION` deployment."""
    return str(action.priority or "").strip().upper() == "P1" and is_colony_escape_reserve_station(action)


__all__ = [
    "COLONY_ESCAPE_RESERVE_BATCH_MAX",
    "COLONY_ESCAPE_RESERVE_DEFAULT_MAX",
    "COLONY_ESCAPE_RESERVE_DIFFUSION_KEY",
    "COLONY_ESCAPE_RESERVE_KRYP_INFLOW_SHARE",
    "COLONY_ESCAPE_RESERVE_MIN_DIFFUSION",
    "COLONY_ESCAPE_RESERVE_MIN_WF",
    "COLONY_ESCAPE_RESERVE_TAG",
    "COLONY_PEAK_MKS_24H_META_KEY",
    "COLONY_RESERVE_HUB_RAID_24H_META_KEY",
    "COLONY_RESERVE_LEDGER_META_KEY",
    "HUB_RAID_KEEP_FLOOR_S3",
    "ColonyEscapeReservePlan",
    "ColonyReserveEntry",
    "colony_reserve_target",
    "compute_colony_escape_reserves",
    "compute_reserves_for_planets",
    "extract_colony_peak_mks",
    "is_colony_escape_reserve_station",
    "is_p1_colony_escape_reserve_station",
    "reserved_s3_for_planet",
    "resolve_colony_reserve_hub_planet_id",
    "station_has_unreserved_hull",
    "transmitter_cargo_capacity",
    "transmitter_unit_cost",
]
