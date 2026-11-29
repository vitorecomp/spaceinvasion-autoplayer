"""Pure instance identity, env/DB hint parsing, and webhook alert title formatting."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlparse

from backend.core._instances_isolation import (
    DEFAULT_POSTGRES_CONTAINER_NAME as DEFAULT_POSTGRES_CONTAINER_NAME,
)
from backend.core._instances_isolation import (
    build_compose_postgres_up_cmd as build_compose_postgres_up_cmd,
)
from backend.core._instances_isolation import (
    compute_webhook_fingerprint as compute_webhook_fingerprint,
)
from backend.core._instances_isolation import (
    normalize_instance_data_dir as normalize_instance_data_dir,
)
from backend.core._instances_isolation import (
    resolve_cache_dir as resolve_cache_dir,
)
from backend.core._instances_isolation import (
    resolve_data_dir as resolve_data_dir,
)
from backend.core._instances_isolation import (
    resolve_log_dir as resolve_log_dir,
)
from backend.core._instances_isolation import (
    resolve_postgres_container_name as resolve_postgres_container_name,
)
from backend.core._instances_isolation import (
    validate_instance_registry_conflicts as validate_instance_registry_conflicts,
)
from backend.core._instances_registry import (
    DEFAULT_API_PORT as DEFAULT_API_PORT,
)
from backend.core._instances_registry import (
    DEFAULT_FRONTEND_PORT as DEFAULT_FRONTEND_PORT,
)
from backend.core._instances_registry import (
    DEFAULT_NOVNC_PORT as DEFAULT_NOVNC_PORT,
)
from backend.core._instances_registry import (
    DEFAULT_PG_PORT as DEFAULT_PG_PORT,
)
from backend.core._instances_registry import (
    DEFAULT_REGISTRY_PATH as DEFAULT_REGISTRY_PATH,
)
from backend.core._instances_registry import (
    INSTANCE_NAME_RE as INSTANCE_NAME_RE,
)
from backend.core._instances_registry import (
    RESERVED_DEFAULT_NAMES as RESERVED_DEFAULT_NAMES,
)
from backend.core._instances_registry import (
    build_novnc_url_for_port as build_novnc_url_for_port,
)
from backend.core._instances_registry import (
    build_runtime_instance_meta as build_runtime_instance_meta,
)
from backend.core._instances_registry import (
    detect_expected_universe_conflict as detect_expected_universe_conflict,
)
from backend.core._instances_registry import (
    env_lookup as env_lookup,
)
from backend.core._instances_registry import (
    load_instance_registry as load_instance_registry,
)
from backend.core._instances_registry import (
    normalize_registry_instance_name as normalize_registry_instance_name,
)
from backend.core._instances_registry import (
    resolve_api_port as resolve_api_port,
)
from backend.core._instances_registry import (
    resolve_db_name_universe_id as resolve_db_name_universe_id,
)
from backend.core._instances_registry import (
    resolve_instance_name as resolve_instance_name,
)
from backend.core._instances_registry import (
    resolve_novnc_port as resolve_novnc_port,
)
from backend.core._instances_registry import (
    resolve_registry_path as resolve_registry_path,
)
from backend.core._instances_registry import (
    resolve_universe_hint as resolve_universe_hint,
)
from backend.core._instances_registry import (
    sanitize_registry_entry as sanitize_registry_entry,
)
from backend.core._instances_registry import (
    save_instance_registry as save_instance_registry,
)


def resolve_env_file_path(environ: Mapping[str, str] | None = None) -> Path:
    """Return the configured env file path (`SPACEINVASION_ENV_FILE` or `.env`)."""
    raw = env_lookup("SPACEINVASION_ENV_FILE", "", environ).strip()
    return Path(raw) if raw else Path(".env")


def resolve_account_name(environ: Mapping[str, str] | None = None) -> str:
    """Return the configured account profile tag (`SPACEINVASION_ACCOUNT` or `default`)."""
    raw = env_lookup("SPACEINVASION_ACCOUNT", "", environ).strip()
    return raw if raw else "default"


def resolve_db_name_from_dsn(dsn: str | None) -> str:
    """Extract the database path segment from a PostgreSQL DSN without inspecting credentials."""
    raw = str(dsn or "").strip()
    if not raw or "://" not in raw:
        return raw
    try:
        return urlparse(raw).path.lstrip("/")
    except ValueError:
        return ""


def format_instance_alert_title(title: str, *, instance: str = "", universe_label: str = "") -> str:
    """Prefix alert webhook titles for named instances while keeping default titles verbatim."""
    clean_inst = str(instance or "").strip().lower()
    if clean_inst in RESERVED_DEFAULT_NAMES or not INSTANCE_NAME_RE.match(clean_inst):
        return title
    clean_uni = str(universe_label or "").strip()
    prefix = f"[{clean_inst} · {clean_uni}]" if clean_uni else f"[{clean_inst}]"
    stripped = str(title or "").strip()
    if stripped.startswith(f"[{clean_inst}"):
        return stripped
    return f"{prefix} {stripped}" if stripped else prefix
