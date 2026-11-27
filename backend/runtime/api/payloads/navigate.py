"""Typed API payload dataclasses for navigation and frame-inspection commands (`navigate`, `page_frames`, `menu_refresh`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar, Literal

from backend.runtime.api.payloads._meta import OPT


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
