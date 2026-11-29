"""Dataclasses, error types, and result builders for `internalSynth` Node Upgrades."""

from __future__ import annotations

from dataclasses import dataclass

from backend.parsing.shop_free import ShopBalanceSnapshot
from backend.parsing.synth_upgrade import SynthUpgradePanelInspection, synth_balances_unchanged
from backend.session.client._protocols import SELENIUM_NAV_ERRORS

SYNTH_UPGRADE_ERRORS: tuple[type[BaseException], ...] = (
    *SELENIUM_NAV_ERRORS,
    ValueError,
    TypeError,
    KeyError,
    RuntimeError,
    AttributeError,
    OSError,
)

FATAL_POST_RELOAD_CODES: frozenset[str] = frozenset(
    {
        "synth_parse_failed",
        "synth_upgrades_panel_missing",
        "synth_upgrade_reset_active",
        "synth_upgrade_table_invalid",
        "synth_upgrade_unsafe_currency",
        "synth_upgrade_forbidden_control",
        "synth_upgrade_price_mismatch",
        "synth_upgrade_unsafe_target",
        "synth_upgrade_ambiguous_control",
    }
)


@dataclass(frozen=True)
class SynthTierStepResult:
    """Recorded single-tier Node Upgrade click outcome."""

    tier: int
    cost: int
    energy_before: int
    energy_after: int
    control_target: str
    confirm_handled: str
    confirm_text: str


class SynthUpgradeError(RuntimeError):
    """Explicit guardrail refusal or browser failure during `synth_upgrade`."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "synth_upgrade_failed",
        status_code: int = 409,
        clicked: bool = False,
        tiers_bought: int = 0,
        purchased_tiers: tuple[SynthTierStepResult, ...] = (),
        after_html: str = "",
        alert_text: str = "",
        balances_before: ShopBalanceSnapshot | None = None,
        current_tier: int = 0,
        energy: int = 0,
        preferred_planet_id: int | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code
        self.clicked = clicked
        self.tiers_bought = tiers_bought
        self.purchased_tiers = purchased_tiers
        self.after_html = after_html
        self.alert_text = alert_text
        self.balances_before = balances_before
        self.current_tier = current_tier
        self.energy = energy
        self.preferred_planet_id = preferred_planet_id


@dataclass(frozen=True)
class SynthUpgradeResult:
    """Complete pre/post state for dry-run or live `synth_upgrade`."""

    executed: bool
    dry_run: bool
    current_tier_before: int
    current_tier_after: int
    energy_before: int
    energy_after: int
    deleted: bool
    over_budget_before: int
    over_budget_after: int
    next_tier: int | None
    next_cost: int | None
    affordable: bool
    planned_tiers: tuple[tuple[int, int], ...]
    tiers_bought: int
    purchased_tiers: tuple[SynthTierStepResult, ...]
    balances_before: ShopBalanceSnapshot
    balances_after: ShopBalanceSnapshot
    balance_unchanged: bool
    blocked_reason: str | None = None
    blocked_code: str | None = None
    after_html: str = ""
    preferred_planet_id: int | None = None


def raise_step_failure(
    msg: str,
    *,
    error_code: str,
    status_code: int,
    clicked: bool,
    prior_steps: list[SynthTierStepResult],
    after_html: str,
    alert_text: str,
    balances_before: ShopBalanceSnapshot,
    current_tier: int,
    energy: int,
    preferred_pid: int | None,
    cause: BaseException | None = None,
) -> SynthUpgradeError:
    """Construct a contextual `SynthUpgradeError` preserving any prior purchased tiers."""
    err = SynthUpgradeError(
        msg,
        error_code=error_code,
        status_code=status_code,
        clicked=clicked,
        tiers_bought=len(prior_steps),
        purchased_tiers=tuple(prior_steps),
        after_html=after_html,
        alert_text=alert_text,
        balances_before=balances_before,
        current_tier=current_tier,
        energy=energy,
        preferred_planet_id=preferred_pid,
    )
    if cause is not None:
        err.__cause__ = cause
    return err


def build_upgrade_result(
    *,
    dry_run: bool,
    initial_insp: SynthUpgradePanelInspection,
    final_insp: SynthUpgradePanelInspection,
    planned: tuple[tuple[int, int], ...],
    steps: list[SynthTierStepResult],
    balances_before: ShopBalanceSnapshot,
    balances_after: ShopBalanceSnapshot,
    final_html: str,
    preferred_pid: int | None,
) -> SynthUpgradeResult:
    """Assemble `SynthUpgradeResult` from initial and final panel inspections."""
    blk_code = final_insp.blocked_code if final_insp.blocked_code == "synth_upgrade_max_tier" else None
    return SynthUpgradeResult(
        executed=bool(steps),
        dry_run=dry_run,
        current_tier_before=initial_insp.current_tier,
        current_tier_after=final_insp.current_tier,
        energy_before=initial_insp.energy,
        energy_after=final_insp.energy,
        deleted=final_insp.deleted,
        over_budget_before=initial_insp.over_budget,
        over_budget_after=final_insp.over_budget,
        next_tier=final_insp.next_tier,
        next_cost=final_insp.next_cost,
        affordable=final_insp.affordable,
        planned_tiers=planned,
        tiers_bought=len(steps),
        purchased_tiers=tuple(steps),
        balances_before=balances_before,
        balances_after=balances_after,
        balance_unchanged=synth_balances_unchanged(balances_before, balances_after),
        blocked_reason=None,
        blocked_code=blk_code,
        after_html=final_html,
        preferred_planet_id=preferred_pid,
    )


__all__ = [
    "FATAL_POST_RELOAD_CODES",
    "SYNTH_UPGRADE_ERRORS",
    "SynthTierStepResult",
    "SynthUpgradeError",
    "SynthUpgradeResult",
    "build_upgrade_result",
    "raise_step_failure",
]
