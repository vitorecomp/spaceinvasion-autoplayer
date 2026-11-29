"""Pure multi-instance directory, container name, webhook fingerprint, and uniqueness helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
from pathlib import Path
import posixpath
from urllib.parse import urlparse

from backend.core.env import get_env

REPO_ROOT: Path = Path(__file__).resolve().parents[2]
DEFAULT_POSTGRES_CONTAINER_NAME: str = "spaceinvasion_postgres"


def _resolve_instance_tag(environ: Mapping[str, str] | None = None) -> str:
    """Return normalized secondary instance tag (`si2`) or empty string for default."""
    raw = (
        str(
            (
                environ.get("SPACEINVASION_INSTANCE", "")
                if environ is not None
                else get_env("SPACEINVASION_INSTANCE", "")
            )
            or ""
        )
        .strip()
        .lower()
    )
    if raw in ("", "default", "spaceinvasion"):
        return ""
    if not raw[0].isalnum():
        return ""
    if all(ch.isalnum() or ch in ("_", "-") for ch in raw) and len(raw) <= 32:
        return raw
    return ""


def resolve_postgres_container_name(environ: Mapping[str, str] | None = None) -> str:
    """Return compose Postgres container name (`<instance>_postgres` or `spaceinvasion_postgres`)."""
    inst = _resolve_instance_tag(environ)
    return f"{inst}_postgres" if inst else DEFAULT_POSTGRES_CONTAINER_NAME


def build_compose_postgres_up_cmd(
    runner_bin: str,
    repo_root: Path,
    compose_file: Path,
    *,
    compose_subcmd: bool = False,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Build instance-scoped `podman-compose` / `docker compose` command to start Postgres."""
    cmd: list[str] = [runner_bin]
    if compose_subcmd:
        cmd.append("compose")
    inst = _resolve_instance_tag(environ)
    if inst:
        cmd.extend(["-p", inst])
    raw_env = str(
        (environ.get("SPACEINVASION_ENV_FILE", "") if environ is not None else get_env("SPACEINVASION_ENV_FILE", ""))
        or ""
    ).strip()
    env_file = Path(raw_env) if raw_env else Path(".env")
    if env_file != Path(".env"):
        cmd.extend(["--env-file", str(env_file)])
    elif inst and (repo_root / f".env.{inst}").is_file():
        cmd.extend(["--env-file", f".env.{inst}"])
    cmd.extend(["-f", str(compose_file), "up", "-d", "postgres"])
    return cmd


def resolve_data_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return the instance-scoped host data root (`SPACEINVASION_DATA_DIR`, `./data/<inst>`, or `./data`)."""
    raw = str(
        (environ.get("SPACEINVASION_DATA_DIR", "") if environ is not None else get_env("SPACEINVASION_DATA_DIR", ""))
        or ""
    ).strip()
    if raw:
        return Path(raw)
    inst = _resolve_instance_tag(environ)
    return Path("data") / inst if inst else Path("data")


def resolve_log_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return the instance-scoped bare-host log directory (`SPACEINVASION_LOG_DIR`, `logs/<inst>`, or `logs`)."""
    raw = str(
        (environ.get("SPACEINVASION_LOG_DIR", "") if environ is not None else get_env("SPACEINVASION_LOG_DIR", ""))
        or ""
    ).strip()
    if raw:
        return Path(raw)
    inst = _resolve_instance_tag(environ)
    return Path("logs") / inst if inst else Path("logs")


def resolve_cache_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return instance-scoped user cache directory (`~/.cache/spaceinvasion-autoplayer[/<inst>]`)."""
    base = Path.home() / ".cache" / "spaceinvasion-autoplayer"
    inst = _resolve_instance_tag(environ)
    return base / inst if inst else base


def normalize_instance_data_dir(raw: object, *, base_dir: Path | None = None) -> str:
    """Normalize a data directory path for deterministic multi-instance collision detection."""
    cleaned = str(raw or "").strip().replace("\\", "/")
    if not cleaned:
        return ""
    if cleaned == "~" or cleaned.startswith("~/"):
        cleaned = str(Path(cleaned).expanduser()).replace("\\", "/")
    if cleaned.startswith("/") or base_dir is not None:
        anchor = (base_dir if base_dir is not None else REPO_ROOT).resolve()
        cand = Path(cleaned)
        resolved = cand.resolve() if cand.is_absolute() else (anchor / cand).resolve()
        try:
            rel_repo = resolved.relative_to(REPO_ROOT.resolve()).as_posix()
            return "." if not rel_repo else rel_repo.rstrip("/") or "."
        except ValueError:
            return resolved.as_posix()
    norm = posixpath.normpath(cleaned)
    return "" if norm == "." else norm.rstrip("/")


def compute_webhook_fingerprint(raw_url: object) -> str:
    """Return a secret-free deterministic SHA-256 fingerprint for a webhook/ntfy URL, or `""` when empty."""
    cleaned = str(raw_url or "").strip()
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").strip().lower()
    if host:
        scheme = (parsed.scheme or "https").strip().lower()
        port_s = f":{parsed.port}" if parsed.port else ""
        clean_path = "/" + parsed.path.strip("/") if parsed.path.strip("/") else ""
        canonical = f"{scheme}://{host}{port_s}{clean_path}"
    else:
        canonical = cleaned.rstrip("/")
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    return f"sha256:{digest}"


def _check_unique_field(
    entries: Sequence[Mapping[str, object]],
    field: str,
    label: str,
    *,
    is_port: bool = False,
) -> None:
    seen: dict[str, str] = {}
    for entry in entries:
        name = str(entry.get("name") or "")
        raw_val = entry.get(field)
        if is_port:
            if not isinstance(raw_val, int) or isinstance(raw_val, bool):
                continue
            key = str(int(raw_val))
        else:
            key = str(raw_val or "").strip()
            if not key:
                continue
        prev = seen.get(key)
        if prev is not None and prev != name:
            shown = key if field != "webhook_fingerprint" else "<same target>"
            raise ValueError(f"{label} conflict ({shown}) between instances {prev!r} and {name!r}.")
        seen[key] = name


def validate_instance_registry_conflicts(entries: Sequence[Mapping[str, object]]) -> None:
    """Validate that registered instances share no TCP port, data dir, PostgreSQL DB, or webhook target."""
    for port_field in ("api_port", "frontend_port", "novnc_port", "pg_port"):
        _check_unique_field(entries, port_field, f"Port conflict on {port_field}", is_port=True)
    _check_unique_field(entries, "data_dir", "Data directory conflict (`SPACEINVASION_DATA_DIR`)")
    _check_unique_field(entries, "db_name", "Database conflict (`SPACEINVASION_DB_NAME` / `SPACEINVASION_PG_DB`)")
    _check_unique_field(
        entries,
        "webhook_fingerprint",
        "Alert webhook / ntfy topic conflict (`SPACEINVASION_ALERT_WEBHOOK_URL`)",
    )
