"""Centralized process environment boundary for `backend`, `bin`, and `scripts`."""

from __future__ import annotations

from collections.abc import Callable, MutableMapping
import hashlib
import os
import threading
from urllib.parse import quote, urlparse

PLANNER_PROC_DB_DSN_ENV: str = "SPACEINVASION_PLANNER_PROC_DB_DSN"

_WEBHOOK_CACHE_LOCK = threading.Lock()
_WEBHOOK_CACHE: tuple[str, str, tuple[str, ...], Callable[[str], str]] | None = None


def _process_environ() -> MutableMapping[str, str]:
    """Single centralized boundary accessor for `os.environ`."""
    return os.environ


def get_process_env() -> dict[str, str]:
    """Return a shallow snapshot copy of the current process environment."""
    return dict(_process_environ())


def get_env(name: str, default: str = "") -> str:
    """Read an environment variable through the centralized process-env boundary."""
    return _process_environ().get(name, default)


def pop_env(name: str, default: str = "") -> str:
    """Read and remove an environment variable through the centralized process-env boundary."""
    return _process_environ().pop(name, default)


def set_env(name: str, value: str) -> None:
    """Write an environment variable through the centralized process-env boundary."""
    _process_environ()[name] = value


def setdefault_env(name: str, value: str) -> str:
    """Set an environment variable if unset through the centralized process-env boundary."""
    return _process_environ().setdefault(name, value)


def _build_webhook_scrub_tokens(raw_hook: str) -> tuple[str, ...]:
    candidates: list[str] = [raw_hook]
    try:
        encoded = quote(raw_hook, safe="")
        if encoded and encoded != raw_hook:
            candidates.append(encoded)
        parsed = urlparse(raw_hook)
        if parsed.netloc and parsed.path and parsed.path != "/":
            host_path = f"{parsed.netloc}{parsed.path}"
            base_no_query = f"{parsed.scheme}://{host_path}" if parsed.scheme else host_path
            candidates.extend((base_no_query, host_path))
            if parsed.query:
                candidates.append(f"{host_path}?{parsed.query}")
    except ValueError:
        pass
    return tuple(sorted(set(candidates), key=len, reverse=True))


def _get_active_webhook_entry() -> tuple[str, tuple[str, ...], Callable[[str], str]] | None:
    """Return `(sha256_digest, tokens, scrubber)` for the single active webhook, dropping rotated/cleared URLs."""
    global _WEBHOOK_CACHE
    raw_hook = get_env("SPACEINVASION_ALERT_WEBHOOK_URL", "").strip()
    if not raw_hook:
        if _WEBHOOK_CACHE is not None:
            with _WEBHOOK_CACHE_LOCK:
                _WEBHOOK_CACHE = None
        return None
    cached = _WEBHOOK_CACHE
    if cached is not None and cached[0] == raw_hook:
        return cached[1], cached[2], cached[3]
    digest = hashlib.sha256(raw_hook.encode("utf-8")).hexdigest()
    tokens = _build_webhook_scrub_tokens(raw_hook)

    def _scrub(text: str) -> str:
        out = text
        for tok in tokens:
            if tok in out:
                out = out.replace(tok, "REDACTED")
        return out

    with _WEBHOOK_CACHE_LOCK:
        _WEBHOOK_CACHE = (raw_hook, digest, tokens, _scrub)
    return digest, tokens, _scrub


def resolve_webhook_scrubber() -> tuple[str, Callable[[str], str] | None]:
    """Return `(sha256_digest_or_empty, scrubber_or_none)` for the currently configured webhook URL."""
    entry = _get_active_webhook_entry()
    return (entry[0], entry[2]) if entry is not None else ("", None)


def scrub_configured_webhook(text: str) -> str:
    """Scrub the configured alert webhook URL (and encoded/host-path forms) from text."""
    entry = _get_active_webhook_entry()
    if entry is None:
        return text
    return entry[2](text)
