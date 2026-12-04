"""Typed API payload dataclasses for `/health`, `/state`, `/dashboard`, and exported settings schema."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar, Literal

from backend.runtime.api.payloads._browser_restart import BrowserRestartStatusData as BrowserRestartStatusData
from backend.runtime.api.payloads._events import AdventCalendarStatusPayload
from backend.runtime.api.payloads._events import EventCalendarData as EventCalendarData
from backend.runtime.api.payloads._events import EventCalendarEntryData as EventCalendarEntryData
from backend.runtime.api.payloads._events import SpecialEventItem as SpecialEventItem
from backend.runtime.api.payloads._events import UniverseStatusData as UniverseStatusData
from backend.runtime.api.payloads._hostile_history import HostileAttackHistoryItem as HostileAttackHistoryItem
from backend.runtime.api.payloads._meta import OPT, JsonDict
from backend.runtime.api.payloads._settings_schema import SettingGroupSchemaPayload as SettingGroupSchemaPayload
from backend.runtime.api.payloads._settings_schema import SettingItemSchemaPayload as SettingItemSchemaPayload
from backend.runtime.api.payloads._settings_schema import SettingOptionPayload as SettingOptionPayload
from backend.runtime.api.payloads._settings_schema import SettingsSchemaPayload as SettingsSchemaPayload
from backend.runtime.api.payloads._starbases import PadReserveData as PadReserveData
from backend.runtime.api.payloads._starbases import PadReserveResourcesData as PadReserveResourcesData
from backend.runtime.api.payloads._starbases import StarbaseShipyardQueueData as StarbaseShipyardQueueData
from backend.runtime.api.payloads._starbases import StarbaseStatusData as StarbaseStatusData
from backend.runtime.api.payloads.alien import AlienStatusData
from backend.runtime.api.payloads.christmas import ChristmasEventStatusPayload
from backend.runtime.api.payloads.gate import GateLedgerEventData, GateProbationData
from backend.runtime.api.payloads.gold_shop import GoldShopStatusPayload
from backend.runtime.api.payloads.instances import InstanceMetaData
from backend.runtime.api.payloads.intel import UniverseResearchMaxRow
from backend.runtime.api.payloads.merchant import MerchantStatusData
from backend.runtime.api.payloads.planners import FieldConflictItem, PlannerJobsStatusPayload
from backend.runtime.api.payloads.research import ResearchQueueItemData, UrplasmaStatusData
from backend.runtime.api.payloads.space_pass import SpacePassStatusPayload
from backend.runtime.api.payloads.specialization import SpecializationStatusData
from backend.runtime.api.payloads.state import (
    BuildingResourceRequestItem,
    HourlyProductionPoint,
    LootRecycleBucket,
    LootRecycleSummary,
    NotificationsState,
    PlanetData,
    PlannedActionData,
    QueueJobData,
    StrategyConfigData,
)
from backend.runtime.api.payloads.statistics import GameStatisticsPayload, RaidStatsPayload, RaidTargetPayload
from backend.runtime.api.payloads.teleporter import TeleporterStatusData


@dataclass(frozen=True)
class HealthPayload:
    """Read-only bridge health & pacing status."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool = field(default=True, metadata=OPT)
    in_game: bool = field(default=False, metadata=OPT)
    debug_port_open: bool = field(default=False, metadata=OPT)
    debug_port: int = field(default=9222, metadata=OPT)
    rate_limited: bool = field(default=False, metadata=OPT)
    retry_after: float = field(default=0.0, metadata=OPT)
    action_batch_interval_seconds: int = field(default=120, metadata=OPT)
    remaining_hourly_actions: int = field(default=60, metadata=OPT)
    browser_restart_in_progress: bool = field(default=False, metadata=OPT)


@dataclass(frozen=True)
class OperatorAlertsStatusData:
    """Non-secret incoming webhook configuration and delivery status."""

    configured: bool = field(default=False, metadata=OPT)
    enabled: bool = field(default=True, metadata=OPT)
    active: bool = field(default=False, metadata=OPT)
    format: Literal["json", "ntfy"] | str = field(default="json", metadata=OPT)
    last_sent_ts: float | None = field(default=None, metadata=OPT)
    last_error: str | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class BotControlPayload:
    """Automation pause, mode override, and CAPTCHA gate state."""

    _ts_open_record: ClassVar[bool] = True

    paused: bool = field(default=False, metadata=OPT)
    mode_override: str | None = field(default=None, metadata=OPT)
    captcha_blocked: bool = field(default=False, metadata=OPT)
    captcha_message: str | None = field(default=None, metadata=OPT)
    universe_mismatch_blocked: bool = field(default=False, metadata=OPT)
    login_blocked: bool = field(default=False, metadata=OPT)
    login_message: str | None = field(default=None, metadata=OPT)
    resuming_from_gate: bool | None = field(default=None, metadata=OPT)
    resuming_started_ts: float | None = field(default=None, metadata=OPT)
    resuming_until_ts: float | None = field(default=None, metadata=OPT)
    last_gate_cleared_ts: float | None = field(default=None, metadata=OPT)
    seconds_since_gate_cleared: float | None = field(default=None, metadata=OPT)
    gate_probation: GateProbationData | None = field(default=None, metadata=OPT)
    space_pass_status: SpacePassStatusPayload | None = field(default=None, metadata=OPT)
    specialization: SpecializationStatusData | None = field(default=None, metadata=OPT)
    christmas_event: ChristmasEventStatusPayload | None = field(default=None, metadata=OPT)
    gold_shop: GoldShopStatusPayload | None = field(default=None, metadata=OPT)
    advent_calendar: AdventCalendarStatusPayload | None = field(default=None, metadata=OPT)
    alien_status: AlienStatusData | None = field(default=None, metadata=OPT)
    merchant_status: MerchantStatusData | None = field(default=None, metadata=OPT)
    teleporter: TeleporterStatusData | None = field(default=None, metadata=OPT)
    operator_alerts: OperatorAlertsStatusData | None = field(default=None, metadata=OPT)
    browser_restart_in_progress: bool = field(default=False, metadata=OPT)
    browser_restart: BrowserRestartStatusData | None = field(default=None, metadata=OPT)
    planet_switch_hold: JsonDict | None = field(default=None, metadata=OPT)
    planet_switch_blocked: bool = field(default=False, metadata=OPT)
    planet_switch_hold_until_ts: float | None = field(default=None, metadata=OPT)
    planet_switch_hold_until_utc_hhmm: str | None = field(default=None, metadata=OPT)
    planet_switch_hold_remaining_seconds: float | None = field(default=None, metadata=OPT)
    planet_switch_hold_message: str | None = field(default=None, metadata=OPT)


@dataclass(frozen=True)
class FleetAlertItem:
    """Incoming or active fleet alert indicator."""

    _ts_open_record: ClassVar[bool] = True

    hostile: bool = field(default=False, metadata=OPT)
    mission: str = field(default="ATTACK", metadata=OPT)
    raw_text: str = field(default="", metadata=OPT)
    target_coords: str = field(default="", metadata=OPT)
    target_name: str = field(default="", metadata=OPT)
    origin_coords: str = field(default="", metadata=OPT)
    origin_name: str = field(default="", metadata=OPT)
    attacker: str = field(default="", metadata=OPT)
    attacker_id: int | None = field(default=None, metadata=OPT)
    remaining_seconds: float | None = field(default=None, metadata=OPT)
    arrival_ts: float | None = field(default=None, metadata=OPT)
    ships_detail: str = field(default="", metadata=OPT)
    row_id: int | None = field(default=None, metadata=OPT)
    source: str = field(default="", metadata=OPT)


@dataclass(frozen=True)
class TutorialTaskItem:
    """Single tutorial objective row."""

    building_name: str = field(default="", metadata=OPT)
    description: str = field(default="", metadata=OPT)
    current: int = field(default=0, metadata=OPT)
    target: int = field(default=0, metadata=OPT)


@dataclass(frozen=True)
class TutorialState:
    """Active tutorial quest progress."""

    step: int = field(default=0, metadata=OPT)
    total_steps: int = field(default=0, metadata=OPT)
    reward_text: str = field(default="", metadata=OPT)
    can_complete: bool = field(default=False, metadata=OPT)
    tasks: list[TutorialTaskItem] = field(default_factory=list, metadata=OPT)


@dataclass(frozen=True)
class SpeedBonusTierItem:
    """Single tier row of the universe Speed-Up table."""

    max_spice_share_pct: float = field(default=0.0, metadata=OPT)
    factor: float = field(default=1.0, metadata=OPT)


@dataclass(frozen=True)
class SpeedBonusState:
    """Serialized header speed-bonus status block inside `GameStatePayload`."""

    active: bool | None = field(default=None, metadata=OPT)
    active_factor: float | None = field(default=None, metadata=OPT)
    active_until_text: str | None = field(default=None, metadata=OPT)
    active_until_ts: float | None = field(default=None, metadata=OPT)
    spice_first: int | None = field(default=None, metadata=OPT)
    spice_own: int | None = field(default=None, metadata=OPT)
    current_factor: float | None = field(default=None, metadata=OPT)
    points_goal: int | None = field(default=None, metadata=OPT)
    points_left: int | None = field(default=None, metadata=OPT)
    tiers: list[SpeedBonusTierItem] = field(default_factory=list, metadata=OPT)


@dataclass(frozen=True)
class GameStatePayload:
    """Serialized `GameState` embedded inside `/state` and `/dashboard`."""

    _ts_open_record: ClassVar[bool] = True

    universe_id: int = field(default=0, metadata=OPT)
    user_id: int = field(default=0, metadata=OPT)
    nickname: str = field(default="", metadata=OPT)
    timestamp: float = field(default=0.0, metadata=OPT)
    speedup_factor: float = field(default=1.0, metadata=OPT)
    speed_bonus: SpeedBonusState | None = field(default=None, metadata=OPT)
    active_planet_id: int = field(default=0, metadata=OPT)
    planets: list[PlanetData] = field(default_factory=list, metadata=OPT)
    researches: dict[str, int] = field(default_factory=dict, metadata=OPT)
    research_names: dict[str, str] = field(default_factory=dict, metadata=OPT)
    active_queues: list[QueueJobData] = field(default_factory=list, metadata=OPT)
    fleet_alerts: list[FleetAlertItem] = field(default_factory=list, metadata=OPT)
    tutorial: TutorialState | None = field(default=None, metadata=OPT)
    raid_stats: RaidStatsPayload | None = field(default=None, metadata=OPT)
    raid_targets: list[RaidTargetPayload] = field(default_factory=list, metadata=OPT)


@dataclass(frozen=True)
class PlanetGoalEntry:
    """Target building levels and specialization for a single colony."""

    planet_id: int = field(default=0, metadata=OPT)
    coords: str = field(default="", metadata=OPT)
    specialization: str = field(default="", metadata=OPT)
    goals: dict[str, int] = field(default_factory=dict, metadata=OPT)


@dataclass(frozen=True)
class ConfigOptimizerGoalsPayload:
    """Indexed per-planet building goals from the active Config Optimizer run."""

    run_id: int | None = field(default=None, metadata=OPT)
    updated_ts: float = field(default=0.0, metadata=OPT)
    by_planet_id: dict[str, PlanetGoalEntry] = field(default_factory=dict, metadata=OPT)
    by_coords: dict[str, PlanetGoalEntry] = field(default_factory=dict, metadata=OPT)


@dataclass(frozen=True)
class PodmanStatusPayload:
    """Optional container runtime status for PostgreSQL backend."""

    runtime: str = field(default="", metadata=OPT)
    container_name: str = field(default="", metadata=OPT)
    container_running: bool = field(default=False, metadata=OPT)
    container_status: str = field(default="", metadata=OPT)


@dataclass(frozen=True)
class DbBackendPayload:
    """Database backend health and target diagnostic payload."""

    _ts_open_record: ClassVar[bool] = True

    backend: Literal["postgres", "sqlite"] | str = field(default="postgres", metadata=OPT)
    target: str = field(default="", metadata=OPT)
    selection_source: str = field(default="", metadata=OPT)
    container_mode: bool = field(default=False, metadata=OPT)
    postgres_target: str = field(default="", metadata=OPT)
    sqlite_target: str = field(default="", metadata=OPT)
    sqlite_exists: bool = field(default=False, metadata=OPT)
    sqlite_size_bytes: int = field(default=0, metadata=OPT)
    postgres_reachable: bool = field(default=False, metadata=OPT)
    postgres_latency_ms: float = field(default=0.0, metadata=OPT)
    postgres_server: str = field(default="", metadata=OPT)
    podman: PodmanStatusPayload = field(default_factory=PodmanStatusPayload, metadata=OPT)


@dataclass(frozen=True)
class GalaxySweepPayload:
    """Live 2-phase galaxy sweep cursor and progress counters."""

    _ts_open_record: ClassVar[bool] = True

    cursor_galaxy: int = field(default=1, metadata=OPT)
    cursor_system: int = field(default=1, metadata=OPT)
    active_sweep_mode: str = field(default="", metadata=OPT)
    last_sweep_mode: str = field(default="", metadata=OPT)
    home_galaxy: int = field(default=1, metadata=OPT)
    home_cursor_system: int = field(default=1, metadata=OPT)
    home_pages_done: int = field(default=0, metadata=OPT)
    home_cycle_started_ts: float = field(default=0.0, metadata=OPT)
    home_manual_active: bool = field(default=False, metadata=OPT)
    last_home_sweep_ts: float = field(default=0.0, metadata=OPT)
    next_home_sweep_due_ts: float = field(default=0.0, metadata=OPT)
    last_strategic_sweep_ts: float = field(default=0.0, metadata=OPT)
    next_strategic_sweep_due_ts: float = field(default=0.0, metadata=OPT)
    universe_cursor_galaxy: int = field(default=1, metadata=OPT)
    universe_cursor_system: int = field(default=1, metadata=OPT)
    universe_pages_done: int = field(default=0, metadata=OPT)
    universe_total_pages: int = field(default=5600, metadata=OPT)
    universe_manual_active: bool = field(default=False, metadata=OPT)
    next_universe_sweep_due_ts: float = field(default=0.0, metadata=OPT)
    scan_phase: str = field(default="", metadata=OPT)
    selection_mode: str = field(default="", metadata=OPT)
    explored_systems: int = field(default=0, metadata=OPT)
    unscanned_systems: int = field(default=0, metadata=OPT)
    total_systems: int = field(default=0, metadata=OPT)
    coverage_pct: float = field(default=0.0, metadata=OPT)
    universe_explored_systems: int = field(default=0, metadata=OPT)
    universe_total_systems: int = field(default=0, metadata=OPT)
    universe_coverage_pct: float = field(default=0.0, metadata=OPT)
    refresh_pct: int = field(default=0, metadata=OPT)
    discovery_pct: int = field(default=0, metadata=OPT)
    exploratory_count: int = field(default=0, metadata=OPT)
    refresh_count: int = field(default=0, metadata=OPT)
    scan_galaxies: list[int] = field(default_factory=list, metadata=OPT)
    in_progress: bool = field(default=False, metadata=OPT)


@dataclass(frozen=True)
class CommanderFlowData:
    """Rolling 24h Commander throughput, raid ready-to-launch wait, sweep deferral, and live wake telemetry."""

    actions_per_hour: float = field(default=0.0, metadata=OPT)
    raids_per_hour: float = field(default=0.0, metadata=OPT)
    actions_24h: int = field(default=0, metadata=OPT)
    raids_24h: int = field(default=0, metadata=OPT)
    running_hours_24h: float = field(default=0.0, metadata=OPT)
    raid_wait_median_minutes: float | None = field(default=None, metadata=OPT)
    raid_wait_p90_minutes: float | None = field(default=None, metadata=OPT)
    raid_wait_samples: int = field(default=0, metadata=OPT)
    sweep_deferred_ticks_24h: int = field(default=0, metadata=OPT)
    galaxy_views_since_gate: int = field(default=0, metadata=OPT)
    current_wake_seconds: float | None = field(default=None, metadata=OPT)
    current_wake_reason: str = field(default="", metadata=OPT)
    quiet_hours_active: bool = field(default=False, metadata=OPT)
    quiet_hours_utc: str = field(default="", metadata=OPT)


@dataclass(frozen=True)
class DashboardPayload:
    """Primary `/dashboard` aggregate envelope served to the Operator Console."""

    _ts_open_record: ClassVar[bool] = True

    ok: bool = field(default=True, metadata=OPT)
    code_version: str | None = field(default=None, metadata=OPT)
    css_version: str | None = field(default=None, metadata=OPT)
    server_boot_id: str | None = field(default=None, metadata=OPT)
    planner_mode: str = field(default="priority", metadata=OPT)
    effective_planner_mode: str = field(default="priority", metadata=OPT)
    fallback_reason: str | None = field(default=None, metadata=OPT)
    colonies_owned: int = field(default=0, metadata=OPT)
    max_planets: int = field(default=11, metadata=OPT)
    live_ai_unlocked: bool = field(default=False, metadata=OPT)
    pending_field_conflicts: list[FieldConflictItem] = field(default_factory=list, metadata=OPT)
    planner_jobs_status: PlannerJobsStatusPayload | None = field(default=None, metadata=OPT)
    planner_status: PlannerJobsStatusPayload | None = field(default=None, metadata=OPT)
    ai_planner_summary: JsonDict | None = field(default=None, metadata=OPT)
    health: HealthPayload = field(default_factory=HealthPayload, metadata=OPT)
    bot_control: BotControlPayload = field(default_factory=BotControlPayload, metadata=OPT)
    state: GameStatePayload = field(default_factory=GameStatePayload, metadata=OPT)
    config: StrategyConfigData = field(default_factory=StrategyConfigData, metadata=OPT)
    plan: list[PlannedActionData] = field(default_factory=list, metadata=OPT)
    building_resource_requests: list[BuildingResourceRequestItem] = field(default_factory=list, metadata=OPT)
    custom_planet_names: dict[str, str] = field(default_factory=dict, metadata=OPT)
    hourly_production_history: list[HourlyProductionPoint] = field(default_factory=list, metadata=OPT)
    current_hourly_production: HourlyProductionPoint | None = field(default=None, metadata=OPT)
    loot_recycle_history: list[LootRecycleBucket] = field(default_factory=list, metadata=OPT)
    loot_recycle_summary: LootRecycleSummary | None = field(default=None, metadata=OPT)
    manual_queue: list[JsonDict] = field(default_factory=list, metadata=OPT)
    buildings_eta: JsonDict | None = field(default=None, metadata=OPT)
    planet_economies: dict[str, JsonDict] | None = field(default=None, metadata=OPT)
    furnace_toggles_24h: dict[str, int] = field(default_factory=dict, metadata=OPT)
    commander_flow: CommanderFlowData | None = field(default=None, metadata=OPT)
    combat: JsonDict | None = field(default=None, metadata=OPT)
    ranking: JsonDict | None = field(default=None, metadata=OPT)
    action_graph: JsonDict | None = field(default=None, metadata=OPT)
    optimizer_summary: JsonDict | None = field(default=None, metadata=OPT)
    config_optimizer_goals: ConfigOptimizerGoalsPayload | None = field(default=None, metadata=OPT)
    novnc_url: str | None = field(default=None, metadata=OPT)
    db_summary: JsonDict | None = field(default=None, metadata=OPT)
    db_backend: DbBackendPayload | None = field(default=None, metadata=OPT)
    game_statistics: GameStatisticsPayload | None = field(default=None, metadata=OPT)
    galaxy_sweep: GalaxySweepPayload | None = field(default=None, metadata=OPT)
    building_upgrades: JsonDict | None = field(default=None, metadata=OPT)
    synth_status: JsonDict | None = field(default=None, metadata=OPT)
    universe_status: UniverseStatusData = field(default_factory=UniverseStatusData, metadata=OPT)
    urplasma: UrplasmaStatusData = field(default_factory=UrplasmaStatusData, metadata=OPT)
    research_queue: list[ResearchQueueItemData] = field(default_factory=list, metadata=OPT)
    alien_status: AlienStatusData = field(default_factory=AlienStatusData, metadata=OPT)
    merchant_status: MerchantStatusData = field(default_factory=MerchantStatusData, metadata=OPT)
    starbases: StarbaseStatusData = field(default_factory=StarbaseStatusData, metadata=OPT)
    pad_reserve: PadReserveData | None = field(default=None, metadata=OPT)
    space_pass_status: SpacePassStatusPayload | None = field(default=None, metadata=OPT)
    specialization: SpecializationStatusData | None = field(default=None, metadata=OPT)
    christmas_event: ChristmasEventStatusPayload | None = field(default=None, metadata=OPT)
    advent_calendar: AdventCalendarStatusPayload | None = field(default=None, metadata=OPT)
    gold_shop: GoldShopStatusPayload | None = field(default=None, metadata=OPT)
    teleporter: TeleporterStatusData = field(default_factory=TeleporterStatusData, metadata=OPT)
    operator_alerts: OperatorAlertsStatusData | None = field(default=None, metadata=OPT)
    browser_restart: BrowserRestartStatusData | None = field(default=None, metadata=OPT)
    latest_gate: GateLedgerEventData | None = field(default=None, metadata=OPT)
    hostile_attack_history: list[HostileAttackHistoryItem] = field(default_factory=list, metadata=OPT)
    universe_research_max: list[UniverseResearchMaxRow] = field(default_factory=list, metadata=OPT)
    notifications: NotificationsState = field(
        default_factory=lambda: NotificationsState(unread_count=0, items=[]),
        metadata=OPT,
    )
    instance_meta: InstanceMetaData | None = field(default=None, metadata=OPT)
    delta: bool = field(default=False, metadata=OPT)
    snapshot_generation: int | None = field(default=None, metadata=OPT)
    published_at: float | None = field(default=None, metadata=OPT)
    section_versions: dict[str, str] = field(default_factory=dict, metadata=OPT)
    unchanged_sections: list[str] = field(default_factory=list, metadata=OPT)
    hourly_production_mode: Literal["full", "delta"] | str | None = field(default=None, metadata=OPT)
    loot_recycle_mode: Literal["full", "delta"] | str | None = field(default=None, metadata=OPT)
    loot_recycle_hourly: list[LootRecycleBucket] = field(default_factory=list, metadata=OPT)
    latest_minute_bucket: int | None = field(default=None, metadata=OPT)
    latest_loot_hour: int | None = field(default=None, metadata=OPT)
    ui_meta: JsonDict | None = field(default=None, metadata=OPT)
