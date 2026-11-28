"""Guarded operator-only `synth_upgrade` API command handler."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import logging
import sys
from typing import Protocol, runtime_checkable

from selenium.common.exceptions import NoSuchElementException

from backend.core.hostile_fast import has_active_hostile_attack
from backend.core.model import PlannedAction
from backend.core.redaction import redact_text
from backend.core.synth import SYNTH_UPGRADE_MAX_TIER
from backend.parsing import truncate_redacted_html
from backend.parsing.shop_free import ShopBalanceSnapshot
from backend.parsing.synth_upgrade import parse_synth_upgrade_panel
from backend.runtime.api.handlers._browser_proto import BrowserBridgeFacade
from backend.runtime.api.handlers._browser_session import BrowserCommandSession, run_browser_command
from backend.runtime.api.handlers._exec_synth_upgrade_log import (
    build_dry_run_synth_upgrade_response,
    build_live_synth_upgrade_response,
    extract_synth_int_list,
    format_synth_upgrade_outcome_message,
    new_synth_upgrade_state_box,
    populate_box_from_upgrade_res,
    record_synth_upgrade_telemetry,
)
from backend.runtime.api.registry import CommandRegistry
from backend.runtime.api.validation import ApiRequestError, FieldBounds
from backend.runtime.bridge._hostile_lifecycle import get_carried_hostile_alerts, resolve_bridge_now_wall
from backend.runtime.bridge._ledgers_synth import record_synth_execution_outcome
from backend.runtime.bridge.universe_guard import raise_if_automation_blocked
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client import GameBrowserClient
from backend.session.client._missions_cleanup import MissionPageCleanupResult
from backend.session.client._synth_upgrade import SynthTierStepResult, SynthUpgradeError, SynthUpgradeResult
from backend.session.limiter import RateLimitError

_LOGGER = logging.getLogger(__name__)
_GATE_EXCEPTIONS = (AntiBotChallengeError, SpaceInvasionAuthError, RateLimitError)


@dataclass(frozen=True)
class SynthUpgradeParams:
    """Parameters for guarded `synth_upgrade` operator command (`dry_run` defaults to true)."""

    dry_run: bool = True
    max_tiers: int = field(
        default=SYNTH_UPGRADE_MAX_TIER,
        metadata={
            "bounds": FieldBounds(
                min_val=1,
                max_val=SYNTH_UPGRADE_MAX_TIER,
                description="Maximum consecutive affordable Node Upgrade tiers (1..30) to buy.",
            )
        },
    )


@runtime_checkable
class _SynthUpgradeClient(Protocol):
    """Browser client capability needed for guarded `synth_upgrade`."""

    def upgrade_synth_tiers(
        self, *, max_tiers: int = 30, dry_run: bool = True, open_page: bool = True
    ) -> SynthUpgradeResult: ...


@runtime_checkable
class _SynthCleanupClient(Protocol):
    """Post-upgrade reload and planet-switch verification surface."""

    def cleanup_universe_mission_page(
        self, *, preferred_planet_id: int | None = None, menu_action: str = "internalUniverse"
    ) -> MissionPageCleanupResult: ...


def _ensure_synth_upgrade_allowed(bridge: BrowserBridgeFacade) -> None:
    ctx = bridge.ctx
    raise_if_automation_blocked(ctx)
    if bool(ctx.bot_control.get("login_blocked")):
        msg = str(ctx.bot_control.get("login_message") or "").strip()
        raise SpaceInvasionAuthError(msg or "Login gate is open; resolve authentication in the browser and retry.")
    if bool(ctx.bot_control.get("paused")):
        raise ApiRequestError(
            "Automation is paused; resume before running 'synth_upgrade'.",
            status_code=409,
            error_code="automation_paused",
        )
    now_wall = resolve_bridge_now_wall(ctx, ctx.last_state)
    has_active_attack = ctx.last_state is not None and has_active_hostile_attack(ctx.last_state, now_ts=now_wall)
    if has_active_attack or bool(get_carried_hostile_alerts(ctx, ctx.last_state, now_ts=now_wall)):
        raise ApiRequestError(
            "Hostile attack alert active; 'synth_upgrade' is deferred until the threat clears.",
            status_code=409,
            error_code="hostile_alert_active",
        )


def _failed_cleanup(method: str, pid: int | None, err: str) -> MissionPageCleanupResult:
    return MissionPageCleanupResult(False, method, False, False, False, 0, pid, None, pid, err)


def _run_synth_finally_cleanup(
    bridge: BrowserBridgeFacade,
    live_client: object,
    *,
    preferred_pid: int | None,
    caught_exc: BaseException | None,
) -> tuple[MissionPageCleanupResult, BaseException | None]:
    if isinstance(caught_exc, _GATE_EXCEPTIONS):
        return _failed_cleanup("skipped_gate", preferred_pid, type(caught_exc).__name__), None
    if not isinstance(live_client, _SynthCleanupClient):
        return _failed_cleanup(
            "cleanup_unavailable", preferred_pid, "Client lacks cleanup_universe_mission_page."
        ), None
    try:
        res = live_client.cleanup_universe_mission_page(preferred_planet_id=preferred_pid, menu_action="internalSynth")
    except _GATE_EXCEPTIONS as gate_exc:
        if bridge.ctx.last_state is not None:
            bridge.state_cache.sync_observed_active_planet_state(
                bridge.ctx.last_state, obs_pid=preferred_pid, obs_confirmed=False
            )
        return _failed_cleanup(
            "cleanup_gate_interrupted", preferred_pid, redact_text(f"{type(gate_exc).__name__}: {gate_exc}")
        ), gate_exc
    if bridge.ctx.last_state is not None:
        bridge.state_cache.sync_observed_active_planet_state(
            bridge.ctx.last_state, obs_pid=res.final_planet_id, obs_confirmed=bool(res.planet_switch_verified)
        )
    return res, None


def _finalize_synth_upgrade_finally(
    bridge: BrowserBridgeFacade,
    live_client: object,
    *,
    state_box: dict[str, object],
    exc_cur: BaseException | None,
) -> None:
    raw_after = str(state_box["raw_after_html"] or "")
    raw_redacted_html = truncate_redacted_html(redact_text(raw_after), max_chars=32720)[:32768] if raw_after else ""
    pref_raw = state_box["preferred_pid"]
    preferred_pid = pref_raw if isinstance(pref_raw, int) and not isinstance(pref_raw, bool) else None
    cleanup_res, cleanup_gate_exc = _run_synth_finally_cleanup(
        bridge, live_client, preferred_pid=preferred_pid, caught_exc=exc_cur
    )
    post_err_str = redact_text(f"{type(exc_cur).__name__}: {exc_cur}") if exc_cur is not None else ""
    bal_before, bal_after = state_box["balances_before"], state_box["balances_after"]
    b_before = bal_before if isinstance(bal_before, ShopBalanceSnapshot) else None
    b_after = bal_after if isinstance(bal_after, ShopBalanceSnapshot) else None
    raw_steps = state_box["purchased_tiers"]
    steps = [s for s in raw_steps if isinstance(s, SynthTierStepResult)] if isinstance(raw_steps, list) else []
    tiers_bought = int(state_box["tiers_bought"]) if isinstance(state_box["tiers_bought"], int) else 0
    tier_after = int(state_box["current_tier_after"]) if isinstance(state_box["current_tier_after"], int) else 0
    energy_after = int(state_box["energy_after"]) if isinstance(state_box["energy_after"], int) else 0

    severity, summary_msg = format_synth_upgrade_outcome_message(
        tiers_bought=tiers_bought,
        steps=steps,
        tier_after=tier_after,
        energy_after=energy_after,
        placed_nodes=bool(state_box["placed_nodes"]),
        placed_ids=extract_synth_int_list(state_box["placed_node_ids"]),
        balances_before=b_before,
        balances_after=b_after,
        balance_unchanged=bool(state_box["balance_unchanged"]),
        cleanup_res=cleanup_res,
        post_err_str=post_err_str,
    )
    if severity == "error":
        _LOGGER.critical("%s", summary_msg)
    act_rec, notif_id = record_synth_upgrade_telemetry(
        bridge,
        state_box=state_box,
        raw_redacted_html=raw_redacted_html,
        cleanup_res=cleanup_res,
        severity=severity,
        message=summary_msg,
        post_error=post_err_str,
    )
    state_box.update(
        {
            "raw_redacted_html": raw_redacted_html,
            "cleanup_res": cleanup_res,
            "action_recorded": act_rec,
            "notification_id": notif_id,
            "severity": severity,
            "message": summary_msg,
        }
    )
    bridge.publish_snapshot()
    if cleanup_gate_exc is not None:
        raise cleanup_gate_exc
    if (
        exc_cur is not None
        and not isinstance(exc_cur, _GATE_EXCEPTIONS)
        and (not cleanup_res.cleanup_ok or not cleanup_res.planet_switch_verified)
    ):
        if isinstance(exc_cur, ApiRequestError):
            raise ApiRequestError(
                f"{exc_cur} | {summary_msg}",
                status_code=exc_cur.status_code,
                error_code=exc_cur.error_code,
                field=exc_cur.field,
            ) from exc_cur
        raise RuntimeError(f"{exc_cur} | {summary_msg}") from exc_cur


def _run_post_upgrade_placement(
    bridge: BrowserBridgeFacade,
    live_client: GameBrowserClient,
    upgrade_res: SynthUpgradeResult,
    *,
    state_box: dict[str, object],
) -> None:
    after_insp = parse_synth_upgrade_panel(upgrade_res.after_html)
    if after_insp.synth_state is not None:
        s = after_insp.synth_state
        bridge.record_synth_state_locked(
            points=s.points.points,
            used=s.points.used,
            free=s.points.free,
            active_ids=list(s.active_ids),
            inactive_ids=list(s.inactive_ids),
            synth_tier=s.points.synth,
            energy=s.energy,
            deleted=bool(s.points.deleted),
        )
    ctx = bridge.ctx
    if ctx.last_state is not None and ctx.last_snapshot_at >= 0.0:
        state = ctx.last_state
    else:
        snap = bridge.state_cache.read_snapshot(
            live_client,
            include_buildings=False,
            include_research=False,
            include_shipyard=False,
            include_home=False,
            priority="interactive",
        )
        try:
            obs_active = bool(live_client.last_snapshot_observed_active_planet)
        except AttributeError:
            obs_active = False
        state = bridge.state_cache.record_state(snap, fetched_home=False, observed_active_planet=obs_active)

    planet = state.active_planet() or (state.planets[0] if state.planets else None)
    planned = PlannedAction(
        priority="P2",
        kind="SYNTH_PLACE_NODES",
        planet_id=planet.planet_id if planet is not None else 0,
        planet_coords=planet.coords if planet is not None else "",
        target_name="Synth Network",
        reason="Place Synth nodes after operator synth_upgrade",
        executable_now=True,
    )
    executor = ctx.pick_executor(False)
    place_res = executor.synth_ops.execute_place_nodes(
        live_client, state, planned, dry_run=False, allow_tier_upgrade=False
    )
    synth_info = executor.last_synth_info
    record_synth_execution_outcome(
        bridge.record_synth_state_locked,
        synth_info,
        executed=place_res.executed,
        validated=bool(place_res.validated),
        dry_run=False,
        validation_error=place_res.validation_error,
    )
    chosen_ids = extract_synth_int_list(synth_info.get("chosen_ids")) if isinstance(synth_info, Mapping) else []
    state_box["placed_nodes"] = bool(place_res.executed)
    state_box["placed_node_ids"] = chosen_ids
    state_box["place_message"] = str(place_res.message or "")
    try:
        placed_html = str(live_client.page_source_safe() or "")
    except (AttributeError, OSError, RuntimeError, ValueError):
        placed_html = ""
    if placed_html:
        state_box["raw_after_html"] = placed_html
    if not place_res.validated:
        raise ApiRequestError(
            place_res.validation_error or place_res.message or "Synth node placement failed after tier upgrade.",
            status_code=500,
            error_code="synth_place_post_check_failed",
        )


def _execute_live_upgrade_with_finally(
    bridge: BrowserBridgeFacade,
    live_client: GameBrowserClient,
    upgrade_client: _SynthUpgradeClient,
    *,
    max_tiers: int,
) -> dict[str, object]:
    fallback_pid = bridge.ctx.last_state.active_planet_id if bridge.ctx.last_state is not None else None
    upgrade_res: SynthUpgradeResult | None = None
    pre_err: ApiRequestError | None = None
    state_box = new_synth_upgrade_state_box(fallback_pid, max_tiers=max_tiers)
    try:
        upgrade_res = upgrade_client.upgrade_synth_tiers(max_tiers=max_tiers, dry_run=False, open_page=True)
    except NoSuchElementException as exc:
        raise ApiRequestError(
            "Visible Navi link for 'internalSynth' was not found in F_Navi.",
            error_code="synth_menu_link_not_found",
        ) from exc
    except SynthUpgradeError as exc:
        if not exc.clicked:
            raise ApiRequestError(str(exc), status_code=exc.status_code, error_code=exc.error_code) from exc
        state_box.update(
            {
                "raw_after_html": exc.after_html,
                "preferred_pid": exc.preferred_planet_id or fallback_pid,
                "balances_before": exc.balances_before,
                "current_tier_after": int(exc.current_tier),
                "energy_after": int(exc.energy),
                "tiers_bought": int(exc.tiers_bought),
                "purchased_tiers": list(exc.purchased_tiers),
            }
        )
        pre_err = ApiRequestError(str(exc), status_code=exc.status_code, error_code=exc.error_code)

    if upgrade_res is not None:
        populate_box_from_upgrade_res(state_box, upgrade_res, fallback_pid=fallback_pid)
    try:
        if pre_err is not None:
            raise pre_err
        assert upgrade_res is not None
        if upgrade_res.tiers_bought > 0 and upgrade_res.balance_unchanged:
            _run_post_upgrade_placement(bridge, live_client, upgrade_res, state_box=state_box)
    finally:
        _finalize_synth_upgrade_finally(bridge, live_client, state_box=state_box, exc_cur=sys.exc_info()[1])

    assert upgrade_res is not None
    final_cleanup = state_box["cleanup_res"]
    assert isinstance(final_cleanup, MissionPageCleanupResult)
    return build_live_synth_upgrade_response(
        upgrade_res, max_tiers=max_tiers, state_box=state_box, final_cleanup=final_cleanup
    )


def cmd_synth_upgrade(bridge: BrowserBridgeFacade, params: SynthUpgradeParams) -> dict[str, object]:
    """Inspect `#panel-upgrades` on `internalSynth`, or buy affordable Node Upgrade tiers (`dry_run` defaults true)."""
    dry_run = bool(params.dry_run)
    max_tiers = int(params.max_tiers)

    def _run(session: BrowserCommandSession) -> dict[str, object]:
        _ensure_synth_upgrade_allowed(bridge)
        live_client = session.get_client()
        if not isinstance(live_client, _SynthUpgradeClient):
            raise ApiRequestError(
                "Browser client does not support guarded synth_upgrade inspection.",
                status_code=502,
                error_code="synth_upgrade_unavailable",
            )
        if dry_run:
            try:
                res = live_client.upgrade_synth_tiers(max_tiers=max_tiers, dry_run=True, open_page=True)
            except NoSuchElementException as exc:
                raise ApiRequestError(
                    "Visible Navi link for 'internalSynth' was not found in F_Navi.",
                    error_code="synth_menu_link_not_found",
                ) from exc
            except SynthUpgradeError as exc:
                raise ApiRequestError(str(exc), status_code=exc.status_code, error_code=exc.error_code) from exc
            return build_dry_run_synth_upgrade_response(res, max_tiers=max_tiers)
        return _execute_live_upgrade_with_finally(bridge, live_client, live_client, max_tiers=max_tiers)

    return run_browser_command(bridge, "synth_upgrade", {"dry_run": dry_run, "max_tiers": max_tiers}, _run)


def register_synth_upgrade_handlers(registry: CommandRegistry[BrowserBridgeFacade]) -> None:
    """Register guarded operator `synth_upgrade` command."""
    registry.command(
        "synth_upgrade",
        needs_browser=True,
        mutates=True,
        summary=(
            "Inspect internalSynth Upgrades tab or buy affordable Node Upgrade tiers "
            "(1..30, dry_run defaults to true) and place restored/free Synth nodes."
        ),
        params=SynthUpgradeParams,
    )(cmd_synth_upgrade)


__all__ = ["SynthUpgradeParams", "cmd_synth_upgrade", "register_synth_upgrade_handlers"]
