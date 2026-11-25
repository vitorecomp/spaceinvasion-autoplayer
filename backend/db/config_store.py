"""PostgreSQL ORM and JSON file persistence for ``StrategyConfig``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
import json
import os
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from backend.core.config import (
    StrategyConfig,
    _safe_fspath,
    _sanitize_cfg_json_tree,
    _serialize_strategy_config_json,
    strategy_config_from_dict,
)
from backend.core.config import (
    load_strategy_config as load_strategy_config_json,
)
from backend.core.config import (
    save_strategy_config as save_strategy_config_json,
)
from backend.core.env_seeds import (
    CONFIG_HAND_SET_KEYS_META_KEY,
    parse_hand_set_seed_keys,
    resolve_env_config_seeds,
)
from backend.db.dsn import build_default_postgres_url, is_postgres_dsn
from backend.db.store import DatabaseStore


def _apply_postgres_env_seeds(
    base_cfg: Mapping[str, object],
    hand_set_raw: object,
    *,
    env: Mapping[str, str] | None = None,
) -> StrategyConfig:
    hand_set = parse_hand_set_seed_keys(hand_set_raw)
    seed_res = resolve_env_config_seeds(base_cfg, hand_set_keys=hand_set, env=env)
    return strategy_config_from_dict(seed_res.values if seed_res.seeded_keys else base_cfg)


def load_strategy_config_from_postgres(
    dsn: str,
    *,
    env: Mapping[str, str] | None = None,
) -> StrategyConfig | None:
    """Load persisted ``StrategyConfig`` via `SettingsRepository` (`strategy_config_store` / `meta`)."""
    target_dsn = dsn.strip()
    if not is_postgres_dsn(target_dsn):
        return None
    raw_json: str | None = None
    hand_set_raw: object = None
    try:
        with DatabaseStore.from_dsn(target_dsn, pool_size=1, max_overflow=0) as store:
            with store.repositories() as repos:
                rec = repos.settings.load_strategy_config()
                if rec is not None and rec.config_json.strip():
                    raw_json = rec.config_json
                meta_hand = repos.settings.get_meta(CONFIG_HAND_SET_KEYS_META_KEY)
                if meta_hand is not None and meta_hand.value.strip():
                    try:
                        hand_set_raw = json.loads(meta_hand.value)
                    except (ValueError, TypeError):
                        hand_set_raw = None
    except (SQLAlchemyError, OSError, ValueError):
        return None
    if not raw_json:
        seed_res = resolve_env_config_seeds(asdict(StrategyConfig()), env=env)
        return strategy_config_from_dict(seed_res.values) if seed_res.seeded_keys else None
    try:
        parsed = _sanitize_cfg_json_tree(json.loads(raw_json))
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, Mapping):
        return None
    if not str(parsed.get("autonomy_profile") or "").strip():
        parsed = {**parsed, "autonomy_profile": "custom"}
    return _apply_postgres_env_seeds(parsed, hand_set_raw, env=env)


def save_strategy_config_to_postgres(
    cfg: StrategyConfig,
    dsn: str,
    *,
    source: str = "postgres",
) -> str:
    """Persist ``StrategyConfig`` into PostgreSQL via `SettingsRepository.save_strategy_config`."""
    target_dsn = dsn.strip()
    cfg_json = _serialize_strategy_config_json(cfg)
    raw_obj: object = json.loads(cfg_json)
    payload: dict[str, object] = {str(k): v for k, v in raw_obj.items()} if isinstance(raw_obj, Mapping) else {}
    with DatabaseStore.from_dsn(target_dsn, pool_size=1, max_overflow=0) as store:
        with store.repositories() as repos:
            repos.settings.save_strategy_config(payload, source=source)
    return target_dsn


def _resolve_default_config_target(env: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Resolve default ``StrategyConfig`` storage target (PostgreSQL exclusively)."""
    return ("postgres", build_default_postgres_url(env))


def load_strategy_config(
    path: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> StrategyConfig:
    """Load ``StrategyConfig`` from PostgreSQL (default or DSN) or a JSON file path."""
    if path is None:
        _backend, target = _resolve_default_config_target(env)
        from_pg = load_strategy_config_from_postgres(target, env=env)
        if from_pg is not None:
            return from_pg
        seed_res = resolve_env_config_seeds(asdict(StrategyConfig()), env=env)
        return strategy_config_from_dict(seed_res.values) if seed_res.seeded_keys else StrategyConfig()
    if isinstance(path, str) and is_postgres_dsn(path):
        from_pg = load_strategy_config_from_postgres(path, env=env)
        if from_pg is not None:
            return from_pg
        seed_res = resolve_env_config_seeds(asdict(StrategyConfig()), env=env)
        return strategy_config_from_dict(seed_res.values) if seed_res.seeded_keys else StrategyConfig()
    return load_strategy_config_json(path)


def save_strategy_config(
    cfg: StrategyConfig,
    path: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path | str:
    """Persist ``StrategyConfig`` to PostgreSQL (default or DSN) or a JSON file path."""
    if path is None:
        _backend, target = _resolve_default_config_target(env)
        return save_strategy_config_to_postgres(cfg, target)
    if isinstance(path, str) and is_postgres_dsn(path):
        return save_strategy_config_to_postgres(cfg, path)
    if not isinstance(path, Path):
        ok_fsp, fsp_val = _safe_fspath(path)
        if not ok_fsp or not isinstance(fsp_val, (str, bytes)):
            raise TypeError("Expected Path, str, or os.PathLike for config path.")
        path = Path(os.fsdecode(fsp_val))
    return save_strategy_config_json(cfg, path)


__all__ = [
    "load_strategy_config",
    "load_strategy_config_from_postgres",
    "save_strategy_config",
    "save_strategy_config_to_postgres",
]
