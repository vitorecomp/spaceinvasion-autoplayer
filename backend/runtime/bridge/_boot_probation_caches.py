"""Persisted state/cooldown cache serialization & hydration across `api_boot`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict
import math

from backend.core.page_purpose import (
    export_spy_fleet_opens,
    export_targeted_spacia_views,
    seed_spy_fleet_opens,
    seed_targeted_spacia_views,
)
from backend.parsing.models import GalaxySlot
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import bounded_api_str, safe_api_float, safe_api_int

STATE_SNAPSHOT_FRESH_MAX_AGE_S: float = 900.0
HOME_CACHE_FRESH_MAX_AGE_S: float = 600.0
PREFLIGHT_GALAXY_FRESH_MAX_AGE_S: float = 1800.0
_SWEEP_FLOAT_KEYS: tuple[str, ...] = ("last_sweep_started_ts", "last_sweep_completed_ts", "next_sweep_due_ts")
_SWEEP_INT_KEYS: tuple[str, ...] = ("cursor_galaxy", "cursor_system", "last_pages_scanned")


def wall_from_mono(mono_ts: float | None, *, now_wall: float, now_mono: float) -> float:
    """Convert a monotonic timestamp into approximate UNIX epoch seconds."""
    if mono_ts is None or not math.isfinite(mono_ts) or mono_ts <= 0.0:
        return 0.0
    age = max(0.0, now_mono - float(mono_ts))
    return round(now_wall - age, 3)


def mono_from_wall(
    wall_ts: float,
    *,
    now_wall: float,
    now_mono: float,
    max_age_s: float,
    allow_negative: bool = False,
) -> float | None:
    """Convert a bounded-age UNIX timestamp into this process's monotonic clock domain."""
    if wall_ts <= 0.0 or not math.isfinite(wall_ts):
        return None
    age = now_wall - wall_ts
    if 0.0 <= age <= max_age_s:
        val = now_mono - age
        return val if allow_negative else max(0.0, val)
    return None


def encode_research_sig(sig: tuple[int, tuple[tuple[str, int], ...], bool] | None) -> list[object] | None:
    """Encode cached research signature tuple to JSON list."""
    if sig is None or len(sig) != 3:
        return None
    return [int(sig[0]), [[str(k), int(v)] for k, v in sig[1]], bool(sig[2])]


def decode_research_sig(raw: object) -> tuple[int, tuple[tuple[str, int], ...], bool] | None:
    """Decode JSON research signature back into typed tuple."""
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)) or len(raw) != 3:
        return None
    b8 = safe_api_int(raw[0], -1)
    pairs_raw = raw[1]
    if b8 < 0 or not isinstance(pairs_raw, Sequence) or isinstance(pairs_raw, (str, bytes)):
        return None
    pairs = [
        (str(item[0]), safe_api_int(item[1], 0))
        for item in pairs_raw
        if isinstance(item, Sequence) and not isinstance(item, (str, bytes)) and len(item) == 2
    ]
    return (b8, tuple(pairs), bool(raw[2]))


def encode_shipyard_sig(sig: tuple[int, int, tuple[tuple[str, int], ...]] | None) -> list[object] | None:
    """Encode cached shipyard signature tuple to JSON list."""
    if sig is None or len(sig) != 3:
        return None
    return [int(sig[0]), int(sig[1]), [[str(k), int(v)] for k, v in sig[2]]]


def decode_shipyard_sig(raw: object) -> tuple[int, int, tuple[tuple[str, int], ...]] | None:
    """Decode JSON shipyard signature back into typed tuple."""
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)) or len(raw) != 3:
        return None
    pid, b9, pairs_raw = safe_api_int(raw[0], -1), safe_api_int(raw[1], -1), raw[2]
    if pid < 0 or b9 < 0 or not isinstance(pairs_raw, Sequence) or isinstance(pairs_raw, (str, bytes)):
        return None
    pairs = [
        (str(item[0]), safe_api_int(item[1], 0))
        for item in pairs_raw
        if isinstance(item, Sequence) and not isinstance(item, (str, bytes)) and len(item) == 2
    ]
    return (pid, b9, tuple(pairs))


def serialize_preflight_cache(ctx: BridgeContext, *, now_wall: float) -> dict[str, object]:
    """Serialize fresh preflight galaxy system slots for persistence across `api_boot`."""
    out: dict[str, object] = {}
    items = sorted(ctx.preflight_galaxy_system_cache.items(), key=lambda kv: float(kv[1][0]), reverse=True)
    for (gal, sys_n), (scan_ts, slots) in items[:80]:
        age = now_wall - float(scan_ts)
        if slots and -5.0 <= age <= PREFLIGHT_GALAXY_FRESH_MAX_AGE_S:
            out[f"{int(gal)}:{int(sys_n)}"] = {"ts": round(float(scan_ts), 3), "slots": [asdict(s) for s in slots[:25]]}
    return out


def hydrate_preflight_cache(ctx: BridgeContext, raw: object, *, now_wall: float) -> None:
    """Restore unexpired preflight galaxy system slots into `ctx.preflight_galaxy_system_cache`."""
    if not isinstance(raw, Mapping):
        return
    slot_keys = set(GalaxySlot.__dataclass_fields__.keys())
    for key_s, raw_ent in raw.items():
        if not isinstance(raw_ent, Mapping) or len(parts := str(key_s).split(":")) != 2:
            continue
        gal, sys_n = safe_api_int(parts[0], 0), safe_api_int(parts[1], 0)
        ts_val = safe_api_float(raw_ent.get("ts"), 0.0)
        raw_slots = raw_ent.get("slots")
        if gal <= 0 or sys_n <= 0 or ts_val <= 0.0 or not isinstance(raw_slots, Sequence):
            continue
        if not (-5.0 <= (now_wall - ts_val) <= PREFLIGHT_GALAXY_FRESH_MAX_AGE_S):
            continue
        decoded: list[GalaxySlot] = []
        for s_raw in raw_slots:
            if not isinstance(s_raw, Mapping):
                continue
            filtered = {k: v for k, v in s_raw.items() if k in slot_keys}
            if "coords" in filtered and "position" in filtered:
                try:
                    decoded.append(GalaxySlot(**filtered))
                except TypeError:
                    continue
        if decoded:
            ctx.preflight_galaxy_system_cache[(gal, sys_n)] = (ts_val, tuple(decoded))


def serialize_aux_and_sync_fields(
    ctx: BridgeContext, *, now_wall: float, now_mono: float, snap_wall: float
) -> dict[str, object]:
    """Serialize SPY opens, state/sync timestamps, target blocks, sweep timing, and preflight cache."""
    home_wall = (
        wall_from_mono(ctx.last_home_at, now_wall=now_wall, now_mono=now_mono)
        if ctx.last_home_fetched and ctx.last_home_at is not None
        else 0.0
    )
    res_wall = wall_from_mono(ctx.last_research_sync_at, now_wall=now_wall, now_mono=now_mono)
    ship_wall = wall_from_mono(ctx.last_shipyard_sync_at, now_wall=now_wall, now_mono=now_mono)
    target_blocks_out = {
        str(coords): [round(float(until_ts), 3), bounded_api_str(rsn, default="")[:160]]
        for coords, (until_ts, rsn) in list(ctx.target_blocks.items())[:200]
        if math.isfinite(float(until_ts)) and float(until_ts) > now_wall
    }
    sweep_timing: dict[str, object] = {
        k: round(sv, 3) for k in _SWEEP_FLOAT_KEYS if (sv := safe_api_float(ctx.galaxy_sweep_mem.get(k), 0.0)) > 0.0
    }
    for k in _SWEEP_INT_KEYS:
        if (val := safe_api_int(ctx.galaxy_sweep_mem.get(k), 0)) > 0:
            sweep_timing[k] = val
    return {
        "runtime_saved_at_wall": round(float(now_wall), 3),
        "page_view_limiter": ctx.page_limiter.export_runtime_state(now_wall=now_wall),
        "spy_fleet_opens_wall": export_spy_fleet_opens(now_ts=now_wall),
        "targeted_spacia_views_wall": export_targeted_spacia_views(now_ts=now_wall),
        "snapshot_at_wall": round(max(0.0, snap_wall), 3) if snap_wall > 0.0 else 0.0,
        "home_sync_at_wall": round(max(0.0, home_wall), 3) if home_wall > 0.0 else 0.0,
        "research_sync_at_wall": round(max(0.0, res_wall), 3) if res_wall > 0.0 else 0.0,
        "shipyard_sync_at_wall": round(max(0.0, ship_wall), 3) if ship_wall > 0.0 else 0.0,
        "research_offers_stale": bool(ctx.research_offers_stale),
        "research_sync_sig": encode_research_sig(ctx.last_research_sync_sig),
        "shipyard_sync_sig": encode_shipyard_sig(ctx.last_shipyard_sync_sig),
        "target_blocks": target_blocks_out,
        "galaxy_sweep_timing": sweep_timing,
        "preflight_galaxy_systems": serialize_preflight_cache(ctx, now_wall=now_wall),
    }


def hydrate_aux_caches(ctx: BridgeContext, rt_data: Mapping[str, object], *, now_wall: float) -> None:
    """Restore SPY opens, target cooldown blocks, sweep timing, and preflight cache."""
    raw_spy = rt_data.get("spy_fleet_opens_wall")
    if isinstance(raw_spy, Sequence) and not isinstance(raw_spy, (str, bytes)):
        seed_spy_fleet_opens(raw_spy, now_ts=now_wall)
    raw_tsp = rt_data.get("targeted_spacia_views_wall")
    if isinstance(raw_tsp, Sequence) and not isinstance(raw_tsp, (str, bytes)):
        seed_targeted_spacia_views(raw_tsp, now_ts=now_wall)
    raw_tb = rt_data.get("target_blocks")
    if isinstance(raw_tb, Mapping):
        for coords, pair in raw_tb.items():
            if (
                isinstance(pair, Sequence)
                and not isinstance(pair, (str, bytes))
                and len(pair) == 2
                and (until_v := safe_api_float(pair[0], 0.0)) > now_wall
            ):
                ctx.target_blocks[str(coords)] = (until_v, bounded_api_str(pair[1], default="")[:160])
    raw_sw = rt_data.get("galaxy_sweep_timing")
    if isinstance(raw_sw, Mapping):
        for k in _SWEEP_FLOAT_KEYS:
            if (fv := safe_api_float(raw_sw.get(k), 0.0)) > 0.0:
                ctx.galaxy_sweep_mem[k] = fv
        for k in _SWEEP_INT_KEYS:
            if (iv := safe_api_int(raw_sw.get(k), 0)) > 0:
                ctx.galaxy_sweep_mem[k] = iv
    hydrate_preflight_cache(ctx, rt_data.get("preflight_galaxy_systems"), now_wall=now_wall)


def hydrate_sync_subcaches(
    ctx: BridgeContext, rt_data: Mapping[str, object], *, now_wall: float, now_mono: float
) -> None:
    """Restore home, research, and shipyard sync timestamps and signatures inside freshness bounds."""
    home_wall = safe_api_float(rt_data.get("home_sync_at_wall"), 0.0)
    if (
        home_mono := mono_from_wall(
            home_wall, now_wall=now_wall, now_mono=now_mono, max_age_s=HOME_CACHE_FRESH_MAX_AGE_S, allow_negative=True
        )
    ) is not None:
        ctx.last_home_fetched, ctx.last_home_at = True, home_mono
    if (
        res_mono := mono_from_wall(
            safe_api_float(rt_data.get("research_sync_at_wall"), 0.0),
            now_wall=now_wall,
            now_mono=now_mono,
            max_age_s=1800.0,
        )
    ) is not None:
        ctx.last_research_sync_at = max(1e-6, res_mono)
    if (
        ship_mono := mono_from_wall(
            safe_api_float(rt_data.get("shipyard_sync_at_wall"), 0.0),
            now_wall=now_wall,
            now_mono=now_mono,
            max_age_s=1800.0,
        )
    ) is not None:
        ctx.last_shipyard_sync_at = max(1e-6, ship_mono)
    if "research_offers_stale" in rt_data:
        ctx.research_offers_stale = bool(rt_data.get("research_offers_stale"))
    if ctx.last_research_sync_at > 0.0 and (dec_r := decode_research_sig(rt_data.get("research_sync_sig"))) is not None:
        ctx.last_research_sync_sig = dec_r
    if ctx.last_shipyard_sync_at > 0.0 and (dec_s := decode_shipyard_sig(rt_data.get("shipyard_sync_sig"))) is not None:
        ctx.last_shipyard_sync_sig = dec_s


__all__ = [
    "HOME_CACHE_FRESH_MAX_AGE_S",
    "PREFLIGHT_GALAXY_FRESH_MAX_AGE_S",
    "STATE_SNAPSHOT_FRESH_MAX_AGE_S",
    "hydrate_aux_caches",
    "hydrate_sync_subcaches",
    "mono_from_wall",
    "serialize_aux_and_sync_fields",
    "wall_from_mono",
]
