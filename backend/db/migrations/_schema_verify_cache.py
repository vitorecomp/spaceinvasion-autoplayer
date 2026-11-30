"""Hot-reload schema-verification cache keyed by `backend/db/models/` + `backend/db/migrations/` digest."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import hashlib
import json
import os
from pathlib import Path
import tempfile

from backend.core.env import get_env
from backend.db.migrations.runner import SchemaDriftError
from backend.db.session import DatabaseEngine

RELOAD_CHILD_ENV: str = "SPACEINVASION_RELOAD_CHILD"
SCHEMA_CACHE_DIR_ENV: str = "SPACEINVASION_SCHEMA_VERIFY_CACHE_DIR"
SCHEMA_CACHE_SESSION_ENV: str = "SPACEINVASION_SCHEMA_VERIFY_SESSION"
SCHEMA_DB_ROOT_ENV: str = "SPACEINVASION_SCHEMA_VERIFY_DB_ROOT"
_DEFAULT_CACHE_DIR: Path = Path(tempfile.gettempdir()) / "spaceinvasion_schema_verify"
_DB_ROOT_DIR: Path = Path(__file__).resolve().parents[1]


def compute_db_schema_digest(db_root: Path | None = None) -> str:
    """Return a SHA-256 hex digest of all Python files under `db/models/` and `db/migrations/`."""
    raw_root = get_env(SCHEMA_DB_ROOT_ENV, "").strip()
    root = Path(db_root) if db_root is not None else (Path(raw_root) if raw_root else _DB_ROOT_DIR)
    digest = hashlib.sha256()
    for sub in ("models", "migrations"):
        sub_dir = root / sub
        if not sub_dir.is_dir():
            continue
        files = sorted(p for p in sub_dir.rglob("*.py") if "__pycache__" not in p.parts)
        for path in files:
            try:
                rel = path.relative_to(root).as_posix()
                data = path.read_bytes()
            except OSError:
                return ""
            digest.update(rel.encode("utf-8"))
            digest.update(b"\x00")
            digest.update(hashlib.sha256(data).digest())
    return digest.hexdigest()


def _proc_start_ticks(pid: int) -> str:
    if pid <= 0:
        return ""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    rparen = raw.rfind(")")
    if rparen < 0:
        return ""
    fields = raw[rparen + 2 :].split()
    # Field 22 (1-based) in /proc/<pid>/stat is starttime -> index 19 after ') '.
    return fields[19] if len(fields) > 19 else ""


def _kernel_boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8", errors="ignore").strip()[:16]
    except OSError:
        return ""


def _resolve_reloader_session_token() -> str:
    explicit = get_env(SCHEMA_CACHE_SESSION_ENV, "").strip()
    if explicit:
        return explicit
    ppid = os.getppid()
    ticks = _proc_start_ticks(ppid)
    if not ticks:
        return ""
    boot_id = _kernel_boot_id()
    return f"boot={boot_id}:ppid={ppid}:start={ticks}" if boot_id else f"ppid={ppid}:start={ticks}"


def _resolve_cache_path(dsn: str, *, cache_dir: Path | None = None) -> Path | None:
    if get_env(RELOAD_CHILD_ENV, "").strip() != "1":
        return None
    session_tok = _resolve_reloader_session_token()
    if not session_tok:
        return None
    raw_dir = get_env(SCHEMA_CACHE_DIR_ENV, "").strip()
    base_dir = cache_dir if cache_dir is not None else (Path(raw_dir) if raw_dir else _DEFAULT_CACHE_DIR)
    key_hash = hashlib.sha256(f"{session_tok}|{dsn}".encode("utf-8")).hexdigest()[:24]
    return base_dir / f"schema_ok_{key_hash}.json"


def _read_cached_record(cache_path: Path) -> tuple[str, str] | None:
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(raw, Mapping):
        return None
    rev = str(raw.get("alembic_rev") or "").strip()
    dig = str(raw.get("schema_digest") or "").strip()
    return (rev, dig) if (rev and dig) else None


def _write_cached_record(cache_path: Path, *, alembic_rev: str, schema_digest: str) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"alembic_rev": alembic_rev, "schema_digest": schema_digest},
            ensure_ascii=True,
            allow_nan=False,
        )
        tmp_path = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.tmp")
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, cache_path)
    except (OSError, ValueError, TypeError):
        pass


def verify_schema_with_reload_cache(
    db_engine: DatabaseEngine,
    *,
    dsn: str,
    current_rev: str | None,
    applied_revisions: Sequence[object],
    verify_fn: Callable[[DatabaseEngine], Sequence[object]],
    db_root: Path | None = None,
    cache_dir: Path | None = None,
) -> bool:
    """Verify ORM models match migrations, skipping only on hot reloads with matching schema digest.

    Always runs `verify_fn` on cold container starts (`SPACEINVASION_RELOAD_CHILD != '1'` or new
    reloader session), whenever any migration was applied, or whenever any `.py` file under
    `backend/db/models/` or `backend/db/migrations/` changed since the last passing verification.
    Returns True if `verify_fn` ran, False if skipped via verified hot-reload cache hit.
    """
    cache_path = _resolve_cache_path(dsn, cache_dir=cache_dir)
    rev_s = str(current_rev or "").strip()
    digest = compute_db_schema_digest(db_root) if (cache_path is not None and rev_s) else ""
    if cache_path is not None and rev_s and digest and not applied_revisions:
        cached = _read_cached_record(cache_path)
        if cached is not None and cached == (rev_s, digest):
            return False

    diffs = verify_fn(db_engine)
    if diffs:
        raise SchemaDriftError(list(diffs))
    if cache_path is not None and rev_s and digest:
        _write_cached_record(cache_path, alembic_rev=rev_s, schema_digest=digest)
    return True


__all__ = [
    "RELOAD_CHILD_ENV",
    "SCHEMA_CACHE_DIR_ENV",
    "SCHEMA_CACHE_SESSION_ENV",
    "SCHEMA_DB_ROOT_ENV",
    "compute_db_schema_digest",
    "verify_schema_with_reload_cache",
]
