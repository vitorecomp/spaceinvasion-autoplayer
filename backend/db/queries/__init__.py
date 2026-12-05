"""Set-based SQLAlchemy `select()` read queries returning typed DTO rows."""

from __future__ import annotations

from backend.db.queries._bash_queries import query_reconciled_raids_for_bash
from backend.db.queries._commander_flow_queries import (
    EVENT_SWEEP_DEFERRED_TICK,
    query_commander_flow_metrics,
    query_galaxy_scan_count_since,
    query_recent_own_battle_debris_systems,
)
from backend.db.queries._debris_reads import (
    DebrisCandidateRow,
    query_active_debris_candidates,
    query_spy_targets_by_coords,
)
from backend.db.queries._furnace_queries import (
    query_furnace_toggles_24h,
    query_last_throttle_events,
    query_last_throttle_timestamps,
)
from backend.db.queries._hub_event_inflows import query_hub_event_inflows_hourly
from backend.db.queries._open_price import query_open_price_economics
from backend.db.queries._page_cost import query_inactive_refresh_pages_24h
from backend.db.queries._spacia_refill import query_spacia_refill_rph_by_coords
from backend.db.queries._spy_hygiene import (
    query_raids_24h_count,
    query_recent_spy_launches,
    query_spy_hygiene_state,
)
from backend.db.queries.colonies import (
    ColonyAttemptCoordSummary,
    ColonyAttemptsSummary,
    query_colony_attempts_summary,
    query_colony_candidates,
)
from backend.db.queries.dashboard import (
    GAME_REQUIRED_TABLES,
    HISTORY_TABLES,
    HOT_TABLES,
    TABLE_TIER_BY_NAME,
    query_config_optimizer_goals,
    query_dashboard_time_series,
    query_db_summary,
    query_db_verify,
)
from backend.db.queries.furnace_duty import (
    FurnaceDutySample,
    FurnaceDutySummary,
    compute_realized_furnace_duty,
    query_realized_furnace_duty,
)
from backend.db.queries.galaxy import query_galaxy_coverage, query_galaxy_sector_intel
from backend.db.queries.galaxy_detailed import query_galaxy_sector_intel_detailed
from backend.db.queries.gateway_reads import (
    query_active_blocked_targets,
    query_active_debris_targets_raw,
    query_battle_debris_fallbacks,
    query_executed_escape_actions,
    query_executed_transport_actions,
    query_latest_assistant_pack_claim_info,
    query_latest_assistant_pack_claim_ts,
    query_latest_own_researches_and_nick,
    query_latest_runtime_event,
    query_needs_loot_recycle_backfill,
    query_recent_executed_action_kinds,
    query_recent_raids_for_bash,
    query_recycle_debris_candidates,
    query_spy_fleet_opens_since,
    query_spy_research_observations,
    query_state_snapshot_stamp,
)
from backend.db.queries.hub_ledger import (
    HubCargoFlightEvent,
    HubShipInflowHour,
    HubShipInflowSeries,
    HubShipOrderEvent,
    HubStockPoint,
    build_hub_ship_inflow_hours,
    query_hub_ledger,
    query_hub_ship_inflow_hourly,
    resolve_hub_planet,
)
from backend.db.queries.intel import (
    query_active_debris_targets,
    query_discovery_refusal_state,
    query_planner_raid_targets,
    query_spy_budget_24h,
    query_spy_targets,
)
from backend.db.queries.raid_risk import (
    TargetRaidRisk,
    query_stage0_inactive_systems,
    query_target_raid_risks,
    query_target_spy_intel_flags,
)
from backend.db.queries.raids import query_bash_window, query_raid_stats
from backend.db.queries.rank_watch import (
    query_rank_history_daily,
    query_rank_watch_own_window,
    query_toplist_watch_rows,
)
from backend.db.queries.ship_ledger import build_empty_ship_ledger, query_ship_ledger
from backend.db.queries.startup_repair import (
    SPY_TARGETS_REPAIR_META_KEY,
    GameMessageBackfillRow,
    GameMessageBackfillUpdate,
    SpyBackfillUpdate,
    apply_game_message_backfill,
    format_backfill_json,
    load_game_messages_for_backfill,
    rebuild_hot_tables_sql,
    repair_spy_targets_sql,
)
from backend.db.queries.telemetry_summary import (
    query_full_history_summary,
    query_per_target_raid_stats,
    query_raid_stats_detailed,
)
from backend.db.queries.universe_stamp import query_newest_snapshot_universe

__all__ = [
    "SPY_TARGETS_REPAIR_META_KEY",
    "ColonyAttemptCoordSummary",
    "ColonyAttemptsSummary",
    "DebrisCandidateRow",
    "EVENT_SWEEP_DEFERRED_TICK",
    "FurnaceDutySample",
    "FurnaceDutySummary",
    "GAME_REQUIRED_TABLES",
    "GameMessageBackfillRow",
    "GameMessageBackfillUpdate",
    "HISTORY_TABLES",
    "HOT_TABLES",
    "HubCargoFlightEvent",
    "HubShipInflowHour",
    "HubShipInflowSeries",
    "HubShipOrderEvent",
    "HubStockPoint",
    "SpyBackfillUpdate",
    "TABLE_TIER_BY_NAME",
    "TargetRaidRisk",
    "apply_game_message_backfill",
    "build_empty_ship_ledger",
    "build_hub_ship_inflow_hours",
    "compute_realized_furnace_duty",
    "format_backfill_json",
    "load_game_messages_for_backfill",
    "query_active_blocked_targets",
    "query_active_debris_candidates",
    "query_active_debris_targets",
    "query_active_debris_targets_raw",
    "query_bash_window",
    "query_battle_debris_fallbacks",
    "query_colony_attempts_summary",
    "query_colony_candidates",
    "query_commander_flow_metrics",
    "query_config_optimizer_goals",
    "query_dashboard_time_series",
    "query_db_summary",
    "query_db_verify",
    "query_discovery_refusal_state",
    "query_executed_escape_actions",
    "query_executed_transport_actions",
    "query_full_history_summary",
    "query_furnace_toggles_24h",
    "query_galaxy_coverage",
    "query_galaxy_scan_count_since",
    "query_galaxy_sector_intel",
    "query_galaxy_sector_intel_detailed",
    "query_hub_event_inflows_hourly",
    "query_hub_ledger",
    "query_hub_ship_inflow_hourly",
    "query_inactive_refresh_pages_24h",
    "query_last_throttle_events",
    "query_last_throttle_timestamps",
    "query_latest_assistant_pack_claim_info",
    "query_latest_assistant_pack_claim_ts",
    "query_latest_own_researches_and_nick",
    "query_latest_runtime_event",
    "query_needs_loot_recycle_backfill",
    "query_newest_snapshot_universe",
    "query_open_price_economics",
    "query_per_target_raid_stats",
    "query_planner_raid_targets",
    "query_raid_stats",
    "query_raid_stats_detailed",
    "query_raids_24h_count",
    "query_rank_history_daily",
    "query_rank_watch_own_window",
    "query_realized_furnace_duty",
    "query_recent_executed_action_kinds",
    "query_recent_own_battle_debris_systems",
    "query_recent_raids_for_bash",
    "query_recent_spy_launches",
    "query_reconciled_raids_for_bash",
    "query_recycle_debris_candidates",
    "query_ship_ledger",
    "query_spacia_refill_rph_by_coords",
    "query_spy_budget_24h",
    "query_spy_fleet_opens_since",
    "query_spy_hygiene_state",
    "query_spy_research_observations",
    "query_spy_targets",
    "query_spy_targets_by_coords",
    "query_stage0_inactive_systems",
    "query_state_snapshot_stamp",
    "query_target_raid_risks",
    "query_target_spy_intel_flags",
    "query_toplist_watch_rows",
    "rebuild_hot_tables_sql",
    "repair_spy_targets_sql",
    "resolve_hub_planet",
]
