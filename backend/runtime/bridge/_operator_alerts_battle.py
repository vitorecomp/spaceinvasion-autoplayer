"""Defense battle report operator phone alert formatting helpers."""

from __future__ import annotations

from collections.abc import Mapping

from backend.core.coords import normalize_coords
from backend.core.model import GameState
from backend.core.redaction import redact_text
from backend.parsing import InboxMessage
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge._operator_alerts_hostile_mode import resolve_operator_alert_hostile_mode
from backend.runtime.bridge._operator_alerts_text import format_alert_utc_time, resolve_alert_universe_label


def build_defense_battle_alert_text(
    ctx: BridgeContext,
    *,
    msg: InboxMessage,
    defense_coords: str,
    state: GameState | None,
    eff_now: float,
    uni_label: str,
    utc_str: str,
) -> tuple[str, str]:
    """Build operator phone-alert `(title, body)` for a newly synced defense battle report."""
    _ = eff_now
    parsed = msg.parsed_data if isinstance(msg.parsed_data, Mapping) else {}
    raw_outcome = str(parsed.get("outcome") or "").strip().lower()
    outcomes = {
        "loss": ("Defended (attacker repelled)", "defended"),
        "win": ("Attacker won", "attacker won"),
        "draw": ("Draw", "draw"),
    }
    outcome_label, title_outcome = outcomes.get(raw_outcome, ("Battle completed", "completed"))
    dc = normalize_coords(defense_coords or msg.coords or "")
    planet = next((p for p in (state.planets if state else ()) if normalize_coords(p.coords or "") == dc), None)
    p_name = (
        (ctx.custom_planet_names.get(str(planet.planet_id), "") or str(planet.name or "")) if planet is not None else ""
    )
    p_label = f"{redact_text(p_name)[:48]} [{dc}]" if (p_name and dc) else (f"[{dc}]" if dc else "planet")
    attacker = redact_text(str(parsed.get("attacker") or "unknown attacker"))[:48]
    rounds = max(0, safe_api_int(parsed.get("rounds"), 0))
    def_lost = max(0, safe_api_int(parsed.get("defender_lost_spice"), 0))
    att_lost = max(0, safe_api_int(parsed.get("attacker_lost_spice"), 0))
    loot_eq = max(0, int(round(safe_api_float(parsed.get("loot_spice_eq"), 0.0))))
    title = f"Defense battle on {p_label}: {title_outcome}"
    body = (
        f"Defense battle at {p_label} vs {attacker}: {outcome_label} "
        f"({rounds} rounds, our losses: {def_lost:,} Spice-eq, attacker losses: {att_lost:,} Spice-eq, "
        f"looted: {loot_eq:,} Spice-eq). ({uni_label}, {utc_str})"
    )
    return title, body


def collect_defense_battle_alert_updates(
    ctx: BridgeContext,
    *,
    msg: InboxMessage,
    defense_coords: str,
    state: GameState | None,
    eff_now: float,
) -> tuple[dict[str, object] | None, list[tuple[str, str]]]:
    """Build outgoing phone alert payload for a newly ingested defense battle report."""
    if resolve_operator_alert_hostile_mode(ctx.strategy_config) == "off":
        return None, []
    uni_label, utc_str = resolve_alert_universe_label(ctx), format_alert_utc_time(eff_now)
    title, body = build_defense_battle_alert_text(
        ctx,
        msg=msg,
        defense_coords=defense_coords,
        state=state,
        eff_now=eff_now,
        uni_label=uni_label,
        utc_str=utc_str,
    )
    return None, [(title, body)]


def notify_defense_battle_report(
    ctx: BridgeContext,
    *,
    msg: InboxMessage,
    defense_coords: str,
    state: GameState | None = None,
    now_ts: float | None = None,
) -> int:
    """Dispatch an operator phone alert summarizing a defense battle report on one of our planets."""
    from backend.runtime.bridge.operator_alerts import dispatch_scoped_updates

    eff_state = state if state is not None else ctx.last_state
    return dispatch_scoped_updates(
        ctx,
        lambda _rt, eff_now: collect_defense_battle_alert_updates(
            ctx,
            msg=msg,
            defense_coords=defense_coords,
            state=eff_state,
            eff_now=eff_now,
        ),
        now_ts=now_ts,
    )
