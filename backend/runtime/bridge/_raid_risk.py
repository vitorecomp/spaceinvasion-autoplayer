"""Hold back raid targets that would cost a fleet: a lost battle, or a spy report that hides the defence."""

from __future__ import annotations

from collections.abc import Mapping
import time

from backend.combat.raid_fleet import select_raid_fleet
from backend.combat.raid_risk import (
    RAID_RISK_BLOCK_SECONDS,
    is_raid_risk_reason,
    raid_risk_reason,
    spy_cooldown_until_from_raid_risk,
)
from backend.combat.scanner import resolve_home_galaxy
from backend.core.coords import normalize_coords
from backend.core.model import GameState
from backend.core.raid_ships import raid_hulls_docked
from backend.core.target_blocks import is_cant_be_attacked_reason
from backend.db.queries import TargetRaidRisk
from backend.parsing import SpyReport
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int


def _names_units(raw: object) -> bool:
    return isinstance(raw, Mapping) and any(safe_api_int(count, 0) > 0 for count in raw.values())


def _snapshot_server_block(row: dict[str, object]) -> tuple[float, str]:
    cur_until = safe_api_float(row.get("blocked_until_ts", 0.0))
    cur_reason = str(row.get("block_reason") or "")
    if "server_blocked_until_ts" in row or is_raid_risk_reason(cur_reason):
        srv_until = safe_api_float(row.get("server_blocked_until_ts", 0.0))
        srv_reason = str(row.get("server_block_reason") or "")
    else:
        srv_until, srv_reason = cur_until, cur_reason
        if srv_until > 0.0 or srv_reason:
            row["server_blocked_until_ts"] = srv_until
            row["server_block_reason"] = srv_reason
    return srv_until, srv_reason


def apply_raid_risk_blocks(ctx: BridgeContext, rows: list[dict[str, object]], *, now: float | None = None) -> None:
    """Attach `raid_risk` ATTACK blocks, separate `spy_blocked_until_ts`, and `has_known_mines` metadata."""
    if not rows or ctx.db is None:
        return
    risks_raw: object = ctx.db.get_target_raid_risks()
    risks: Mapping[str, object] = risks_raw if isinstance(risks_raw, Mapping) else {}
    flags_raw: object
    try:
        flags_raw = ctx.db.get_target_spy_intel_flags()
    except AttributeError:
        flags_raw = {}
    intel_flags: Mapping[str, object] = flags_raw if isinstance(flags_raw, Mapping) else {}
    until = round((time.time() if now is None else now) + RAID_RISK_BLOCK_SECONDS, 3)
    for row in rows:
        coords = normalize_coords(str(row.get("coords") or row.get("target_coords") or ""))
        srv_until, _srv_reason = _snapshot_server_block(row)
        flag = intel_flags.get(coords) if coords else None
        if isinstance(flag, tuple) and len(flag) >= 3:
            row["defence_hidden"] = bool(flag[0])
            row["has_known_mines"] = bool(flag[1])
        risk = risks.get(coords) if coords else None
        if not isinstance(risk, TargetRaidRisk) or str(row.get("status_color") or "").strip().lower() == "free":
            if srv_until > 0.0 and "spy_blocked_until_ts" not in row:
                row["spy_blocked_until_ts"] = srv_until
            continue
        reason = raid_risk_reason(
            last_battle_lost=risk.last_battle_lost,
            last_battle_ts=risk.last_battle_ts,
            last_battle_date=risk.last_battle_date,
            last_battle_met_defence=risk.last_battle_met_defence,
            defence_hidden=risk.defence_hidden,
            last_spy_ts=risk.last_spy_ts,
            shows_defence=_names_units(row.get("fleet")) or _names_units(row.get("defense")),
        )
        row["defence_hidden"] = bool(risk.defence_hidden or row.get("defence_hidden", False))
        row["last_battle_lost"] = bool(risk.last_battle_lost)
        row["last_battle_ts"] = float(risk.last_battle_ts)
        row["last_battle_date"] = str(risk.last_battle_date or "")
        row["last_battle_met_defence"] = bool(risk.last_battle_met_defence)
        row["raid_risk_reason"] = reason
        spy_cd = spy_cooldown_until_from_raid_risk(
            defence_hidden=bool(risk.defence_hidden),
            last_spy_ts=float(risk.last_spy_ts),
        )
        eff_spy_until = max(srv_until, safe_api_float(row.get("spy_blocked_until_ts", 0.0)), spy_cd)
        if eff_spy_until > 0.0 or "spy_blocked_until_ts" in row:
            row["spy_blocked_until_ts"] = eff_spy_until
        if reason and until > safe_api_float(row.get("blocked_until_ts", 0.0)):
            row["blocked_until_ts"] = until
            row["block_reason"] = reason


def resolve_effective_target_block(
    ctx: BridgeContext,
    *,
    kind: str,
    norm_target: str,
    target_row: Mapping[str, object] | None,
) -> tuple[float, str]:
    """Return effective `(blocked_until_ts, block_reason)`, routing `SPY` past 30d `raid_risk` ATTACK blocks."""
    row = target_row or {}
    blocked_until = safe_api_float(row.get("blocked_until_ts", 0.0))
    block_reason = str(row.get("block_reason") or "")
    if norm_target in ctx.target_blocks:
        mem_until, mem_reason = ctx.target_blocks[norm_target]
        if float(mem_until) >= blocked_until or is_cant_be_attacked_reason(mem_reason):
            blocked_until = max(blocked_until, float(mem_until))
            block_reason = str(mem_reason or block_reason)
    if str(kind or "").strip().upper() == "SPY" and is_raid_risk_reason(block_reason):
        blocked_until = safe_api_float(row.get("spy_blocked_until_ts", row.get("server_blocked_until_ts", 0.0)))
        block_reason = str(row.get("server_block_reason") or "")
        if blocked_until <= 0.0 and norm_target in ctx.target_blocks:
            mem_u, mem_r = ctx.target_blocks[norm_target]
            if not is_raid_risk_reason(mem_r):
                blocked_until = float(mem_u)
                block_reason = str(mem_r or "")
    return blocked_until, block_reason


def _has_pending_tutorial_fight(state: GameState) -> bool:
    if state.tutorial is None or state.tutorial.can_complete:
        return False
    for task in state.tutorial.tasks:
        if task.completed or task.category != "milestone":
            continue
        desc = str(task.description or "").strip().lower()
        if any(word in desc for word in ("fight", "attack", "combat", "battle")):
            return True
    return False


def _stage0_dispatch_fleet(
    *,
    state: GameState,
    planet_coords: str,
    docked: Mapping[str, int],
    norm_target: str,
    target_row: Mapping[str, object] | None,
    report: SpyReport | None,
    is_inactive: bool,
    status_color: str,
    plunder_percent: int,
    is_hidden: bool,
    rr_reason: str,
) -> tuple[str | None, dict[str, int]]:
    row = target_row or {}
    eff_col = (status_color or str(row.get("status_color") or "")).strip().lower()
    if eff_col != "yellow" and not (not eff_col and is_inactive):
        return f"Aborted: automated non-Spacia attack on [{norm_target}] requires a yellow inactive target.", {}
    target_gal = int(norm_target.split(":", 1)[0])
    home_gal = resolve_home_galaxy(state)
    if target_gal != home_gal:
        return f"Aborted: automated Stage-0 attack [{norm_target}] is outside home galaxy {home_gal}.", {}
    if (
        target_row is None
        or report is None
        or is_hidden
        or is_raid_risk_reason(rr_reason)
        or report.resources.is_zero()
    ):
        return (
            f"Aborted: automated Stage-0 attack on [{norm_target}] requires a clean non-hidden spy report with known stock.",
            {},
        )
    if report.fleet or report.defense:
        return (
            f"Aborted: automated Stage-0 attack on [{norm_target}] requires zero defender fleet and zero defence.",
            {},
        )
    stage0_docked = {"s3": max(0, int(docked.get("s3", 0)))}
    if stage0_docked["s3"] <= 0:
        return f"Aborted: automated Stage-0 attack requires docked Transmitters (s3) on [{planet_coords}].", {}
    fleet = select_raid_fleet(
        stage0_docked,
        report,
        planet_coords,
        norm_target,
        researches=state.researches,
        plunder_percent=plunder_percent,
        allow_starbases=False,
    )
    if not fleet:
        return f"Aborted: automated Stage-0 attack requires docked Transmitters (s3) on [{planet_coords}].", {}
    return None, dict(fleet)


def select_safe_raid_fleet_for_dispatch(
    ctx: BridgeContext,
    *,
    state: GameState,
    planet_coords: str,
    planet_ships: Mapping[str, int],
    reserved_s3: int,
    norm_target: str,
    target_row: Mapping[str, object] | None,
    report: SpyReport | None,
    is_inactive: bool,
    is_spacia: bool,
    status_color: str,
    is_automated: bool,
    plunder_percent: int,
) -> tuple[str | None, dict[str, int]]:
    """Enforce Stage-0 guards when `inactive_raid_stage='stage0'`, and keep raid-risk targets blocked."""
    allow_starbases = bool(ctx.strategy_config.starbases_fly_missions)
    docked = raid_hulls_docked(planet_ships, allow_starbases=allow_starbases, reserved_s3=reserved_s3)
    stage0_active = str(ctx.strategy_config.inactive_raid_stage or "off").strip().lower() == "stage0"
    if is_automated and not is_spacia and not _has_pending_tutorial_fight(state):
        row = target_row or {}
        is_hidden = (
            bool(row.get("defence_hidden", False))
            or row.get("ships") is False
            or row.get("report_ships") is False
            or bool(row.get("probe_shot_down", False))
        )
        rr_reason = str(row.get("raid_risk_reason") or "")
        if target_row is not None and (is_hidden or is_raid_risk_reason(rr_reason)):
            return (
                f"Aborted: automated attack on [{norm_target}] is blocked by raid risk / hidden spy report.",
                {},
            )
        if stage0_active:
            return _stage0_dispatch_fleet(
                state=state,
                planet_coords=planet_coords,
                docked=docked,
                norm_target=norm_target,
                target_row=target_row,
                report=report,
                is_inactive=is_inactive,
                status_color=status_color,
                plunder_percent=plunder_percent,
                is_hidden=is_hidden,
                rr_reason=rr_reason,
            )
    fleet = (
        select_raid_fleet(
            docked,
            report,
            planet_coords,
            norm_target,
            researches=state.researches,
            plunder_percent=plunder_percent,
            allow_starbases=allow_starbases,
        )
        if report is not None
        else docked
    )
    if docked and not fleet:
        return (
            f"Aborted: no cargo ship docked on [{planet_coords}]; combat ships stay home from an undefended target.",
            {},
        )
    return None, dict(fleet)


__all__ = ["apply_raid_risk_blocks", "resolve_effective_target_block", "select_safe_raid_fleet_for_dispatch"]
