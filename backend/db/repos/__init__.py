"""Typed SQLAlchemy 2.0 ORM repositories for all 12 SpaceInvasion database table families."""

from __future__ import annotations

from backend.db.repos._hot_refresh import refresh_colony_candidates_hot, refresh_galaxy_sectors_hot
from backend.db.repos._planner_helpers import normalize_floors
from backend.db.repos._queue_matching import complete_matching_queue_item
from backend.db.repos.colonies import ColoniesRepository, ColonyCandidateHotInput
from backend.db.repos.galaxy import GalaxyRepository, GalaxySlotInput
from backend.db.repos.intel import IntelRepository, SpyReportInput, SpyTargetUpsertInput
from backend.db.repos.messages import GameMessageInput, MessagesRepository, RecycleReportInput
from backend.db.repos.notifications import (
    NotificationsRepository,
    format_notification_code,
    parse_notification_id,
)
from backend.db.repos.plan_eval import PLAN_EVAL_SAMPLE_SECONDS, PlanEvalRepository, plan_eval_bucket
from backend.db.repos.planner_runs import PlannerRunsRepository
from backend.db.repos.queue import ManualQueueRepository
from backend.db.repos.raids import BattleReportInput, RaidsRepository
from backend.db.repos.settings import SettingsRepository
from backend.db.repos.snapshots import (
    PlanetSnapshotInput,
    RankSnapshotInput,
    SnapshotsRepository,
    StateSnapshotInput,
)
from backend.db.repos.telemetry import TelemetryRepository, UniverseResearchMaxInput
from backend.db.repos.toplist import ToplistEntryInput, ToplistRepository

__all__ = [
    "PLAN_EVAL_SAMPLE_SECONDS",
    "BattleReportInput",
    "ColoniesRepository",
    "ColonyCandidateHotInput",
    "GalaxyRepository",
    "GalaxySlotInput",
    "GameMessageInput",
    "IntelRepository",
    "ManualQueueRepository",
    "MessagesRepository",
    "NotificationsRepository",
    "PlanEvalRepository",
    "PlanetSnapshotInput",
    "PlannerRunsRepository",
    "RaidsRepository",
    "RankSnapshotInput",
    "RecycleReportInput",
    "SettingsRepository",
    "SnapshotsRepository",
    "SpyReportInput",
    "SpyTargetUpsertInput",
    "StateSnapshotInput",
    "TelemetryRepository",
    "ToplistEntryInput",
    "ToplistRepository",
    "UniverseResearchMaxInput",
    "complete_matching_queue_item",
    "format_notification_code",
    "normalize_floors",
    "parse_notification_id",
    "plan_eval_bucket",
    "refresh_colony_candidates_hot",
    "refresh_galaxy_sectors_hot",
]
