"""Typed API payload dataclasses for Specialization status and `specialization_spend` responses."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

from backend.runtime.api.payloads._meta import OPT, JsonDict
from backend.runtime.api.payloads.state import PlannedActionData


@dataclass(frozen=True)
class SpecializationTiersData:
    """Unlocked tier (`0..4`) for each of the four SpaceInvasion specialization paths."""

    miner: int = field(default=0, metadata=OPT)
    fleeter: int = field(default=0, metadata=OPT)
    researcher: int = field(default=0, metadata=OPT)
    alien: int = field(default=0, metadata=OPT)


@dataclass(frozen=True)
class SpecializationStatusData:
    """Specialization configuration and persisted status exposed on `/dashboard`."""

    _ts_open_record: ClassVar[bool] = True

    configured: list[str] = field(default_factory=list, metadata=OPT)
    tiers: SpecializationTiersData = field(default_factory=SpecializationTiersData, metadata=OPT)
    free_points: int = field(default=0, metadata=OPT)
    last_read_ts: float | None = field(default=None, metadata=OPT)
    last_result: str | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class SpecializationCandidatePayload:
    """Redacted clickable candidate observed inside a specialization path block."""

    _ts_open_record: ClassVar[bool] = True

    index: int = field(default=0, metadata=OPT)
    doc_index: int = field(default=0, metadata=OPT)
    path: str = field(default="", metadata=OPT)
    tier_hint: int | None = field(default=None, metadata=OPT)
    tag: str = field(default="", metadata=OPT)
    text: str = field(default="", metadata=OPT)
    href: str | None = field(default=None, metadata=OPT)
    onclick: str | None = field(default=None, metadata=OPT)
    form_action: str | None = field(default=None, metadata=OPT)
    denied: bool = field(default=False, metadata=OPT)
    deny_reason: str | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class SpecializationPathSummaryPayload:
    """Per-path tier and redacted candidate summary returned by `specialization_status`."""

    _ts_open_record: ClassVar[bool] = True

    path: str = field(default="", metadata=OPT)
    title: str = field(default="", metadata=OPT)
    tier: int = field(default=0, metadata=OPT)
    candidates: list[SpecializationCandidatePayload] = field(default_factory=list, metadata=OPT)
    denied_candidates: list[SpecializationCandidatePayload] = field(default_factory=list, metadata=OPT)


@dataclass(frozen=True)
class SpecializationStatusResponse:
    """API response envelope returned by `specialization_status`."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool
    command: str
    enabled: bool = field(default=False, metadata=OPT)
    invalid_env_tokens: list[str] = field(default_factory=list, metadata=OPT)
    specialization: SpecializationStatusData = field(default_factory=SpecializationStatusData, metadata=OPT)
    earned_milestones: int = field(default=0, metadata=OPT)
    total_milestones: int = field(default=0, metadata=OPT)
    recommended_path: str | None = field(default=None, metadata=OPT)
    reset_countdown_text: str | None = field(default=None, metadata=OPT)
    paths: dict[str, SpecializationPathSummaryPayload] = field(default_factory=dict, metadata=OPT)
    message: str = field(default="", metadata=OPT)


@dataclass(frozen=True)
class SpecializationSpendResponse:
    """API response envelope returned by the guarded `specialization_spend` command."""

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
    specialization: SpecializationStatusData | None = field(default=None, metadata=OPT)
    target_path: str | None = field(default=None, metadata=OPT)
    tiers: SpecializationTiersData | None = field(default=None, metadata=OPT)
    free_points: int = field(default=0, metadata=OPT)
    before_tier: int | None = field(default=None, metadata=OPT)
    after_tier: int | None = field(default=None, metadata=OPT)
    before_free_points: int | None = field(default=None, metadata=OPT)
    after_free_points: int | None = field(default=None, metadata=OPT)
    candidates: list[SpecializationCandidatePayload] = field(default_factory=list, metadata=OPT)
    denied_candidates: list[SpecializationCandidatePayload] = field(default_factory=list, metadata=OPT)
    candidate_count: int = field(default=0, metadata=OPT)
    selected_candidate_index: int | None = field(default=None, metadata=OPT)
    clicked_candidate: SpecializationCandidatePayload | None = field(default=None, metadata=OPT)
    confirm_handled: str | None = field(default=None, metadata=OPT)
    confirm_text: str | None = field(default=None, metadata=OPT)
    verification_failed: bool = field(default=False, metadata=OPT)
    inspection: JsonDict | None = field(default=None, metadata=OPT)


__all__ = [
    "SpecializationCandidatePayload",
    "SpecializationPathSummaryPayload",
    "SpecializationSpendResponse",
    "SpecializationStatusData",
    "SpecializationStatusResponse",
    "SpecializationTiersData",
]
