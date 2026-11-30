"""Plan evaluation samples and runtime lifecycle events mixin for `RuntimeDatabaseGateway`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import time

from sqlalchemy.exc import SQLAlchemyError

from backend.core import catalog as game_data
from backend.core.event_income_horizon import EventIncomeWindow
from backend.db.queries import (
    query_commander_flow_metrics,
    query_discovery_refusal_state,
    query_executed_escape_actions,
    query_galaxy_scan_count_since,
    query_hub_event_inflows_hourly,
    query_hub_ship_inflow_hourly,
    query_latest_runtime_event,
    query_realized_furnace_duty,
    query_recent_own_battle_debris_systems,
)
from backend.db.queries.furnace_duty import FurnaceDutySummary
from backend.db.queries.hub_ledger import HubShipInflowSeries
from backend.runtime.bridge._db_gateway_common import _clean_str, _GatewayCore, _loads_dict, _loads_list

_LOGGER = logging.getLogger(__name__)
_NON_TELEMETRY_RUNTIME_EVENTS: frozenset[str] = frozenset(
    {
        "api_boot",
        "api_shutdown",
        "auto_handoff",
        "bounded_wait_timeout",
        "lock_hold_long",
        "runtime_stats",
        "runtime_stats_sample",
    }
)


class _PlanEvalGatewayMixin(_GatewayCore):
    """Append-only telemetry a plan is judged on afterwards: periodic samples and lifecycle events."""

    def record_plan_eval_sample(
        self,
        sample: Mapping[str, object],
        *,
        planner_mode: str = "",
        adaptive_execution: bool = False,
        plan_run_id: int | None = None,
        ts: float | None = None,
    ) -> bool:
        """Store one plan evaluation sample (at most one per 5-minute bucket); never raises on a database fault."""
        totals = sample.get("totals")
        empire = sample.get("empire")
        colonies = sample.get("colonies")
        rows: list[Mapping[str, object]] = (
            [c for c in colonies if isinstance(c, Mapping)]
            if isinstance(colonies, Sequence) and not isinstance(colonies, (str, bytes))
            else []
        )
        try:
            with self._store.repositories() as repos:
                _rec, inserted = repos.plan_eval.record_sample(
                    planner_mode=planner_mode,
                    adaptive_execution=adaptive_execution,
                    plan_run_id=plan_run_id,
                    totals=totals if isinstance(totals, Mapping) else {},
                    empire=empire if isinstance(empire, Mapping) else {},
                    colonies=rows,
                    ts=ts,
                )
                self._record_tx_own_xids(repos)
        except SQLAlchemyError:
            _LOGGER.warning("Plan evaluation sample was not stored", exc_info=True)
            return False
        if inserted:
            self._bump_change(telemetry=True, raid_targets=False)
        return inserted

    def record_runtime_event(
        self,
        kind: str,
        *,
        source: str = "bridge",
        message: str = "",
        details: Mapping[str, object] | None = None,
        plan_run_id: int | None = None,
        ts: float | None = None,
    ) -> bool:
        """Append one lifecycle event (boot, pause, resume, anti-bot gate); never raises on a database fault."""
        try:
            with self._store.repositories() as repos:
                repos.plan_eval.record_event(
                    kind, source=source, message=message, details=details, plan_run_id=plan_run_id, ts=ts
                )
                self._record_tx_own_xids(repos)
        except (SQLAlchemyError, ValueError):
            _LOGGER.warning("Runtime event %r was not stored", kind, exc_info=True)
            return False
        is_tel = str(kind or "").strip() not in _NON_TELEMETRY_RUNTIME_EVENTS
        if is_tel:
            self._bump_change(telemetry=True, raid_targets=False)
        return True

    def get_plan_eval_samples(
        self,
        *,
        since_ts: float | None = None,
        until_ts: float | None = None,
        limit: int = 2000,
    ) -> list[dict[str, object]]:
        """Return plan evaluation samples in `[since_ts, until_ts)`, oldest first."""
        with self._store.repositories() as repos:
            rows = repos.plan_eval.list_samples(since_ts=since_ts, until_ts=until_ts, limit=limit)
        return [
            {
                "sample_bucket": game_data.cap_json_int(rec.sample_bucket),
                "ts": rec.ts,
                "planner_mode": _clean_str(rec.planner_mode),
                "adaptive_execution": rec.adaptive_execution,
                "plan_run_id": game_data.cap_json_int(rec.plan_run_id) if rec.plan_run_id is not None else None,
                "total_colonies": game_data.cap_json_int(rec.total_colonies),
                "active_builders": game_data.cap_json_int(rec.active_builders),
                "idle_with_affordable": game_data.cap_json_int(rec.idle_with_affordable),
                "furnaces_on": game_data.cap_json_int(rec.furnaces_on),
                "furnace_capacity_per_hour": rec.furnace_capacity_per_hour,
                "metal_per_hour": rec.metal_per_hour,
                "stock_total": rec.stock_total,
                "lost_per_hour": rec.lost_per_hour,
                "empire": _loads_dict(rec.empire_json),
                "colonies": _loads_list(rec.colonies_json),
            }
            for rec in rows
        ]

    def get_runtime_events(
        self,
        *,
        since_ts: float | None = None,
        until_ts: float | None = None,
        kinds: Sequence[str] = (),
        limit: int = 500,
    ) -> list[dict[str, object]]:
        """Return lifecycle events in `[since_ts, until_ts)`, oldest first."""
        with self._store.repositories() as repos:
            rows = repos.plan_eval.list_events(since_ts=since_ts, until_ts=until_ts, kinds=kinds, limit=limit)
        return [
            {
                "id": game_data.cap_json_int(rec.id),
                "ts": rec.ts,
                "kind": _clean_str(rec.kind),
                "source": _clean_str(rec.source),
                "plan_run_id": game_data.cap_json_int(rec.plan_run_id) if rec.plan_run_id is not None else None,
                "message": _clean_str(rec.message),
                "details": _loads_dict(rec.details_json),
            }
            for rec in rows
        ]

    def get_latest_runtime_event(self, *, kinds: Sequence[str] = ()) -> dict[str, object] | None:
        """Return the newest `runtime_events` row matching `kinds`, or `None`."""
        with self._store.session() as session:
            return query_latest_runtime_event(session, kinds=kinds)

    def get_recent_own_battle_debris_systems(self, *, since_ts: float) -> set[tuple[int, int]]:
        """Return `(galaxy, system)` pairs whose only fresh debris comes from our own recent battle reports."""
        with self._store.session() as session:
            return query_recent_own_battle_debris_systems(session, since_ts=since_ts)

    def get_commander_flow_metrics(
        self,
        *,
        now_ts: float | None = None,
        window_seconds: float = 86_400.0,
    ) -> dict[str, object]:
        """Compute rolling 24h Commander throughput, raid ready-to-launch wait, and sweep deferrals."""
        eff_now = float(now_ts) if now_ts is not None else time.time()
        with self._store.session() as session:
            return query_commander_flow_metrics(session, now_ts=eff_now, window_seconds=window_seconds)

    def count_galaxy_scans_since(self, *, since_ts: float) -> int:
        """Count `galaxy_scan_history` rows recorded strictly after `since_ts`."""
        with self._store.session() as session:
            return query_galaxy_scan_count_since(session, since_ts=since_ts)

    def get_discovery_refusal_state(self, *, now_ts: float | None = None) -> dict[str, object]:
        """Return current-UTC-hour consecutive `"can't be attacked"` discovery refusal breaker state."""
        eff_now = float(now_ts) if now_ts is not None else time.time()
        with self._store.session() as session:
            return query_discovery_refusal_state(session, now=eff_now)

    def get_executed_escape_actions(
        self,
        *,
        since_ts: float,
        until_ts: float | None = None,
        limit: int = 40,
    ) -> list[dict[str, object]]:
        """Return recent executed live `ESCAPE_FLIGHT` records (newest first) for loss-alert context."""
        with self._store.session() as session:
            rows = query_executed_escape_actions(session, since_ts=since_ts, until_ts=until_ts, limit=limit)
        return [
            {
                "id": game_data.cap_json_int(r.id),
                "ts": r.ts,
                "priority": _clean_str(r.priority, 16),
                "planet_id": game_data.cap_json_int(r.planet_id) if r.planet_id is not None else None,
                "planet_coords": _clean_str(r.planet_coords, 32),
                "target_name": _clean_str(r.target_name, 120),
                "reason": _clean_str(r.reason, 300),
                "message": _clean_str(r.message, 300),
            }
            for r in rows
        ]

    def get_hub_ship_inflow(self, *, hub_planet_id: int, since_ts: float, until_ts: float) -> HubShipInflowSeries:
        """Return the hub's hourly realized net-for-ships inflow series (in-flight cargo counted as stock)."""
        with self._read_session() as session:
            return query_hub_ship_inflow_hourly(
                session, since_ts=since_ts, until_ts=until_ts, bucket_seconds=3600, hub_planet_id=hub_planet_id
            )

    def get_hub_event_inflows(
        self,
        *,
        hub_planet_id: int,
        since_ts: float,
        until_ts: float,
        windows: Sequence[EventIncomeWindow],
    ) -> dict[int, list[dict[str, object]]]:
        """Return per-hour hub event-class inflow components keyed by bucket end for `value-plan`."""
        with self._read_session() as session:
            return query_hub_event_inflows_hourly(
                session,
                hub_planet_id=hub_planet_id,
                since_ts=since_ts,
                until_ts=until_ts,
                windows=windows,
                bucket_seconds=3600,
            )

    def get_realized_furnace_duty(
        self, *, since_ts: float, until_ts: float, half_life_hours: float = 72.0, speedup_factor: float = 1.0
    ) -> FurnaceDutySummary:
        """Return capacity-weighted EWMA realized Blast furnace duty across normal planets."""
        with self._read_session() as session:
            return query_realized_furnace_duty(
                session,
                since_ts=since_ts,
                until_ts=until_ts,
                half_life_hours=half_life_hours,
                speedup_factor=speedup_factor,
            )


__all__ = ["_PlanEvalGatewayMixin"]
