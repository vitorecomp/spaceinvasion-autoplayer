"""Centralized process environment boundary for `backend`, `bin`, and `scripts`."""

from __future__ import annotations

from collections.abc import MutableMapping
import os
from urllib.parse import quote, urlparse

PLANNER_PROC_DB_DSN_ENV: str = "SPACEINVASION_PLANNER_PROC_DB_DSN"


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


def scrub_configured_webhook(text: str) -> str:
    """Scrub the configured alert webhook URL (and encoded/host-path forms) from text."""
    raw_hook = get_env("SPACEINVASION_ALERT_WEBHOOK_URL", "").strip()
    if not raw_hook:
        return text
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
    out = text
    for tok in sorted(set(candidates), key=len, reverse=True):
        if tok in out:
            out = out.replace(tok, "REDACTED")
    return out
