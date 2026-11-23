"""Typed API payload dataclasses for operator research commands (`cancel_research`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

from backend.runtime.api.payloads._meta import OPT
from backend.runtime.api.payloads.state import PlannedActionData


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
