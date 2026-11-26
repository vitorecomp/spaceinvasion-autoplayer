"""Typed API payload dataclasses for Space Pass status and `space_pass_claim` responses."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar, Literal

from backend.runtime.api.payloads._meta import OPT
from backend.runtime.api.payloads.state import PlannedActionData


@dataclass(frozen=True)
class SpacePassRuntimePayload:
    """Remaining Space Pass countdown in human text and seconds."""

    text: str | None = field(default=None, metadata=OPT)
    seconds: int | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class SpacePassControlPayload:
    """Single parsed interactive control inside a Space Pass task card."""

    _ts_open_record: ClassVar[bool] = True

    index: int = field(default=0, metadata=OPT)
    tag: str = field(default="", metadata=OPT)
    text: str = field(default="", metadata=OPT)
    href: str | None = field(default=None, metadata=OPT)
    onclick: str | None = field(default=None, metadata=OPT)
    row: Literal["free", "vip", "booster", "unknown"] | str = field(default="unknown", metadata=OPT)
    forbidden: bool = field(default=True, metadata=OPT)


@dataclass(frozen=True)
class SpacePassTaskPayload:
    """Single Space Pass task block with progress, rewards, and classified controls."""

    _ts_open_record: ClassVar[bool] = True

    index: int = field(default=0, metadata=OPT)
    period: str = field(default="", metadata=OPT)
    name: str = field(default="", metadata=OPT)
    description: str = field(default="", metadata=OPT)
    done: int | None = field(default=None, metadata=OPT)
    goal: int | None = field(default=None, metadata=OPT)
    booster_urplasma_price: int | None = field(default=None, metadata=OPT)
    free_rewards: list[str] = field(default_factory=list, metadata=OPT)
    vip_rewards: list[str] = field(default_factory=list, metadata=OPT)
    controls: list[SpacePassControlPayload] = field(default_factory=list, metadata=OPT)
    free_collected: bool = field(default=False, metadata=OPT)


@dataclass(frozen=True)
class SpacePassClaimHoldPayload:
    """Dashboard hold verdict and capacity breakdown for timed Assistant rewards."""

    _ts_open_record: ClassVar[bool] = True

    held: bool = field(default=False, metadata=OPT)
    task_name: str = field(default="", metadata=OPT)
    period: str = field(default="", metadata=OPT)
    rewards: list[str] = field(default_factory=list, metadata=OPT)
    reason: str = field(default="", metadata=OPT)
    latest_claim_ts: float | None = field(default=None, metadata=OPT)
    latest_claim_utc: str | None = field(default=None, metadata=OPT)
    convertible_starbases: float = field(default=0.0, metadata=OPT)
    window_capacity_starbases: float = field(default=0.0, metadata=OPT)
    yard_capacity_24h_starbases: float = field(default=0.0, metadata=OPT)
    paired_warehouse_starbases: float = field(default=0.0, metadata=OPT)
    next_metal_wh_starbases_added: float = field(default=0.0, metadata=OPT)
    threshold_starbases: float = field(default=0.0, metadata=OPT)
    dashboard_line: str = field(default="", metadata=OPT)


@dataclass(frozen=True)
class SpacePassStatusPayload:
    """Persisted daily Space Pass status exposed on `/dashboard` and `/bot_status`."""

    _ts_open_record: ClassVar[bool] = True

    enabled: bool = field(default=True, metadata=OPT)
    today_day_key: str = field(default="", metadata=OPT)
    due: bool = field(default=True, metadata=OPT)
    read_ts: float = field(default=0.0, metadata=OPT)
    read_day: str = field(default="", metadata=OPT)
    runtime: SpacePassRuntimePayload | None = field(default=None, metadata=OPT)
    tasks: list[SpacePassTaskPayload] = field(default_factory=list, metadata=OPT)
    claimed_keys: list[str] = field(default_factory=list, metadata=OPT)
    attempted_claims: dict[str, str] = field(default_factory=dict, metadata=OPT)
    claim_hold: SpacePassClaimHoldPayload | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class SpacePassClaimInspection:
    """Redacted inspection and verification outcome for `space_pass_claim`."""

    _ts_open_record: ClassVar[bool] = True

    page_planet_id: int | None = field(default=None, metadata=OPT)
    runtime: SpacePassRuntimePayload | None = field(default=None, metadata=OPT)
    task: SpacePassTaskPayload | None = field(default=None, metadata=OPT)
    controls: list[SpacePassControlPayload] = field(default_factory=list, metadata=OPT)
    eligible_free_control_count: int = field(default=0, metadata=OPT)
    task_html: str | None = field(default=None, metadata=OPT)
    after_task: SpacePassTaskPayload | None = field(default=None, metadata=OPT)
    control_disappeared: bool | None = field(default=None, metadata=OPT)
    confirm_handled: str | None = field(default=None, metadata=OPT)
    confirm_text: str | None = field(default=None, metadata=OPT)
    clicked_control: SpacePassControlPayload | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class SpacePassClaimResponse:
    """API response envelope returned by the guarded `space_pass_claim` command."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool
    command: str
    executed: bool
    validated: bool
    validation_error: str | None = field(default=None, metadata=OPT)
    dry_run: bool = field(default=True, metadata=OPT)
    message: str = field(default="", metadata=OPT)
    action: PlannedActionData | None = field(default=None, metadata=OPT)
    next_action: PlannedActionData | None = field(default=None, metadata=OPT)
    page_planet_id: int | None = field(default=None, metadata=OPT)
    runtime: SpacePassRuntimePayload | None = field(default=None, metadata=OPT)
    task: SpacePassTaskPayload | None = field(default=None, metadata=OPT)
    controls: list[SpacePassControlPayload] = field(default_factory=list, metadata=OPT)
    eligible_free_control_count: int = field(default=0, metadata=OPT)
    task_html: str | None = field(default=None, metadata=OPT)
    after_task: SpacePassTaskPayload | None = field(default=None, metadata=OPT)
    control_disappeared: bool | None = field(default=None, metadata=OPT)
    confirm_handled: str | None = field(default=None, metadata=OPT)
    confirm_text: str | None = field(default=None, metadata=OPT)
    clicked_control: SpacePassControlPayload | None = field(default=None, metadata=OPT)
    inspection: SpacePassClaimInspection | None = field(default=None, metadata=OPT)
