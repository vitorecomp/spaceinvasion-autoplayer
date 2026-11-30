"""Explicit `DatabaseStore` composition root wiring `DatabaseEngine`, Alembic, repos, and queries."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
import logging
from types import TracebackType

from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.db.bootstrap import ensure_database_exists
from backend.db.dsn import redact_db_url
from backend.db.dto import DbSummaryRecord, DbVerifyRecord
from backend.db.migrations import (
    BackupOption,
    MigrationResult,
    SchemaDriftError,
    get_current_revision,
    stamp_baseline_database,
    upgrade_database,
    verify_models_match_migrations,
)
from backend.db.migrations.baseline import BASELINE_TABLE_NAMES
from backend.db.queries.dashboard import query_db_summary, query_db_verify
from backend.db.repos import (
    ColoniesRepository,
    GalaxyRepository,
    IntelRepository,
    ManualQueueRepository,
    MessagesRepository,
    NotificationsRepository,
    PlanEvalRepository,
    PlannerRunsRepository,
    RaidsRepository,
    SettingsRepository,
    SnapshotsRepository,
    TelemetryRepository,
    ToplistEntryInput,
    ToplistRepository,
)
from backend.db.session import (
    DEFAULT_MAX_OVERFLOW,
    DEFAULT_POOL_SIZE,
    DEFAULT_POOL_TIMEOUT_S,
    DEFAULT_STATEMENT_TIMEOUT_MS,
    DatabaseEngine,
    SessionFactory,
    UnitOfWork,
    db_uow,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class StoreRepositories:
    """All typed ORM repositories bound to a single active unit-of-work `Session`."""

    session: Session
    notifications: NotificationsRepository
    queue: ManualQueueRepository
    settings: SettingsRepository
    planner_runs: PlannerRunsRepository
    telemetry: TelemetryRepository
    colonies: ColoniesRepository
    raids: RaidsRepository
    messages: MessagesRepository
    snapshots: SnapshotsRepository
    intel: IntelRepository
    galaxy: GalaxyRepository
    plan_eval: PlanEvalRepository
    toplist: ToplistRepository

    @classmethod
    def from_session(cls, session: Session) -> StoreRepositories:
        """Bind all typed ORM repositories to an open transactional `Session`."""
        return cls(
            session=session,
            notifications=NotificationsRepository(session),
            queue=ManualQueueRepository(session),
            settings=SettingsRepository(session),
            planner_runs=PlannerRunsRepository(session),
            telemetry=TelemetryRepository(session),
            colonies=ColoniesRepository(session),
            raids=RaidsRepository(session),
            messages=MessagesRepository(session),
            snapshots=SnapshotsRepository(session),
            intel=IntelRepository(session),
            galaxy=GalaxyRepository(session),
            plan_eval=PlanEvalRepository(session),
            toplist=ToplistRepository(session),
        )


class DatabaseStore:
    """Collaborator-friendly PostgreSQL composition root for SpaceInvasion services."""

    def __init__(self, db_engine: DatabaseEngine, *, postgres_url: str = "") -> None:
        self._db_engine = db_engine
        self._postgres_url = postgres_url.strip()

    @classmethod
    def from_dsn(
        cls,
        dsn: str,
        *,
        pool_size: int = DEFAULT_POOL_SIZE,
        max_overflow: int = DEFAULT_MAX_OVERFLOW,
        pool_pre_ping: bool = True,
        pool_timeout: float = DEFAULT_POOL_TIMEOUT_S,
        statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
        echo: bool = False,
    ) -> DatabaseStore:
        """Build a `DatabaseStore` from a PostgreSQL TCP or Unix-socket DSN."""
        db_engine = DatabaseEngine.from_dsn(
            dsn,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_pre_ping=pool_pre_ping,
            pool_timeout=pool_timeout,
            statement_timeout_ms=statement_timeout_ms,
            echo=echo,
        )
        return cls(db_engine, postgres_url=dsn)

    @property
    def postgres_url(self) -> str:
        """Configured PostgreSQL DSN (empty string when built from a bare `DatabaseEngine`)."""
        return self._postgres_url

    @property
    def display_target(self) -> str:
        """Redacted PostgreSQL connection target for logs and diagnostics."""
        return redact_db_url(self._postgres_url) if self._postgres_url else "postgres"

    @property
    def db_engine(self) -> DatabaseEngine:
        """Managed `DatabaseEngine` wrapper."""
        return self._db_engine

    @property
    def engine(self) -> Engine:
        """Underlying SQLAlchemy 2.0 `Engine`."""
        return self._db_engine.engine

    @property
    def session_factory(self) -> SessionFactory:
        """Configured SQLAlchemy `sessionmaker` (`expire_on_commit=False`)."""
        return self._db_engine.session_factory

    def uow(self) -> UnitOfWork:
        """Create an explicit `UnitOfWork` context manager for one atomic transaction."""
        return self._db_engine.unit_of_work()

    @contextmanager
    def session(self) -> Iterator[Session]:
        """Run one atomic transaction yielding the active SQLAlchemy `Session`."""
        with db_uow(self._db_engine) as active_session:
            yield active_session

    def bind(self, session: Session) -> StoreRepositories:
        """Bind all 12 typed ORM repositories to an existing active `Session`."""
        return StoreRepositories.from_session(session)

    @contextmanager
    def repositories(self) -> Iterator[StoreRepositories]:
        """Run one atomic transaction yielding all 12 repositories bound to the same `Session`."""
        with db_uow(self._db_engine) as active_session:
            yield StoreRepositories.from_session(active_session)

    def notifications_repo(self, session: Session) -> NotificationsRepository:
        """Bind `NotificationsRepository` to `session`."""
        return NotificationsRepository(session)

    def queue_repo(self, session: Session) -> ManualQueueRepository:
        """Bind `ManualQueueRepository` to `session`."""
        return ManualQueueRepository(session)

    def settings_repo(self, session: Session) -> SettingsRepository:
        """Bind `SettingsRepository` to `session`."""
        return SettingsRepository(session)

    def planner_runs_repo(self, session: Session) -> PlannerRunsRepository:
        """Bind `PlannerRunsRepository` to `session`."""
        return PlannerRunsRepository(session)

    def telemetry_repo(self, session: Session) -> TelemetryRepository:
        """Bind `TelemetryRepository` to `session`."""
        return TelemetryRepository(session)

    def colonies_repo(self, session: Session) -> ColoniesRepository:
        """Bind `ColoniesRepository` to `session`."""
        return ColoniesRepository(session)

    def raids_repo(self, session: Session) -> RaidsRepository:
        """Bind `RaidsRepository` to `session`."""
        return RaidsRepository(session)

    def messages_repo(self, session: Session) -> MessagesRepository:
        """Bind `MessagesRepository` to `session`."""
        return MessagesRepository(session)

    def snapshots_repo(self, session: Session) -> SnapshotsRepository:
        """Bind `SnapshotsRepository` to `session`."""
        return SnapshotsRepository(session)

    def intel_repo(self, session: Session) -> IntelRepository:
        """Bind `IntelRepository` to `session`."""
        return IntelRepository(session)

    def galaxy_repo(self, session: Session) -> GalaxyRepository:
        """Bind `GalaxyRepository` to `session`."""
        return GalaxyRepository(session)

    def try_record_plan_eval_sample(
        self,
        *,
        planner_mode: str,
        adaptive_execution: bool,
        plan_run_id: int | None,
        totals: Mapping[str, object],
        empire: Mapping[str, object],
        colonies: Sequence[Mapping[str, object]],
        ts: float | None = None,
    ) -> bool:
        """Insert one plan evaluation sample; a database fault is logged and returns False.

        Evaluation telemetry is written from the planning cycle, so it must never stop the cycle.
        """
        try:
            with db_uow(self._db_engine) as active_session:
                _rec, inserted = PlanEvalRepository(active_session).record_sample(
                    planner_mode=planner_mode,
                    adaptive_execution=adaptive_execution,
                    plan_run_id=plan_run_id,
                    totals=totals,
                    empire=empire,
                    colonies=colonies,
                    ts=ts,
                )
            return inserted
        except SQLAlchemyError:
            _LOGGER.warning("Plan evaluation sample was not stored", exc_info=True)
            return False

    def try_record_runtime_event(
        self,
        kind: str,
        *,
        source: str = "",
        message: str = "",
        details: Mapping[str, object] | None = None,
        plan_run_id: int | None = None,
        ts: float | None = None,
    ) -> bool:
        """Append one lifecycle event; a database fault is logged and returns False."""
        try:
            with db_uow(self._db_engine) as active_session:
                PlanEvalRepository(active_session).record_event(
                    kind, source=source, message=message, details=details, plan_run_id=plan_run_id, ts=ts
                )
            return True
        except (SQLAlchemyError, ValueError):
            _LOGGER.warning("Runtime event %r was not stored", kind, exc_info=True)
            return False

    def try_record_toplist_entries(
        self,
        entries: Sequence[ToplistEntryInput],
        *,
        day_utc: str | None = None,
        page_place: int = 0,
        point_type: str = "1",
        ts: float | None = None,
    ) -> int:
        """Append daily `internalToplist` rows; a database fault is logged and returns 0."""
        try:
            with db_uow(self._db_engine) as active_session:
                return ToplistRepository(active_session).record_entries(
                    entries, day_utc=day_utc, page_place=page_place, point_type=point_type, ts=ts
                )
        except (SQLAlchemyError, ValueError):
            _LOGGER.warning("Toplist snapshot entries were not stored", exc_info=True)
            return 0

    def ensure_ready(
        self,
        *,
        backup_fn: BackupOption,
        allow_stamp_existing: bool = True,
        verify_schema: bool = True,
    ) -> MigrationResult:
        """Ensure the PostgreSQL schema is at Alembic `head` safely.

        - If `alembic_version` is absent and existing V14 game tables already exist
          (and `allow_stamp_existing=True`), stamps `0001` cleanly with zero table DDL
          before running any post-baseline upgrades.
        - Otherwise runs `upgrade_database(..., target_revision="head", backup_fn=backup_fn)`.
        """
        if self._postgres_url:
            ensure_database_exists(self._postgres_url)
        current_rev = get_current_revision(self._db_engine)
        if current_rev is None and allow_stamp_existing:
            existing = set(inspect(self._db_engine.engine).get_table_names(schema="public"))
            if all(tbl in existing for tbl in BASELINE_TABLE_NAMES):
                stamp_res = stamp_baseline_database(self._db_engine, verify_schema=False)
                upgrade_res = upgrade_database(self._db_engine, "head", backup_fn=backup_fn)
                if verify_schema:
                    diffs = verify_models_match_migrations(self._db_engine)
                    if diffs:
                        raise SchemaDriftError(diffs)
                return upgrade_res if upgrade_res.applied_revisions else stamp_res
        res = upgrade_database(self._db_engine, "head", backup_fn=backup_fn)
        if verify_schema:
            diffs = verify_models_match_migrations(self._db_engine)
            if diffs:
                raise SchemaDriftError(diffs)
        return res

    def summary(
        self,
        *,
        recent_actions_limit: int = 12,
        spy_targets_limit: int = 25,
    ) -> DbSummaryRecord:
        """Execute `query_db_summary` inside a dedicated read transaction."""
        with self.session() as active_session:
            return query_db_summary(
                active_session,
                recent_actions_limit=recent_actions_limit,
                spy_targets_limit=spy_targets_limit,
            )

    def verify(self) -> DbVerifyRecord:
        """Execute `query_db_verify` inside a dedicated read transaction."""
        with self.session() as active_session:
            return query_db_verify(active_session, self._db_engine)

    def snapshot_xid(self) -> int:
        """Return PostgreSQL `pg_snapshot_xmax(pg_current_snapshot())` for cross-process cache invalidation."""
        return self.snapshot_xid_state()[1]

    def snapshot_xid_state(self) -> tuple[int, int, frozenset[int]]:
        """Return PostgreSQL `(xmin, xmax, active_xips)` from `pg_current_snapshot()`."""
        try:
            with self._db_engine.engine.connect() as conn:
                raw = conn.execute(text("SELECT pg_current_snapshot()::text")).scalar()
                conn.rollback()
            parts = str(raw or "").split(":")
            if len(parts) < 2:
                return 0, 0, frozenset()
            xip_raw = parts[2] if len(parts) > 2 else ""
            return int(parts[0]), int(parts[1]), frozenset(int(tok) for tok in xip_raw.split(",") if tok)
        except (SQLAlchemyError, ValueError, TypeError):
            return 0, 0, frozenset()

    @staticmethod
    def current_xact_id(session: Session) -> int | None:
        """Return the active write transaction's 64-bit PostgreSQL `xid8`, or `None` if unassigned."""
        try:
            raw = session.execute(text("SELECT pg_current_xact_id_if_assigned()::text")).scalar()
            return int(str(raw)) if raw is not None else None
        except (SQLAlchemyError, ValueError, TypeError):
            return None

    def flush_and_current_xact_id(self, repos: StoreRepositories) -> int | None:
        """Flush pending ORM statements in `repos` and return the transaction's 64-bit PostgreSQL `xid8`."""
        repos.session.flush()
        return self.current_xact_id(repos.session)

    def close(self) -> None:
        """Dispose pooled SQLAlchemy connections."""
        self._db_engine.dispose()

    def __enter__(self) -> DatabaseStore:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()


DbSession = Session

DB_RUNTIME_ERRORS: tuple[type[Exception], ...] = (SQLAlchemyError, OSError, RuntimeError, ValueError, TypeError)

__all__ = ["DB_RUNTIME_ERRORS", "DatabaseStore", "DbSession", "StoreRepositories"]
