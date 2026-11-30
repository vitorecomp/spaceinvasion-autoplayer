"""Fast section-only snapshot publishers for config updates, profile switches, and planet renames."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
import re

from backend.core.catalog.json_sanitize import PreSanitizedJsonDict
from backend.core.config import StrategyConfig, normalize_planner_mode
from backend.core.coords import normalize_coords
from backend.planner.starbase_program import summarize_starbases
from backend.runtime.api.handlers._bridge_proto import BridgeApiFacade
from backend.runtime.bridge._gate_probation import build_bot_control_probation_fields
from backend.runtime.bridge._helpers import safe_api_int, sanitize_json_dict
from backend.runtime.bridge._helpers_queue import extract_coords_from_text
from backend.runtime.bridge._planner_jobs_telemetry import evaluate_ai_planner_gate
from backend.runtime.bridge._space_pass import get_space_pass_status
from backend.runtime.bridge._views_status_fast import (
    current_bot_status_seq,
    note_bot_status_published,
    record_bot_status_mem_build,
)
from backend.runtime.bridge.snapshot import PublishedBridgeSnapshot, compute_section_version
from backend.runtime.bridge.urplasma_status import get_urplasma_dashboard_status


def _mode_fields_changed(prev_cfg: StrategyConfig, new_cfg: StrategyConfig) -> bool:
    return (
        prev_cfg.planner_mode != new_cfg.planner_mode
        or prev_cfg.max_planets != new_cfg.max_planets
        or prev_cfg.planet_limit_from_universe != new_cfg.planet_limit_from_universe
    )


def _build_fast_patched_bot_control(
    bridge: BridgeApiFacade,
    new_cfg: StrategyConfig,
    cfg_clean: dict[str, object],
    snap: PublishedBridgeSnapshot | None,
) -> tuple[PreSanitizedJsonDict | None, int | None, object]:
    ctx = bridge.ctx
    with ctx.state_lock:
        st = ctx.last_state
        cached_ai = ctx.active_ai_cache
        raw_sum = cached_ai.get("summary") if isinstance(cached_ai, Mapping) else None
        ai_sum = raw_sum if isinstance(raw_sum, Mapping) else None
    sb_clean = sanitize_json_dict({"v": summarize_starbases(st, new_cfg, ai_planner_summary=ai_sum)})["v"]

    mem_base = ctx.last_bot_control_payload
    base: Mapping[str, object] | None
    if snap is not None and snap.bot_control:
        if isinstance(mem_base, Mapping) and current_bot_status_seq(ctx) > snap.bot_control_seq:
            base = mem_base
        else:
            base = snap.bot_control
    elif isinstance(mem_base, Mapping):
        base = mem_base
    else:
        return None, None, sb_clean

    patched = PreSanitizedJsonDict({**base, "strategy_config": cfg_clean, "starbases": sb_clean})
    bot_seq = record_bot_status_mem_build(ctx, patched)
    return patched, bot_seq, sb_clean


def _patch_stale_action_graph(
    prev_ag: object,
    cfg_clean: Mapping[str, object],
) -> PreSanitizedJsonDict | None:
    if not isinstance(prev_ag, Mapping):
        return None
    eff_cfg = prev_ag.get("effective_config")
    if not isinstance(eff_cfg, Mapping):
        return None
    changed_keys = sorted(k for k in cfg_clean if eff_cfg.get(k) != cfg_clean.get(k))
    ag_copy = dict(prev_ag)
    ag_copy["active_config"] = dict(cfg_clean)
    ag_copy["changed_keys"] = changed_keys
    ag_copy["is_dirty"] = bool(changed_keys)
    ag_copy["plan_stale"] = bool(changed_keys)
    return PreSanitizedJsonDict(ag_copy)


def publish_config_update_sections(
    bridge: BridgeApiFacade,
    prev_cfg: StrategyConfig,
    new_cfg: StrategyConfig,
) -> None:
    """Publish updated config/status sections lock-free without `coord.build_lock`, replanning, or status DB reads."""
    snap = bridge.ctx.snapshot_publisher.current()
    cfg_clean = sanitize_json_dict(asdict(new_cfg))
    bot_ctrl, bot_seq, sb_clean = _build_fast_patched_bot_control(bridge, new_cfg, cfg_clean, snap)
    if snap is None:
        return

    cfg_changed = new_cfg != prev_cfg
    updates: dict[str, object] = {"config": cfg_clean, "starbases": sb_clean}
    full_overrides: dict[str, object] = {}
    if bot_ctrl is not None:
        updates["bot_control"] = bot_ctrl
        with bridge.ctx.state_lock:
            bc_summary = PreSanitizedJsonDict(
                sanitize_json_dict(
                    {
                        **dict(bridge.ctx.bot_control),
                        **build_bot_control_probation_fields(bridge.ctx, mem_only=True),
                    }
                )
            )
        full_overrides["bot_control"] = bc_summary

    prev_ps = snap.sections.get("planner_status")
    next_ps: dict[str, object] | None = None
    if _mode_fields_changed(prev_cfg, new_cfg):
        with bridge.ctx.state_lock:
            gate = evaluate_ai_planner_gate(bridge.ctx, bridge.ctx.last_state, cfg=new_cfg, allow_latch_write=False)
        eff_mode = normalize_planner_mode(new_cfg.planner_mode)
        mode_fields: dict[str, object] = {
            "planner_mode": eff_mode,
            "effective_planner_mode": gate["effective_planner_mode"],
            "fallback_reason": gate["fallback_reason"],
            "live_ai_unlocked": gate["live_ai_unlocked"],
        }
        next_ps = {
            **(dict(prev_ps) if isinstance(prev_ps, Mapping) else {}),
            "colonies_owned": gate["colonies_owned"],
            "max_planets": gate["max_planets"],
            "live_ai_unlocked": gate["live_ai_unlocked"],
            "active_planner_mode": gate["active_planner_mode"],
            "effective_planner_mode": gate["effective_planner_mode"],
            "fallback_reason": gate["fallback_reason"],
        }
        prev_ui = snap.sections.get("ui_meta")
        updates["ui_meta"] = {**(dict(prev_ui) if isinstance(prev_ui, Mapping) else {}), **mode_fields}
        full_overrides.update(mode_fields)

    if cfg_changed:
        full_overrides["plan_stale"] = True
        if next_ps is None:
            next_ps = dict(prev_ps) if isinstance(prev_ps, Mapping) else {}
        next_ps["plan_stale"] = True
        stale_ag = _patch_stale_action_graph(snap.sections.get("action_graph"), cfg_clean)
        if stale_ag is not None:
            updates["action_graph"] = stale_ag
    if next_ps is not None:
        updates["planner_status"] = next_ps

    if new_cfg.economy_focus != prev_cfg.economy_focus:
        with bridge.ctx.state_lock:
            updates["notifications"] = bridge.lifecycle.get_notifications_summary_locked()

    if abs(float(new_cfg.research_urplasma_lab_share) - float(prev_cfg.research_urplasma_lab_share)) > 1e-9:
        with bridge.ctx.state_lock:
            sp_st = get_space_pass_status(bridge.ctx)
            updates["urplasma"] = get_urplasma_dashboard_status(
                bridge.ctx, bridge.ctx.last_state, space_pass_status=sp_st
            )

    snap_new = bridge.ctx.snapshot_publisher.publish_sections(
        updates,
        full_overrides=full_overrides or None,
        pre_warm_http=None,
        bot_control_seq=bot_seq,
    )
    if bot_seq is not None:
        note_bot_status_published(bridge.ctx, snap_new.effective_bot_control_published_at)


def _patch_state_queue_names(
    raw_queues: object,
    owned_by_coords: Mapping[str, tuple[str, str, str]],
) -> object:
    if not owned_by_coords or not isinstance(raw_queues, (list, tuple)):
        return raw_queues
    patched: list[object] = []
    changed = False
    for row in raw_queues:
        if not isinstance(row, Mapping):
            patched.append(row)
            continue
        q_name = str(row.get("name") or "")
        cat = str(row.get("category") or "").strip().lower()
        if q_name and cat == "fleet":
            dest_nc = extract_coords_from_text(q_name)
            if dest_nc and dest_nc in owned_by_coords:
                raw_nm, prev_cust, eff_nm = owned_by_coords[dest_nc]
                alts = list(dict.fromkeys(tok for tok in (prev_cust, raw_nm, eff_nm, "Colony") if tok))
                if alts and eff_nm:
                    pat = r"(\[\s*\d{1,2}:\d{1,3}:\d{1,2}\s*\]\s*)(?:" + "|".join(re.escape(a) for a in alts) + r")\s*$"

                    def _replace_match(match: re.Match[str], target_nm: str = eff_nm) -> str:
                        return f"{match.group(1)}{target_nm}"

                    updated_q_name = re.sub(pat, _replace_match, q_name, flags=re.IGNORECASE)
                    if updated_q_name != q_name:
                        q_copy = dict(row)
                        q_copy["name"] = updated_q_name
                        patched.append(q_copy)
                        changed = True
                        continue
        patched.append(row)
    return patched if changed else raw_queues


def publish_rename_planet_sections(
    bridge: BridgeApiFacade,
    updated_names: Mapping[str, str],
) -> None:
    """Publish renamed planet metadata in O(planets) without rebuilding the full dashboard snapshot."""
    snap = bridge.ctx.snapshot_publisher.current()
    if snap is None:
        return
    names_copy = dict(updated_names)
    updates: dict[str, object] = {"custom_planet_names": names_copy}
    versions: dict[str, str] | None = None
    if snap.state and snap.state.get("planets"):
        next_state = dict(snap.state)
        raw_planets = next_state.get("planets")
        owned_by_coords: dict[str, tuple[str, str, str]] = {}
        if isinstance(raw_planets, (list, tuple)):
            patched_planets: list[object] = []
            for item in raw_planets:
                if not isinstance(item, Mapping):
                    patched_planets.append(item)
                    continue
                p_copy = dict(item)
                pid = safe_api_int(p_copy.get("planet_id"), 0)
                raw_game = str(p_copy.get("game_name") or p_copy.get("name") or "")
                prev_cust = str(p_copy.get("custom_name") or "")
                cust = names_copy.get(str(pid)) if pid > 0 else None
                eff_nm = cust if cust else raw_game
                p_copy["game_name"] = raw_game
                p_copy["custom_name"] = cust if cust else None
                p_copy["name"] = eff_nm
                nc = normalize_coords(str(p_copy.get("coords") or ""))
                if nc and eff_nm:
                    owned_by_coords[nc] = (raw_game, prev_cust, eff_nm)
                patched_planets.append(p_copy)
            next_state["planets"] = patched_planets
        if owned_by_coords and "active_queues" in next_state:
            next_state["active_queues"] = _patch_state_queue_names(next_state.get("active_queues"), owned_by_coords)
        updates["state"] = PreSanitizedJsonDict(next_state)
        prev_ver = str(snap.section_versions.get("state") or "")
        versions = {
            "state": compute_section_version({"prev": prev_ver, "names": names_copy}, pre_sanitized=True),
        }
    else:
        with bridge.ctx.state_lock:
            raw_last = bridge.ctx.last_state
        if raw_last is not None:
            enriched_last = bridge.attach_raid_stats(raw_last)
            raw_ser = bridge.names.serialize_state_with_custom_names(enriched_last, custom_names=names_copy)
            clean_ser = PreSanitizedJsonDict(sanitize_json_dict(raw_ser))
            updates["state"] = clean_ser
            versions = {"state": compute_section_version(clean_ser, pre_sanitized=True)}
    bridge.ctx.snapshot_publisher.publish_sections(updates, versions=versions, pre_warm_http=None)


__all__ = ["publish_config_update_sections", "publish_rename_planet_sections"]
