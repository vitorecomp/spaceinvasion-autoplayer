"""Defense loss alert (`loss-alert`): PG dedupe, `attack_loss` telemetry, console notice & low-priority webhook."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging

from backend.core.coords import normalize_coords
from backend.core.model import GameState
from backend.core.redaction import redact_text
from backend.parsing import InboxMessage, classify_battle_report_defender_role
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_int, sanitize_json_dict
from backend.runtime.bridge._hostile_lifecycle import (
    HL_LOCK,
    HostileLifecycleState,
    WatchedAttackRecord,
    hl_rt,
    resolve_bridge_now_wall,
)
from backend.runtime.bridge._loss_alert_format import (
    build_loss_alert_text,
    clean_unit_loss_map,
    format_planet_label,
    format_unit_losses_text,
    parse_stolen_breakdown,
    resolve_escape_context,
)
from backend.runtime.bridge._operator_alerts_dispatch import (
    dispatch_operator_alert_message,
    is_operator_alerts_enabled,
)
from backend.runtime.bridge._operator_alerts_hostile_mode import resolve_operator_alert_hostile_mode
from backend.runtime.webhook_sender import load_alert_webhook_config

_LOGGER = logging.getLogger(__name__)
EVENT_ATTACK_LOSS: str = "attack_loss"
NOTIF_CATEGORY_ATTACK_LOSS: str = "attack_loss"
_NOTIFIED_BATTLE_TTL_S: float = 7.0 * 86400.0
_NOTIFIED_BATTLE_MAX: int = 200


def _extract_canonical_and_alias_keys(msg: InboxMessage, defense_coords: str) -> tuple[str, tuple[str, ...]]:
    parsed = msg.parsed_data if isinstance(msg.parsed_data, Mapping) else {}
    battle_id = str(parsed.get("battle_id") or "").strip()
    srv_id = str(msg.server_msg_id or "").strip()
    msg_uid = str(msg.msg_uid or "").strip()
    if battle_id:
        canon = f"battle_id:{battle_id}"
    elif srv_id:
        canon = f"msg:{srv_id}"
    elif msg_uid:
        canon = f"uid:{msg_uid}"
    else:
        canon = f"fb:{defense_coords}|{msg.msg_date_text}|{msg.subject[:60]}".strip()
    aliases: list[str] = [f"loss_alert:{canon}"]
    if battle_id:
        aliases.append(f"loss_bid:{battle_id}")
    if srv_id:
        aliases.append(f"loss_srv:{srv_id}")
    if msg_uid:
        aliases.append(f"loss_uid:{msg_uid}")
    return canon[:160], tuple(dict.fromkeys(k[:160] for k in aliases if k))


def _record_aliases_locked(hl: HostileLifecycleState, aliases: Sequence[str], *, eff_now: float) -> None:
    for k in [k0 for k0, ts_v in hl.notified_defense_battles.items() if (eff_now - ts_v) > _NOTIFIED_BATTLE_TTL_S]:
        hl.notified_defense_battles.pop(k, None)
    for ak in aliases:
        hl.notified_defense_battles[ak] = round(eff_now, 3)
    while len(hl.notified_defense_battles) > _NOTIFIED_BATTLE_MAX:
        oldest_k = min(hl.notified_defense_battles, key=hl.notified_defense_battles.__getitem__)
        hl.notified_defense_battles.pop(oldest_k, None)


def _db_has_attack_loss_event(
    ctx: BridgeContext,
    *,
    canon_key: str,
    battle_id: str,
    server_msg_id: str,
    msg_uid: str,
) -> bool:
    if ctx.db is None:
        return False
    try:
        rows = ctx.db.get_runtime_events(kinds=(EVENT_ATTACK_LOSS,), limit=200)
    except BRIDGE_RUNTIME_ERRORS:
        return False
    for row in rows:
        det = row.get("details")
        if not isinstance(det, Mapping):
            continue
        if canon_key and str(det.get("dedupe_key") or "") == canon_key:
            return True
        if battle_id and str(det.get("battle_id") or "") == battle_id:
            return True
        if server_msg_id and str(det.get("server_msg_id") or "") == server_msg_id:
            return True
        if msg_uid and str(det.get("msg_uid") or "") == msg_uid:
            return True
    return False


def _claim_defense_battle_once(
    ctx: BridgeContext, msg: InboxMessage, defense_coords: str, eff_now: float
) -> str | None:
    """Return canonical dedupe key if newly claimed; ``None`` if already processed."""
    parsed = msg.parsed_data if isinstance(msg.parsed_data, Mapping) else {}
    battle_id = str(parsed.get("battle_id") or "").strip()
    srv_id = str(msg.server_msg_id or "").strip()
    msg_uid = str(msg.msg_uid or "").strip()
    canon_key, aliases = _extract_canonical_and_alias_keys(msg, defense_coords)
    hl = hl_rt(ctx)
    with HL_LOCK:
        for k in [k0 for k0, ts_v in hl.notified_defense_battles.items() if (eff_now - ts_v) > _NOTIFIED_BATTLE_TTL_S]:
            hl.notified_defense_battles.pop(k, None)
        if any(ak in hl.notified_defense_battles for ak in aliases):
            return None
    if _db_has_attack_loss_event(ctx, canon_key=canon_key, battle_id=battle_id, server_msg_id=srv_id, msg_uid=msg_uid):
        with HL_LOCK:
            _record_aliases_locked(hl, aliases, eff_now=eff_now)
        return None
    with HL_LOCK:
        if any(ak in hl.notified_defense_battles for ak in aliases):
            return None
        _record_aliases_locked(hl, aliases, eff_now=eff_now)
    return canon_key


def _emit_attack_loss_telemetry(
    ctx: BridgeContext,
    *,
    canon_key: str,
    dc: str,
    attacker: str,
    title: str,
    body: str,
    loot_unknown: bool,
    above_threshold: bool,
    def_lost_spice: int,
    event_details: dict[str, object],
    eff_now: float,
) -> None:
    if ctx.db is None:
        return
    try:
        ctx.db.record_runtime_event(
            EVENT_ATTACK_LOSS,
            source="hostile_lifecycle",
            message=body[:240],
            details=event_details,
            ts=eff_now,
        )
        notif_sev = "warning" if (loot_unknown or above_threshold or def_lost_spice > 0) else "info"
        ctx.db.create_or_bump_notification(
            title=title[:180],
            message=body[:1000],
            help_prompt=(
                "Review lost resources/units and escape status; raise alert threshold if needed."
                if (loot_unknown or above_threshold)
                else "Attack landed below phone-alert resource threshold."
            ),
            severity=notif_sev,
            category=NOTIF_CATEGORY_ATTACK_LOSS,
            action_kind="DEFENSE_BATTLE",
            planet_coords=dc,
            target_name=attacker,
            dedupe_key=f"attack_loss:{canon_key}",
            details=event_details,
            status="read" if notif_sev == "info" else "unread",
            ts=eff_now,
        )
        ctx.invalidate_dashboard_cache()
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed recording attack_loss runtime_event/notification", exc_info=True)


def _maybe_dispatch_loss_webhook(
    ctx: BridgeContext,
    *,
    loot_unknown: bool,
    above_threshold: bool,
    title: str,
    body: str,
) -> int:
    if not is_operator_alerts_enabled(ctx):
        return 0
    mode = resolve_operator_alert_hostile_mode(ctx.strategy_config)
    if mode == "off" or not (loot_unknown or above_threshold):
        return 0
    url, fmt = load_alert_webhook_config()
    if not url:
        return 0
    from backend.runtime.bridge.operator_alerts import _get_rt, _now_ts

    dispatch_operator_alert_message(
        ctx, _get_rt(ctx), now_ts_fn=_now_ts, url=url, fmt=fmt, title=title, message=body, priority="low"
    )
    return 1


def notify_defense_battle_loss_report(
    ctx: BridgeContext,
    *,
    msg: InboxMessage,
    defense_coords: str,
    state: GameState | None = None,
    now_ts: float | None = None,
    matched_attack: WatchedAttackRecord | None = None,
) -> int:
    """Process one defense battle report: dedupe, emit `attack_loss` + notice, and alert phone if due."""
    eff_state = state if state is not None else ctx.last_state
    own_coords = [str(p.coords or "") for p in eff_state.planets] if eff_state is not None else []
    own_nick = str(eff_state.nickname or "") if eff_state is not None else ""
    if defense_coords and not own_coords:
        own_coords = [defense_coords]
    is_def, resolved_dc = classify_battle_report_defender_role(msg, own_coords=own_coords, own_nick=own_nick)
    if not is_def:
        return 0
    dc = normalize_coords(resolved_dc or defense_coords or msg.coords or "")
    eff_now = resolve_bridge_now_wall(ctx, eff_state, now_ts)
    canon_key = _claim_defense_battle_once(ctx, msg, dc, eff_now)
    if canon_key is None:
        return 0

    parsed = msg.parsed_data if isinstance(msg.parsed_data, Mapping) else {}
    pid, p_label = format_planet_label(ctx, eff_state, dc)
    attacker = redact_text(str(parsed.get("attacker") or "unknown attacker").strip() or "unknown attacker")[:48]
    def_lost_spice = max(0, safe_api_int(parsed.get("defender_lost_spice"), 0))
    lost_ships = clean_unit_loss_map(parsed.get("defender_lost_ships"))
    lost_defense = clean_unit_loss_map(parsed.get("defender_lost_defense"))
    loot_map, total_stolen, loot_unknown = parse_stolen_breakdown(msg)
    min_res = max(0, safe_api_int(ctx.strategy_config.operator_alert_loss_min_resources, 1_000_000))
    above_threshold = (not loot_unknown) and (total_stolen > min_res)
    esc_launched, left_behind, esc_txt = resolve_escape_context(
        ctx, planet_id=pid, defense_coords=dc, eff_now=eff_now, matched_attack=matched_attack
    )
    losses_txt = format_unit_losses_text(lost_ships, lost_defense, def_lost_spice)
    title, body, time_txt = build_loss_alert_text(
        ctx,
        p_label=p_label,
        attacker=attacker,
        msg_date_text=msg.msg_date_text,
        eff_now=eff_now,
        loot_map=loot_map,
        total_stolen=total_stolen,
        loot_unknown=loot_unknown,
        losses_txt=losses_txt,
        esc_txt=esc_txt,
    )
    event_details = sanitize_json_dict(
        {
            "dedupe_key": canon_key,
            "battle_id": str(parsed.get("battle_id") or ""),
            "server_msg_id": str(msg.server_msg_id or ""),
            "msg_uid": str(msg.msg_uid or ""),
            "planet_id": pid,
            "planet_coords": dc,
            "planet_label": p_label,
            "attacker": attacker,
            "outcome": str(parsed.get("outcome") or "").strip().lower(),
            "rounds": max(0, safe_api_int(parsed.get("rounds"), 0)),
            "loot": loot_map,
            "total_stolen": total_stolen,
            "loot_unknown": loot_unknown,
            "threshold": min_res,
            "above_threshold": above_threshold,
            "defender_lost_spice": def_lost_spice,
            "defender_lost_ships": lost_ships,
            "defender_lost_defense": lost_defense,
            "escape_launched": esc_launched,
            "escape_left_behind": left_behind,
            "battle_time_text": time_txt,
        }
    )
    _emit_attack_loss_telemetry(
        ctx,
        canon_key=canon_key,
        dc=dc,
        attacker=attacker,
        title=title,
        body=body,
        loot_unknown=loot_unknown,
        above_threshold=above_threshold,
        def_lost_spice=def_lost_spice,
        event_details=event_details,
        eff_now=eff_now,
    )

    return _maybe_dispatch_loss_webhook(
        ctx, loot_unknown=loot_unknown, above_threshold=above_threshold, title=title, body=body
    )


__all__ = ["EVENT_ATTACK_LOSS", "NOTIF_CATEGORY_ATTACK_LOSS", "notify_defense_battle_loss_report"]
