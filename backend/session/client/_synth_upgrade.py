"""Guarded visible-click `internalSynth` Node Upgrade inspection and tier purchase flow."""

from __future__ import annotations

from collections.abc import Callable

from selenium.common.exceptions import UnexpectedAlertPresentException

from backend.core.synth import (
    SYNTH_UPGRADE_MAX_TIER,
    next_synth_upgrade_tier,
    plan_affordable_synth_upgrade_tiers,
)
from backend.parsing.missions import parse_header_planet_options
from backend.parsing.shop_free import ShopBalanceSnapshot
from backend.parsing.synth_upgrade import (
    SynthUpgradePanelInspection,
    parse_synth_upgrade_panel,
    read_synth_balances,
    synth_balances_unchanged,
)
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._shop_claim_modal import scroll_and_click_once
from backend.session.client._state import ClientSessionState
from backend.session.client._synth_upgrade_dom import (
    check_visible_inpage_modals,
    locate_live_tier_control,
    open_upgrades_tab,
    safe_capture_html,
    settle_after_upgrade_click,
)
from backend.session.client._synth_upgrade_types import (
    FATAL_POST_RELOAD_CODES,
    SYNTH_UPGRADE_ERRORS,
    SynthTierStepResult,
    SynthUpgradeError,
    SynthUpgradeResult,
    build_upgrade_result,
    raise_step_failure,
)
from backend.session.client.frames import FrameNavigator
from backend.session.client.guards import PageGuardChecker
from backend.session.limiter import RateLimitError


def _verify_post_upgrade_page(
    *,
    insp: SynthUpgradePanelInspection,
    after_html: str,
    confirm_handled: str,
    confirm_text: str,
    balances_before: ShopBalanceSnapshot,
    prior_steps: list[SynthTierStepResult],
    preferred_pid: int | None,
) -> tuple[SynthTierStepResult, ShopBalanceSnapshot, SynthUpgradePanelInspection]:
    assert insp.control is not None and insp.next_tier is not None and insp.next_cost is not None
    balances_after = read_synth_balances(after_html)
    if not synth_balances_unchanged(balances_before, balances_after):
        raise raise_step_failure(
            f"CRITICAL: Urplasma/Bits balance changed after Tier {insp.next_tier} Synth Upgrade!",
            error_code="synth_upgrade_balance_changed",
            status_code=500,
            clicked=True,
            prior_steps=prior_steps,
            after_html=after_html,
            alert_text=confirm_text,
            balances_before=balances_before,
            current_tier=insp.current_tier,
            energy=insp.energy,
            preferred_pid=preferred_pid,
        )
    after_insp = parse_synth_upgrade_panel(after_html)
    if after_insp.synth_state is None or (after_insp.blocked_code in FATAL_POST_RELOAD_CODES):
        raise raise_step_failure(
            after_insp.blocked_reason or f"Invalid internalSynth state after Tier {insp.next_tier} click.",
            error_code=after_insp.blocked_code or "synth_upgrade_post_check_failed",
            status_code=500,
            clicked=True,
            prior_steps=prior_steps,
            after_html=after_html,
            alert_text=confirm_text,
            balances_before=balances_before,
            current_tier=insp.current_tier,
            energy=insp.energy,
            preferred_pid=preferred_pid,
        )
    if after_insp.current_tier < insp.current_tier + 1:
        raise raise_step_failure(
            f"Tier {insp.next_tier} purchase did not advance tier (remained {after_insp.current_tier}).",
            error_code="synth_upgrade_post_check_failed",
            status_code=500,
            clicked=True,
            prior_steps=prior_steps,
            after_html=after_html,
            alert_text=confirm_text,
            balances_before=balances_before,
            current_tier=after_insp.current_tier,
            energy=after_insp.energy,
            preferred_pid=preferred_pid,
        )
    step = SynthTierStepResult(
        tier=insp.next_tier,
        cost=insp.next_cost,
        energy_before=insp.energy,
        energy_after=after_insp.energy,
        control_target=insp.control.safe_target,
        confirm_handled=confirm_handled,
        confirm_text=confirm_text,
    )
    return step, balances_after, after_insp


def _run_single_tier_click(
    state: ClientSessionState,
    guards: PageGuardChecker,
    frames: FrameNavigator,
    *,
    insp: SynthUpgradePanelInspection,
    balances_before: ShopBalanceSnapshot,
    prior_steps: list[SynthTierStepResult],
    preferred_pid: int | None,
) -> tuple[SynthTierStepResult, str, ShopBalanceSnapshot, SynthUpgradePanelInspection]:
    assert insp.control is not None and insp.next_tier is not None and insp.next_cost is not None
    driver = state.driver
    had_prior = bool(prior_steps)
    target_el = locate_live_tier_control(driver, insp.control)
    state.pace(priority="interactive")
    nav_tok = frames.mark_frame_navigation("F_Hauptframe")
    frames.switch_frame("F_Hauptframe")
    clicked = False
    snap_box: dict[str, str] = {"html": "", "alert": ""}
    try:
        try:
            scroll_and_click_once(driver, target_el)
            clicked = True
        except UnexpectedAlertPresentException:
            clicked = True
        after_html, confirm_handled, confirm_text = settle_after_upgrade_click(
            driver, guards, frames, nav_token=nav_tok, snap_box=snap_box
        )
        step, balances_after, after_insp = _verify_post_upgrade_page(
            insp=insp,
            after_html=after_html,
            confirm_handled=confirm_handled,
            confirm_text=confirm_text,
            balances_before=balances_before,
            prior_steps=prior_steps,
            preferred_pid=preferred_pid,
        )
        return step, after_html, balances_after, after_insp
    except (AntiBotChallengeError, RateLimitError, SpaceInvasionAuthError):
        raise
    except SynthUpgradeError as exc:
        if (clicked or had_prior) and (not exc.clicked or len(exc.purchased_tiers) != len(prior_steps)):
            raise raise_step_failure(
                str(exc),
                error_code=exc.error_code,
                status_code=exc.status_code,
                clicked=(clicked or had_prior),
                prior_steps=prior_steps,
                after_html=exc.after_html or safe_capture_html(driver, snap_box),
                alert_text=exc.alert_text or snap_box["alert"],
                balances_before=balances_before,
                current_tier=insp.current_tier,
                energy=insp.energy,
                preferred_pid=preferred_pid,
                cause=exc,
            ) from exc
        raise
    except SYNTH_UPGRADE_ERRORS as exc:
        if not (clicked or had_prior):
            raise
        raise raise_step_failure(
            f"Post-click error purchasing Synth Tier {insp.next_tier}: {type(exc).__name__}: {exc}",
            error_code="synth_upgrade_post_click_error",
            status_code=500,
            clicked=True,
            prior_steps=prior_steps,
            after_html=safe_capture_html(driver, snap_box),
            alert_text=snap_box["alert"],
            balances_before=balances_before,
            current_tier=insp.current_tier,
            energy=insp.energy,
            preferred_pid=preferred_pid,
            cause=exc,
        ) from exc


def _buy_tier_loop(
    state: ClientSessionState,
    guards: PageGuardChecker,
    frames: FrameNavigator,
    *,
    tab_html: str,
    initial_insp: SynthUpgradePanelInspection,
    balances_before: ShopBalanceSnapshot,
    max_tiers: int,
    preferred_pid: int | None,
) -> tuple[list[SynthTierStepResult], str, SynthUpgradePanelInspection, ShopBalanceSnapshot]:
    steps: list[SynthTierStepResult] = []
    cur_html = tab_html
    cur_insp = initial_insp
    cur_balances = balances_before
    while len(steps) < max_tiers:
        if steps:
            try:
                cur_html, cur_insp = open_upgrades_tab(state.driver, guards, frames, pre_html=cur_html)
            except SynthUpgradeError as exc:
                raise raise_step_failure(
                    str(exc),
                    error_code=exc.error_code,
                    status_code=exc.status_code,
                    clicked=True,
                    prior_steps=steps,
                    after_html=exc.after_html or cur_html,
                    alert_text=exc.alert_text,
                    balances_before=balances_before,
                    current_tier=cur_insp.current_tier,
                    energy=cur_insp.energy,
                    preferred_pid=preferred_pid,
                    cause=exc,
                ) from exc
            if cur_insp.blocked_reason is not None and cur_insp.blocked_code != "synth_upgrade_max_tier":
                raise raise_step_failure(
                    cur_insp.blocked_reason,
                    error_code=cur_insp.blocked_code or "synth_upgrade_blocked",
                    status_code=409,
                    clicked=True,
                    prior_steps=steps,
                    after_html=cur_html,
                    alert_text="",
                    balances_before=balances_before,
                    current_tier=cur_insp.current_tier,
                    energy=cur_insp.energy,
                    preferred_pid=preferred_pid,
                )
        if not cur_insp.affordable or cur_insp.next_tier is None or cur_insp.control is None:
            break
        step, cur_html, cur_balances, cur_insp = _run_single_tier_click(
            state,
            guards,
            frames,
            insp=cur_insp,
            balances_before=balances_before,
            prior_steps=steps,
            preferred_pid=preferred_pid,
        )
        steps.append(step)
        nxt, _cost, nxt_aff = next_synth_upgrade_tier(cur_insp.current_tier, cur_insp.energy)
        if nxt is None or not nxt_aff or len(steps) >= max_tiers:
            break
    return steps, cur_html, cur_insp, cur_balances


def upgrade_synth_tiers_impl(
    state: ClientSessionState,
    guards: PageGuardChecker,
    frames: FrameNavigator,
    navigate_menu_fn: Callable[..., str],
    *,
    max_tiers: int = SYNTH_UPGRADE_MAX_TIER,
    dry_run: bool = True,
    open_page: bool = True,
) -> SynthUpgradeResult:
    """Open `internalSynth`, click visible `#tab-upgrades`, validate guards, and buy up to `max_tiers` tiers."""
    if (
        isinstance(max_tiers, bool)
        or not isinstance(max_tiers, int)
        or max_tiers < 1
        or max_tiers > SYNTH_UPGRADE_MAX_TIER
    ):
        raise SynthUpgradeError(
            f"Parameter 'max_tiers' must be an integer 1..{SYNTH_UPGRADE_MAX_TIER}, got {max_tiers!r}.",
            error_code="invalid_max_tiers",
            status_code=400,
        )

    driver = state.driver
    init_html = str(navigate_menu_fn("internalSynth", priority="interactive") or "") if open_page else ""
    if init_html:
        guards.check_page_guards(init_html)
        guards.check_portal_redirect(init_html, context_msg="Portal redirect while opening internalSynth.")

    tab_html, initial_insp = open_upgrades_tab(driver, guards, frames, pre_html=init_html)
    preferred_pid = next((o.planet_id for o in parse_header_planet_options(tab_html) if o.selected), None)
    balances_before = read_synth_balances(tab_html)
    check_visible_inpage_modals(driver, clicked=False)

    if initial_insp.blocked_reason is not None and initial_insp.blocked_code != "synth_upgrade_max_tier":
        raise SynthUpgradeError(
            initial_insp.blocked_reason,
            error_code=initial_insp.blocked_code or "synth_upgrade_blocked",
            status_code=409,
            after_html=tab_html,
            balances_before=balances_before,
            current_tier=initial_insp.current_tier,
            energy=initial_insp.energy,
            preferred_planet_id=preferred_pid,
        )

    planned = tuple(
        plan_affordable_synth_upgrade_tiers(initial_insp.current_tier, initial_insp.energy, max_tiers=max_tiers)
    )
    if dry_run or not planned:
        return build_upgrade_result(
            dry_run=dry_run,
            initial_insp=initial_insp,
            final_insp=initial_insp,
            planned=planned,
            steps=[],
            balances_before=balances_before,
            balances_after=balances_before,
            final_html=tab_html,
            preferred_pid=preferred_pid,
        )

    steps, final_html, final_insp, final_balances = _buy_tier_loop(
        state,
        guards,
        frames,
        tab_html=tab_html,
        initial_insp=initial_insp,
        balances_before=balances_before,
        max_tiers=max_tiers,
        preferred_pid=preferred_pid,
    )
    return build_upgrade_result(
        dry_run=False,
        initial_insp=initial_insp,
        final_insp=final_insp,
        planned=planned,
        steps=steps,
        balances_before=balances_before,
        balances_after=final_balances,
        final_html=final_html,
        preferred_pid=preferred_pid,
    )


__all__ = [
    "SYNTH_UPGRADE_ERRORS",
    "SynthTierStepResult",
    "SynthUpgradeError",
    "SynthUpgradeResult",
    "upgrade_synth_tiers_impl",
]
