"""Action deserialization, `/command` payload builders, and busy-slot holding."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
import re
from typing import TypeVar

from backend.core.action_priority import extract_yardstick_r_hi_floor, is_own_planet_high_value_recycle
from backend.core.colony_escape_reserve import is_colony_escape_reserve_station
from backend.core.escape_recall import build_recall_fleet_command_payload
from backend.core.full_events import full_events_sort_override
from backend.core.hub_drain import is_hub_surplus_recycler_station
from backend.core.hub_slot_pricing import p2_value_sort_key, priced_action_rph
from backend.core.model import PlannedAction, Resources
from backend.core.standing_save import is_standing_save_reason, parse_escape_ships_note, parse_escape_speed_note
from backend.core.standing_save_priority import apply_fleet_slot_or_priority_resort
from backend.parsing.trade import decode_merchant_target_id
from backend.runtime.commander._payloads_alien import (
    attach_fleet_action_provenance,
    build_alien_action_payload,
    resources_cmd_dict,
)
from backend.runtime.commander._types import FLEET_ACTION_KINDS, PlannedActionCmdLike
from backend.runtime.commander.errors import safe_cmd_int, safe_cmd_opt_int, safe_cmd_str, safe_finite_float

_TAction = TypeVar("_TAction", bound=PlannedActionCmdLike)

_COORD_TRIPLE_RE = re.compile(r"(\d{1,2}:\d{1,3}:\d{1,2})", re.ASCII)
_GAL_SYS_RE = re.compile(r"(\d{1,2}):(\d{1,3})", re.ASCII)
_STATION_SHIP_TOKEN_RE = re.compile(r"\b(\d{1,9})\s*x\s*(s\d{1,3})\b", re.IGNORECASE | re.ASCII)
_INT_KEY_RE = re.compile(r"-?\d{1,18}", re.ASCII)
_VALID_STATION_SHIP_KEYS: frozenset[str] = frozenset({f"s{i}" for i in range(1, 17)} - {"s9"})
_PRIO_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
_P1_KIND_SUBRANK: dict[str, int] = {"ABANDON_COLONY": 0, "SPECIALIZATION_SPEND": 1, "MERCHANT_TRADE": 3, "COLONIZE": 6}


def parse_station_ships_spec(text: str) -> dict[str, int]:
    """Extract ``{ship_key: qty}`` pairs from a formatted ``STATION`` label (e.g. ``[15x s11, 6x s4]``)."""
    out: dict[str, int] = {}
    for match in _STATION_SHIP_TOKEN_RE.finditer(str(text or "")):
        qty = max(0, safe_cmd_int(match.group(1), 0))
        skey = match.group(2).lower()
        if qty > 0 and skey in _VALID_STATION_SHIP_KEYS:
            out[skey] = out.get(skey, 0) + qty
    return out


def _coerce_resources(val: object) -> Resources:
    if isinstance(val, Resources):
        return val
    if not isinstance(val, Mapping):
        return Resources()
    return Resources(
        pig_iron=max(0, safe_cmd_int(val.get("pig_iron", 0), 0)),
        metal=max(0, safe_cmd_int(val.get("metal", 0), 0)),
        kryptonite=max(0, safe_cmd_int(val.get("kryptonite", 0), 0)),
        spice=max(0, safe_cmd_int(val.get("spice", 0), 0)),
    )


def planned_action_from_dict(raw: object) -> PlannedAction | None:
    """Deserialize an API action dictionary into a canonical ``PlannedAction``."""
    if not isinstance(raw, Mapping):
        return None
    kind = safe_cmd_str(raw.get("kind"), "").strip().upper()
    if not kind:
        return None
    prio = safe_cmd_str(raw.get("priority"), "P2").strip().upper()
    if prio not in _PRIO_RANK:
        prio = "P2"
    raw_href = raw.get("action_href")
    raw_bn = raw.get("eta_bottleneck")
    return PlannedAction(
        priority=prio,
        kind=kind,
        planet_id=safe_cmd_int(raw.get("planet_id", 0), 0),
        planet_coords=safe_cmd_str(raw.get("planet_coords"), ""),
        target_name=safe_cmd_str(raw.get("target_name"), kind),
        reason=safe_cmd_str(raw.get("reason"), ""),
        target_id=safe_cmd_opt_int(raw.get("target_id")),
        target_level=safe_cmd_opt_int(raw.get("target_level")),
        cost=_coerce_resources(raw.get("cost")),
        missing=_coerce_resources(raw.get("missing")),
        executable_now=bool(raw.get("executable_now", False)),
        action_href=safe_cmd_str(raw_href) if raw_href is not None else None,
        wait_hours=safe_finite_float(raw.get("wait_hours")),
        wait_seconds=safe_finite_float(raw.get("wait_seconds")),
        wait_eta=safe_cmd_str(raw.get("wait_eta"), "Ready"),
        duration_seconds=safe_finite_float(raw.get("duration_seconds")) or 0.0,
        duration_text=safe_cmd_str(raw.get("duration_text"), "Instant"),
        total_hours=safe_finite_float(raw.get("total_hours")),
        total_seconds=safe_finite_float(raw.get("total_seconds")),
        total_eta=safe_cmd_str(raw.get("total_eta"), "Ready"),
        eta_bottleneck=safe_cmd_str(raw_bn) if raw_bn is not None else None,
        manual_queue_id=safe_cmd_opt_int(raw.get("manual_queue_id")),
        manual_sort_rank=safe_cmd_opt_int(raw.get("manual_sort_rank")),
    )


def _core_action_payload(action: PlannedActionCmdLike, pid: int, *, dry_run: bool) -> dict[str, object] | None:
    if action.kind == "CLAIM_TUTORIAL":
        return {"command": "claim_tutorial", "dry_run": dry_run}
    if action.kind == "BUILD" and action.target_id is not None:
        return {
            "command": "build",
            "building_id": safe_cmd_opt_int(action.target_id),
            "planet_id": pid,
            "dry_run": dry_run,
        }
    if action.kind == "DEMOLISH_BUILDING" and action.target_id is not None:
        return {
            "command": "demolish_building",
            "building_id": safe_cmd_opt_int(action.target_id) or 6,
            "planet_id": pid,
            "dry_run": dry_run,
        }
    if action.kind == "RESEARCH" and action.target_id is not None:
        return {
            "command": "research",
            "research_id": safe_cmd_opt_int(action.target_id),
            "planet_id": pid,
            "dry_run": dry_run,
        }
    if action.kind == "BUILD_SHIP" and action.target_id is not None:
        return {
            "command": "build_ship",
            "ship_id": safe_cmd_opt_int(action.target_id),
            "quantity": max(1, safe_cmd_int(action.target_level, 1)),
            "planet_id": pid,
            "dry_run": dry_run,
        }
    if action.kind == "THROTTLE_BUILDING" and action.target_id is not None:
        th_payload: dict[str, object] = {
            "command": "throttle_building",
            "building_id": safe_cmd_opt_int(action.target_id),
            "percentage": 0 if action.target_level is None else safe_cmd_int(action.target_level, 0),
            "planet_id": pid,
            "dry_run": dry_run,
        }
        th_reason = safe_cmd_str(action.reason).strip()
        if th_reason:
            th_payload["reason"] = th_reason
        return th_payload
    if action.kind == "ABANDON_COLONY":
        return {
            "command": "abandon_colony",
            "planet_id": pid,
            "min_colony_fields": max(50, safe_cmd_int(action.target_level, 300)),
            "dry_run": dry_run,
        }
    if action.kind == "ACTIVATE_TRANSMITTER":
        return {"command": "activate_transmitter", "planet_id": pid, "dry_run": dry_run, "auto_batch": not dry_run}
    if action.kind == "ACTIVATE_BUILDING_UPGRADE":
        bid = safe_cmd_opt_int(action.target_id)
        return {"command": "building_upgrade", "building_id": bid, "dry_run": dry_run}
    if action.kind == "SYNTH_PLACE_NODES":
        return {"command": "synth_place", "dry_run": dry_run}
    if action.kind == "MERCHANT_TRADE":
        pair = decode_merchant_target_id(safe_cmd_opt_int(action.target_id))
        amt = safe_cmd_int(action.target_level, 0)
        if pair is None or amt <= 0:
            return None
        return {
            "command": "merchant_trade",
            "planet_id": pid,
            "from": pair[0],
            "to": pair[1],
            "amount": amt,
            "dry_run": dry_run,
        }
    if action.kind == "SPACE_PASS_CLAIM":
        task_sel: object = (
            safe_cmd_opt_int(action.target_id)
            if action.target_id is not None
            else safe_cmd_str(action.target_name).strip()
        )
        if task_sel in (None, ""):
            return None
        sp_payload: dict[str, object] = {"command": "space_pass_claim", "task": task_sel, "dry_run": dry_run}
        if pid > 0:
            sp_payload["planet_id"] = pid
        return sp_payload
    if action.kind == "SPECIALIZATION_SPEND":
        spec_payload: dict[str, object] = {"command": "specialization_spend", "dry_run": dry_run}
        spec_path = safe_cmd_str(action.target_name).strip().lower()
        if spec_path:
            spec_payload["path"] = spec_path
        if action.target_id is not None:
            cand_i = safe_cmd_opt_int(action.target_id)
            if cand_i is not None and cand_i >= 0:
                spec_payload["candidate_index"] = cand_i
        return spec_payload
    return None


def _fleet_action_payload(action: PlannedActionCmdLike, pid: int, *, dry_run: bool) -> dict[str, object] | None:
    t_name = safe_cmd_str(action.target_name)
    coord_m = _COORD_TRIPLE_RE.search(t_name)
    coords_or_name = coord_m.group(1) if coord_m else t_name

    if action.kind == "ESCAPE_FLIGHT":
        rsn_s = safe_cmd_str(action.reason)
        esc_payload: dict[str, object] = {
            "command": "escape_flight",
            "planet_id": pid,
            "target_coords": coord_m.group(1) if coord_m else None,
            "reason": rsn_s,
            "dry_run": dry_run,
        }
        esc_ships = parse_escape_ships_note(rsn_s)
        if esc_ships:
            esc_payload["ships"] = esc_ships
        esc_speed = parse_escape_speed_note(rsn_s)
        if esc_speed is not None:
            esc_payload["speed_pct"] = esc_speed
        if is_standing_save_reason(rsn_s):
            esc_payload["pack_cargo"] = False
        return esc_payload
    if action.kind == "SCAN_GALAXY":
        p_coords = safe_cmd_str(action.planet_coords)
        gs_m = _GAL_SYS_RE.search(t_name) or _GAL_SYS_RE.search(p_coords)
        gal, sys_num = (int(gs_m.group(1)), int(gs_m.group(2))) if gs_m else (1, 1)
        return {"command": "scan_galaxy", "galaxy": gal, "system": sys_num, "planet_id": pid, "dry_run": dry_run}
    if action.kind in ("SPY", "RECYCLE", "EVENT_FLIGHT"):
        sr_payload: dict[str, object] = {
            "command": action.kind.lower(),
            "target_coords": coords_or_name,
            "quantity": max(1, safe_cmd_int(action.target_level, 1)),
            "planet_id": pid,
            "dry_run": dry_run,
        }
        return attach_fleet_action_provenance(sr_payload, action)
    if action.kind == "TRANSPORT":
        payload_tr: dict[str, object] = {
            "command": "transport",
            "target_coords": coords_or_name,
            "planet_id": pid,
            "resources": resources_cmd_dict(action.cost),
            "dry_run": dry_run,
        }
        if action.target_id is not None and safe_cmd_int(action.target_id, 0) > 0:
            payload_tr["dest_planet_id"] = safe_cmd_int(action.target_id, 0)
        if (rsn_tr := safe_cmd_str(action.reason)).startswith("Hub convoy:") and (
            ships_tr := parse_station_ships_spec(rsn_tr)
        ):
            payload_tr["ships"] = ships_tr
        return attach_fleet_action_provenance(payload_tr, action)
    if action.kind == "STATION":
        ships_map = parse_station_ships_spec(t_name) or parse_station_ships_spec(safe_cmd_str(action.reason))
        payload_st: dict[str, object] = {
            "command": "station",
            "target_coords": coords_or_name,
            "planet_id": pid,
            "ships": ships_map,
            "dry_run": dry_run,
        }
        if action.target_id is not None and safe_cmd_int(action.target_id, 0) > 0:
            payload_st["dest_planet_id"] = safe_cmd_int(action.target_id, 0)
        return attach_fleet_action_provenance(payload_st, action)
    if action.kind == "COLONIZE":
        return {"command": "colonize", "target_coords": coords_or_name, "planet_id": pid, "dry_run": dry_run}
    if action.kind == "ATTACK":
        return attach_fleet_action_provenance(
            {"command": "attack", "target_coords": coords_or_name, "planet_id": pid, "dry_run": dry_run}, action
        )
    if action.kind in ("ALIEN_ATTACK", "ALIEN_PROBE"):
        return build_alien_action_payload(action, pid, dry_run=dry_run)
    return None


def action_to_command_payload(action: PlannedActionCmdLike, *, dry_run: bool) -> dict[str, object]:
    """Convert a ``PlannedAction`` into a ``POST /command`` JSON payload."""
    pid = safe_cmd_int(action.planet_id, 0)
    if action.kind == "RECALL_FLEET":
        return build_recall_fleet_command_payload(
            action.reason,
            planet_id=pid,
            target_id=safe_cmd_opt_int(action.target_id),
            planet_coords=safe_cmd_str(action.planet_coords),
            dry_run=dry_run,
        )
    core = _core_action_payload(action, pid, dry_run=dry_run)
    if core is not None:
        return core
    fleet = _fleet_action_payload(action, pid, dry_run=dry_run)
    if fleet is not None:
        return fleet
    return {"command": "plan", "dry_run": True}


def _cmd_fleet_subrank(
    act: PlannedActionCmdLike,
    *,
    state: object | None = None,
    recycle_floor_rph: float | None = None,
) -> tuple[int, int]:
    eff_floor = (
        recycle_floor_rph
        if recycle_floor_rph is not None
        else (
            extract_yardstick_r_hi_floor(state, act.planet_id)
            if state is not None and act.kind in ("RECYCLE", "STATION", "ATTACK")
            else None
        )
    )
    if act.priority == "P1":
        if act.kind in _P1_KIND_SUBRANK:
            return (_P1_KIND_SUBRANK[act.kind], 0)
        if act.kind == "SPY":
            return (1 if "(free slot)" in safe_cmd_str(act.target_name).lower() else 2, 0)
        if is_own_planet_high_value_recycle(act, state=state, rph_floor=eff_floor):
            return (3, 0)
        if is_hub_surplus_recycler_station(act):
            return (4, 0)
        if act.kind == "TRANSPORT" or is_colony_escape_reserve_station(act):
            return (5, 0)
        if act.kind == "BUILD_SHIP" and "[Raid cargo target]" in safe_cmd_str(act.reason):
            return (7, 0)
        return (8, 0)
    if act.priority == "P2":
        if act.kind == "MERCHANT_TRADE":
            return (-1, 0)
        if act.kind in ("CLAIM_TUTORIAL", "SPACE_PASS_CLAIM"):
            return (0, 0)
        val_sub = p2_value_sort_key(act, state=state, recycle_floor_rph=eff_floor, require_floor_for_attack=False)
        if val_sub is not None:
            return val_sub
        if act.kind in ("SPY", "COLONIZE", "TRANSPORT", "STATION"):
            return ({"SPY": 1, "COLONIZE": 3, "TRANSPORT": 4, "STATION": 5}[act.kind], 0)
        rph_tail = min(1_000_000_000, max(0, round(priced_action_rph(act, state=state))))
        return (6, -rph_tail if act.kind == "ATTACK" else 0)
    return (0, 0)


def hold_busy_fleet_slots(
    actions: Sequence[PlannedAction],
    fleet_slot_cooldowns: Mapping[int, float] | None,
    *,
    re_sort_priority: bool = False,
    state: object | None = None,
    recycle_floor_rph: float | None = None,
    full_events_mode: bool = False,
) -> list[PlannedAction]:
    """Mark fleet dispatches on cooldown-busy planets non-executable and optionally re-sort."""
    if not fleet_slot_cooldowns or not actions:
        return list(actions)
    busy_pids: set[int] = set()
    for key, val in fleet_slot_cooldowns.items():
        fv = safe_finite_float(val)
        if fv is None or fv <= 0.0:
            continue
        if isinstance(key, int) and not isinstance(key, bool):
            busy_pids.add(key)
        else:
            ks = safe_cmd_str(key).strip()
            if _INT_KEY_RE.fullmatch(ks):
                busy_pids.add(int(ks))
    if not busy_pids:
        return list(actions)

    hold_suffix = " [Hold: fleet slots busy / returning]"
    changed = False
    out: list[PlannedAction] = []
    for act in actions:
        is_p0_escape = (
            act.kind == "ESCAPE_FLIGHT"
            and str(act.priority or "").upper() == "P0"
            and not is_standing_save_reason(safe_cmd_str(act.reason))
        )
        if act.kind in FLEET_ACTION_KINDS and act.planet_id in busy_pids and not is_p0_escape:
            cur_reason = safe_cmd_str(act.reason)
            new_reason = (
                cur_reason if "[Hold: fleet slots busy / returning]" in cur_reason else f"{cur_reason}{hold_suffix}"
            )
            if act.executable_now or new_reason != cur_reason:
                changed = True
                out.append(replace(act, executable_now=False, reason=new_reason))
                continue
        out.append(act)

    if changed and re_sort_priority:
        apply_fleet_slot_or_priority_resort(
            out,
            key=lambda a: (
                ov
                if (full_events_mode and (ov := full_events_sort_override(a, state=state)) is not None)
                else (
                    _PRIO_RANK.get(a.priority, 9),
                    -1 if a.kind == "ALERT_HOSTILE" else (0 if a.executable_now else 1),
                    _cmd_fleet_subrank(a, state=state, recycle_floor_rph=recycle_floor_rph),
                )
            ),
        )
    return out
