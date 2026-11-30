"""Circular debris target scoring, RPH ranking, and funnel telemetry (pure domain logic)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import math

from backend.combat.flight import (
    DEFAULT_UNKNOWN_DEBRIS_RESOURCES,
    FLIGHT_SECONDS_SCALE,
    estimate_resource_per_hour,
    fleet_effective_speed,
)
from backend.combat.harvest_floor import MAX_RECYCLE_OUTBOUND_SECONDS
from backend.core.coercion import coerce_int
from backend.core.coords import circular_system_distance, flight_time_factor_parts, normalize_coords, parse_coords

_CROSS_GALAXY_RECYCLE_MAX_RT_SECONDS: float = 12.0 * 3600.0
_RECYCLE_PROBE_SHIPS: dict[str, int] = {"s11": 1}


@dataclass(frozen=True)
class DebrisSelectionStats:
    """Candidate funnel accounting for active debris target selection."""

    seen: int = 0
    kept: int = 0
    dropped_own: int = 0
    dropped_distance: int = 0
    dropped_limit: int = 0

    def to_dict(self) -> dict[str, object]:
        """Serialize stats into the JSON structure tracked by `plan_eval`."""
        return {
            "seen": int(self.seen),
            "kept": int(self.kept),
            "dropped": {
                "own": int(self.dropped_own),
                "distance": int(self.dropped_distance),
                "limit": int(self.dropped_limit),
            },
        }


@dataclass(frozen=True)
class RankedDebrisCandidate:
    """Single scored debris row returned by :func:`select_ranked_debris_indices`."""

    index: int
    coords: str
    is_own: bool
    known_total: int
    effective_total: int
    best_rph: float
    min_rt_seconds: float
    circular_sys_dist: int
    reachable: bool


def _is_debris_flight_reachable(orig_gal: int, tgt_gal: int, rt_seconds: float) -> bool:
    if (rt_seconds / 2.0) > MAX_RECYCLE_OUTBOUND_SECONDS + 1e-6:
        return False
    if orig_gal != tgt_gal and rt_seconds > _CROSS_GALAXY_RECYCLE_MAX_RT_SECONDS + 1e-6:
        return False
    return True


def _origin_coords_from_iterable(origin_coords: Iterable[str]) -> list[tuple[str, tuple[int, int, int]]]:
    out: list[tuple[str, tuple[int, int, int]]] = []
    seen: set[str] = set()
    for raw in origin_coords:
        nc = normalize_coords(str(raw or ""))
        if not nc or nc in seen:
            continue
        parsed_c = parse_coords(nc, strict_bounds=True)
        if parsed_c is None:
            continue
        seen.add(nc)
        out.append((nc, (parsed_c.galaxy, parsed_c.system, parsed_c.position)))
    return out


def _is_canonical_gsp(raw: str) -> bool:
    return (
        len(raw) == 9
        and raw[2] == ":"
        and raw[6] == ":"
        and raw[:2].isascii()
        and raw[:2].isdigit()
        and raw[3:6].isascii()
        and raw[3:6].isdigit()
        and raw[7:9].isascii()
        and raw[7:9].isdigit()
    )


def _best_same_and_cross_origin(
    same_origins: Sequence[tuple[int, int]] | None,
    cross_gals: Sequence[int],
    tg: int,
    tsys: int,
    tp: int,
) -> list[tuple[int, int, int]]:
    candidates: list[tuple[int, int, int]] = []
    if same_origins:
        best_same_key: tuple[int, int] | None = None
        best_same_pt: tuple[int, int, int] | None = None
        for osys, op in same_origins:
            if osys == tsys:
                key = (0, 0) if op == tp else (1, 0)
            else:
                ds = abs(osys - tsys)
                if ds > 200:
                    ds = 400 - ds
                key = (2, ds)
            if best_same_key is None or key < best_same_key:
                best_same_key = key
                best_same_pt = (tg, osys, op)
                if key == (0, 0):
                    break
        if best_same_pt is not None:
            candidates.append(best_same_pt)
    if cross_gals:
        best_dg: int | None = None
        best_og = 0
        for og in cross_gals:
            if og == tg:
                continue
            dg = abs(og - tg)
            if best_dg is None or dg < best_dg:
                best_dg = dg
                best_og = og
        if best_dg is not None:
            candidates.append((best_og, 1, 1))
    return candidates


def _score_debris_row(
    idx: int,
    rec: object,
    *,
    coords: str,
    is_own: bool,
    debris_lookup: Mapping[str, tuple[int, int, int, int]],
    origins_by_gal: Mapping[int, list[tuple[int, int]]],
    unique_gals: Sequence[int],
    has_origins: bool,
    rec_sqrt: float,
    rt_cache: dict[tuple[int, int, int, int, int, int], float],
) -> tuple[tuple[int, float, int, float, int, float, str], RankedDebrisCandidate]:
    d_tup = debris_lookup.get(coords)
    known_tot = max(0, sum(d_tup)) if d_tup is not None else 0
    eff_tot = known_tot if known_tot > 0 else DEFAULT_UNKNOWN_DEBRIS_RESOURCES
    scanned_ts = float(getattr(rec, "last_scanned_ts", 0.0) or 0.0)
    p_t = parse_coords(coords, strict_bounds=True)

    if has_origins and p_t is not None:
        tg, tsys, tp = p_t.galaxy, p_t.system, p_t.position
        t_parts = (tg, tsys, tp)
        best_key: tuple[int, float, int, float] | None = None
        for og, osys, op in _best_same_and_cross_origin(origins_by_gal.get(tg), unique_gals, tg, tsys, tp):
            same_sys = og == tg and osys == tsys
            ckey = (og, osys, op if same_sys else 0, tg, tsys, tp if same_sys else 0)
            rt_s = rt_cache.get(ckey)
            if rt_s is None:
                one_way_s = FLIGHT_SECONDS_SCALE * flight_time_factor_parts((og, osys, op), t_parts) / rec_sqrt
                rt_s = round(max(1.0, 2.0 * one_way_s), 2)
                rt_cache[ckey] = rt_s
            reachable = _is_debris_flight_reachable(og, tg, rt_s)
            rph = estimate_resource_per_hour(eff_tot, rt_s)
            circ_sys = circular_system_distance(osys, tsys) if og == tg else (1000 * abs(tg - og) + tsys)
            orig_key = (0 if reachable else 1, -rph, circ_sys, rt_s)
            if best_key is None or orig_key < best_key:
                best_key = orig_key
        assert best_key is not None
        tier, neg_rph, circ_sys, best_rt = best_key
        cand = RankedDebrisCandidate(
            index=idx,
            coords=coords,
            is_own=is_own,
            known_total=known_tot,
            effective_total=eff_tot,
            best_rph=-neg_rph,
            min_rt_seconds=best_rt,
            circular_sys_dist=circ_sys,
            reachable=(tier == 0),
        )
        return (tier, neg_rph, circ_sys, best_rt, -eff_tot, -scanned_ts, coords), cand

    cand = RankedDebrisCandidate(
        index=idx,
        coords=coords,
        is_own=is_own,
        known_total=known_tot,
        effective_total=eff_tot,
        best_rph=float(eff_tot),
        min_rt_seconds=0.0,
        circular_sys_dist=0,
        reachable=True,
    )
    return (0, -float(eff_tot), 0, 0.0, -eff_tot, -scanned_ts, coords), cand


def select_ranked_debris_indices(
    rows: Sequence[object],
    debris_lookup: Mapping[str, tuple[int, int, int, int]],
    *,
    origin_coords: Iterable[str] = (),
    researches: Mapping[str, object] | None = None,
    limit: int = 200,
    include_own: bool = False,
) -> tuple[tuple[RankedDebrisCandidate, ...], DebrisSelectionStats]:
    """Score all active debris rows by best-origin RPH (circular distance) before slicing `[:limit]`."""
    lim = max(1, coerce_int(limit, 200))
    origins = _origin_coords_from_iterable(origin_coords)
    own_coord_set = {nc for nc, _ in origins}
    origins_by_gal: dict[int, list[tuple[int, int]]] = {}
    for _nc, (og, osys, op) in origins:
        origins_by_gal.setdefault(og, []).append((osys, op))
    unique_gals = sorted(origins_by_gal)
    rec_speed = fleet_effective_speed(_RECYCLE_PROBE_SHIPS, researches)
    rec_sqrt = math.sqrt(rec_speed if rec_speed > 0.0 else 3000.0)
    rt_cache: dict[tuple[int, int, int, int, int, int], float] = {}

    seen = 0
    dropped_own = 0
    scored: list[tuple[tuple[int, float, int, float, int, float, str], RankedDebrisCandidate]] = []

    for idx, rec in enumerate(rows):
        raw_c = getattr(rec, "coords", "") or ""
        coords = (
            raw_c
            if (isinstance(raw_c, str) and _is_canonical_gsp(raw_c) and raw_c != "00:000:00")
            else normalize_coords(str(raw_c))
        )
        if not coords:
            continue
        seen += 1
        is_own = bool(getattr(rec, "is_own_planet", False)) or (coords in own_coord_set)
        if not include_own and is_own:
            dropped_own += 1
            continue
        scored.append(
            _score_debris_row(
                idx,
                rec,
                coords=coords,
                is_own=is_own,
                debris_lookup=debris_lookup,
                origins_by_gal=origins_by_gal,
                unique_gals=unique_gals,
                has_origins=bool(origins),
                rec_sqrt=rec_sqrt,
                rt_cache=rt_cache,
            )
        )

    scored.sort(key=lambda item: item[0])
    kept_cands = tuple(cand for _, cand in scored[:lim])
    cut_cands = scored[lim:]
    dropped_distance = sum(1 for _, c in cut_cands if not c.reachable)
    dropped_limit = sum(1 for _, c in cut_cands if c.reachable)
    stats = DebrisSelectionStats(
        seen=seen,
        kept=len(kept_cands),
        dropped_own=dropped_own,
        dropped_distance=dropped_distance,
        dropped_limit=dropped_limit,
    )
    return kept_cands, stats


_EMPTY_DEBRIS_TEXT_MARKERS: tuple[str, ...] = (
    "couldn't find any more",
    "could not find any more",
    "keine weiteren rohstoffe",
    "keine rohstoffe",
)
_RES_4_KEYS: tuple[str, str, str, str] = ("pig_iron", "metal", "kryptonite", "spice")


def compute_post_recycle_debris(
    parsed: Mapping[str, object] | None,
    prev_amounts: Mapping[str, object] | None,
    body_text: str = "",
) -> tuple[int, int, int, int]:
    """Compute remaining `(pig, metal, kry, spice)` debris after a `recycle_report` drops harvested haul."""
    p_map = parsed if isinstance(parsed, Mapping) else {}
    prev_map = prev_amounts if isinstance(prev_amounts, Mapping) else {}
    harv_raw = p_map.get("harvested")
    harv_map = harv_raw if isinstance(harv_raw, Mapping) else {}
    avail_raw = p_map.get("debris_available")
    avail_map = avail_raw if isinstance(avail_raw, Mapping) else {}

    ppig, pmet, pkry, pspi = (max(0, coerce_int(prev_map.get(k), 0)) for k in _RES_4_KEYS)
    hpig, hmet, hkry, hspi = (max(0, coerce_int(harv_map.get(k), 0)) for k in _RES_4_KEYS)
    apig = max(0, coerce_int(avail_map.get("pig_iron"), 0))
    amet = max(0, coerce_int(avail_map.get("metal"), 0))

    low = str(body_text or "").lower()
    if any(tok in low for tok in _EMPTY_DEBRIS_TEXT_MARKERS) and (hpig + hmet + hkry + hspi) == 0:
        return (0, 0, 0, 0)

    rpig = max(0, apig - hpig) if apig > hpig else max(0, ppig - hpig)
    rmet = max(0, amet - hmet) if amet > hmet else max(0, pmet - hmet)
    rkry = max(0, pkry - hkry)
    rspi = max(0, pspi - hspi)
    return (rpig, rmet, rkry, rspi)


__all__ = [
    "DebrisSelectionStats",
    "RankedDebrisCandidate",
    "compute_post_recycle_debris",
    "select_ranked_debris_indices",
]
