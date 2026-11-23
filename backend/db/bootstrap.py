"""Automatic PostgreSQL database bootstrap (`CREATE DATABASE` when target DB is missing)."""

from __future__ import annotations

import logging

import psycopg
from psycopg import errors as pg_errors
from psycopg import sql as pg_sql

from backend.db.dsn import (
    DEFAULT_MAINTENANCE_DB,
    extract_db_name,
    is_postgres_dsn,
    redact_db_url,
    replace_db_name,
    validate_postgres_db_name,
)

_LOGGER = logging.getLogger(__name__)
_FALLBACK_MAINTENANCE_DB = "template1"


def _to_libpq_dsn(dsn: str) -> str:
    cleaned = str(dsn or "").strip()
    if cleaned.startswith("postgresql+psycopg://"):
        return "postgresql://" + cleaned[len("postgresql+psycopg://") :]
    return cleaned


def _maintenance_candidates(libpq_dsn: str, target_db: str) -> tuple[str, ...]:
    names: list[str] = []
    for cand in (DEFAULT_MAINTENANCE_DB, _FALLBACK_MAINTENANCE_DB):
        if cand != target_db and cand not in names:
            names.append(cand)
    return tuple(replace_db_name(libpq_dsn, name) for name in names)


def _is_missing_database_error(exc: BaseException) -> bool:
    if isinstance(exc, pg_errors.InvalidCatalogName):
        return True
    if isinstance(exc, psycopg.OperationalError):
        msg = str(exc).lower()
        return "database " in msg and "does not exist" in msg
    return False


def ensure_database_exists(dsn: str, *, connect_timeout: float = 5.0) -> bool:
    """Ensure the PostgreSQL database named in `dsn` exists, creating it if absent.

    Returns `True` when this call created the database, or `False` when it already existed.
    Only connects to the maintenance database (`postgres`, fallback `template1`) when opening
    the target database fails with missing-catalog (`3D000` / `database "..." does not exist`).
    """
    libpq_dsn = _to_libpq_dsn(dsn)
    if not is_postgres_dsn(libpq_dsn):
        raise ValueError(f"Expected a PostgreSQL DSN, got {redact_db_url(dsn)!r}")
    target_db = validate_postgres_db_name(extract_db_name(libpq_dsn))
    timeout_s = max(1, int(round(max(1.0, float(connect_timeout)))))

    try:
        with psycopg.connect(libpq_dsn, connect_timeout=timeout_s, autocommit=True):
            return False
    except (pg_errors.InvalidCatalogName, psycopg.OperationalError) as exc:
        if not _is_missing_database_error(exc):
            raise

    last_err: Exception | None = None
    for maint_dsn in _maintenance_candidates(libpq_dsn, target_db):
        try:
            with psycopg.connect(maint_dsn, connect_timeout=timeout_s, autocommit=True) as conn:
                existing = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (target_db,)).fetchone()
                if existing is not None:
                    return False
                try:
                    conn.execute(pg_sql.SQL("CREATE DATABASE {}").format(pg_sql.Identifier(target_db)))
                except pg_errors.DuplicateDatabase:
                    return False
                _LOGGER.info("Created PostgreSQL database %r (%s)", target_db, redact_db_url(libpq_dsn))
                return True
        except (pg_errors.InvalidCatalogName, psycopg.OperationalError) as exc:
            if not _is_missing_database_error(exc):
                raise
            last_err = exc
            continue
    if last_err is not None:
        raise last_err
    return False


def try_ensure_database_exists(dsn: str, *, connect_timeout: float = 5.0) -> tuple[bool, bool, str]:
    """Best-effort wrapper around `ensure_database_exists` returning `(ok, created, error_msg)`."""
    try:
        created = ensure_database_exists(dsn, connect_timeout=connect_timeout)
        return (True, created, "")
    except (psycopg.Error, OSError, RuntimeError, ValueError) as exc:
        return (False, False, str(redact_db_url(str(exc))))


__all__ = ["ensure_database_exists", "try_ensure_database_exists"]
