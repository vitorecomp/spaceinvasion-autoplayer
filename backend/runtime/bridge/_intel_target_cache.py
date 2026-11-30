"""Per-gateway token-scoped cache, debris hydration, and target dict helpers for intel gateway."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
import math
import threading
from typing import Protocol
from weakref import WeakKeyDictionary

from backend.combat.debris_targets import DebrisSelectionStats, RankedDebrisCandidate
from backend.core.catalog import cap_json_int
from backend.db.dto import SpyTargetRecord
from backend.db.dto.serializers import spy_target_to_dict
from backend.db.queries import query_battle_debris_fallbacks, query_recycle_debris_candidates
from backend.db.store import DatabaseStore
from backend.parsing.inbox import is_non_recycle_fleet_notice_text

_PLANNER_CACHE_LOCK = threading.Lock()
_PLANNER_CACHE_BY_GW: WeakKeyDictionary[
    object, tuple[tuple[int, int, int], dict[tuple[bool, bool], list[dict[str, object]]]]
] = WeakKeyDictionary()
_DEBRIS_CACHE_BY_GW: WeakKeyDictionary[
    object, tuple[tuple[int, int, int], dict[tuple[object, ...], tuple[list[dict[str, object]], DebrisSelectionStats]]]
] = WeakKeyDictionary()


class _DebrisGatewayProto(Protocol):
    _store: DatabaseStore

    def load_meta_json(self, key: str) -> object: ...


def _safe_nonneg_int(val: object) -> int:
    if isinstance(val, bool):
        return 0
    if isinstance(val, int):
        return max(0, val)
    if isinstance(val, float):
        return max(0, int(val)) if math.isfinite(val) else 0
    if isinstance(val, str):
        try:
            fval = float(val.strip())
        except (ValueError, OverflowError):
            return 0
        if not math.isfinite(fval):
            return 0
        try:
            return max(0, int(fval))
        except OverflowError:
            return 0
    return 0


def build_debris_lookup_for_db(
    gw: _DebrisGatewayProto, debris_coords: Sequence[str]
) -> dict[str, tuple[int, int, int, int]]:
    """Build `{coords: (pig_iron, metal, kryptonite, spice)}` from meta + battle/recycle fallbacks."""
    if not debris_coords:
        return {}
    lookup: dict[str, tuple[int, int, int, int]] = {}
    raw_meta = gw.load_meta_json("galaxy_debris_amounts")
    if isinstance(raw_meta, Mapping):
        for nc in debris_coords:
            entry = raw_meta.get(nc)
            if isinstance(entry, Sequence) and not isinstance(entry, (str, bytes)) and len(entry) >= 4:
                dp = cap_json_int(_safe_nonneg_int(entry[0]))
                dm = cap_json_int(_safe_nonneg_int(entry[1]))
                dk = cap_json_int(_safe_nonneg_int(entry[2]))
                ds = cap_json_int(_safe_nonneg_int(entry[3]))
                if dp + dm + dk + ds > 0:
                    lookup[nc] = (dp, dm, dk, ds)
    missing = [c for c in debris_coords if c not in lookup]
    if not missing:
        return lookup
    with gw._store.session() as session:
        lookup.update(query_battle_debris_fallbacks(session, missing))
        still_missing = [c for c in missing if c not in lookup]
        if still_missing:
            still_set = set(still_missing)
            for nc, ap, am, hp, hm, raw_txt in query_recycle_debris_candidates(session, still_missing):
                if not nc or nc not in still_set or nc in lookup or is_non_recycle_fleet_notice_text(raw_txt):
                    continue
                dp, dm = max(0, ap - hp), max(0, am - hm)
                if dp + dm > 0:
                    lookup[nc] = (cap_json_int(dp), cap_json_int(dm), 0, 0)
    return lookup


def enrich_debris_target_list(gw: _DebrisGatewayProto, targets: list[dict[str, object]]) -> None:
    """Attach `debris_*` fields in place for targets marked `has_debris`."""
    coords = [str(t["coords"]) for t in targets if t.get("has_debris") and t.get("coords")]
    if not coords:
        return
    lookup = build_debris_lookup_for_db(gw, coords)
    for t in targets:
        c = str(t.get("coords") or "")
        if t.get("has_debris") and c in lookup:
            dp, dm, dk, ds = lookup[c]
            t["debris_pig_iron"] = dp
            t["debris_metal"] = dm
            t["debris_kryptonite"] = dk
            t["debris_spice"] = ds
            t["debris_total"] = cap_json_int(dp + dm + dk + ds)


def copy_spy_target_dict(row: Mapping[str, object]) -> dict[str, object]:
    """Return a mutable shallow copy of one spy/raid target dict including nested resource/ship maps."""
    copied = dict(row)
    for key in ("resources", "fleet", "defense"):
        sub = copied.get(key)
        if isinstance(sub, Mapping):
            copied[key] = dict(sub)
    return copied


def assemble_debris_target_dicts(
    kept_cands: Sequence[RankedDebrisCandidate],
    cand_coords: Sequence[str],
    dtos_by_coords: Mapping[str, SpyTargetRecord],
    lookup: Mapping[str, tuple[int, int, int, int]],
) -> list[dict[str, object]]:
    """Hydrate selected ranked debris candidates with full spy target DTO fields and debris breakdown."""
    out: list[dict[str, object]] = []
    for cand in kept_cands:
        rec = dtos_by_coords.get(cand_coords[cand.index])
        if rec is None:
            continue
        t = spy_target_to_dict(rec)
        if bool(rec.is_own_planet) or cand.is_own:
            t["is_own_planet"] = True
        c = str(t["coords"])
        if t["has_debris"] and c in lookup:
            dp, dm, dk, ds = lookup[c]
            t["debris_pig_iron"] = dp
            t["debris_metal"] = dm
            t["debris_kryptonite"] = dk
            t["debris_spice"] = ds
            t["debris_total"] = cap_json_int(dp + dm + dk + ds)
        out.append(t)
    return out


def _safe_cache_atom(val: object) -> tuple[int, object]:
    if isinstance(val, bool):
        return (0, val)
    if isinstance(val, int):
        return (1, val)
    if isinstance(val, float):
        return (2, val) if math.isfinite(val) else (3, str(val))
    if isinstance(val, str):
        return (4, val)
    return (5, repr(val))


def _research_cache_key(
    researches: Mapping[str, object] | None,
) -> tuple[tuple[tuple[int, object], tuple[int, object]], ...]:
    if not isinstance(researches, Mapping) or not researches:
        return ()
    return tuple(sorted((_safe_cache_atom(k), _safe_cache_atom(v)) for k, v in researches.items()))


def get_cached_planner_targets(
    owner: object,
    tok: tuple[int, int, int],
    *,
    include_light_red: bool,
    include_free_colonies: bool,
    loader: Callable[[], list[dict[str, object]]],
) -> list[dict[str, object]]:
    """Return `get_planner_raid_targets` rows cached per `(owner, raid_targets_change_token)`."""
    sub_key = (bool(include_light_red), bool(include_free_colonies))
    with _PLANNER_CACHE_LOCK:
        entry = _PLANNER_CACHE_BY_GW.get(owner)
        if entry is not None and entry[0] == tok and (hit := entry[1].get(sub_key)) is not None:
            return [copy_spy_target_dict(r) for r in hit]
    fresh = loader()
    stored = [copy_spy_target_dict(r) for r in fresh]
    with _PLANNER_CACHE_LOCK:
        entry = _PLANNER_CACHE_BY_GW.get(owner)
        by_args = dict(entry[1]) if (entry is not None and entry[0] == tok) else {}
        if len(by_args) >= 8:
            by_args.clear()
        by_args[sub_key] = stored
        _PLANNER_CACHE_BY_GW[owner] = (tok, by_args)
    return fresh


def get_cached_debris_targets(
    owner: object,
    tok: tuple[int, int, int],
    *,
    origin_coords: Iterable[str],
    researches: Mapping[str, object] | None,
    limit: int,
    include_own: bool,
    loader: Callable[[], tuple[list[dict[str, object]], DebrisSelectionStats]],
) -> tuple[list[dict[str, object]], DebrisSelectionStats]:
    """Return `get_active_debris_targets_with_stats` cached per `(owner, raid_targets_change_token, args)`."""
    origins = origin_coords if isinstance(origin_coords, tuple) else tuple(str(c) for c in origin_coords)
    sub_key: tuple[object, ...] = (
        tuple(str(c) for c in origins),
        _research_cache_key(researches),
        int(limit),
        bool(include_own),
    )
    with _PLANNER_CACHE_LOCK:
        entry = _DEBRIS_CACHE_BY_GW.get(owner)
        if entry is not None and entry[0] == tok and (hit := entry[1].get(sub_key)) is not None:
            return [copy_spy_target_dict(r) for r in hit[0]], hit[1]
    rows, stats = loader()
    stored = ([copy_spy_target_dict(r) for r in rows], stats)
    with _PLANNER_CACHE_LOCK:
        entry = _DEBRIS_CACHE_BY_GW.get(owner)
        by_args = dict(entry[1]) if (entry is not None and entry[0] == tok) else {}
        if len(by_args) >= 8:
            by_args.clear()
        by_args[sub_key] = stored
        _DEBRIS_CACHE_BY_GW[owner] = (tok, by_args)
    return rows, stats


__all__ = [
    "assemble_debris_target_dicts",
    "build_debris_lookup_for_db",
    "copy_spy_target_dict",
    "enrich_debris_target_list",
    "get_cached_debris_targets",
    "get_cached_planner_targets",
]
