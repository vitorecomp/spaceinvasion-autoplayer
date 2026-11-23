"""Event-loading helpers for Built, Combat-Lost, and Settled ship ledger rows."""

from __future__ import annotations

from collections.abc import Mapping
import json
import re

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from backend.core.catalog import MERCHANT_RATES_IN_SPICE, SHIP_SLUG_BY_KEY, cap_json_int
from backend.db.models import ActionHistory, BattleReport, GameMessage
from backend.db.queries._ship_ledger_losses import (
    ORDERED_SHIP_KEYS,
    OutboundDispatchItem,
    build_ships_breakdown,
    parse_colonize_origin,
    parse_dispatch_ships_and_one_way,
    resolve_own_battle_loss,
    ship_meta,
)
from backend.db.repos._helpers import normalize_coords, to_float, to_int

_COORDS_RE = re.compile(r"(\d{1,2}:\d{1,3}:\d{1,2})")


def _resolve_ship_key_for_build(target_id: int | None, target_name: str) -> str:
    if target_id is not None and f"s{target_id}" in SHIP_SLUG_BY_KEY:
        return f"s{target_id}"
    low = target_name.strip().lower()
    for sk in ORDERED_SHIP_KEYS:
        slug, name, _c, _sp = ship_meta(sk)
        if low in (sk, slug, name.lower()):
            return sk
    return "s1"


def _parse_details_dict(raw_json: str | None) -> dict[str, object]:
    if not raw_json or not raw_json.strip():
        return {}
    try:
        parsed = json.loads(raw_json)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _format_build_event(
    *,
    act_id: int,
    ts_val: float,
    src: str,
    pid: int | None,
    p_coords: str,
    tid: int | None,
    tname: str,
    tlvl: int,
    reason_col: str,
    msg_col: str,
    det_str: str,
) -> dict[str, object]:
    sk = _resolve_ship_key_for_build(tid, tname)
    qty = max(1, tlvl)
    ships_list, cat_cost, cat_sp, hull_txt = build_ships_breakdown({sk: qty})
    det = _parse_details_dict(det_str)
    raw_c = det.get("cost") if isinstance(det.get("cost"), Mapping) else None
    if isinstance(raw_c, Mapping) and sum(to_int(raw_c.get(k), 0) for k in cat_cost) > 0:
        cost = {k: max(0, to_int(raw_c.get(k), 0)) for k in cat_cost}
        sp_eq = round(
            cost["pig_iron"] / float(MERCHANT_RATES_IN_SPICE["pig_iron"])
            + cost["metal"] / float(MERCHANT_RATES_IN_SPICE["metal"])
            + cost["kryptonite"] / float(MERCHANT_RATES_IN_SPICE["kryptonite"])
            + cost["spice"] / float(MERCHANT_RATES_IN_SPICE["spice"]),
            1,
        )
    else:
        cost, sp_eq = cat_cost, cat_sp
    plan_raw = det.get("plan")
    plan_d: Mapping[str, object] = plan_raw if isinstance(plan_raw, Mapping) else {}
    detail_txt = str(plan_d.get("reason") or reason_col or msg_col).strip()
    is_auto = src in ("commander", "batch") or bool(det.get("adaptive")) or bool(plan_d)
    return {
        "event_id": f"build:{act_id}",
        "ts": ts_val,
        "date_text": "",
        "event_type": "built",
        "ships": ships_list,
        "hull_summary": hull_txt,
        "total_ships": cap_json_int(qty),
        "planet_id": pid,
        "planet_coords": p_coords,
        "target_coords": "",
        "opponent": "",
        "battle_id": "",
        "outcome": "built",
        "cost": {k: cap_json_int(v) for k, v in cost.items()},
        "spice_eq": sp_eq,
        "source_label": "Auto Shipyard" if is_auto else "Manual Order",
        "detail": detail_txt,
    }


def load_build_and_dispatch_actions(
    session: Session,
) -> tuple[list[dict[str, object]], dict[str, list[OutboundDispatchItem]]]:
    """Load executed `BUILD_SHIP` events and outbound `ATTACK`/`SPY` manifests from `action_history`."""
    rows = session.execute(
        select(
            ActionHistory.id,
            ActionHistory.ts,
            ActionHistory.source,
            ActionHistory.kind,
            ActionHistory.planet_id,
            ActionHistory.planet_coords,
            ActionHistory.target_id,
            ActionHistory.target_name,
            ActionHistory.target_level,
            ActionHistory.reason,
            ActionHistory.message,
            ActionHistory.details_json,
        )
        .where(
            ActionHistory.kind.in_(("BUILD_SHIP", "ATTACK", "SPY")),
            ActionHistory.executed == 1,
            ActionHistory.dry_run == 0,
        )
        .order_by(ActionHistory.ts.asc(), ActionHistory.id.asc())
    ).all()

    build_events: list[dict[str, object]] = []
    dispatches_by_target: dict[str, list[OutboundDispatchItem]] = {}
    for raw_r in rows:
        m = raw_r._mapping
        act_id, ts_val = to_int(m["id"], 0), to_float(m["ts"], 0.0)
        src, kind = str(m["source"] or ""), str(m["kind"] or "")
        pid = cap_json_int(to_int(m["planet_id"], 0)) if m["planet_id"] is not None else None
        p_coords = normalize_coords(str(m["planet_coords"] or ""))
        tid = to_int(m["target_id"], 0) if m["target_id"] is not None else None
        tname = str(m["target_name"] or "")
        tlvl = to_int(m["target_level"], 1) if m["target_level"] is not None else 1
        reason_col = str(m["reason"] or "")
        msg_col = str(m["message"] or "")
        det_str = str(m["details_json"] or "")
        if kind == "BUILD_SHIP":
            build_events.append(
                _format_build_event(
                    act_id=act_id,
                    ts_val=ts_val,
                    src=src,
                    pid=pid,
                    p_coords=p_coords,
                    tid=tid,
                    tname=tname,
                    tlvl=tlvl,
                    reason_col=reason_col,
                    msg_col=msg_col,
                    det_str=det_str,
                )
            )
            continue
        t_match = _COORDS_RE.search(tname) or _COORDS_RE.search(msg_col)
        t_coords = normalize_coords(t_match.group(1)) if t_match else normalize_coords(tname)
        if not t_coords:
            continue
        disp_ships, one_way_s = parse_dispatch_ships_and_one_way(
            kind=kind, target_id=tid, target_level=tlvl, message=msg_col, details_json=det_str
        )
        if disp_ships:
            _items, _dcost, disp_sp, _htxt = build_ships_breakdown(disp_ships)
            dispatches_by_target.setdefault(t_coords, []).append(
                OutboundDispatchItem(
                    action_id=act_id,
                    ts=ts_val,
                    kind=kind,
                    origin_coords=p_coords,
                    planet_id=pid,
                    target_coords=t_coords,
                    ships=disp_ships,
                    spice_eq=disp_sp,
                    one_way_seconds=one_way_s,
                )
            )
    return build_events, dispatches_by_target


def load_combat_loss_events(
    session: Session,
    *,
    own_nickname: str,
    dispatches_by_target: Mapping[str, list[OutboundDispatchItem]],
) -> list[dict[str, object]]:
    """Load own-fleet combat losses from `battle_reports` joined with `game_messages`."""
    rows = session.execute(
        select(
            BattleReport.id,
            BattleReport.ts,
            BattleReport.msg_date_text,
            BattleReport.battle_id,
            BattleReport.target_coords,
            BattleReport.attacker,
            BattleReport.defender,
            BattleReport.outcome,
            BattleReport.attacker_lost_spice,
            BattleReport.defender_lost_spice,
            BattleReport.debris_metal,
            GameMessage.raw_html,
        )
        .outerjoin(GameMessage, GameMessage.msg_uid == BattleReport.msg_uid)
        .where(or_(BattleReport.attacker_lost_spice > 0, BattleReport.defender_lost_spice > 0))
        .order_by(BattleReport.ts.asc(), BattleReport.id.asc())
    ).all()

    consumed: set[int] = set()
    loss_events: list[dict[str, object]] = []
    for raw_r in rows:
        m = raw_r._mapping
        br_id, ts_val = to_int(m["id"], 0), to_float(m["ts"], 0.0)
        date_txt, battle_id = str(m["msg_date_text"] or ""), str(m["battle_id"] or "")
        t_coords = normalize_coords(str(m["target_coords"] or ""))
        attacker = str(m["attacker"] or "")
        defender = str(m["defender"] or "")
        outcome = str(m["outcome"] or "loss")
        resolved = resolve_own_battle_loss(
            battle_ts=ts_val,
            target_coords=t_coords,
            attacker=attacker,
            defender=defender,
            outcome=outcome,
            attacker_lost_spice=max(0, to_int(m["attacker_lost_spice"], 0)),
            defender_lost_spice=max(0, to_int(m["defender_lost_spice"], 0)),
            debris_metal=max(0, to_int(m["debris_metal"], 0)),
            raw_html=str(m["raw_html"] or ""),
            own_nickname=own_nickname,
            dispatches_by_target=dispatches_by_target,
            consumed_dispatch_ids=consumed,
        )
        if resolved is None:
            continue
        is_atk, opponent, lost_map, lost_sp, orig_coords, orig_pid = resolved
        ships_list, cost_map, calc_sp, hull_txt = build_ships_breakdown(lost_map)
        eff_sp = lost_sp if lost_sp > 0.0 else calc_sp
        parts = [
            p
            for p in (
                f"Battle #{battle_id}" if battle_id else "",
                f"vs {opponent}" if opponent else "",
                outcome.upper(),
            )
            if p
        ]
        loss_events.append(
            {
                "event_id": f"loss:{br_id}",
                "ts": ts_val,
                "date_text": date_txt,
                "event_type": "lost",
                "ships": ships_list,
                "hull_summary": hull_txt or f"Combat Loss ({int(round(eff_sp)):,} SpEq)",
                "total_ships": cap_json_int(sum(lost_map.values())),
                "planet_id": orig_pid,
                "planet_coords": orig_coords if is_atk else t_coords,
                "target_coords": t_coords,
                "opponent": opponent,
                "battle_id": battle_id,
                "outcome": outcome,
                "cost": {k: cap_json_int(v) for k, v in cost_map.items()},
                "spice_eq": eff_sp,
                "source_label": "Combat Attack" if is_atk else "Combat Defense",
                "detail": " · ".join(parts),
            }
        )
    return loss_events


def load_colonize_events(session: Session) -> list[dict[str, object]]:
    """Load Colony ship (`s8`) settlement events from archived `colonize_report` messages."""
    rows = session.execute(
        select(
            GameMessage.id,
            GameMessage.ingested_ts,
            GameMessage.msg_date_text,
            GameMessage.coords,
            GameMessage.body_text,
        )
        .where(GameMessage.category == "colonize_report")
        .order_by(GameMessage.ingested_ts.asc(), GameMessage.id.asc())
    ).all()
    ships_list, cost_map, sp_eq, hull_txt = build_ships_breakdown({"s8": 1})
    out: list[dict[str, object]] = []
    for r in rows:
        body = str(r[4] or "")
        if "successfully colonized" not in body.lower():
            continue
        t_coords = normalize_coords(str(r[3] or ""))
        out.append(
            {
                "event_id": f"colonize:{to_int(r[0], 0)}",
                "ts": to_float(r[1], 0.0),
                "date_text": str(r[2] or ""),
                "event_type": "colonized",
                "ships": [dict(s) for s in ships_list],
                "hull_summary": hull_txt,
                "total_ships": 1,
                "planet_id": None,
                "planet_coords": normalize_coords(parse_colonize_origin(body)),
                "target_coords": t_coords,
                "opponent": "",
                "battle_id": "",
                "outcome": "settled",
                "cost": {k: cap_json_int(v) for k, v in cost_map.items()},
                "spice_eq": sp_eq,
                "source_label": "Colony Settled",
                "detail": f"Colony ship dismantled settling [{t_coords}]" if t_coords else "Colony settled",
            }
        )
    return out
