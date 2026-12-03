"""Raid-target enrichment with battle-based raid statistics and target cooldown blocks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol, runtime_checkable
from weakref import WeakKeyDictionary

from backend.combat.target_discovery import raid_origins_and_reference_ships, rank_and_filter_raid_targets
from backend.core import catalog as game_data
from backend.core.coords import normalize_coords
from backend.core.model import GameState
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._db_token_scope import read_raid_targets_change_token
from backend.runtime.bridge._event_planets import apply_event_planet_fields_to_item, inject_event_planet_rows
from backend.runtime.bridge._helpers import (
    bounded_api_str,
    safe_api_float,
    safe_api_int,
    sanitize_finite_json,
)
from backend.runtime.bridge._helpers_sig import supports_kwarg
from backend.runtime.bridge._raid_risk import apply_raid_risk_blocks


@runtime_checkable
class _HasPerTargetRaidStatsProto(Protocol):
    def get_per_target_raid_stats(self) -> Mapping[str, object]: ...


_PER_TARGET_RS_CACHE: WeakKeyDictionary[BridgeContext, tuple[object, Mapping[str, object]]] = WeakKeyDictionary()


def _load_per_target_raid_stats(ctx: BridgeContext) -> Mapping[str, object]:
    db = ctx.db
    if db is None:
        return {}
    if isinstance(db, _HasPerTargetRaidStatsProto):
        raid_tok = read_raid_targets_change_token(db)
        get_pt = db.get_per_target_raid_stats
        if raid_tok is not None and (hit := _PER_TARGET_RS_CACHE.get(ctx)) is not None and hit[0] == (raid_tok, get_pt):
            return hit[1]
        pt_map = get_pt()
        if isinstance(pt_map, Mapping):
            if raid_tok is not None:
                _PER_TARGET_RS_CACHE[ctx] = ((raid_tok, get_pt), pt_map)
            return pt_map
        return {}
    get_stats = db.get_raid_stats
    tok = ctx.db_telemetry_changes_token()
    if tok is not None and ctx.raid_stats_cache_key == (tok, get_stats) and ctx.raid_stats_cache is not None:
        stats: object = ctx.raid_stats_cache
    else:
        stats = (
            get_stats(include_telemetry_summary=False)
            if supports_kwarg(get_stats, "include_telemetry_summary")
            else get_stats()
        )
    raw_pt = stats.get("per_target") if isinstance(stats, Mapping) else None
    return raw_pt if isinstance(raw_pt, Mapping) else {}


def enrich_raid_target_rows(
    ctx: BridgeContext,
    rows: Sequence[Mapping[str, object]],
) -> tuple[dict[str, object], ...]:
    """Attach per-target battle/launch history and in-memory target cooldown blocks onto raid target rows."""
    if not rows:
        return ()
    per_target = _load_per_target_raid_stats(ctx)

    enriched: list[dict[str, object]] = []
    for raw in rows:
        if not isinstance(raw, Mapping):
            continue
        item: dict[str, object] = dict(raw)
        coords = normalize_coords(str(item.get("coords") or item.get("target_coords") or ""))
        if coords and coords in ctx.target_blocks:
            mem_until, mem_reason = ctx.target_blocks[coords]
            if mem_until > safe_api_float(item.get("blocked_until_ts", 0.0)):
                item["blocked_until_ts"] = round(float(mem_until), 3)
                item["block_reason"] = bounded_api_str(mem_reason, default="")
        item["has_debris"] = bool(item.get("has_debris", False))
        deb_override = ctx.galaxy_debris_amounts.get(coords) if (coords and item["has_debris"]) else None
        if isinstance(deb_override, Mapping):
            dp = max(0, safe_api_int(deb_override.get("pig_iron"), 0))
            dm = max(0, safe_api_int(deb_override.get("metal"), 0))
            dk = max(0, safe_api_int(deb_override.get("kryptonite"), 0))
            ds = max(0, safe_api_int(deb_override.get("spice"), 0))
            if dp + dm + dk + ds > 0:
                item["debris_pig_iron"], item["debris_metal"] = dp, dm
                item["debris_kryptonite"], item["debris_spice"] = dk, ds
                item["debris_total"] = game_data.cap_json_int(dp + dm + dk + ds)
        apply_event_planet_fields_to_item(ctx, item, coords)
        item["blocked_until_ts"] = safe_api_float(item.get("blocked_until_ts", 0.0))
        item["block_reason"] = bounded_api_str(item.get("block_reason") or "", default="")
        item["bash_hits"] = game_data.cap_json_int(safe_api_int(item.get("bash_hits", 0)))
        item["last_blocked_ts"] = safe_api_float(item.get("last_blocked_ts", 0.0))
        pt = per_target.get(coords) if coords else None
        attacks = safe_api_int(pt.get("attacks", pt.get("attempts", 0))) if isinstance(pt, Mapping) else 0
        battles = safe_api_int(pt.get("battles", 0)) if isinstance(pt, Mapping) else 0
        if isinstance(pt, Mapping) and (attacks > 0 or battles > 0):
            avg_loot = pt.get("avg_loot")
            tot_loot = pt.get("total_loot")
            last_loot = pt.get("last_loot")
            wins = game_data.cap_json_int(safe_api_int(pt.get("attack_wins", pt.get("wins", 0))))
            losses = game_data.cap_json_int(safe_api_int(pt.get("attack_losses", pt.get("losses", 0))))
            pending = game_data.cap_json_int(max(0, safe_api_int(pt.get("attacks_pending", max(0, attacks - battles)))))
            item.update(
                {
                    "attacks": game_data.cap_json_int(attacks),
                    "attack_attempts": game_data.cap_json_int(attacks),
                    "battles": game_data.cap_json_int(battles),
                    "attack_wins": wins,
                    "attack_losses": losses,
                    "attacks_pending": pending,
                    "attack_success_rate": safe_api_float(pt.get("attack_success_rate", pt.get("success_rate", 0.0))),
                    "avg_attack_loot": sanitize_finite_json(dict(avg_loot)) if isinstance(avg_loot, Mapping) else {},
                    "avg_attack_loot_spice_eq": safe_api_float(pt.get("avg_loot_spice_eq", 0.0)),
                    "total_attack_loot": sanitize_finite_json(dict(tot_loot)) if isinstance(tot_loot, Mapping) else {},
                    "total_attack_loot_spice_eq": safe_api_float(pt.get("total_loot_spice_eq", 0.0)),
                    "recency_weighted_loot_spice_eq": safe_api_float(pt.get("recency_weighted_loot_spice_eq", 0.0)),
                    "last_attack_outcome": bounded_api_str(pt.get("last_outcome") or "", default=""),
                    "last_attack_loot": sanitize_finite_json(dict(last_loot)) if isinstance(last_loot, Mapping) else {},
                    "last_attack_loot_spice_eq": safe_api_float(pt.get("last_loot_spice_eq", 0.0)),
                    "last_attack_ts": safe_api_float(pt.get("last_attacked_ts", 0.0)),
                }
            )
        else:
            item.update(
                {
                    "attacks": 0,
                    "attack_attempts": 0,
                    "battles": 0,
                    "attack_wins": 0,
                    "attack_losses": 0,
                    "attacks_pending": 0,
                    "attack_success_rate": None,
                    "avg_attack_loot": None,
                    "avg_attack_loot_spice_eq": None,
                    "total_attack_loot": None,
                    "total_attack_loot_spice_eq": None,
                    "recency_weighted_loot_spice_eq": None,
                    "last_attack_outcome": "",
                    "last_attack_loot": None,
                    "last_attack_loot_spice_eq": None,
                    "last_attack_ts": 0.0,
                }
            )
        enriched.append(item)
    apply_raid_risk_blocks(ctx, enriched)
    return tuple(enriched)


def load_ranked_raid_targets_for_ctx(
    ctx: BridgeContext,
    *,
    state: GameState | None,
    limit: int | None,
    debris_limit: int,
) -> tuple[dict[str, object], ...]:
    """Load, enrich, filter (<=24h outbound), and rank raid targets by expected loot per RT hour."""
    db = ctx.db
    if db is None:
        mem_rows = [dict(r) for r in ctx.raid_targets if isinstance(r, Mapping)]
        mem_seen = {
            nc for r in mem_rows if (nc := normalize_coords(str(r.get("coords") or r.get("target_coords") or "")))
        }
        inject_event_planet_rows(ctx, mem_rows, mem_seen)
        return enrich_raid_target_rows(ctx, mem_rows)
    own_coords = [str(p.coords or "") for p in (state.planets if state is not None else ()) if p.coords]
    allow_pvp = bool(ctx.strategy_config.allow_pvp_in_az)
    if limit is None:
        spy_rows = db.get_planner_raid_targets(include_light_red=allow_pvp)
    else:
        eff_limit = int(limit) if limit is not None else 5000
        spy_rows = db.get_spy_targets(limit=eff_limit)
    merged: list[dict[str, object]] = []
    seen_coords: set[str] = set()
    origins, ref_ships = raid_origins_and_reference_ships(state)
    researches = state.researches if state is not None else None
    specs = state.specs if state is not None else None
    if debris_limit > 0:
        debris_rows, deb_stats = db.get_active_debris_targets_with_stats(
            origin_coords=own_coords, researches=researches, limit=debris_limit, include_own=True
        )
        ctx.plan_eval.debris_query_stats = deb_stats.to_dict()
        for drow in debris_rows:
            if not isinstance(drow, Mapping):
                continue
            nc = normalize_coords(str(drow.get("coords") or drow.get("target_coords") or ""))
            if nc and nc not in seen_coords:
                seen_coords.add(nc)
                merged.append(dict(drow))
    for srow in spy_rows:
        if not isinstance(srow, Mapping):
            continue
        nc = normalize_coords(str(srow.get("coords") or srow.get("target_coords") or ""))
        if nc and nc in seen_coords:
            continue
        if nc:
            seen_coords.add(nc)
        merged.append(dict(srow))
    inject_event_planet_rows(ctx, merged, seen_coords)
    enriched = enrich_raid_target_rows(ctx, merged)
    return rank_and_filter_raid_targets(
        enriched,
        origin_coords=origins,
        raid_ships=ref_ships,
        researches=researches,
        specs=specs,
        allow_pvp_in_az=allow_pvp,
    )


__all__ = ["enrich_raid_target_rows", "load_ranked_raid_targets_for_ctx"]
