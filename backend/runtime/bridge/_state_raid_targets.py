"""Raid-target enrichment with battle-based raid statistics and target cooldown blocks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core import catalog as game_data
from backend.core.coords import normalize_coords
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import (
    bounded_api_str,
    safe_api_float,
    safe_api_int,
    sanitize_finite_json,
)
from backend.runtime.bridge._helpers_sig import supports_kwarg
from backend.runtime.bridge._raid_risk import apply_raid_risk_blocks


def enrich_raid_target_rows(
    ctx: BridgeContext,
    rows: Sequence[Mapping[str, object]],
) -> tuple[dict[str, object], ...]:
    """Attach per-target battle/launch history and in-memory target cooldown blocks onto raid target rows."""
    if not rows:
        return ()
    per_target: Mapping[str, object] = {}
    if ctx.db is not None:
        get_stats = ctx.db.get_raid_stats
        stats = (
            get_stats(include_telemetry_summary=False)
            if supports_kwarg(get_stats, "include_telemetry_summary")
            else get_stats()
        )
        if isinstance(stats, Mapping):
            raw_pt = stats.get("per_target")
            if isinstance(raw_pt, Mapping):
                per_target = raw_pt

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


__all__ = ["enrich_raid_target_rows"]
