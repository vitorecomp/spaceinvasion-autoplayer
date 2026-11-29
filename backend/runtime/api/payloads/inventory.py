"""Typed API payload dataclasses for ``internalEconomy`` Bonus Inventory commands (``inventory_inspect``, ``inventory_activate``)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

from backend.runtime.api.payloads._meta import OPT


@dataclass(frozen=True)
class EcoOverviewTimersPayload:
    """Extracted active boost countdowns from ``SI_TPL.ecoOverview``."""

    _ts_open_record: ClassVar[bool] = True

    found: bool = False
    global_time: int | None = field(default=None, metadata=OPT)
    prod_left: int | float | str | None = field(default=None, metadata=OPT)
    event_left: int | float | str | None = field(default=None, metadata=OPT)
    raw_redacted_js: str = ""


@dataclass(frozen=True)
class InventoryStockRowPayload:
    """Parsed Bonus Inventory row inside ``#setting-multi`` without clicking activation controls."""

    _ts_open_record: ClassVar[bool] = True

    kind: str = ""
    title: str = ""
    factor: float | None = field(default=None, metadata=OPT)
    percent: int | None = field(default=None, metadata=OPT)
    hours: float | None = field(default=None, metadata=OPT)
    quantity: int | None = field(default=None, metadata=OPT)
    timer_text: str = ""
    control_text: str = ""
    control_target: str = ""
    at_max: bool = False
    raw_cells: list[str] = field(default_factory=list, metadata=OPT)
    subsection: str = ""
    action_param: str = ""


@dataclass(frozen=True)
class InventoryStockSectionPayload:
    """Stock section (``multi production stock`` or ``alien bonus stock``) inside ``#setting-multi``."""

    _ts_open_record: ClassVar[bool] = True

    kind: str = ""
    heading: str = ""
    capacity_used: int | None = field(default=None, metadata=OPT)
    capacity_max: int | None = field(default=None, metadata=OPT)
    capacity_text: str = ""
    empty_text: str = ""
    rows: list[InventoryStockRowPayload] = field(default_factory=list, metadata=OPT)


@dataclass(frozen=True)
class InventoryInspectPayload:
    """Response envelope for read-only operator ``inventory_inspect`` command."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool = field(default=True, metadata=OPT)
    command: str = field(default="inventory_inspect", metadata=OPT)
    action: str = field(default="internalEconomy", metadata=OPT)
    tab: str = field(default="Bonus Inventory", metadata=OPT)
    html_bytes: int = field(default=0, metadata=OPT)
    panel_html: str = field(default="", metadata=OPT)
    panel_text: str = field(default="", metadata=OPT)
    redacted_tokens: list[str] = field(default_factory=list, metadata=OPT)
    redacted_count: int = field(default=0, metadata=OPT)
    eco_overview: EcoOverviewTimersPayload | None = field(default=None, metadata=OPT)
    multi_production_stock: InventoryStockSectionPayload | None = field(default=None, metadata=OPT)
    alien_bonus_stock: InventoryStockSectionPayload | None = field(default=None, metadata=OPT)
    rows: list[InventoryStockRowPayload] = field(default_factory=list, metadata=OPT)
    raw_redacted_html: str = field(default="", metadata=OPT)
    cleanup_ok: bool = field(default=False, metadata=OPT)
    cleanup_method: str = field(default="", metadata=OPT)
    planet_switch_verified: bool = field(default=False, metadata=OPT)
    cleanup_error: str = field(default="", metadata=OPT)
    warning: str = field(default="", metadata=OPT)
    critical_alert: bool = field(default=False, metadata=OPT)
    action_recorded: bool = field(default=False, metadata=OPT)
    notification_id: int | None = field(default=None, metadata=OPT)
    message: str = field(default="", metadata=OPT)


@dataclass(frozen=True)
class InventoryActivatePayload:
    """Response envelope for guarded operator ``inventory_activate`` command."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool = field(default=True, metadata=OPT)
    command: str = field(default="inventory_activate", metadata=OPT)
    item: str = field(default="", metadata=OPT)
    dry_run: bool = field(default=True, metadata=OPT)
    executed: bool = field(default=False, metadata=OPT)
    would_click: bool = field(default=False, metadata=OPT)
    matched_row: InventoryStockRowPayload | None = field(default=None, metadata=OPT)
    control_text: str = field(default="", metadata=OPT)
    control_target: str = field(default="", metadata=OPT)
    action_param: str = field(default="", metadata=OPT)
    count_before: int | None = field(default=None, metadata=OPT)
    count_after: int | None = field(default=None, metadata=OPT)
    consumed_or_decremented: bool = field(default=False, metadata=OPT)
    timer_started: bool = field(default=False, metadata=OPT)
    activated_or_changed: bool = field(default=False, metadata=OPT)
    confirm_handled: str = field(default="none", metadata=OPT)
    confirm_text: str = field(default="", metadata=OPT)
    eco_overview_before: EcoOverviewTimersPayload | None = field(default=None, metadata=OPT)
    eco_overview_after: EcoOverviewTimersPayload | None = field(default=None, metadata=OPT)
    raw_redacted_html: str = field(default="", metadata=OPT)
    cleanup_ok: bool = field(default=False, metadata=OPT)
    cleanup_method: str = field(default="", metadata=OPT)
    planet_switch_verified: bool = field(default=False, metadata=OPT)
    cleanup_error: str = field(default="", metadata=OPT)
    warning: str = field(default="", metadata=OPT)
    critical_alert: bool = field(default=False, metadata=OPT)
    action_recorded: bool = field(default=False, metadata=OPT)
    notification_id: int | None = field(default=None, metadata=OPT)
    message: str = field(default="", metadata=OPT)


__all__ = [
    "EcoOverviewTimersPayload",
    "InventoryActivatePayload",
    "InventoryInspectPayload",
    "InventoryStockRowPayload",
    "InventoryStockSectionPayload",
]
