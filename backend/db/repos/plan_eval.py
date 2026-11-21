"""SQLAlchemy 2.0 ORM repository for plan evaluation samples and runtime lifecycle events."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from backend.db.dto.plan_eval import PlanEvalSampleRecord, RuntimeEventRecord
from backend.db.models import PlanEvalSample, RuntimeEvent
from backend.db.repos._helpers import (
    clamp_int64,
    clamp_limit,
    dumps_json,
    round_ts,
    sanitize_text,
    to_float,
    to_int,
    to_opt_int,
)

PLAN_EVAL_SAMPLE_SECONDS: int = 300
_MAX_KIND_LEN: int = 64
_MAX_SOURCE_LEN: int = 64
_MAX_MESSAGE_LEN: int = 500


def plan_eval_bucket(ts: float, *, bucket_seconds: int = PLAN_EVAL_SAMPLE_SECONDS) -> int:
    """Return the start of the sample bucket that holds epoch time `ts`."""
    width = max(1, int(bucket_seconds))
    return int(ts // width) * width


def _sample_to_dto(row: PlanEvalSample) -> PlanEvalSampleRecord:
    return PlanEvalSampleRecord(
        id=row.id,
        sample_bucket=to_int(row.sample_bucket, 0),
        ts=round(to_float(row.ts, 0.0), 3),
        planner_mode=row.planner_mode,
        adaptive_execution=bool(row.adaptive_execution),
        plan_run_id=to_opt_int(row.plan_run_id),
        total_colonies=max(0, to_int(row.total_colonies, 0)),
        active_builders=max(0, to_int(row.active_builders, 0)),
        idle_with_affordable=max(0, to_int(row.idle_with_affordable, 0)),
        furnaces_on=max(0, to_int(row.furnaces_on, 0)),
        furnace_capacity_per_hour=round(to_float(row.furnace_capacity_per_hour, 0.0), 1),
        metal_per_hour=round(to_float(row.metal_per_hour, 0.0), 1),
        stock_total=round(to_float(row.stock_total, 0.0), 1),
        lost_per_hour=round(to_float(row.lost_per_hour, 0.0), 1),
        empire_json=row.empire_json,
        colonies_json=row.colonies_json,
    )


def _event_to_dto(row: RuntimeEvent) -> RuntimeEventRecord:
    return RuntimeEventRecord(
        id=row.id,
        ts=round(to_float(row.ts, 0.0), 3),
        kind=row.kind,
        source=row.source,
        plan_run_id=to_opt_int(row.plan_run_id),
        message=row.message,
        details_json=row.details_json,
    )


def _nonneg_int(raw: object) -> int:
    return clamp_int64(max(0, to_int(raw, 0)))


def _nonneg_float(raw: object) -> float:
    return round(max(0.0, to_float(raw, 0.0)), 1)


class PlanEvalRepository:
    """Append-only writes and time-window reads over `plan_eval_samples` and `runtime_events`."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def record_sample(
        self,
        *,
        planner_mode: str = "",
        adaptive_execution: bool = False,
        plan_run_id: int | None = None,
        totals: Mapping[str, object] | None = None,
        empire: Mapping[str, object] | None = None,
        colonies: Sequence[Mapping[str, object]] = (),
        ts: float | None = None,
        bucket_seconds: int = PLAN_EVAL_SAMPLE_SECONDS,
    ) -> tuple[PlanEvalSampleRecord | None, bool]:
        """Insert at most one sample per bucket (`ON CONFLICT DO NOTHING`); returns `(row, inserted)`."""
        eff_now = round_ts(ts)
        tot = totals or {}
        ins = (
            pg_insert(PlanEvalSample)
            .values(
                sample_bucket=plan_eval_bucket(eff_now, bucket_seconds=bucket_seconds),
                ts=eff_now,
                planner_mode=sanitize_text(planner_mode, _MAX_SOURCE_LEN),
                adaptive_execution=1 if adaptive_execution else 0,
                plan_run_id=clamp_int64(int(plan_run_id)) if plan_run_id is not None else None,
                total_colonies=_nonneg_int(tot.get("total_colonies")),
                active_builders=_nonneg_int(tot.get("active_builders")),
                idle_with_affordable=_nonneg_int(tot.get("idle_with_affordable")),
                furnaces_on=_nonneg_int(tot.get("furnaces_on")),
                furnace_capacity_per_hour=_nonneg_float(tot.get("furnace_capacity_per_hour")),
                metal_per_hour=_nonneg_float(tot.get("metal_per_hour")),
                stock_total=_nonneg_float(tot.get("stock_total")),
                lost_per_hour=_nonneg_float(tot.get("lost_per_hour")),
                empire_json=dumps_json(dict(empire or {})),
                colonies_json=dumps_json([dict(c) for c in colonies]),
            )
            .on_conflict_do_nothing(index_elements=[PlanEvalSample.sample_bucket])
            .returning(PlanEvalSample)
        )
        inserted_row = self._session.execute(ins).scalar_one_or_none()
        if inserted_row is None:
            return None, False
        return _sample_to_dto(inserted_row), True

    def list_samples(
        self,
        *,
        since_ts: float | None = None,
        until_ts: float | None = None,
        limit: int = 2000,
    ) -> tuple[PlanEvalSampleRecord, ...]:
        """Return samples in `[since_ts, until_ts)` oldest first (the newest `limit` of them)."""
        stmt = select(PlanEvalSample)
        if since_ts is not None:
            stmt = stmt.where(PlanEvalSample.ts >= to_float(since_ts, 0.0))
        if until_ts is not None:
            stmt = stmt.where(PlanEvalSample.ts < to_float(until_ts, 0.0))
        lim = clamp_limit(limit, 2000, max_limit=20_000)
        rows = self._session.execute(stmt.order_by(PlanEvalSample.sample_bucket.desc()).limit(lim)).scalars().all()
        return tuple(_sample_to_dto(r) for r in reversed(rows))

    def record_event(
        self,
        kind: str,
        *,
        source: str = "",
        message: str = "",
        details: Mapping[str, object] | None = None,
        plan_run_id: int | None = None,
        ts: float | None = None,
    ) -> RuntimeEventRecord:
        """Append one lifecycle event to `runtime_events`."""
        kind_s = sanitize_text(kind, _MAX_KIND_LEN).strip().lower()
        if not kind_s:
            raise ValueError("runtime event kind must not be empty")
        row = RuntimeEvent(
            ts=round_ts(ts),
            kind=kind_s,
            source=sanitize_text(source, _MAX_SOURCE_LEN),
            plan_run_id=clamp_int64(int(plan_run_id)) if plan_run_id is not None else None,
            message=sanitize_text(message, _MAX_MESSAGE_LEN),
            details_json=dumps_json(dict(details or {})),
        )
        self._session.add(row)
        self._session.flush()
        return _event_to_dto(row)

    def list_events(
        self,
        *,
        since_ts: float | None = None,
        until_ts: float | None = None,
        kinds: Sequence[str] = (),
        limit: int = 500,
    ) -> tuple[RuntimeEventRecord, ...]:
        """Return lifecycle events in `[since_ts, until_ts)` oldest first (the newest `limit` of them)."""
        stmt = select(RuntimeEvent)
        if since_ts is not None:
            stmt = stmt.where(RuntimeEvent.ts >= to_float(since_ts, 0.0))
        if until_ts is not None:
            stmt = stmt.where(RuntimeEvent.ts < to_float(until_ts, 0.0))
        clean_kinds = [k.strip().lower() for k in kinds if k and k.strip()]
        if clean_kinds:
            stmt = stmt.where(RuntimeEvent.kind.in_(clean_kinds))
        lim = clamp_limit(limit, 500, max_limit=20_000)
        rows = self._session.execute(stmt.order_by(RuntimeEvent.id.desc()).limit(lim)).scalars().all()
        return tuple(_event_to_dto(r) for r in reversed(rows))


__all__ = ["PLAN_EVAL_SAMPLE_SECONDS", "PlanEvalRepository", "plan_eval_bucket"]
