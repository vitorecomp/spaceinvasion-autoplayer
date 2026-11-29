"""Typed API payload dataclasses for navigation and frame-inspection commands (`navigate`, `page_frames`, `menu_refresh`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar, Literal

from backend.runtime.api.payloads._meta import OPT
from backend.runtime.api.payloads.dashboard import FleetAlertItem
from backend.runtime.api.payloads.state import QueueJobData


@dataclass(frozen=True)
class PageFrameInfo:
    """Metadata for a single frame in the active browser game window."""

    _ts_open_record: ClassVar[bool] = True

    name: str
    url: str
    html_bytes: int


@dataclass(frozen=True)
class PageFramesPayload:
    """Response envelope for `page_frames` command."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool = field(default=True, metadata=OPT)
    command: str = field(default="page_frames", metadata=OPT)
    frames: list[PageFrameInfo] = field(default_factory=list, metadata=OPT)
    frame: str | None = field(default=None, metadata=OPT)
    html_bytes: int | None = field(default=None, metadata=OPT)
    html: str | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class NavigatePayload:
    """Response envelope for `navigate` command."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool = field(default=True, metadata=OPT)
    command: str = field(default="navigate", metadata=OPT)
    action: str = field(default="", metadata=OPT)
    allowed_by: Literal["allowlist", "menu", "tool_link"] = field(default="allowlist", metadata=OPT)
    html_bytes: int = field(default=0, metadata=OPT)
    scanned_targets: int | None = field(default=None, metadata=OPT)
    galaxy: int | None = field(default=None, metadata=OPT)
    system: int | None = field(default=None, metadata=OPT)
    html: str | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class MenuLinkItem:
    """Single `(action, text)` entry extracted from the `Navi` menu frame."""

    action: str
    text: str


@dataclass(frozen=True)
class MenuRefreshPayload:
    """Response envelope for `menu_refresh` command."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool = field(default=True, metadata=OPT)
    command: str = field(default="menu_refresh", metadata=OPT)
    links: list[MenuLinkItem] = field(default_factory=list, metadata=OPT)
    added: list[MenuLinkItem] = field(default_factory=list, metadata=OPT)
    removed: list[MenuLinkItem] = field(default_factory=list, metadata=OPT)
    html_bytes: int = field(default=0, metadata=OPT)


@dataclass(frozen=True)
class ShopUpgradeItemPayload:
    """Single upgrade entry parsed from the `internalShop` Upgrades tab (`cat=upgrade`)."""

    _ts_open_record: ClassVar[bool] = True

    upgrade_id: int | None = field(default=None, metadata=OPT)
    category: str = field(default="upgrade", metadata=OPT)
    title: str = field(default="", metadata=OPT)
    description: str = field(default="", metadata=OPT)
    price: int | None = field(default=None, metadata=OPT)
    bought: int | None = field(default=None, metadata=OPT)
    max_limit: int | None = field(default=None, metadata=OPT)
    control_href: str = field(default="", metadata=OPT)
    disabled: bool = field(default=False, metadata=OPT)


@dataclass(frozen=True)
class ShopInspectPayload:
    """Response envelope for read-only `shop_inspect` command."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool = field(default=True, metadata=OPT)
    command: str = field(default="shop_inspect", metadata=OPT)
    action: str = field(default="internalShop", metadata=OPT)
    title: str = field(default="", metadata=OPT)
    urplasma_shown: int | None = field(default=None, metadata=OPT)
    global_urplasma: int | None = field(default=None, metadata=OPT)
    uni_urplasma: int | None = field(default=None, metadata=OPT)
    upgrades: list[ShopUpgradeItemPayload] = field(default_factory=list, metadata=OPT)
    html_bytes: int = field(default=0, metadata=OPT)
    html: str = field(default="", metadata=OPT)


@dataclass(frozen=True)
class PioneerTaskPayload:
    """Single task entry inside an Events tab Pioneer Path tier."""

    _ts_open_record: ClassVar[bool] = True

    key: str = field(default="", metadata=OPT)
    label: str = field(default="", metadata=OPT)
    goal: int | None = field(default=None, metadata=OPT)
    value: int | None = field(default=None, metadata=OPT)
    done: bool = field(default=False, metadata=OPT)


@dataclass(frozen=True)
class PioneerTierPayload:
    """Single tier entry inside the Events tab Pioneer Path block."""

    _ts_open_record: ClassVar[bool] = True

    tier: int = field(default=0, metadata=OPT)
    key: str = field(default="", metadata=OPT)
    name: str = field(default="", metadata=OPT)
    state: str = field(default="", metadata=OPT)
    locked: bool = field(default=False, metadata=OPT)
    running: bool = field(default=False, metadata=OPT)
    completed: bool = field(default=False, metadata=OPT)
    claimable: bool = field(default=False, metadata=OPT)
    tasks: list[PioneerTaskPayload] = field(default_factory=list, metadata=OPT)
    rewards: list[str] = field(default_factory=list, metadata=OPT)


@dataclass(frozen=True)
class PioneerPathPayload:
    """Parsed read-only Pioneer Path block from `internalUniverse` `#uni-tab-events`."""

    _ts_open_record: ClassVar[bool] = True

    present: bool = field(default=False, metadata=OPT)
    title: str = field(default="", metadata=OPT)
    subtitle: str = field(default="", metadata=OPT)
    universe: str = field(default="", metadata=OPT)
    ends_in: str = field(default="", metadata=OPT)
    starts_at: int | None = field(default=None, metadata=OPT)
    ends_at: int | None = field(default=None, metadata=OPT)
    active: bool = field(default=False, metadata=OPT)
    tiers: list[PioneerTierPayload] = field(default_factory=list, metadata=OPT)


@dataclass(frozen=True)
class MissionConfirmControlPayload:
    """Clickable confirm/submit control discovered inside opened mission UI (never clicked)."""

    _ts_open_record: ClassVar[bool] = True

    tag: str = field(default="", metadata=OPT)
    text: str = field(default="", metadata=OPT)
    input_type: str = field(default="", metadata=OPT)
    safe_target: str = field(default="", metadata=OPT)


@dataclass(frozen=True)
class MissionsInspectPayload:
    """Response envelope for `missions_inspect` (default read-only, or guarded `open_card`)."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool = field(default=True, metadata=OPT)
    command: str = field(default="missions_inspect", metadata=OPT)
    action: str = field(default="internalUniverse", metadata=OPT)
    tab: str = field(default="Missions", metadata=OPT)
    title: str = field(default="", metadata=OPT)
    timed_out: bool = field(default=False, metadata=OPT)
    html_bytes: int = field(default=0, metadata=OPT)
    panel_html: str = field(default="", metadata=OPT)
    panel_text: str = field(default="", metadata=OPT)
    redacted_tokens: list[str] = field(default_factory=list, metadata=OPT)
    redacted_count: int = field(default=0, metadata=OPT)
    pioneer_path: PioneerPathPayload | None = field(default=None, metadata=OPT)
    open_card: str = field(default="", metadata=OPT)
    card_clicked: bool = field(default=False, metadata=OPT)
    opened_detected: bool = field(default=False, metadata=OPT)
    opened_html: str = field(default="", metadata=OPT)
    opened_text: str = field(default="", metadata=OPT)
    panel_after_html: str = field(default="", metadata=OPT)
    panel_after_text: str = field(default="", metadata=OPT)
    daily_counter_before: str = field(default="", metadata=OPT)
    daily_counter_after: str = field(default="", metadata=OPT)
    card_picked_or_changed: bool = field(default=False, metadata=OPT)
    confirm_controls: list[MissionConfirmControlPayload] = field(default_factory=list, metadata=OPT)
    raw_redacted_html: str = field(default="", metadata=OPT)
    top_raw_redacted_html: str = field(default="", metadata=OPT)
    cleanup_ok: bool = field(default=True, metadata=OPT)
    overlay_gone: bool = field(default=True, metadata=OPT)
    cleanup_method: str = field(default="", metadata=OPT)
    planet_switch_verified: bool = field(default=True, metadata=OPT)
    cleanup_error: str = field(default="", metadata=OPT)
    warning: str = field(default="", metadata=OPT)
    action_recorded: bool = field(default=False, metadata=OPT)
    notification_id: int | None = field(default=None, metadata=OPT)
    message: str = field(default="", metadata=OPT)


@dataclass(frozen=True)
class HomeCheckPayload:
    """Response envelope for read-only `home_check` command."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool = field(default=True, metadata=OPT)
    command: str = field(default="home_check", metadata=OPT)
    action: str = field(default="internalHome", metadata=OPT)
    observed_active_planet_id: int | None = field(default=None, metadata=OPT)
    hostile_attack: bool = field(default=False, metadata=OPT)
    fleet_alerts: list[FleetAlertItem] = field(default_factory=list, metadata=OPT)
    active_queues: list[QueueJobData] = field(default_factory=list, metadata=OPT)
    enemy_spy_watch_active: bool = field(default=False, metadata=OPT)
    seconds_since_last_valid_home_observation: float | None = field(default=None, metadata=OPT)
    html_bytes: int = field(default=0, metadata=OPT)


@dataclass(frozen=True)
class ShopBalanceSnapshotPayload:
    """Urplasma and Bits balances read from `internalShop` before/after claiming a free offer."""

    _ts_open_record: ClassVar[bool] = True

    urplasma_shown: int | None = field(default=None, metadata=OPT)
    global_urplasma: int | None = field(default=None, metadata=OPT)
    uni_urplasma: int | None = field(default=None, metadata=OPT)
    bits_shown: int | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class ShopClaimReceivedPayload:
    """Parsed received items and free Transmitter game count returned by `shop_claim_free`."""

    _ts_open_record: ClassVar[bool] = True

    transmitter_games: int = field(default=0, metadata=OPT)
    items: list[str] = field(default_factory=list, metadata=OPT)


@dataclass(frozen=True)
class ShopClaimFreePayload:
    """Response envelope for guarded `shop_claim_free` command."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool = field(default=True, metadata=OPT)
    command: str = field(default="shop_claim_free", metadata=OPT)
    item: str = field(default="", metadata=OPT)
    dry_run: bool = field(default=True, metadata=OPT)
    executed: bool = field(default=False, metadata=OPT)
    would_click: bool = field(default=False, metadata=OPT)
    card_title: str = field(default="", metadata=OPT)
    contents: list[str] = field(default_factory=list, metadata=OPT)
    end_time: str = field(default="", metadata=OPT)
    control_text: str = field(default="", metadata=OPT)
    control_target: str = field(default="", metadata=OPT)
    balances_before: ShopBalanceSnapshotPayload | None = field(default=None, metadata=OPT)
    balances_after: ShopBalanceSnapshotPayload | None = field(default=None, metadata=OPT)
    balance_unchanged: bool = field(default=True, metadata=OPT)
    claimed_or_gone: bool = field(default=False, metadata=OPT)
    confirm_handled: str = field(default="none", metadata=OPT)
    confirm_text: str = field(default="", metadata=OPT)
    received: ShopClaimReceivedPayload | None = field(default=None, metadata=OPT)
    raw_redacted_html: str = field(default="", metadata=OPT)
    top_raw_redacted_html: str = field(default="", metadata=OPT)
    cleanup_ok: bool = field(default=True, metadata=OPT)
    overlay_gone: bool = field(default=True, metadata=OPT)
    cleanup_method: str = field(default="", metadata=OPT)
    planet_switch_verified: bool = field(default=True, metadata=OPT)
    cleanup_error: str = field(default="", metadata=OPT)
    warning: str = field(default="", metadata=OPT)
    action_recorded: bool = field(default=False, metadata=OPT)
    notification_id: int | None = field(default=None, metadata=OPT)
    critical_alert: bool = field(default=False, metadata=OPT)
    message: str = field(default="", metadata=OPT)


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
