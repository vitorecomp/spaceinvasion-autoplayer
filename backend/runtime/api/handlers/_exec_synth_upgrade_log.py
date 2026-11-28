"""Telemetry formatting and PostgreSQL recording helpers for live `synth_upgrade` calls."""

from __future__ import annotations

import logging

from backend.parsing.shop_free import ShopBalanceSnapshot
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, sanitize_json_dict
from backend.session.client._missions_cleanup import MissionPageCleanupResult
from backend.session.client._synth_upgrade import SynthTierStepResult, SynthUpgradeResult

_LOGGER = logging.getLogger(__name__)


def _format_steps_summary(steps: tuple[SynthTierStepResult, ...] | list[SynthTierStepResult]) -> str:
    if not steps:
        return "none"
    if len(steps) == 1:
        return f"Tier {steps[0].tier} ({steps[0].cost:,})"
    return f"Tiers {steps[0].tier}..{steps[-1].tier} ({sum(s.cost for s in steps):,} energy)"


def format_synth_upgrade_outcome_message(
    *,
    tiers_bought: int,
    steps: tuple[SynthTierStepResult, ...] | list[SynthTierStepResult],
    tier_after: int,
    energy_after: int,
    placed_nodes: bool,
    placed_ids: list[int],
    balances_before: ShopBalanceSnapshot | None,
    balances_after: ShopBalanceSnapshot | None,
    balance_unchanged: bool,
    cleanup_res: MissionPageCleanupResult,
    post_err_str: str,
) -> tuple[str, str]:
    """Build `(severity, message)` highlighting any post-click error, balance change, or unverified switch."""
    c_note = f"cleanup={cleanup_res.cleanup_method}, planet_switch_verified={cleanup_res.planet_switch_verified}"
    unverified = not cleanup_res.cleanup_ok or not cleanup_res.planet_switch_verified
    b_before = balances_before.as_dict() if balances_before is not None else {}
    b_after = balances_after.as_dict() if balances_after is not None else {}
    steps_s = _format_steps_summary(steps)

    if post_err_str:
        if unverified:
            return "error", (
                f"CRITICAL: Synth Node Upgrade failed post-click ({post_err_str}; bought={tiers_bought} {steps_s}); "
                f"cleanup/planet-switch UNVERIFIED ({c_note}: {cleanup_res.cleanup_error or 'failed'})!"
            )
        msg = f"CRITICAL: Synth Node Upgrade failed post-click ({post_err_str}; bought={tiers_bought} {steps_s}); {c_note}."
        if cleanup_res.cleanup_error:
            msg = f"{msg} Cleanup detail: {cleanup_res.cleanup_error}"
        return "error", msg

    if not balance_unchanged:
        base = (
            f"CRITICAL: Urplasma/Bits balance changed during Synth Node Upgrade ({steps_s})! "
            f"before={b_before} after={b_after}; {c_note}"
        )
        if unverified:
            return "error", f"{base}; cleanup/planet-switch UNVERIFIED ({cleanup_res.cleanup_error or 'failed'})!"
        return "error", f"{base}."

    if unverified:
        return "error", (
            f"CRITICAL: Synth Node Upgrade bought {tiers_bought} tier(s) ({steps_s} -> Tier {tier_after}), "
            f"cleanup/planet-switch UNVERIFIED ({c_note}: {cleanup_res.cleanup_error or 'failed'})!"
        )

    place_s = f", placed_nodes={placed_ids}" if placed_nodes else ""
    sw_s = (
        f" ({cleanup_res.probe_planet_from}->{cleanup_res.probe_planet_to}->{cleanup_res.final_planet_id})"
        if cleanup_res.probe_planet_to is not None
        else ""
    )
    if tiers_bought == 0:
        return "info", (
            f"Checked Synth Upgrades cleanly (Tier {tier_after}, {energy_after:,} energy, "
            f"0 tiers bought, balance_unchanged=True, {c_note}{sw_s})."
        )
    return "info", (
        f"Upgraded Synth Node tier cleanly: {tiers_bought} tier(s) [{steps_s}] -> Tier {tier_after} "
        f"({energy_after:,} energy left{place_s}, balance_unchanged=True, {c_note}{sw_s})."
    )


def _step_to_dict(step: SynthTierStepResult) -> dict[str, object]:
    return {
        "tier": int(step.tier),
        "cost": int(step.cost),
        "energy_before": int(step.energy_before),
        "energy_after": int(step.energy_after),
        "control_target": step.control_target,
        "confirm_handled": step.confirm_handled,
        "confirm_text": step.confirm_text,
    }


def record_synth_upgrade_telemetry(
    bridge: BrowserBridgeFacade,
    *,
    state_box: dict[str, object],
    raw_redacted_html: str,
    cleanup_res: MissionPageCleanupResult,
    severity: str,
    message: str,
    post_error: str,
) -> tuple[bool, int | None]:
    """Persist one append-only `SYNTH_UPGRADE` action row and one console notification."""
    ctx = bridge.ctx
    if ctx.db is None:
        return False, None
    b_before = state_box["balances_before"]
    b_after = state_box["balances_after"]
    b_before_d = b_before.as_dict() if isinstance(b_before, ShopBalanceSnapshot) else {}
    b_after_d = b_after.as_dict() if isinstance(b_after, ShopBalanceSnapshot) else {}
    raw_steps = state_box["purchased_tiers"]
    steps_list = (
        [_step_to_dict(s) for s in raw_steps if isinstance(s, SynthTierStepResult)]
        if isinstance(raw_steps, list)
        else []
    )
    tiers_bought = int(state_box["tiers_bought"]) if isinstance(state_box["tiers_bought"], int) else 0
    tier_after = int(state_box["current_tier_after"]) if isinstance(state_box["current_tier_after"], int) else 0
    details = sanitize_json_dict(
        {
            "max_tiers": state_box["max_tiers"],
            "current_tier_before": state_box["current_tier_before"],
            "current_tier_after": tier_after,
            "energy_before": state_box["energy_before"],
            "energy_after": state_box["energy_after"],
            "tiers_bought": tiers_bought,
            "purchased_tiers": steps_list,
            "placed_nodes": bool(state_box["placed_nodes"]),
            "placed_node_ids": state_box["placed_node_ids"],
            "place_message": str(state_box["place_message"] or ""),
            "balances_before": b_before_d,
            "balances_after": b_after_d,
            "balance_unchanged": bool(state_box["balance_unchanged"]),
            "cleanup_ok": cleanup_res.cleanup_ok,
            "cleanup_method": cleanup_res.cleanup_method,
            "dialog_closed": cleanup_res.dialog_closed,
            "frame_reloaded": cleanup_res.frame_reloaded,
            "planet_switch_verified": cleanup_res.planet_switch_verified,
            "planet_options_count": cleanup_res.planet_options_count,
            "probe_planet_from": cleanup_res.probe_planet_from,
            "probe_planet_to": cleanup_res.probe_planet_to,
            "final_planet_id": cleanup_res.final_planet_id,
            "cleanup_error": cleanup_res.cleanup_error,
            "post_error": post_error,
            "raw_redacted_html": raw_redacted_html,
        }
    )
    target_lbl = f"Tier {tier_after}" if tiers_bought > 0 else "Synth Upgrades"
    action_recorded = False
    notif_id: int | None = None
    try:
        ctx.db.record_action(
            source="operator",
            command="synth_upgrade",
            action={
                "kind": "SYNTH_UPGRADE",
                "priority": "P2",
                "target_name": target_lbl,
                "reason": "Operator synth_upgrade",
            },
            executed=bool(tiers_bought > 0 or bool(post_error)),
            dry_run=False,
            message=message,
            details=details,
        )
        action_recorded = True
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record SYNTH_UPGRADE action_history", exc_info=True)

    title = (
        f"Synth Node Upgrade: {tiers_bought} tier(s) -> Tier {tier_after}"
        if severity == "info"
        else "CRITICAL: Synth Node Upgrade alert"
    )
    try:
        rec = ctx.db.create_or_bump_notification(
            title=title,
            message=message,
            severity=severity,
            category="synth_upgrade",
            action_kind="SYNTH_UPGRADE",
            target_name=target_lbl,
            dedupe_key=f"synth_upgrade:{tier_after}:{severity}",
            details=details,
        )
        raw_nid = rec.get("id")
        if isinstance(raw_nid, int) and not isinstance(raw_nid, bool):
            notif_id = raw_nid
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to record synth_upgrade console notification", exc_info=True)
    return action_recorded, notif_id


def new_synth_upgrade_state_box(fallback_pid: int | None, *, max_tiers: int) -> dict[str, object]:
    """Initialize mutable state box consumed by live `finally:` `synth_upgrade` audit."""
    return {
        "max_tiers": int(max_tiers),
        "raw_after_html": "",
        "preferred_pid": fallback_pid,
        "balances_before": None,
        "balances_after": None,
        "balance_unchanged": True,
        "current_tier_before": 0,
        "current_tier_after": 0,
        "energy_before": 0,
        "energy_after": 0,
        "tiers_bought": 0,
        "purchased_tiers": [],
        "placed_nodes": False,
        "placed_node_ids": [],
        "place_message": "",
        "raw_redacted_html": "",
        "cleanup_res": None,
        "action_recorded": False,
        "notification_id": None,
        "severity": "info",
        "message": "",
    }


def extract_synth_int_list(raw: object) -> list[int]:
    """Extract non-boolean integers from an arbitrary sequence payload."""
    if not isinstance(raw, list | tuple):
        return []
    return [item for item in raw if isinstance(item, int) and not isinstance(item, bool)]


def populate_box_from_upgrade_res(
    state_box: dict[str, object],
    res: SynthUpgradeResult,
    *,
    fallback_pid: int | None,
) -> None:
    """Copy successful live `SynthUpgradeResult` fields into `state_box` for `finally:` telemetry."""
    state_box.update(
        {
            "raw_after_html": res.after_html,
            "preferred_pid": res.preferred_planet_id or fallback_pid,
            "balances_before": res.balances_before,
            "balances_after": res.balances_after,
            "balance_unchanged": bool(res.balance_unchanged),
            "current_tier_before": int(res.current_tier_before),
            "current_tier_after": int(res.current_tier_after),
            "energy_before": int(res.energy_before),
            "energy_after": int(res.energy_after),
            "tiers_bought": int(res.tiers_bought),
            "purchased_tiers": list(res.purchased_tiers),
        }
    )


def build_dry_run_synth_upgrade_response(res: SynthUpgradeResult, *, max_tiers: int) -> dict[str, object]:
    """Assemble JSON payload for dry-run `synth_upgrade` inspection."""
    planned_list = [{"tier": int(t), "cost": int(c)} for t, c in res.planned_tiers]
    would_click = bool(planned_list)
    if res.next_tier is None:
        msg = f"Dry run: all 30 Synth Node Upgrade tiers unlocked ({res.energy_before:,} Synth energy)."
    elif not would_click:
        msg = (
            f"Dry run: Tier {res.current_tier_before}, {res.energy_before:,} Synth energy "
            f"(next Tier {res.next_tier} needs {res.next_cost or 0:,}; 0 upgrades affordable)."
        )
    else:
        msg = (
            f"Dry run: Tier {res.current_tier_before}, {res.energy_before:,} Synth energy; "
            f"would upgrade {len(planned_list)} tier(s) up to Tier {planned_list[-1]['tier']}."
        )
    return sanitize_json_dict(
        {
            "ok": True,
            "command": "synth_upgrade",
            "dry_run": True,
            "executed": False,
            "would_click": would_click,
            "max_tiers": int(max_tiers),
            "current_tier_before": int(res.current_tier_before),
            "current_tier_after": int(res.current_tier_after),
            "energy_before": int(res.energy_before),
            "energy_after": int(res.energy_after),
            "deleted": bool(res.deleted),
            "over_budget_before": int(res.over_budget_before),
            "over_budget_after": int(res.over_budget_after),
            "next_tier": res.next_tier,
            "next_cost": res.next_cost,
            "affordable": bool(res.affordable),
            "planned_tiers": planned_list,
            "tiers_bought": 0,
            "purchased_tiers": [],
            "placed_nodes": False,
            "placed_node_ids": [],
            "place_message": "",
            "balances_before": res.balances_before.as_dict(),
            "balances_after": res.balances_after.as_dict(),
            "balance_unchanged": True,
            "cleanup_ok": False,
            "cleanup_method": "none",
            "planet_switch_verified": False,
            "cleanup_error": "",
            "warning": "",
            "action_recorded": False,
            "notification_id": None,
            "critical_alert": False,
            "message": msg,
        }
    )


def build_live_synth_upgrade_response(
    res: SynthUpgradeResult,
    *,
    max_tiers: int,
    state_box: dict[str, object],
    final_cleanup: MissionPageCleanupResult,
) -> dict[str, object]:
    """Assemble final JSON payload for live `synth_upgrade(dry_run=False)` execution."""
    all_ok = bool(res.balance_unchanged and final_cleanup.cleanup_ok and final_cleanup.planet_switch_verified)
    return sanitize_json_dict(
        {
            "ok": all_ok,
            "command": "synth_upgrade",
            "dry_run": False,
            "executed": bool(res.executed),
            "would_click": False,
            "max_tiers": int(max_tiers),
            "current_tier_before": int(res.current_tier_before),
            "current_tier_after": int(res.current_tier_after),
            "energy_before": int(res.energy_before),
            "energy_after": int(res.energy_after),
            "deleted": bool(res.deleted),
            "over_budget_before": int(res.over_budget_before),
            "over_budget_after": int(res.over_budget_after),
            "next_tier": res.next_tier,
            "next_cost": res.next_cost,
            "affordable": bool(res.affordable),
            "planned_tiers": [{"tier": int(t), "cost": int(c)} for t, c in res.planned_tiers],
            "tiers_bought": int(res.tiers_bought),
            "purchased_tiers": [_step_to_dict(s) for s in res.purchased_tiers],
            "placed_nodes": bool(state_box["placed_nodes"]),
            "placed_node_ids": state_box["placed_node_ids"],
            "place_message": str(state_box["place_message"] or ""),
            "balances_before": res.balances_before.as_dict(),
            "balances_after": res.balances_after.as_dict(),
            "balance_unchanged": bool(res.balance_unchanged),
            "raw_redacted_html": state_box["raw_redacted_html"],
            "cleanup_ok": final_cleanup.cleanup_ok,
            "cleanup_method": final_cleanup.cleanup_method,
            "planet_switch_verified": final_cleanup.planet_switch_verified,
            "cleanup_error": final_cleanup.cleanup_error,
            "warning": str(state_box["message"]) if not all_ok else "",
            "action_recorded": state_box["action_recorded"],
            "notification_id": state_box["notification_id"],
            "critical_alert": (not all_ok),
            "message": state_box["message"],
        }
    )


__all__ = [
    "build_dry_run_synth_upgrade_response",
    "build_live_synth_upgrade_response",
    "extract_synth_int_list",
    "format_synth_upgrade_outcome_message",
    "new_synth_upgrade_state_box",
    "populate_box_from_upgrade_res",
    "record_synth_upgrade_telemetry",
]
