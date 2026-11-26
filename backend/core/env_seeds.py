"""Declarative `.env` config seeding helpers for account-level `StrategyConfig` fields."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
import json
import logging

from backend.core.env import get_env
from backend.core.quiet_hours import normalize_quiet_hours_utc
from backend.core.redaction import redact_text
from backend.core.settings.end_date import normalize_account_end_utc

_LOGGER = logging.getLogger(__name__)

CONFIG_HAND_SET_KEYS_META_KEY: str = "config_hand_set_keys"
_WARNED_INVALID_ENV_SEEDS: set[tuple[str, str]] = set()


def _normalize_account_end_env(raw: str) -> str:
    return normalize_account_end_utc(raw, strict=True)


@dataclass(frozen=True)
class EnvConfigSeedSpec:
    """Declarative mapping from a process env var to a `StrategyConfig` seed field."""

    env_var: str
    config_key: str
    normalizer: Callable[[str], str]
    format_hint: str


@dataclass(frozen=True)
class EnvConfigSeedWarning:
    """Single validation warning for an ignored invalid `.env` seed variable."""

    env_var: str
    config_key: str
    raw_value: str
    error_message: str
    format_hint: str


@dataclass(frozen=True)
class EnvConfigSeedResult:
    """Resolved config mapping alongside newly seeded field keys and ignored invalid-env warnings."""

    values: dict[str, object]
    seeded_keys: tuple[str, ...]
    warnings: tuple[EnvConfigSeedWarning, ...]


ENV_CONFIG_SEED_SPECS: tuple[EnvConfigSeedSpec, ...] = (
    EnvConfigSeedSpec(
        env_var="SPACEINVASION_ACCOUNT_END_UTC",
        config_key="account_end_utc",
        normalizer=_normalize_account_end_env,
        format_hint="YYYY-MM-DD or YYYY-MM-DDTHH:MMZ",
    ),
    EnvConfigSeedSpec(
        env_var="SPACEINVASION_OPERATOR_QUIET_HOURS_UTC",
        config_key="operator_quiet_hours_utc",
        normalizer=normalize_quiet_hours_utc,
        format_hint="'HH:MM-HH:MM' UTC (e.g. '03:30-13:30')",
    ),
)

_SEEDED_CONFIG_KEYS: frozenset[str] = frozenset(spec.config_key for spec in ENV_CONFIG_SEED_SPECS)


def clear_env_seed_warning_cache() -> None:
    """Reset in-memory invalid `.env` warning deduplication (for hermetic unit tests)."""
    _WARNED_INVALID_ENV_SEEDS.clear()


def parse_hand_set_seed_keys(raw: object) -> set[str]:
    """Normalize persisted `config_hand_set_keys` meta payloads into a set of field keys."""
    if raw is None:
        return set()
    items: object = raw
    if isinstance(raw, str):
        txt = raw.strip()
        if not txt:
            return set()
        if txt.startswith("["):
            try:
                items = json.loads(txt)
            except ValueError:
                return set()
        else:
            items = [part.strip() for part in txt.split(",")]
    if isinstance(items, (list, tuple, set, frozenset)):
        return {key_s for item in items if isinstance(item, str) and (key_s := item.strip())}
    return set()


def merge_hand_set_seed_keys(existing_raw: object, updated_keys: Iterable[object]) -> list[str] | None:
    """Return updated sorted hand-set seed keys when `updated_keys` touches any `.env`-seedable field."""
    touched = {
        key_s
        for raw_k in updated_keys
        if isinstance(raw_k, str) and (key_s := raw_k.strip()) and key_s in _SEEDED_CONFIG_KEYS
    }
    if not touched:
        return None
    cur = parse_hand_set_seed_keys(existing_raw)
    if touched <= cur:
        return None
    return sorted(cur | touched)


def resolve_env_config_seeds(
    data: Mapping[str, object] | None = None,
    *,
    hand_set_keys: AbstractSet[str] = frozenset(),
    env: Mapping[str, str] | None = None,
    warn_once: bool = True,
) -> EnvConfigSeedResult:
    """Resolve valid unset `.env` seeds onto `data` while letting persisted/hand-set console values win."""
    out: dict[str, object] = dict(data) if isinstance(data, Mapping) else {}
    seeded: list[str] = []
    warnings: list[EnvConfigSeedWarning] = []
    for spec in ENV_CONFIG_SEED_SPECS:
        raw_val = env.get(spec.env_var, "") if env is not None else get_env(spec.env_var, "")
        txt = raw_val.strip() if isinstance(raw_val, str) else ""
        if not txt:
            continue
        cur_val = out.get(spec.config_key)
        cur_str = cur_val.strip() if isinstance(cur_val, str) else ""
        if spec.config_key in hand_set_keys or cur_str:
            continue
        try:
            normalized = spec.normalizer(txt)
        except (ValueError, TypeError) as exc:
            red_raw = redact_text(txt)[:120]
            err_msg = redact_text(str(exc))[:200]
            warn_key = (spec.env_var, red_raw)
            if not warn_once or warn_key not in _WARNED_INVALID_ENV_SEEDS:
                if warn_once:
                    _WARNED_INVALID_ENV_SEEDS.add(warn_key)
                _LOGGER.warning(
                    "Ignoring invalid %s=%r for %s (%s). Expected %s.",
                    spec.env_var,
                    red_raw,
                    spec.config_key,
                    err_msg,
                    spec.format_hint,
                )
            warnings.append(
                EnvConfigSeedWarning(
                    env_var=spec.env_var,
                    config_key=spec.config_key,
                    raw_value=red_raw,
                    error_message=err_msg,
                    format_hint=spec.format_hint,
                )
            )
            continue
        if normalized:
            out[spec.config_key] = normalized
            seeded.append(spec.config_key)
    return EnvConfigSeedResult(values=out, seeded_keys=tuple(seeded), warnings=tuple(warnings))


__all__ = [
    "CONFIG_HAND_SET_KEYS_META_KEY",
    "ENV_CONFIG_SEED_SPECS",
    "EnvConfigSeedResult",
    "EnvConfigSeedSpec",
    "EnvConfigSeedWarning",
    "clear_env_seed_warning_cache",
    "merge_hand_set_seed_keys",
    "parse_hand_set_seed_keys",
    "resolve_env_config_seeds",
]
