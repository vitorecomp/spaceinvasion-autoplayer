"""Typed response envelopes for guarded operator ``synth_upgrade`` commands."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

from backend.runtime.api.payloads._meta import OPT
from backend.runtime.api.payloads.navigate import ShopBalanceSnapshotPayload


@dataclass(frozen=True)
class SynthUpgradePlanItemPayload:
    """Single planned affordable Synth Node Upgrade tier step."""

    tier: int = 0
    cost: int = 0


@dataclass(frozen=True)
class SynthUpgradeStepPayload:
    """Recorded execution outcome for one purchased Synth Node Upgrade tier."""

    _ts_open_record: ClassVar[bool] = True

    tier: int = 0
    cost: int = 0
    energy_before: int = 0
    energy_after: int = 0
    control_target: str = ""
    confirm_handled: str = "none"
    confirm_text: str = ""


@dataclass(frozen=True)
class SynthUpgradePayload:
    """Response envelope for guarded operator ``synth_upgrade`` command."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool = field(default=True, metadata=OPT)
    command: str = field(default="synth_upgrade", metadata=OPT)
    dry_run: bool = field(default=True, metadata=OPT)
    executed: bool = field(default=False, metadata=OPT)
    would_click: bool = field(default=False, metadata=OPT)
    max_tiers: int = field(default=30, metadata=OPT)
    current_tier_before: int = field(default=0, metadata=OPT)
    current_tier_after: int = field(default=0, metadata=OPT)
    energy_before: int = field(default=0, metadata=OPT)
    energy_after: int = field(default=0, metadata=OPT)
    deleted: bool = field(default=False, metadata=OPT)
    over_budget_before: int = field(default=0, metadata=OPT)
    over_budget_after: int = field(default=0, metadata=OPT)
    next_tier: int | None = field(default=None, metadata=OPT)
    next_cost: int | None = field(default=None, metadata=OPT)
    affordable: bool = field(default=False, metadata=OPT)
    planned_tiers: list[SynthUpgradePlanItemPayload] = field(default_factory=list, metadata=OPT)
    tiers_bought: int = field(default=0, metadata=OPT)
    purchased_tiers: list[SynthUpgradeStepPayload] = field(default_factory=list, metadata=OPT)
    placed_nodes: bool = field(default=False, metadata=OPT)
    placed_node_ids: list[int] = field(default_factory=list, metadata=OPT)
    place_message: str = field(default="", metadata=OPT)
    balances_before: ShopBalanceSnapshotPayload | None = field(default=None, metadata=OPT)
    balances_after: ShopBalanceSnapshotPayload | None = field(default=None, metadata=OPT)
    balance_unchanged: bool = field(default=True, metadata=OPT)
    raw_redacted_html: str = field(default="", metadata=OPT)
    cleanup_ok: bool = field(default=False, metadata=OPT)
    cleanup_method: str = field(default="", metadata=OPT)
    planet_switch_verified: bool = field(default=False, metadata=OPT)
    cleanup_error: str = field(default="", metadata=OPT)
    warning: str = field(default="", metadata=OPT)
    action_recorded: bool = field(default=False, metadata=OPT)
    notification_id: int | None = field(default=None, metadata=OPT)
    critical_alert: bool = field(default=False, metadata=OPT)
    message: str = field(default="", metadata=OPT)


__all__ = [
    "SynthUpgradePayload",
    "SynthUpgradePlanItemPayload",
    "SynthUpgradeStepPayload",
]
