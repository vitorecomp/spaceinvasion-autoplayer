"""Typed API payload dataclasses for operator research commands (`cancel_research`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

from backend.runtime.api.payloads._meta import OPT
from backend.runtime.api.payloads.state import PlannedActionData, ResourceBundle


@dataclass(frozen=True)
class CancelResearchInspection:
    """Redacted inspection snapshot of the running research row on `internalResearch`."""

    _ts_open_record: ClassVar[bool] = True

    running: bool
    matches_expected: bool
    page_planet_id: int | None = field(default=None, metadata=OPT)
    row_planet_id: int | None = field(default=None, metadata=OPT)
    row_planet_coords: str = field(default="", metadata=OPT)
    row_research_id: int | None = field(default=None, metadata=OPT)
    row_name: str = field(default="", metadata=OPT)
    row_level: int | None = field(default=None, metadata=OPT)
    row_text: str | None = field(default=None, metadata=OPT)
    remaining_text: str = field(default="", metadata=OPT)
    progress_text: str = field(default="", metadata=OPT)
    has_cancel_anchor: bool = field(default=False, metadata=OPT)
    cancel_text: str | None = field(default=None, metadata=OPT)
    cancel_href: str | None = field(default=None, metadata=OPT)
    other_anchor_hrefs: list[str] = field(default_factory=list, metadata=OPT)
    confirmation_kind: str | None = field(default=None, metadata=OPT)
    confirmation_detail: str | None = field(default=None, metadata=OPT)
    observed_after_click: list[str] = field(default_factory=list, metadata=OPT)
    abort_handler_where: str | None = field(default=None, metadata=OPT)
    abort_handler_source: str | None = field(default=None, metadata=OPT)
    abort_handler_callees: dict[str, str] = field(default_factory=dict, metadata=OPT)
    abort_layer_visible: bool = field(default=False, metadata=OPT)
    abort_layer_html: str | None = field(default=None, metadata=OPT)
    abort_layer_candidates: list[str] = field(default_factory=list, metadata=OPT)


@dataclass(frozen=True)
class CancelResearchResponse:
    """API response envelope returned by the `cancel_research` operator command."""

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
    row_text: str | None = field(default=None, metadata=OPT)
    has_cancel_anchor: bool = field(default=False, metadata=OPT)
    cancel_text: str | None = field(default=None, metadata=OPT)
    cancel_href: str | None = field(default=None, metadata=OPT)
    other_anchor_hrefs: list[str] = field(default_factory=list, metadata=OPT)
    abort_handler_where: str | None = field(default=None, metadata=OPT)
    abort_handler_source: str | None = field(default=None, metadata=OPT)
    abort_handler_callees: dict[str, str] = field(default_factory=dict, metadata=OPT)
    abort_layer_visible: bool = field(default=False, metadata=OPT)
    abort_layer_html: str | None = field(default=None, metadata=OPT)
    inspection: CancelResearchInspection | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class ResearchQueueItemData:
    """Single numbered entry in the ordered Research Lab queue."""

    position: int = field(default=1, metadata=OPT)
    research_key: str = field(default="", metadata=OPT)
    target_id: int = field(default=0, metadata=OPT)
    research_name: str = field(default="", metadata=OPT)
    target_level: int = field(default=1, metadata=OPT)
    lab_seconds: float = field(default=0.0, metadata=OPT)
    cost: ResourceBundle = field(default_factory=ResourceBundle, metadata=OPT)
    value: float = field(default=0.0, metadata=OPT)
    value_per_lab_hour: float = field(default=0.0, metadata=OPT)
    entry_class: str = field(default="B", metadata=OPT)
    state: str = field(default="next", metadata=OPT)
    missing: ResourceBundle = field(default_factory=ResourceBundle, metadata=OPT)
    resource_eta_seconds: float | None = field(default=None, metadata=OPT)
    reason: str = field(default="", metadata=OPT)
    value_basis: str = field(default="", metadata=OPT)
    finish_ts: float | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class UrplasmaStatusData:
    """Uni Urplasma balance, cumulative lab-share ledger, and extraction telemetry for `/dashboard`."""

    balance: int | None = field(default=None, metadata=OPT)
    balance_ts: float | None = field(default=None, metadata=OPT)
    balance_source: str | None = field(default=None, metadata=OPT)
    global_balance: int | None = field(default=None, metadata=OPT)
    global_balance_ts: float | None = field(default=None, metadata=OPT)
    global_balance_source: str | None = field(default=None, metadata=OPT)
    runs_completed: int = field(default=0, metadata=OPT)
    urplasma_earned: int = field(default=0, metadata=OPT)
    active: bool = field(default=False, metadata=OPT)
    active_finish_ts: float | None = field(default=None, metadata=OPT)
    active_remaining_seconds: float | None = field(default=None, metadata=OPT)
    last_completed_ts: float | None = field(default=None, metadata=OPT)
    u_seconds: float = field(default=0.0, metadata=OPT)
    r_seconds: float = field(default=0.0, metadata=OPT)
    target_share: float = field(default=0.30, metadata=OPT)
    realized_share: float | None = field(default=None, metadata=OPT)
    ledger_reset_ts: float | None = field(default=None, metadata=OPT)
    lab_active_kind: str | None = field(default=None, metadata=OPT)
    lab_active_label: str | None = field(default=None, metadata=OPT)
    lab_decision_line: str = field(default="", metadata=OPT)
    next_label: str = field(default="", metadata=OPT)


@dataclass(frozen=True)
class ResearchQueueResponse:
    """Read-only API response for `research_queue` command returning numbered queue and ledger."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool = field(default=True, metadata=OPT)
    command: str = field(default="research_queue", metadata=OPT)
    queue: list[ResearchQueueItemData] = field(default_factory=list, metadata=OPT)
    ledger: UrplasmaStatusData = field(default_factory=UrplasmaStatusData, metadata=OPT)
    lab_planet_id: int | None = field(default=None, metadata=OPT)
    lab_planet_name: str = field(default="", metadata=OPT)
    lab_level: int = field(default=0, metadata=OPT)
    max_idle_minutes: float = field(default=10.0, metadata=OPT)
