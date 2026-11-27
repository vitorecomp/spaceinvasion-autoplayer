"""Formatting, unit-loss rendering, and escape-context lookup for `loss-alert`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core import catalog as game_data
from backend.core.coords import normalize_coords
from backend.core.model import GameState
from backend.core.redaction import redact_text
from backend.core.standing_save import is_standing_save_reason
from backend.parsing import InboxMessage
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._escape_recall_io import ER_LOCK, er_rt
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_int
from backend.runtime.bridge._hostile_lifecycle import WatchedAttackRecord
from backend.runtime.bridge._operator_alerts_text import format_alert_utc_time, resolve_alert_universe_label

_ESCAPE_LOOKBACK_S: float = 12.0 * 3600.0
_RES_KEYS: tuple[str, ...] = ("pig_iron", "metal", "kryptonite", "spice")


def parse_stolen_breakdown(msg: InboxMessage) -> tuple[dict[str, int], int, bool]:
    """Return `(loot_by_resource, total_stolen, loot_unknown)`."""
    parsed = msg.parsed_data if isinstance(msg.parsed_data, Mapping) else {}
    loot_map: dict[str, int] = {k: 0 for k in _RES_KEYS}
    raw_loot = parsed.get("loot")
    has_loot_map = isinstance(raw_loot, Mapping)
    if isinstance(raw_loot, Mapping):
        for rk in _RES_KEYS:
            loot_map[rk] = max(0, safe_api_int(raw_loot.get(rk), 0))
    raw_stolen = parsed.get("stolen")
    has_stolen_arr = isinstance(raw_stolen, Sequence) and not isinstance(raw_stolen, (str, bytes))
    if isinstance(raw_stolen, Sequence) and not isinstance(raw_stolen, (str, bytes)) and sum(loot_map.values()) == 0:
        rmap = {1: "pig_iron", 2: "metal", 3: "kryptonite", 4: "spice"}
        for item in raw_stolen:
            if isinstance(item, Mapping):
                rk_item = rmap.get(safe_api_int(item.get("r"), 0))
                if rk_item is not None:
                    loot_map[rk_item] = max(0, safe_api_int(item.get("v"), 0))

    total_stolen = sum(loot_map.values())
    outcome = str(parsed.get("outcome") or "").strip().lower()
    if bool(parsed.get("loot_unknown")):
        return loot_map, total_stolen, True
    if total_stolen > 0 or outcome in ("loss", "draw") or has_stolen_arr:
        return loot_map, total_stolen, False
    if has_loot_map or ("loot_spice_eq" in parsed):
        return loot_map, total_stolen, False
    return loot_map, total_stolen, True


def clean_unit_loss_map(raw: object) -> dict[str, int]:
    """Normalize a `{unit_key: lost_count}` mapping, keeping strictly positive counts."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, int] = {}
    for k, v in raw.items():
        qty = max(0, safe_api_int(v, 0))
        if qty > 0:
            out[str(k)] = qty
    return out


def _unit_display_name(kind: str, key: str) -> str:
    if kind == "ship":
        slug = game_data.SHIP_SLUG_BY_KEY.get(key, key)
        entry = game_data.SHIPS.get(slug)
    else:
        slug = game_data.DEFENSE_SLUG_BY_KEY.get(key, key)
        entry = game_data.DEFENSES.get(slug)
    if isinstance(entry, Mapping) and entry.get("name"):
        return str(entry["name"])
    return key


def format_unit_losses_text(ships: Mapping[str, int], defense: Mapping[str, int], def_lost_spice: int) -> str:
    """Format lost ship and defense units clearly for notifications and phone messages."""

    def _fmt_group(kind: str, counts: Mapping[str, int]) -> str:
        items = sorted(counts.items(), key=lambda kv: (len(kv[0]), kv[0]))
        return ", ".join(f"{qty:,}x {_unit_display_name(kind, k)}" for k, qty in items if qty > 0)

    s_txt = _fmt_group("ship", ships)
    d_txt = _fmt_group("defense", defense)
    if s_txt or d_txt:
        sp_note = f" ({def_lost_spice:,} Spice-eq)" if def_lost_spice > 0 else ""
        return f"ships: {s_txt or 'none'}; defense: {d_txt or 'none'}{sp_note}"
    if def_lost_spice > 0:
        return f"ships/defense: {def_lost_spice:,} Spice-eq (unit breakdown unavailable in summary)"
    return "ships: none; defense: none"


def resolve_escape_context(
    ctx: BridgeContext,
    *,
    planet_id: int | None,
    defense_coords: str,
    eff_now: float,
    matched_attack: WatchedAttackRecord | None,
) -> tuple[bool, dict[str, int] | None, str]:
    """Return `(escape_launched, escape_left_behind, human_text)` for a defended planet."""
    ref_ts = matched_attack.arrival_ts if (matched_attack and matched_attack.arrival_ts > 0.0) else eff_now
    win_lo = max(0.0, ref_ts - _ESCAPE_LOOKBACK_S)
    win_hi = max(eff_now, ref_ts) + 120.0
    dc = normalize_coords(defense_coords or "")
    escape_launched = False
    left_behind: dict[str, int] | None = None

    if ctx.db is not None:
        try:
            lb_events = ctx.db.get_runtime_events(
                kinds=("escape_left_behind",), since_ts=win_lo, until_ts=win_hi, limit=40
            )
            for ev in reversed(lb_events):
                det = ev.get("details")
                if not isinstance(det, Mapping):
                    continue
                ev_pid = safe_api_int(det.get("planet_id"), 0)
                ev_coords = normalize_coords(str(det.get("planet_coords") or ""))
                if (planet_id and ev_pid == planet_id) or (dc and ev_coords == dc):
                    escape_launched = True
                    raw_lb = det.get("left_behind")
                    if isinstance(raw_lb, Mapping):
                        left_behind = {rk: max(0, safe_api_int(raw_lb.get(rk), 0)) for rk in _RES_KEYS}
                    break
        except BRIDGE_RUNTIME_ERRORS:
            pass

    if not escape_launched:
        er = er_rt(ctx)
        with ER_LOCK:
            for ent in er.entries.values():
                if ent.launched_ts > win_hi or ent.launched_ts < win_lo:
                    continue
                if (
                    (planet_id and ent.planet_id == planet_id)
                    or (dc and ent.origin_coords == dc)
                    or (matched_attack and ent.alert_key == matched_attack.key)
                ):
                    escape_launched = True
                    break

    if not escape_launched and ctx.db is not None:
        try:
            for r in ctx.db.get_executed_escape_actions(since_ts=win_lo, until_ts=win_hi, limit=40):
                if is_standing_save_reason(str(r.get("reason") or "")):
                    continue
                r_pid = safe_api_int(r.get("planet_id"), 0)
                r_coords = normalize_coords(str(r.get("planet_coords") or ""))
                if (planet_id and r_pid == planet_id) or (dc and r_coords == dc):
                    escape_launched = True
                    break
        except BRIDGE_RUNTIME_ERRORS:
            pass

    if escape_launched and left_behind is not None:
        lb_txt = (
            f"left behind Pig iron {left_behind['pig_iron']:,}, Metal {left_behind['metal']:,}, "
            f"Kryptonite {left_behind['kryptonite']:,}, Spice {left_behind['spice']:,}"
        )
        return True, left_behind, f"Escape flight: yes ({lb_txt})"
    return (True, None, "Escape flight: yes") if escape_launched else (False, None, "Escape flight: no")


def format_planet_label(ctx: BridgeContext, state: GameState | None, defense_coords: str) -> tuple[int | None, str]:
    """Return `(planet_id, 'PlanetName [GG:SSS:PP]')` for a defense battle location."""
    dc = normalize_coords(defense_coords or "")
    planet = next((p for p in (state.planets if state else ()) if normalize_coords(p.coords or "") == dc), None)
    if planet is None:
        return None, (f"[{dc}]" if dc else "planet")
    pid = int(planet.planet_id)
    p_name = str(ctx.custom_planet_names.get(str(pid), "") or planet.name or "").strip()
    label = f"{redact_text(p_name)[:48]} [{dc}]" if (p_name and dc) else (f"[{dc}]" if dc else f"planet #{pid}")
    return pid, label


def build_loss_alert_text(
    ctx: BridgeContext,
    *,
    p_label: str,
    attacker: str,
    msg_date_text: str,
    eff_now: float,
    loot_map: Mapping[str, int],
    total_stolen: int,
    loot_unknown: bool,
    losses_txt: str,
    esc_txt: str,
) -> tuple[str, str, str]:
    """Return `(title, body, time_txt)` containing all required loss-alert fields."""
    stolen_txt = (
        "amount unknown (unparseable battle report)"
        if loot_unknown
        else (
            f"Pig iron {loot_map['pig_iron']:,}, Metal {loot_map['metal']:,}, "
            f"Kryptonite {loot_map['kryptonite']:,}, Spice {loot_map['spice']:,} (total {total_stolen:,})"
        )
    )
    utc_str = format_alert_utc_time(eff_now)
    msg_dt = redact_text(str(msg_date_text or "").strip())[:32]
    time_txt = f"{msg_dt} / {utc_str}" if msg_dt else utc_str
    uni_label = resolve_alert_universe_label(ctx)
    title = (
        f"Defense loss (amount unknown) on {p_label}"
        if loot_unknown
        else (
            f"Defense loss (-{total_stolen:,} res) on {p_label}" if total_stolen > 0 else f"Defense battle on {p_label}"
        )
    )
    body = (
        f"Defense battle at {p_label} vs {attacker} ({time_txt}). "
        f"Stolen: {stolen_txt}. Our losses: {losses_txt}. {esc_txt}. ({uni_label})"
    )
    return title, body, time_txt


__all__ = [
    "build_loss_alert_text",
    "clean_unit_loss_map",
    "format_planet_label",
    "format_unit_losses_text",
    "parse_stolen_breakdown",
    "resolve_escape_context",
]
