"""Shared instance constants, atomic runtime registry I/O, and conflict detection."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
import tempfile
import threading
from urllib.parse import urlparse

from backend.core.env import get_env, get_process_env

REPO_ROOT: Path = Path(__file__).resolve().parents[2]
DEFAULT_REGISTRY_PATH: Path = REPO_ROOT / "scripts" / "instances.json"
DEFAULT_NOVNC_PORT: int = 7900
DEFAULT_API_PORT: int = 8787
DEFAULT_FRONTEND_PORT: int = 5173
DEFAULT_PG_PORT: int = 5433

INSTANCE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
DB_UID_SUFFIX_RE = re.compile(r"_u(\d+)$", re.IGNORECASE)
RESERVED_DEFAULT_NAMES: frozenset[str] = frozenset({"", "default", "spaceinvasion"})
_PUBLIC_UI_REGISTRY_KEYS: tuple[str, ...] = (
    "name",
    "universe",
    "universe_id",
    "api_port",
    "frontend_port",
    "novnc_port",
    "pg_port",
    "console_url",
    "frontend_url",
    "novnc_url",
)
_OPTIONAL_ISOLATION_KEYS: tuple[str, ...] = ("data_dir", "db_name", "webhook_fingerprint")
_SAFE_REGISTRY_KEYS: tuple[str, ...] = (*_PUBLIC_UI_REGISTRY_KEYS, *_OPTIONAL_ISOLATION_KEYS)

_REGISTRY_CACHE_LOCK = threading.Lock()
_REGISTRY_CACHE: dict[str, tuple[int, list[dict[str, object]]]] = {}


def env_lookup(key: str, default: str = "", environ: Mapping[str, str] | None = None) -> str:
    """Read `key` from explicit `environ` override or centralized process env."""
    if environ is not None:
        return str(environ.get(key, default) or "")
    return get_env(key, default)


def normalize_registry_instance_name(raw: object) -> str:
    """Normalize a registry instance key (`default` or `[a-z0-9][a-z0-9_-]*`)."""
    txt = str(raw or "").strip().lower()
    if txt in ("", "spaceinvasion", "primary", "default"):
        return "default"
    if not INSTANCE_NAME_RE.match(txt):
        raise ValueError(f"Invalid instance name {raw!r}: must match ^[a-z0-9][a-z0-9_-]{{0,31}}$ or 'default'.")
    return txt


def resolve_instance_name(environ: Mapping[str, str] | None = None) -> str:
    """Return non-empty secondary instance tag from `SPACEINVASION_INSTANCE`, or `""` for default."""
    raw = env_lookup("SPACEINVASION_INSTANCE", "", environ).strip().lower()
    if raw in RESERVED_DEFAULT_NAMES or not INSTANCE_NAME_RE.match(raw):
        return ""
    return raw


def parse_port_str(raw: object, default: int) -> int:
    """Parse a bounded TCP port (`1..65535`) returning `default` on invalid values."""
    if isinstance(raw, bool):
        return default
    try:
        val = int(str(raw or "").strip())
    except ValueError:
        return default
    return val if 1 <= val <= 65535 else default


def resolve_api_port(environ: Mapping[str, str] | None = None, *, fallback: int = DEFAULT_API_PORT) -> int:
    """Return the host API port from `SPACEINVASION_API_PORT` or `fallback`."""
    return parse_port_str(env_lookup("SPACEINVASION_API_PORT", "", environ), fallback)


def resolve_novnc_port(novnc_url: str | None = None, environ: Mapping[str, str] | None = None) -> int:
    """Return the configured noVNC host port from `novnc_url` or `SPACEINVASION_NOVNC_PORT`."""
    raw_url = str(novnc_url or "").strip()
    if raw_url:
        try:
            parsed_port = urlparse(raw_url).port
            if isinstance(parsed_port, int) and 1 <= parsed_port <= 65535:
                return parsed_port
        except ValueError:
            pass
    return parse_port_str(env_lookup("SPACEINVASION_NOVNC_PORT", "", environ), DEFAULT_NOVNC_PORT)


def build_novnc_url_for_port(port: int, *, host: str = "127.0.0.1") -> str:
    """Build standard auto-scaled noVNC browser URL for `host:port`."""
    safe_port = port if 1 <= int(port) <= 65535 else DEFAULT_NOVNC_PORT
    return f"http://{host}:{safe_port}/vnc.html?autoconnect=true&resize=scale"


def resolve_db_name_universe_id(db_name: str | None) -> int | None:
    """Extract numeric universe ID from explicit `<prefix>_u<N>` database naming convention."""
    cleaned = str(db_name or "").strip()
    if not cleaned:
        return None
    match = DB_UID_SUFFIX_RE.search(cleaned)
    if match is None:
        return None
    uid = int(match.group(1))
    return uid if uid > 0 else None


def resolve_universe_hint(
    environ: Mapping[str, str] | None = None,
    *,
    db_name: str | None = None,
) -> tuple[int | None, str]:
    """Return `(expected_universe_id, configured_universe_label)` from env/DB hints."""
    raw_uid = env_lookup("SPACEINVASION_UNIVERSE_ID", "", environ).strip()
    uid: int | None = int(raw_uid) if raw_uid.isdigit() and int(raw_uid) > 0 else None
    raw_label = env_lookup("SPACEINVASION_UNIVERSE", "", environ).strip()
    if uid is None and raw_label.isdigit() and int(raw_label) > 0:
        uid = int(raw_label)
    if uid is None:
        for cand_db in (
            db_name,
            env_lookup("SPACEINVASION_DB_NAME", "", environ),
            env_lookup("SPACEINVASION_PG_DB", "", environ),
        ):
            uid = resolve_db_name_universe_id(cand_db)
            if uid is not None:
                break
    return uid, raw_label


def resolve_registry_path(
    path: Path | str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    """Resolve `scripts/instances.json`, staying isolated during pytest unless overridden."""
    if path is not None:
        return Path(path)
    explicit = env_lookup("SPACEINVASION_INSTANCES_REGISTRY", "", environ).strip()
    if explicit:
        return Path(explicit)
    env_map = get_process_env() if environ is None else environ
    if env_map.get("PYTEST_CURRENT_TEST"):
        return None
    return DEFAULT_REGISTRY_PATH


def sanitize_registry_entry(raw: Mapping[str, object]) -> dict[str, object] | None:
    """Validate and normalize one public instance-registry record (zero secret fields)."""
    if not isinstance(raw, Mapping):
        return None
    try:
        name = normalize_registry_instance_name(raw.get("name"))
    except ValueError:
        return None
    universe = str(raw.get("universe") or "").strip()[:64]
    raw_uid = raw.get("universe_id")
    uid: int | None = None
    if isinstance(raw_uid, int) and not isinstance(raw_uid, bool) and raw_uid > 0:
        uid = int(raw_uid)
    elif isinstance(raw_uid, str) and raw_uid.strip().isdigit() and int(raw_uid.strip()) > 0:
        uid = int(raw_uid.strip())

    api_port = parse_port_str(raw.get("api_port"), DEFAULT_API_PORT)
    frontend_port = parse_port_str(raw.get("frontend_port"), DEFAULT_FRONTEND_PORT)
    novnc_port = parse_port_str(raw.get("novnc_port"), DEFAULT_NOVNC_PORT)
    pg_port = parse_port_str(raw.get("pg_port"), DEFAULT_PG_PORT)
    data_dir = str(raw.get("data_dir") or "").strip()[:240]
    db_name = str(raw.get("db_name") or "").strip()[:64]
    webhook_fingerprint = str(raw.get("webhook_fingerprint") or "").strip()[:80]
    entry: dict[str, object] = {
        "name": name,
        "universe": universe,
        "universe_id": uid,
        "api_port": api_port,
        "frontend_port": frontend_port,
        "novnc_port": novnc_port,
        "pg_port": pg_port,
        "console_url": str(raw.get("console_url") or f"http://127.0.0.1:{api_port}").strip(),
        "frontend_url": str(raw.get("frontend_url") or f"http://127.0.0.1:{frontend_port}").strip(),
        "novnc_url": str(raw.get("novnc_url") or build_novnc_url_for_port(novnc_port)).strip(),
    }
    if data_dir:
        entry["data_dir"] = data_dir
    if db_name:
        entry["db_name"] = db_name
    if webhook_fingerprint:
        entry["webhook_fingerprint"] = webhook_fingerprint
    return {k: entry[k] for k in _SAFE_REGISTRY_KEYS if k in entry}


def load_instance_registry(
    path: Path | str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> list[dict[str, object]]:
    """Load public registered instances using an mtime cache; returns `[]` if absent."""
    reg_path = resolve_registry_path(path, environ=environ)
    if reg_path is None:
        return []
    try:
        st = reg_path.stat()
    except OSError:
        return []
    cache_key = str(reg_path)
    mtime_ns = int(st.st_mtime_ns)
    with _REGISTRY_CACHE_LOCK:
        cached = _REGISTRY_CACHE.get(cache_key)
        if cached is not None and cached[0] == mtime_ns:
            return [dict(item) for item in cached[1]]
    try:
        raw_obj = json.loads(reg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return []
    raw_items = raw_obj.get("instances") if isinstance(raw_obj, Mapping) else raw_obj
    if not isinstance(raw_items, list):
        return []
    entries: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in raw_items:
        norm = sanitize_registry_entry(item) if isinstance(item, Mapping) else None
        if norm is not None and str(norm["name"]) not in seen:
            seen.add(str(norm["name"]))
            entries.append(norm)
    entries.sort(key=lambda e: (0 if e["name"] == "default" else 1, str(e["name"])))
    with _REGISTRY_CACHE_LOCK:
        _REGISTRY_CACHE[cache_key] = (mtime_ns, [dict(item) for item in entries])
    return entries


def save_instance_registry(entries: list[dict[str, object]], path: Path | str | None = None) -> Path:
    """Atomically write secret-free public instance registry JSON (`0o644`)."""
    reg_path = Path(path) if path is not None else DEFAULT_REGISTRY_PATH
    cleaned: list[dict[str, object]] = []
    seen: set[str] = set()
    for raw in entries:
        norm = sanitize_registry_entry(raw)
        if norm is not None and str(norm["name"]) not in seen:
            seen.add(str(norm["name"]))
            cleaned.append(norm)
    cleaned.sort(key=lambda e: (0 if e["name"] == "default" else 1, str(e["name"])))
    payload = {"instances": cleaned}
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".instances_", suffix=".tmp", dir=str(reg_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=False, allow_nan=False)
            handle.write("\n")
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, reg_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    with _REGISTRY_CACHE_LOCK:
        _REGISTRY_CACHE.pop(str(reg_path), None)
    return reg_path


def _match_current_entry(
    entries: list[dict[str, object]],
    *,
    inst_name: str,
    api_port: int,
) -> dict[str, object] | None:
    target = inst_name or "default"
    for entry in entries:
        if str(entry.get("name") or "") == target:
            return entry
    for entry in entries:
        if parse_port_str(entry.get("api_port"), 0) == api_port:
            return entry
    return None


def build_runtime_instance_meta(
    *,
    api_port: int | None = None,
    novnc_url: str | None = None,
    universe_id: int | None = None,
    universe_name: str = "",
    environ: Mapping[str, str] | None = None,
    registry_path: Path | str | None = None,
) -> dict[str, object] | None:
    """Build `/dashboard` `instance_meta`, returning None for unregistered single-instance hosts."""
    inst_name = resolve_instance_name(environ)
    entries = load_instance_registry(registry_path, environ=environ)
    eff_api_port = api_port if isinstance(api_port, int) and api_port > 0 else resolve_api_port(environ)
    eff_novnc_port = resolve_novnc_port(novnc_url, environ)
    _, env_uni = resolve_universe_hint(environ)
    matched = _match_current_entry(entries, inst_name=inst_name, api_port=eff_api_port)

    if not inst_name and len(entries) <= 1:
        return None

    eff_name = str(matched.get("name") or "") if matched is not None else (inst_name or "default")
    matched_uni = str(matched.get("universe") or "").strip() if matched is not None else ""
    eff_uni = str(universe_name or "").strip() or env_uni or matched_uni
    matched_uid = matched.get("universe_id") if matched is not None else None
    eff_uid: int | None = (
        int(universe_id)
        if isinstance(universe_id, int) and universe_id > 0
        else (int(matched_uid) if isinstance(matched_uid, int) and matched_uid > 0 else None)
    )
    public_entries = [{k: item[k] for k in _PUBLIC_UI_REGISTRY_KEYS if k in item} for item in entries]
    return {
        "instance": eff_name,
        "universe": eff_uni,
        "universe_id": eff_uid,
        "api_port": eff_api_port,
        "novnc_port": eff_novnc_port,
        "instances": public_entries,
    }


def detect_expected_universe_conflict(
    *,
    live_uid: int,
    portal_uid: int | None = None,
    portal_label: str = "",
    db_name: str | None = None,
    environ: Mapping[str, str] | None = None,
    registry_path: Path | str | None = None,
) -> tuple[int, str, str] | None:
    """Detect whether a fresh DB's configured/portal universe conflicts with `live_uid`."""
    env_uid, env_label = resolve_universe_hint(environ, db_name=db_name)
    entries = load_instance_registry(registry_path, environ=environ)

    reg_live_label = ""
    reg_uid_for_label: int | None = None
    low_env = env_label.strip().lower()
    for entry in entries:
        e_uid = entry.get("universe_id")
        e_label = str(entry.get("universe") or "").strip()
        if isinstance(e_uid, int) and e_uid == live_uid and e_label and not reg_live_label:
            reg_live_label = e_label
        if (
            low_env
            and not low_env.isdigit()
            and e_label.lower() == low_env
            and isinstance(e_uid, int)
            and e_uid > 0
            and reg_uid_for_label is None
        ):
            reg_uid_for_label = e_uid

    exp_uid = env_uid if env_uid is not None else (portal_uid if portal_uid is not None else reg_uid_for_label)
    exp_label = env_label or portal_label
    if exp_uid is not None and exp_uid > 0 and exp_uid != live_uid:
        return (exp_uid, exp_label, reg_live_label)
    if low_env and not low_env.isdigit() and reg_live_label and reg_live_label.lower() != low_env:
        return (0, env_label, reg_live_label)
    return None
