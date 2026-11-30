"""Field-conflict resolution and Fleet Planner command handler helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import re

from backend.core import catalog as game_data
from backend.core.model import GameState, PlanetState
from backend.runtime.api.validation import ApiRequestError
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_int, sanitize_json_dict
from backend.runtime.bridge._plan_helpers import check_demolish_energy_safety
from backend.runtime.bridge._planner_jobs_fleet_get import handle_fleet_planner_get as handle_fleet_planner_get
from backend.runtime.bridge._planner_jobs_state import (
    get_planner_state,
    list_field_conflicts,
    update_reserved_floor,
)


def _extract_conflict_candidate(
    target_conflict: Mapping[str, object],
    override_bkey: object,
    conflict_key: str,
) -> tuple[int, str, str, int]:
    cand_bkey = str(override_bkey or target_conflict.get("candidate_building_key") or "").strip()
    cand_lvl = safe_api_int(target_conflict.get("candidate_level", 0), 0)
    raw_detail = target_conflict.get("detail")
    detail_m: Mapping[str, object] = raw_detail if isinstance(raw_detail, Mapping) else {}
    raw_cands = detail_m.get("candidates")
    cands_list: Sequence[object] = (
        raw_cands if isinstance(raw_cands, Sequence) and not isinstance(raw_cands, (str, bytes)) else ()
    )
    if not cand_bkey and cands_list:
        first_c = cands_list[0]
        if isinstance(first_c, Mapping):
            cand_bkey = str(first_c.get("building_key") or first_c.get("key") or "").strip()
            cand_lvl = max(cand_lvl, safe_api_int(first_c.get("level", first_c.get("current_level", 0)), 0))
    elif override_bkey and cands_list:
        for c_it in cands_list:
            if isinstance(c_it, Mapping) and str(c_it.get("building_key") or c_it.get("key") or "") == cand_bkey:
                cand_lvl = max(1, safe_api_int(c_it.get("level", c_it.get("current_level", cand_lvl)), cand_lvl))
                break
    m_bid = re.fullmatch(r"b?(\d{1,3})", cand_bkey.lower(), re.ASCII)
    if not m_bid:
        raise ApiRequestError(f"Field conflict {conflict_key!r} has invalid candidate building key {cand_bkey!r}.")
    bid = int(m_bid.group(1))
    binfo = game_data.BUILDING_BY_ID.get(bid)
    bname = str(binfo.get("name") or f"Building b{bid}") if isinstance(binfo, Mapping) else f"Building b{bid}"
    return bid, f"b{bid}", bname, cand_lvl


def _resolve_conflict_demolish_locked(
    ctx: BridgeContext,
    *,
    snap_state: GameState | None,
    planet_obj: PlanetState | None,
    target_conflict: Mapping[str, object],
    conflict_key: str,
    pid: int,
    pcoords: str,
    bid: int,
    cand_bkey: str,
    bname: str,
) -> tuple[dict[str, object], dict[str, object]]:
    safe_ok, safe_reason, live_lvl = check_demolish_energy_safety(snap_state, planet_obj, bid)
    if not safe_ok:
        raise ApiRequestError(safe_reason)
    if ctx.db is None:
        raise ApiRequestError("Database is not configured for manual command queuing.")
    queued_item = dict(
        ctx.db.enqueue_manual_command(
            kind="DEMOLISH_BUILDING",
            priority="P1",
            position="top",
            planet_id=int(pid),
            planet_coords=pcoords,
            target_id=bid,
            target_name=bname,
            target_level=max(0, live_lvl - 1),
            note=f"Approved demolition via field conflict {conflict_key}",
            deduplicate_pending=True,
        )
    )
    resolved_db = ctx.db.resolve_field_conflict_prompt(
        conflict_key, "demolish", detail={"building_key": cand_bkey, "queued_demolish_id": queued_item.get("id")}
    )
    resolved = (
        dict(resolved_db)
        if isinstance(resolved_db, Mapping)
        else {**target_conflict, "status": "resolved", "decision": "demolish"}
    )
    ctx.invalidate_dashboard_cache()
    return resolved, queued_item


def _resolve_conflict_keep_reserve_locked(
    ctx: BridgeContext,
    *,
    planet_obj: PlanetState | None,
    target_conflict: dict[str, object],
    conflict_key: str,
    pid: int,
    pcoords: str,
    bid: int,
    cand_bkey: str,
    cand_lvl: int,
) -> tuple[dict[str, object], dict[str, dict[str, int]]]:
    live_lvl = planet_obj.building_level(bid) if planet_obj is not None else 0
    min_lvl = max(1, cand_lvl, live_lvl)
    planet_key = str(pid) if pid > 0 else pcoords
    reserved_floors = update_reserved_floor(
        ctx, planet_key, cand_bkey, min_lvl, reason=f"Field conflict {conflict_key}"
    )
    if ctx.db is not None:
        resolved_db = ctx.db.resolve_field_conflict_prompt(
            conflict_key,
            "keep_reserve",
            detail={"planet_key": planet_key, "building_key": cand_bkey, "min_level": min_lvl},
        )
        resolved = (
            dict(resolved_db)
            if isinstance(resolved_db, Mapping)
            else {**target_conflict, "status": "resolved", "decision": "keep_reserve"}
        )
    else:
        target_conflict["status"] = "resolved"
        target_conflict["decision"] = "keep_reserve"
        ctx.field_conflicts_mem[conflict_key] = dict(target_conflict)
        resolved = dict(target_conflict)
    ctx.invalidate_dashboard_cache()
    return resolved, reserved_floors


def handle_resolve_field_conflict(
    ctx: BridgeContext,
    payload: Mapping[str, object],
    *,
    start_co_fn: Callable[..., dict[str, object]],
    on_publish_snapshot: Callable[[], None] | None = None,
) -> dict[str, object]:
    """Resolve a pending field conflict by queuing a demolition or recording a reserved floor & rerunning."""
    raw_ck = payload.get("conflict_key")
    if not isinstance(raw_ck, str) or not raw_ck.strip():
        raise ApiRequestError("'resolve_field_conflict' requires a non-empty 'conflict_key'.")
    conflict_key = raw_ck.strip()
    raw_dec = payload.get("decision") if payload.get("decision") is not None else payload.get("action")
    if not isinstance(raw_dec, str) or raw_dec.strip().lower() not in ("demolish", "keep_reserve"):
        raise ApiRequestError("'resolve_field_conflict' requires 'decision' of 'demolish' or 'keep_reserve'.")
    decision = raw_dec.strip().lower()
    sync_raw = payload.get("sync", False)
    if not isinstance(sync_raw, bool):
        raise ApiRequestError("'resolve_field_conflict' field 'sync' must be a boolean.")
    override_bkey = payload.get("candidate_building_key") or payload.get("building_key")

    with ctx.state_lock:
        all_conflicts = list_field_conflicts(ctx, status=None)
        target_conflict = next((c for c in all_conflicts if str(c.get("conflict_key") or "") == conflict_key), None)
        if target_conflict is None:
            raise ApiRequestError(f"Unknown field conflict {conflict_key!r}.")
        pid = safe_api_int(target_conflict.get("planet_id", 0), 0)
        pcoords = str(target_conflict.get("planet_coords") or "")
        bid, cand_bkey, bname, cand_lvl = _extract_conflict_candidate(target_conflict, override_bkey, conflict_key)
        snap_state = get_planner_state(ctx)
        planet_obj: PlanetState | None = None
        if snap_state is not None:
            planet_obj = next(
                (
                    p
                    for p in snap_state.planets
                    if (pid > 0 and p.planet_id == pid) or (pcoords and p.coords == pcoords)
                ),
                None,
            )
            if planet_obj is not None:
                pid, pcoords = planet_obj.planet_id, planet_obj.coords

        if decision == "demolish":
            resolved, queued_item = _resolve_conflict_demolish_locked(
                ctx,
                snap_state=snap_state,
                planet_obj=planet_obj,
                target_conflict=target_conflict,
                conflict_key=conflict_key,
                pid=pid,
                pcoords=pcoords,
                bid=bid,
                cand_bkey=cand_bkey,
                bname=bname,
            )
            if on_publish_snapshot is not None:
                on_publish_snapshot()
            return sanitize_json_dict(
                {"ok": True, "command": "resolve_field_conflict", "conflict": resolved, "queued_demolish": queued_item}
            )

        resolved, reserved_floors = _resolve_conflict_keep_reserve_locked(
            ctx,
            planet_obj=planet_obj,
            target_conflict=target_conflict,
            conflict_key=conflict_key,
            pid=pid,
            pcoords=pcoords,
            bid=bid,
            cand_bkey=cand_bkey,
            cand_lvl=cand_lvl,
        )

    if on_publish_snapshot is not None:
        on_publish_snapshot()
    rerun_resp = start_co_fn(
        params=None, auto_replan_ai=True, sync=sync_raw, trigger_source="field_conflict_keep_reserve"
    )
    out_res: dict[str, object] = {
        "ok": True,
        "command": "resolve_field_conflict",
        "conflict": resolved,
        "reserved_floors": reserved_floors,
        "job": rerun_resp.get("job"),
    }
    if "ai_planner_job" in rerun_resp:
        out_res["ai_planner_job"] = rerun_resp["ai_planner_job"]
    return sanitize_json_dict(out_res)


__all__ = ["handle_fleet_planner_get", "handle_resolve_field_conflict"]
