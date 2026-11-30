"""Concurrency-safe section merge and versioned dashboard delta builders for `SnapshotPublisher`."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from backend.core.catalog.coercion import safe_int
from backend.core.catalog.json_sanitize import PreSanitizedJsonDict
from backend.runtime.bridge._helpers import SERVER_BOOT_ID
from backend.runtime.bridge._helpers_sig import compute_ui_assets_state

if TYPE_CHECKING:
    from backend.runtime.bridge.snapshot import PublishedBridgeSnapshot


def _extract_cursor(row: Mapping[str, object], key: str) -> int:
    return safe_int(row.get(key, 0), 0)


def preserve_newer_fast_sections(
    *,
    prev_sections: Mapping[str, object],
    prev_versions: Mapping[str, str],
    prev_full: Mapping[str, object],
    prev_state: Mapping[str, object],
    prev_fast_section_gens: Mapping[str, int],
    prev_fast_full_gens: Mapping[str, int],
    base_generation: int | None,
    sanitized_sections: dict[str, object],
    computed_versions: dict[str, str],
    clean_full: dict[str, object],
    clean_state: object,
) -> tuple[object, Mapping[str, int], Mapping[str, int]]:
    """Keep fast-published sections/overrides newer than `base_generation` intact on full publish."""
    if base_generation is None or (not prev_fast_section_gens and not prev_fast_full_gens):
        return clean_state, MappingProxyType({}), MappingProxyType({})
    kept_sec_gens: dict[str, int] = {}
    kept_full_gens: dict[str, int] = {}
    for sname, sgen in prev_fast_section_gens.items():
        if sgen <= base_generation or sname == "bot_control":
            continue
        if sname in prev_sections:
            sanitized_sections[sname] = prev_sections[sname]
        if sname in prev_versions:
            computed_versions[sname] = prev_versions[sname]
        if sname in prev_full:
            clean_full[sname] = prev_full[sname]
        if sname == "state":
            clean_state = dict(prev_state)
        kept_sec_gens[sname] = sgen
    for fk, fgen in prev_fast_full_gens.items():
        if fgen <= base_generation or fk == "bot_control":
            continue
        if fk in prev_full:
            clean_full[fk] = prev_full[fk]
            kept_full_gens[fk] = fgen
    return clean_state, MappingProxyType(kept_sec_gens), MappingProxyType(kept_full_gens)


def merge_section_updates(
    *,
    prev_sections: Mapping[str, object],
    prev_versions: Mapping[str, str],
    prev_full: Mapping[str, object],
    prev_state: Mapping[str, object],
    prev_bot_control: Mapping[str, object],
    prev_health: Mapping[str, object],
    prev_bot_ts: float,
    prev_bot_seq: int,
    prev_fast_section_gens: Mapping[str, int],
    prev_fast_full_gens: Mapping[str, int],
    next_gen: int,
    ts: float,
    sanitized_map: Mapping[str, object],
    token_map: Mapping[str, str],
    clean_full_ov: Mapping[str, object],
    clean_health_override: Mapping[str, object] | None,
    bot_control_seq: int | None,
) -> tuple[
    dict[str, object],
    dict[str, str],
    dict[str, object],
    Mapping[str, object],
    Mapping[str, object],
    Mapping[str, object],
    float,
    int,
    Mapping[str, int],
    Mapping[str, int],
]:
    """Merge fast section updates onto previous snapshot maps while recording generation watermarks."""
    next_sections, next_versions, next_full = dict(prev_sections), dict(prev_versions), dict(prev_full)
    next_state, next_bot_control, next_health = prev_state, prev_bot_control, (clean_health_override or prev_health)
    next_bot_ts, next_bot_seq = prev_bot_ts, prev_bot_seq
    next_sec_gens, next_full_gens = dict(prev_fast_section_gens), dict(prev_fast_full_gens)

    for sname, sval in sanitized_map.items():
        if sname == "bot_control" and bot_control_seq is not None and prev_bot_seq > bot_control_seq:
            continue
        next_sections[sname] = sval
        next_versions[sname] = token_map[sname]
        next_full[sname] = clean_full_ov.get(sname, sval)
        next_sec_gens[sname] = next_gen
        if sname in clean_full_ov:
            next_full_gens[sname] = next_gen
        if sname == "state" and isinstance(sval, Mapping):
            next_state = MappingProxyType(dict(sval))
        elif sname == "bot_control" and isinstance(sval, Mapping):
            next_bot_control = MappingProxyType(dict(sval))
            next_bot_ts, next_bot_seq = ts, max(prev_bot_seq, bot_control_seq or 0)
        elif sname == "health" and clean_health_override is None and isinstance(sval, Mapping):
            next_health = MappingProxyType(dict(sval))
    for fk, fv in clean_full_ov.items():
        if fk not in sanitized_map:
            next_full[fk] = fv
            next_full_gens[fk] = next_gen
    return (
        next_sections,
        next_versions,
        next_full,
        next_state,
        next_bot_control,
        next_health,
        next_bot_ts,
        next_bot_seq,
        MappingProxyType(next_sec_gens),
        MappingProxyType(next_full_gens),
    )


def build_delta_payload(
    snapshot: PublishedBridgeSnapshot,
    *,
    compute_version_fn: Callable[..., str],
    client_section_versions: Mapping[str, str] | None = None,
    since_minute_bucket: int | None = None,
    since_loot_hour: int | None = None,
    ui_dir: Path | None = None,
) -> PreSanitizedJsonDict:
    """Assemble a Phase 4.3 versioned dashboard response omitting unchanged sections."""
    client_versions = client_section_versions or {}
    unchanged: list[str] = []
    section_versions = dict(snapshot.section_versions)
    ui_assets = compute_ui_assets_state(ui_dir)
    payload: PreSanitizedJsonDict = PreSanitizedJsonDict(
        {
            "ok": True,
            "delta": bool(client_versions) or since_minute_bucket is not None or since_loot_hour is not None,
            "snapshot_generation": snapshot.generation,
            "published_at": snapshot.published_at,
            "server_boot_id": SERVER_BOOT_ID,
            **ui_assets,
            "health": dict(snapshot.health),
            "section_versions": section_versions,
            "unchanged_sections": unchanged,
        }
    )
    if snapshot.full_payload.get("plan_stale"):
        payload["plan_stale"] = True

    for sec_name in sorted(snapshot.sections):
        sec_ver = section_versions.get(sec_name, "")
        if client_versions.get(sec_name) == sec_ver:
            unchanged.append(sec_name)
        else:
            sec_val = snapshot.sections[sec_name]
            payload[sec_name] = dict(sec_val) if isinstance(sec_val, MappingProxyType) else sec_val
    if "bot_control" not in snapshot.sections:
        bot_ver = section_versions.get("bot_control") or compute_version_fn(
            dict(snapshot.bot_control), pre_sanitized=True
        )
        section_versions.setdefault("bot_control", bot_ver)
        if client_versions.get("bot_control") == bot_ver:
            unchanged.append("bot_control")
        else:
            payload["bot_control"] = dict(snapshot.bot_control)
    payload["hourly_production_mode"] = "full" if since_minute_bucket is None else "delta"
    payload["hourly_production_history"] = [
        dict(row)
        for row in snapshot.hourly_production_history
        if since_minute_bucket is None or _extract_cursor(row, "minute_bucket") > since_minute_bucket
    ]
    payload["latest_minute_bucket"] = snapshot.latest_minute_bucket
    payload["loot_recycle_mode"] = "full" if since_loot_hour is None else "delta"
    payload["loot_recycle_hourly"] = [
        dict(row)
        for row in snapshot.loot_recycle_hourly
        if since_loot_hour is None or _extract_cursor(row, "hour_bucket") > since_loot_hour
    ]
    payload["latest_loot_hour"] = snapshot.latest_loot_hour
    return payload


__all__ = ["build_delta_payload", "merge_section_updates", "preserve_newer_fast_sections"]
