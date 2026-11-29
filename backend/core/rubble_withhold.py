"""Per-Recycler-hour withhold rule protecting high-yield local rubble against ALL transports (including P1)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import math
import re

from backend.core.catalog import SHIP_SLUG_BY_KEY, resolve_unit, safe_int
from backend.core.coercion import coerce_int
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.flight_math import estimate_fleet_flight_seconds
from backend.core.hub_drain import (
    colony_has_ready_harvest_debris,
    format_transport_abort_no_hulls,
    is_hub_transport_destination,
)
from backend.core.transport_hulls import (
    resolve_transport_exec_prefer_fast,
    resolve_transport_exec_recycler_flags,
    transport_hulls_available,
)

MAX_P1_RUBBLE_WITHHOLD_RT_SECONDS: float = 2700.0
_DEFAULT_S11_CARGO: int = 25_000
_DEBRIS_KEYS: tuple[str, ...] = ("debris_pig_iron", "debris_metal", "debris_kryptonite", "debris_spice")
_RECYCLER_JOB_RE = re.compile(r"\b(\d{1,9})\s*x?\s*(?:recyclers?|s11)\b", re.IGNORECASE | re.ASCII)


def s11_cargo_per_hull(state: object) -> int:
    """Return cargo capacity of a single `s11` Recycler including Miner specialization."""
    info = resolve_unit("ships", "recycler") or {}
    stats = info.get("stats") if isinstance(info, Mapping) else None
    base_cap = (
        max(1, coerce_int(stats.get("cargo"), _DEFAULT_S11_CARGO)) if isinstance(stats, Mapping) else _DEFAULT_S11_CARGO
    )
    specs = getattr(state, "specs", None)
    miner = min(100_000, max(0, coerce_int(specs.get("miner", 0), 0))) if isinstance(specs, Mapping) else 0
    return max(1, (base_cap * (100 + 5 * miner)) // 100)


def _debris_total_from_mapping(raw: Mapping[str, object]) -> int:
    tot = sum(max(0, coerce_int(raw.get(k, 0), 0)) for k in _DEBRIS_KEYS)
    if tot > 0:
        return tot
    return max(0, coerce_int(raw.get("debris_total", 0), 0))


def _collect_known_debris_coords(state: object) -> dict[str, int]:
    """Return `{norm_coords: known_debris}` combining `raid_targets` and `galaxy_debris_amounts`."""
    by_coords: dict[str, int] = {}
    for raw in getattr(state, "raid_targets", ()) or ():
        if not isinstance(raw, Mapping):
            continue
        tc = normalize_coords(str(raw.get("coords") or raw.get("target_coords") or ""))
        if not tc:
            continue
        known = _debris_total_from_mapping(raw)
        if known > 0 or bool(raw.get("has_debris", False)):
            by_coords[tc] = max(by_coords.get(tc, 0), known if known > 0 else _DEFAULT_S11_CARGO)
    rs = getattr(state, "raid_stats", None)
    raw_meta = rs.get("galaxy_debris_amounts") if isinstance(rs, Mapping) else None
    if isinstance(raw_meta, Mapping):
        for raw_c, raw_val in raw_meta.items():
            tc = normalize_coords(str(raw_c or ""))
            if not tc:
                continue
            known = (
                _debris_total_from_mapping(raw_val) if isinstance(raw_val, Mapping) else max(0, coerce_int(raw_val, 0))
            )
            if known > 0:
                by_coords[tc] = max(by_coords.get(tc, 0), known)
    return by_coords


def _in_flight_recycle_cap_by_coords(state: object, per_s11_cap: int) -> dict[str, int]:
    cap_by_tc: dict[str, int] = {}
    for job in getattr(state, "active_queues", ()) or ():
        if str(getattr(job, "category", "") or "").lower() != "fleet" or bool(getattr(job, "hostile", False)):
            continue
        name_s = str(getattr(job, "name", "") or "")
        detail_s = str(getattr(job, "detail", "") or "")
        if "recycle" not in name_s.lower() and "trümmer" not in name_s.lower():
            continue
        tc = normalize_coords(extract_coords_from_text(name_s))
        if not tc:
            continue
        qty = sum(max(0, coerce_int(m.group(1), 0)) for m in _RECYCLER_JOB_RE.finditer(f"{name_s} {detail_s}"))
        if qty > 0:
            cap_by_tc[tc] = cap_by_tc.get(tc, 0) + qty * per_s11_cap
    return cap_by_tc


def _transport_s11_rph(
    state: object,
    orig_c: str,
    dest_c: str,
    *,
    per_s11_cap: int,
    researches: Mapping[str, object] | None,
    transport_ships: Mapping[str, int] | None,
    transport_cargo_tot: int,
) -> float:
    if not dest_c:
        return 0.0
    ships_for_rt = transport_ships if (transport_ships and sum(transport_ships.values()) > 0) else {"s11": 1}
    tr_rt_s = estimate_fleet_flight_seconds(orig_c, dest_c, ships_for_rt, researches=researches, round_trip=True)
    per_s11_load = float(per_s11_cap)
    if transport_ships and transport_cargo_tot > 0:
        s11_cnt = max(0, safe_int(transport_ships.get("s11", 0), 0))
        if s11_cnt > 0:
            other_cap = 0
            for k, q in transport_ships.items():
                if k == "s11" or safe_int(q, 0) <= 0:
                    continue
                info = resolve_unit("ships", SHIP_SLUG_BY_KEY.get(k, k)) or {}
                stats = info.get("stats") if isinstance(info, Mapping) else None
                base = coerce_int(stats.get("cargo"), 0) if isinstance(stats, Mapping) else 0
                specs = getattr(state, "specs", None)
                miner = min(100_000, max(0, coerce_int(specs.get("miner", 0), 0))) if isinstance(specs, Mapping) else 0
                other_cap += safe_int(q, 0) * ((base * (100 + 5 * miner)) // 100)
            s11_cargo = min(s11_cnt * per_s11_cap, max(0, int(transport_cargo_tot) - other_cap))
            per_s11_load = max(0.0, float(s11_cargo) / float(s11_cnt))
    return (per_s11_load * 3600.0) / max(1.0, tr_rt_s)


def p1_rubble_s11_keep_for_trip(
    state: object,
    origin: object,
    dest_coords: object,
    *,
    researches: Mapping[str, object] | None = None,
    transport_ships: Mapping[str, int] | None = None,
    transport_cargo_tot: int = 0,
) -> int:
    """Return docked `s11` on `origin` withheld from ANY transport (including P1) for faster local rubble.

    When `origin`'s own slot (or a field within `MAX_P1_RUBBLE_WITHHOLD_RT_SECONDS`) yields strictly more
    resources per Recycler-hour than the transport flight, retain enough `s11` (up to all docked) to harvest it.
    """
    ships = getattr(origin, "ships", None) or {}
    avail_s11 = max(0, coerce_int(ships.get("s11", 0), 0))
    orig_c = normalize_coords(str(getattr(origin, "coords", "") or ""))
    dest_c = normalize_coords(str(dest_coords or ""))
    if avail_s11 <= 0 or not orig_c or not dest_c:
        return 0
    res_map = researches if isinstance(researches, Mapping) else getattr(state, "researches", None)
    per_s11_cap = s11_cargo_per_hull(state)
    debris_map = _collect_known_debris_coords(state)
    if not debris_map:
        return 0
    tr_rph = _transport_s11_rph(
        state,
        orig_c,
        dest_c,
        per_s11_cap=per_s11_cap,
        researches=res_map,
        transport_ships=transport_ships,
        transport_cargo_tot=transport_cargo_tot,
    )
    inflight_cap = _in_flight_recycle_cap_by_coords(state, per_s11_cap)
    keep = 0
    for tc, known_d in debris_map.items():
        rem_deb = max(0, known_d - inflight_cap.get(tc, 0))
        if rem_deb <= 0:
            continue
        rt_s = estimate_fleet_flight_seconds(orig_c, tc, {"s11": 1}, researches=res_map, round_trip=True)
        if tc != orig_c and rt_s > MAX_P1_RUBBLE_WITHHOLD_RT_SECONDS + 1e-6:
            continue
        need_s11 = max(1, math.ceil(rem_deb / per_s11_cap))
        eval_qty = min(avail_s11, need_s11)
        per_s11_load = min(float(per_s11_cap), float(rem_deb) / float(eval_qty))
        rub_rph = (per_s11_load * 3600.0) / max(1.0, rt_s)
        if rub_rph > tr_rph + 1e-6:
            keep = max(keep, eval_qty)
    return keep


def transport_s11_block_reason(
    state: object,
    origin: object,
    *,
    target_id: int | None = None,
    dest_coords: object = "",
    target_name: str = "",
    reason: str = "",
) -> str:
    """Return `'hub-bound'` or `'colony-harvest'` when `s11` is forbidden on this transport, else `''`."""
    if is_hub_transport_destination(
        state, target_id=target_id, dest_coords=dest_coords, target_name=target_name, reason=reason
    ):
        return "hub-bound"
    if colony_has_ready_harvest_debris(state, origin):
        return "colony-harvest"
    return ""


def trim_pool_for_p1_rubble(
    state: object,
    origin: object,
    dest_coords: object,
    pool_ships: Mapping[str, int],
    chosen_ships: Mapping[str, int],
    cargo_tot: int,
    *,
    researches: Mapping[str, object] | None = None,
    target_id: int | None = None,
    target_name: str = "",
    reason: str = "",
) -> dict[str, int] | None:
    """Return `pool_ships` with `s11` withheld when forbidden (`hub-bound`/`colony-harvest`) or slower than rubble."""
    if safe_int(chosen_ships.get("s11", 0), 0) <= 0:
        return None
    if transport_s11_block_reason(
        state, origin, target_id=target_id, dest_coords=dest_coords, target_name=target_name, reason=reason
    ):
        return {k: safe_int(v, 0) for k, v in pool_ships.items() if k != "s11" and safe_int(v, 0) > 0}
    keep = p1_rubble_s11_keep_for_trip(
        state,
        origin,
        dest_coords,
        researches=researches,
        transport_ships=chosen_ships,
        transport_cargo_tot=cargo_tot,
    )
    if keep <= 0:
        return None
    docked_s11 = max(0, coerce_int(((getattr(origin, "ships", None) or {}).get("s11", 0)), 0))
    allowed_s11 = max(0, docked_s11 - keep)
    if safe_int(chosen_ships.get("s11", 0), 0) <= allowed_s11:
        return None
    return {
        k: qty
        for k, v in pool_ships.items()
        if (qty := (min(safe_int(v, 0), allowed_s11) if k == "s11" else safe_int(v, 0))) > 0
    }


def select_p1_rubble_safe_ships(
    state: object,
    origin: object,
    dest_coords: object,
    ships: Mapping[str, int],
    cargo_units: int,
    *,
    miner_spec: int,
    prefer_fast_before_recycler: bool,
    raid_s3_reserve: int,
    select_fn: Callable[..., dict[str, int]],
    researches: Mapping[str, object] | None = None,
    target_id: int | None = None,
    target_name: str = "",
    reason: str = "",
) -> dict[str, int]:
    """Select transport hulls via `select_fn`, withholding `s11` for hub/harvest blocks or fast local rubble."""
    chosen = select_fn(
        ships,
        cargo_units,
        miner_spec_level=miner_spec,
        prefer_fast_before_recycler=prefer_fast_before_recycler,
        raid_s3_reserve=raid_s3_reserve,
    )
    trimmed = trim_pool_for_p1_rubble(
        state,
        origin,
        dest_coords,
        ships,
        chosen,
        cargo_units,
        researches=researches,
        target_id=target_id,
        target_name=target_name,
        reason=reason,
    )
    if trimmed is None:
        return chosen
    if not trimmed:
        return {}
    return select_fn(
        trimmed,
        cargo_units,
        miner_spec_level=miner_spec,
        prefer_fast_before_recycler=prefer_fast_before_recycler,
        raid_s3_reserve=raid_s3_reserve,
    )


def resolve_transport_exec_s11_limits(
    state: object,
    origin: object,
    *,
    target_id: int | None,
    target_name: str,
    reason: str,
    total_units: int,
    eff_rec_reserve: int,
    disallow_rec: bool,
) -> tuple[int, bool, int, bool]:
    """Return `(eff_rec_reserve, disallow_rec, max_explicit_s11, has_p1_withhold)` for executor."""
    dest_p = next((p for p in (getattr(state, "planets", ()) or ()) if int(p.planet_id) == int(target_id or 0)), None)
    dest_c = (
        getattr(dest_p, "coords", "") if dest_p is not None else extract_coords_from_text(f"{target_name} {reason}")
    )
    ships = getattr(origin, "ships", None) or {}
    docked_s11 = max(0, coerce_int(ships.get("s11", 0), 0))
    if transport_s11_block_reason(
        state, origin, target_id=target_id, dest_coords=dest_c, target_name=target_name, reason=reason
    ):
        return max(eff_rec_reserve, docked_s11), True, 0, True
    keep = p1_rubble_s11_keep_for_trip(
        state, origin, dest_c, researches=getattr(state, "researches", None), transport_cargo_tot=total_units
    )
    if keep <= 0:
        return eff_rec_reserve, disallow_rec, docked_s11, False
    new_resv = max(eff_rec_reserve, keep)
    return new_resv, (True if new_resv >= docked_s11 else disallow_rec), max(0, docked_s11 - new_resv), True


def select_exec_transport_ships(
    state: object,
    origin: object,
    *,
    cfg: object | None,
    priority: str,
    target_id: int | None,
    target_name: str,
    reason: str,
    total_units: int,
    fuel_reserve: int,
    reserved_s3: int,
    miner_spec: int,
    explicit_ships: Mapping[str, int] | None,
    select_fn: Callable[..., dict[str, int]],
) -> tuple[dict[str, int], int]:
    """Resolve `(ships_to_send, eff_rec_reserve)` for live transport execution respecting fast local rubble."""
    eff_rec_reserve, disallow_rec = resolve_transport_exec_recycler_flags(state, cfg, priority=priority, reason=reason)
    eff_rec_reserve, disallow_rec, max_explicit_s11, has_p1_withhold = resolve_transport_exec_s11_limits(
        state,
        origin,
        target_id=target_id,
        target_name=target_name,
        reason=reason,
        total_units=total_units,
        eff_rec_reserve=eff_rec_reserve,
        disallow_rec=disallow_rec,
    )
    origin_ships = getattr(origin, "ships", None) or {}
    if explicit_ships is not None:
        ships_to_send = {
            k: cnt_ok
            for k, cnt in explicit_ships.items()
            if (
                cnt_ok := min(
                    cnt,
                    max_explicit_s11
                    if (has_p1_withhold and k == "s11")
                    else max(0, safe_int(origin_ships.get(k, 0), 0)),
                )
            )
            > 0
        }
        return ships_to_send, eff_rec_reserve
    avail_tr = transport_hulls_available(
        origin_ships, reserved_s3=reserved_s3, recycler_reserve=eff_rec_reserve, disallow_recycler=disallow_rec
    )
    prefer_fast = resolve_transport_exec_prefer_fast(state, cfg, reason=reason)
    return (
        select_fn(
            avail_tr, total_units + fuel_reserve, miner_spec_level=miner_spec, prefer_fast_before_recycler=prefer_fast
        ),
        eff_rec_reserve,
    )


def transport_abort_no_hulls_message(
    state: object,
    origin: object,
    *,
    target_id: int | None = None,
    target_name: str = "",
    reason: str = "",
    eff_rec_reserve: int = 0,
) -> str:
    """Return specific aborted `ExecutionResult` reason when zero transport cargo hulls remain."""
    coords = str(getattr(origin, "coords", "") or "")
    block = transport_s11_block_reason(state, origin, target_id=target_id, target_name=target_name, reason=reason)
    return format_transport_abort_no_hulls(coords, block, eff_rec_reserve)


__all__ = [
    "MAX_P1_RUBBLE_WITHHOLD_RT_SECONDS",
    "p1_rubble_s11_keep_for_trip",
    "resolve_transport_exec_s11_limits",
    "s11_cargo_per_hull",
    "select_exec_transport_ships",
    "select_p1_rubble_safe_ships",
    "transport_abort_no_hulls_message",
    "transport_s11_block_reason",
    "trim_pool_for_p1_rubble",
]
