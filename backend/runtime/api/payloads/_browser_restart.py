"""Typed API payload contracts for scheduled and on-demand browser restart status."""

from __future__ import annotations

from dataclasses import dataclass, field

from backend.runtime.api.payloads._meta import OPT


@dataclass(frozen=True)
class BrowserRestartConditionsPayload:
    """Boolean breakdown of the four safety preconditions required before a restart."""

    no_open_gates: bool = field(default=True, metadata=OPT)
    no_hostile_or_p0_due: bool = field(default=True, metadata=OPT)
    no_browser_work_or_sweep: bool = field(default=True, metadata=OPT)
    cooldown_and_interval_safe: bool = field(default=False, metadata=OPT)


@dataclass(frozen=True)
class BrowserRestartStandingSavePayload:
    """Standing starbase save timing window around a browser restart."""

    active: bool = field(default=False, metadata=OPT)
    in_flight_count: int = field(default=0, metadata=OPT)
    soonest_returning_seconds: float | None = field(default=None, metadata=OPT)
    returning_within_20m: bool = field(default=False, metadata=OPT)
    waiting_to_relaunch: bool = field(default=False, metadata=OPT)
    last_launch_ts: float | None = field(default=None, metadata=OPT)
    in_post_launch_window: bool = field(default=False, metadata=OPT)


@dataclass(frozen=True)
class BrowserRestartScheduleSlotPayload:
    """Projected browser restart timestamp against `operator_quiet_hours_utc`."""

    nominal_ts: float = field(default=0.0, metadata=OPT)
    effective_ts: float = field(default=0.0, metadata=OPT)
    utc_time: str = field(default="", metadata=OPT)
    quiet_shifted: bool = field(default=False, metadata=OPT)
    in_quiet_window: bool = field(default=False, metadata=OPT)
    note: str = field(default="", metadata=OPT)


@dataclass(frozen=True)
class BrowserRestartStatusData:
    """Current browser container restart readiness, timers, and latest execution summary."""

    enabled: bool = field(default=True, metadata=OPT)
    interval_hours: int = field(default=8, metadata=OPT)
    fresh_login_on_restart: bool = field(default=False, metadata=OPT)
    restart_in_quiet_hours: bool = field(default=True, metadata=OPT)
    gate_probation_active: bool = field(default=False, metadata=OPT)
    boot_probation_active: bool = field(default=False, metadata=OPT)
    in_progress: bool = field(default=False, metadata=OPT)
    conditions: BrowserRestartConditionsPayload = field(default_factory=BrowserRestartConditionsPayload, metadata=OPT)
    all_conditions_hold: bool = field(default=False, metadata=OPT)
    manual_eligible: bool = field(default=False, metadata=OPT)
    scheduled_due: bool = field(default=False, metadata=OPT)
    scheduled_gap_eligible: bool = field(default=False, metadata=OPT)
    scheduled_ready: bool = field(default=False, metadata=OPT)
    priority_hold_active: bool = field(default=False, metadata=OPT)
    priority_hold_reason: str | None = field(default=None, metadata=OPT)
    standing_save_deferring: bool = field(default=False, metadata=OPT)
    standing_save: BrowserRestartStandingSavePayload = field(
        default_factory=BrowserRestartStandingSavePayload, metadata=OPT
    )
    standing_save_deadline_ts: float | None = field(default=None, metadata=OPT)
    paused: bool = field(default=False, metadata=OPT)
    boot_ts: float | None = field(default=None, metadata=OPT)
    timer_anchor_ts: float | None = field(default=None, metadata=OPT)
    nominal_due_ts: float | None = field(default=None, metadata=OPT)
    next_restart_ts: float | None = field(default=None, metadata=OPT)
    quiet_shifted: bool = field(default=False, metadata=OPT)
    quiet_note: str = field(default="", metadata=OPT)
    quiet_hours_active_now: bool = field(default=False, metadata=OPT)
    daily_schedule_preview: list[BrowserRestartScheduleSlotPayload] = field(default_factory=list, metadata=OPT)
    blockers: list[str] = field(default_factory=list, metadata=OPT)
    reason: str | None = field(default=None, metadata=OPT)
    last_restart_ts: float | None = field(default=None, metadata=OPT)
    last_attempt_ts: float | None = field(default=None, metadata=OPT)
    last_login_ts: float | None = field(default=None, metadata=OPT)
    session_age_seconds: float | None = field(default=None, metadata=OPT)
    last_result: str | None = field(default=None, metadata=OPT)
    last_reason: str | None = field(default=None, metadata=OPT)
    last_elapsed_seconds: float | None = field(default=None, metadata=OPT)
    last_pages_loaded: int = field(default=0, metadata=OPT)
    last_error: str | None = field(default=None, metadata=OPT)
