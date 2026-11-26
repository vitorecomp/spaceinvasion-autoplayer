#!/usr/bin/env python3
"""Register or remove SpaceInvasion instances in the shared secret-free `scripts/instances.json`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from dotenv import dotenv_values

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from backend.core.instances import (  # noqa: E402
    DEFAULT_API_PORT,
    DEFAULT_FRONTEND_PORT,
    DEFAULT_NOVNC_PORT,
    DEFAULT_PG_PORT,
    DEFAULT_REGISTRY_PATH,
    build_novnc_url_for_port,
    load_instance_registry,
    normalize_registry_instance_name,
    resolve_db_name_universe_id,
    sanitize_registry_entry,
    save_instance_registry,
)

_SAFE_ENV_KEYS: tuple[str, ...] = (
    "SPACEINVASION_INSTANCE",
    "SPACEINVASION_UNIVERSE",
    "SPACEINVASION_UNIVERSE_ID",
    "SPACEINVASION_API_PORT",
    "SPACEINVASION_FRONTEND_PORT",
    "SPACEINVASION_NOVNC_PORT",
    "SPACEINVASION_PG_PORT",
    "SPACEINVASION_DB_NAME",
    "SPACEINVASION_PG_DB",
)


def _port_from_env(values: dict[str, str], key: str, default: int) -> int:
    raw = str(values.get(key, "") or "").strip()
    if not raw:
        return default
    port = int(raw)
    if not (1 <= port <= 65535):
        raise ValueError(f"{key} out of port range 1..65535: {raw!r}")
    return port


def entry_from_env_file(env_path: Path, *, instance_override: str | None = None) -> dict[str, object]:
    """Extract only safe public routing/universe metadata from an instance `.env` file."""
    if not env_path.is_file():
        raise FileNotFoundError(f"Env file not found: {env_path}")
    raw_all = dotenv_values(env_path)
    safe: dict[str, str] = {k: str(raw_all[k]) for k in _SAFE_ENV_KEYS if k in raw_all and raw_all[k] is not None}
    inferred_name = safe.get("SPACEINVASION_INSTANCE", "").strip()
    if not inferred_name and env_path.name.startswith(".env.") and env_path.name != ".env.example":
        inferred_name = env_path.name[len(".env.") :]
    name = normalize_registry_instance_name(instance_override or inferred_name or "default")

    raw_uid = safe.get("SPACEINVASION_UNIVERSE_ID", "").strip()
    uid: int | None = int(raw_uid) if raw_uid.isdigit() and int(raw_uid) > 0 else None
    universe = safe.get("SPACEINVASION_UNIVERSE", "").strip()
    if uid is None and universe.isdigit() and int(universe) > 0:
        uid = int(universe)
    if uid is None:
        uid = resolve_db_name_universe_id(safe.get("SPACEINVASION_DB_NAME") or safe.get("SPACEINVASION_PG_DB"))

    api_port = _port_from_env(safe, "SPACEINVASION_API_PORT", DEFAULT_API_PORT)
    frontend_port = _port_from_env(safe, "SPACEINVASION_FRONTEND_PORT", DEFAULT_FRONTEND_PORT)
    novnc_port = _port_from_env(safe, "SPACEINVASION_NOVNC_PORT", DEFAULT_NOVNC_PORT)
    pg_port = _port_from_env(safe, "SPACEINVASION_PG_PORT", DEFAULT_PG_PORT)

    norm = sanitize_registry_entry(
        {
            "name": name,
            "universe": universe,
            "universe_id": uid,
            "api_port": api_port,
            "frontend_port": frontend_port,
            "novnc_port": novnc_port,
            "pg_port": pg_port,
            "console_url": f"http://127.0.0.1:{api_port}",
            "frontend_url": f"http://127.0.0.1:{frontend_port}",
            "novnc_url": build_novnc_url_for_port(novnc_port),
        }
    )
    if norm is None:
        raise ValueError(f"Failed to normalize instance entry from {env_path}")
    return norm


def _validate_port_conflicts(entries: list[dict[str, object]]) -> None:
    port_fields = ("api_port", "frontend_port", "novnc_port", "pg_port")
    for field in port_fields:
        seen: dict[int, str] = {}
        for entry in entries:
            port = int(entry.get(field) or 0)  # type: ignore[call-overload]
            name = str(entry.get("name") or "")
            if port in seen and seen[port] != name:
                raise ValueError(f"Port conflict on {field}={port} between instances {seen[port]!r} and {name!r}.")
            seen[port] = name


def upsert_entries(
    existing: list[dict[str, object]],
    updates: list[dict[str, object]],
    *,
    remove_names: list[str] | None = None,
) -> list[dict[str, object]]:
    """Merge updated instance entries and apply removals without port collisions."""
    by_name: dict[str, dict[str, object]] = {
        str(e["name"]): dict(e) for e in existing if isinstance(e.get("name"), str)
    }
    for rem in remove_names or ():
        by_name.pop(normalize_registry_instance_name(rem), None)
    for item in updates:
        by_name[str(item["name"])] = dict(item)
    merged = list(by_name.values())
    _validate_port_conflicts(merged)
    merged.sort(key=lambda e: (0 if e["name"] == "default" else 1, str(e["name"])))
    return merged


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage SpaceInvasion runtime instances registry.")
    parser.add_argument(
        "--from-env-file",
        dest="env_files",
        action="append",
        default=[],
        type=Path,
        help="Env file(s) to read public instance metadata from (may be repeated).",
    )
    parser.add_argument("--instance", default=None, help="Explicit instance name to add/update.")
    parser.add_argument("--universe", default="", help="Universe label when registering via CLI flags.")
    parser.add_argument("--universe-id", type=int, default=None, help="Numeric universe ID.")
    parser.add_argument("--api-port", type=int, default=DEFAULT_API_PORT, help="Host API port.")
    parser.add_argument("--frontend-port", type=int, default=DEFAULT_FRONTEND_PORT, help="Host Vite port.")
    parser.add_argument("--novnc-port", type=int, default=DEFAULT_NOVNC_PORT, help="Host noVNC port.")
    parser.add_argument("--pg-port", type=int, default=DEFAULT_PG_PORT, help="Host PostgreSQL port.")
    parser.add_argument("--remove", action="append", default=[], help="Instance name to unregister.")
    parser.add_argument("--list", action="store_true", help="Print registered instances and exit.")
    parser.add_argument(
        "--registry",
        type=Path,
        default=DEFAULT_REGISTRY_PATH,
        help=f"Registry JSON path (default: {DEFAULT_REGISTRY_PATH}).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    existing = load_instance_registry(args.registry)
    if args.list and not args.env_files and args.instance is None and not args.remove:
        sys.stdout.write(json.dumps({"instances": existing}, indent=2, allow_nan=False) + "\n")
        return 0

    updates: list[dict[str, object]] = []
    for idx, env_path in enumerate(args.env_files):
        override = args.instance if (idx == len(args.env_files) - 1 and args.instance) else None
        updates.append(entry_from_env_file(env_path, instance_override=override))

    if args.instance and not args.env_files:
        norm = sanitize_registry_entry(
            {
                "name": args.instance,
                "universe": args.universe,
                "universe_id": args.universe_id,
                "api_port": args.api_port,
                "frontend_port": args.frontend_port,
                "novnc_port": args.novnc_port,
                "pg_port": args.pg_port,
                "console_url": f"http://127.0.0.1:{args.api_port}",
                "frontend_url": f"http://127.0.0.1:{args.frontend_port}",
                "novnc_url": build_novnc_url_for_port(args.novnc_port),
            }
        )
        if norm is None:
            raise ValueError(f"Invalid --instance arguments for {args.instance!r}")
        updates.append(norm)

    if not updates and not args.remove:
        sys.stdout.write(json.dumps({"instances": existing}, indent=2, allow_nan=False) + "\n")
        return 0

    merged = upsert_entries(existing, updates, remove_names=args.remove)
    saved_path = save_instance_registry(merged, args.registry)
    sys.stdout.write(json.dumps({"registry": str(saved_path), "instances": merged}, indent=2, allow_nan=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
