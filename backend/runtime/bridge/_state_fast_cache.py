"""Fast GameState serialization, cached sanitized sections, and pre-encoded `/state` JSON bytes."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
import copy
from dataclasses import asdict, dataclass, field, replace
import json
import threading
from weakref import WeakKeyDictionary

from backend.core.catalog.json_sanitize import PreEncodedJsonDict
from backend.core.model import GameState
from backend.runtime._lock_timing import note_state_cache_stats, timed_state_phase
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_gateway_hot import deferred_hot_dispatch_scope
from backend.runtime.bridge._db_token_scope import db_snapshot_xid_cache_scope
from backend.runtime.bridge._helpers import safe_api_int, sanitize_finite_json, sanitize_json_dict
from backend.runtime.bridge._hostile_lifecycle import resolve_seconds_since_last_valid_home_observation
from backend.runtime.bridge._runtime_persist_scope import is_sync_state_snapshot_forced
from backend.runtime.bridge._snapshot_rebuilder import defer_snapshot_dirty_scope

_RS_HEAVY_KEYS: tuple[str, ...] = (
    "per_target",
    "history",
    "battle_reports",
    "telemetry_summary",
    "page_cost_economics",
    "slot_saturation",
    "slot_yardstick_history",
    "raid_shortfalls",
    "open_price_economics",
    "hub_lender",
    "hub_lender_cooldowns",
    "hub_lender_resource_locks",
    "hub_lender_inflow",
    "station_s11_received_6h",
    "station_s11_peak_48h",
    "shipyard_orders",
    "bash_blocks",
    "blocked_targets",
    "hub_truth",
    "value_plan",
)


class PreEncodedJsonResponse(PreEncodedJsonDict):
    """Pre-sanitized `/state` response dictionary carrying optional pre-encoded UTF-8 JSON bytes."""

    def __init__(self, data: Mapping[str, object] | None = None, *, encoded_bytes: bytes | None = None) -> None:
        if data is not None:
            super().__init__(data)
        else:
            super().__init__()
        self.encoded_bytes = encoded_bytes


@dataclass
class _StateSerializationCache:
    rt_raw: tuple[object, ...] | None = None
    rt_clean: list[object] | None = None
    rt_bytes: bytes | None = None
    rs_heavy: dict[str, tuple[object, object, bytes]] = field(default_factory=dict)


_CACHE_LOCK = threading.Lock()
_CACHE_BY_CTX: WeakKeyDictionary[BridgeContext, _StateSerializationCache] = WeakKeyDictionary()


def _ctx_cache(ctx: BridgeContext) -> _StateSerializationCache:
    with _CACHE_LOCK:
        st = _CACHE_BY_CTX.get(ctx)
        if st is None:
            st = _StateSerializationCache()
            _CACHE_BY_CTX[ctx] = st
        return st


def invalidate_state_response_cache(ctx: BridgeContext) -> None:
    """Clear memoized `/state` heavy-section caches after explicit mutations."""
    with _CACHE_LOCK:
        st = _CACHE_BY_CTX.get(ctx)
        if st is not None:
            st.rt_raw = None
            st.rt_clean = None
            st.rt_bytes = None
            st.rs_heavy.clear()


def _sanitize_rt_cached(cache: _StateSerializationCache, raw_val: object) -> tuple[list[object], bytes]:
    src_tuple = tuple(raw_val) if isinstance(raw_val, (list, tuple)) else ()
    with _CACHE_LOCK:
        cached_raw, cached_clean, cached_bytes = cache.rt_raw, cache.rt_clean, cache.rt_bytes
    if cached_raw is not None and cached_clean is not None and cached_bytes is not None and cached_raw == src_tuple:
        note_state_cache_stats(rt_hit=True)
        return list(cached_clean), cached_bytes
    note_state_cache_stats(rt_hit=False)
    with timed_state_phase("san_s"):
        raw_snapshot = copy.deepcopy(src_tuple)
        cleaned = sanitize_finite_json(list(src_tuple))
        clean_rt: list[object] = list(cleaned) if isinstance(cleaned, list) else []
    with timed_state_phase("enc_s"):
        encoded = json.dumps(clean_rt, allow_nan=False).encode("utf-8")
    with _CACHE_LOCK:
        cache.rt_raw, cache.rt_clean, cache.rt_bytes = raw_snapshot, clean_rt, encoded
    return list(clean_rt), encoded


def _sanitize_rs_cached(cache: _StateSerializationCache, raw_val: object) -> tuple[dict[str, object], bytes]:
    src_map = dict(raw_val) if isinstance(raw_val, Mapping) else {}
    rest_map: dict[str, object] = {}
    heavy_in: dict[str, object] = {}
    for raw_key, raw_item in src_map.items():
        key_str = str(raw_key)
        if key_str in _RS_HEAVY_KEYS:
            heavy_in[key_str] = raw_item
        else:
            rest_map[raw_key] = raw_item
    with timed_state_phase("san_s"):
        clean_rest = sanitize_json_dict(rest_map)
    with timed_state_phase("enc_s"):
        rest_bytes = json.dumps(clean_rest, allow_nan=False).encode("utf-8")
    if not heavy_in:
        note_state_cache_stats(rs_sub_hits=0, rs_sub_misses=0)
        return clean_rest, rest_bytes

    clean_rs = dict(clean_rest)
    heavy_chunks: list[bytes] = []
    sub_hits = 0
    sub_misses = 0
    for hk in _RS_HEAVY_KEYS:
        if hk not in heavy_in:
            continue
        cur_val = heavy_in[hk]
        with _CACHE_LOCK:
            cached_entry = cache.rs_heavy.get(hk)
        if cached_entry is not None and cached_entry[0] == cur_val:
            sub_hits += 1
            _, clean_sub, sub_bytes = cached_entry
        else:
            sub_misses += 1
            with timed_state_phase("san_s"):
                raw_snap = copy.deepcopy(cur_val)
                clean_sub = sanitize_finite_json(cur_val)
            with timed_state_phase("enc_s"):
                sub_bytes = json.dumps(clean_sub, allow_nan=False).encode("utf-8")
            with _CACHE_LOCK:
                cache.rs_heavy[hk] = (raw_snap, clean_sub, sub_bytes)
        clean_rs[hk] = clean_sub
        with timed_state_phase("enc_s"):
            key_bytes = json.dumps(hk, allow_nan=False).encode("utf-8")
            heavy_chunks.append(key_bytes + b": " + sub_bytes)

    note_state_cache_stats(rs_sub_hits=sub_hits, rs_sub_misses=sub_misses)
    with timed_state_phase("enc_s"):
        joined_heavy = b", ".join(heavy_chunks)
        if rest_bytes == b"{}":
            rs_bytes = b"{" + joined_heavy + b"}"
        else:
            rs_bytes = rest_bytes[:-1] + b", " + joined_heavy + b"}"
    return clean_rs, rs_bytes


def fast_serialize_state_head_with_custom_names(
    raw_state: GameState,
    eff_state: GameState,
    custom_names: Mapping[str, str],
) -> dict[str, object]:
    """Serialize `GameState` without recursively deep-copying `raid_targets` and `raid_stats`."""
    raw_by_pid = {int(p.planet_id): str(p.name or "") for p in (raw_state.planets or ())}
    out: dict[str, object] = asdict(replace(eff_state, raid_targets=(), raid_stats={}))
    planets_list = out.get("planets")
    if isinstance(planets_list, (list, tuple)):
        planets_out: list[object] = []
        for p_dict in planets_list:
            if not isinstance(p_dict, dict):
                planets_out.append(p_dict)
                continue
            pid = safe_api_int(p_dict.get("planet_id"), 0)
            raw_name = raw_by_pid.get(pid, str(p_dict.get("name") or ""))
            custom = custom_names.get(str(pid)) if pid > 0 else None
            p_dict["game_name"] = raw_name
            p_dict["custom_name"] = custom if custom else None
            if custom:
                p_dict["name"] = custom
            planets_out.append(p_dict)
        out["planets"] = planets_out
    out.pop("raid_targets", None)
    out.pop("raid_stats", None)
    return out


def _build_fast_json_response(
    clean_head: dict[str, object],
    *,
    clean_rt: list[object],
    rt_bytes: bytes,
    clean_rs: dict[str, object],
    rs_bytes: bytes,
    obs_age: object,
) -> tuple[bytes, dict[str, object]]:
    head_bytes = json.dumps(clean_head, allow_nan=False).encode("utf-8")
    obs_bytes = json.dumps(obs_age, allow_nan=False).encode("utf-8")
    full_bytes = (
        head_bytes[:-1]
        + b', "raid_targets": '
        + rt_bytes
        + b', "raid_stats": '
        + rs_bytes
        + b', "seconds_since_last_valid_home_observation": '
        + obs_bytes
        + b"}"
    )
    full_dict: dict[str, object] = {
        **clean_head,
        "raid_targets": clean_rt,
        "raid_stats": clean_rs,
        "seconds_since_last_valid_home_observation": obs_age,
    }
    return full_bytes, full_dict


def build_fast_serialized_state(
    ctx: BridgeContext,
    *,
    raw_state: GameState,
    custom_names: Mapping[str, str],
    sweep_in_progress: bool,
    attach_raid_stats_fn: Callable[[GameState], GameState] | None = None,
    apply_names_fn: Callable[[GameState, Mapping[str, str]], GameState | None] | None = None,
) -> PreEncodedJsonResponse:
    """Serialize enriched `GameState` using cached heavy sections and pre-encoded UTF-8 JSON bytes."""
    cache = _ctx_cache(ctx)
    buildings_fetched = bool(ctx.last_buildings_fetched)
    with db_snapshot_xid_cache_scope():
        with timed_state_phase("attach_s"):
            enriched = attach_raid_stats_fn(raw_state) if attach_raid_stats_fn is not None else raw_state
        eff_out = (apply_names_fn(enriched, custom_names) or enriched) if apply_names_fn is not None else enriched
    with timed_state_phase("san_s"):
        obs_age = sanitize_finite_json(resolve_seconds_since_last_valid_home_observation(ctx))
        head = fast_serialize_state_head_with_custom_names(enriched, eff_out, custom_names)
        head["custom_planet_names"] = dict(custom_names)
        head["buildings_fetched"] = buildings_fetched
        if sweep_in_progress:
            head["sweep_in_progress"] = True
        clean_head = sanitize_json_dict(head)

    clean_rt, rt_bytes = _sanitize_rt_cached(cache, enriched.raid_targets)
    clean_rs, rs_bytes = _sanitize_rs_cached(cache, enriched.raid_stats)
    with timed_state_phase("enc_s"):
        full_bytes, full_dict = _build_fast_json_response(
            clean_head,
            clean_rt=clean_rt,
            rt_bytes=rt_bytes,
            clean_rs=clean_rs,
            rs_bytes=rs_bytes,
            obs_age=obs_age,
        )
    return PreEncodedJsonResponse(full_dict, encoded_bytes=full_bytes)


@contextmanager
def get_state_lock_scopes(ctx: BridgeContext) -> Iterator[None]:
    """Bind off-lock hot snapshot dispatch and defer dirty auto-rebuild past `GET /state` serialization."""
    defer_db = None if is_sync_state_snapshot_forced() or not ctx.rank_samples else ctx.db
    with defer_snapshot_dirty_scope(ctx), deferred_hot_dispatch_scope(defer_db):
        yield


__all__ = [
    "PreEncodedJsonResponse",
    "build_fast_serialized_state",
    "fast_serialize_state_head_with_custom_names",
    "get_state_lock_scopes",
    "invalidate_state_response_cache",
]
