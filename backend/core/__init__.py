"""Core domain models, SpaceInvasion Classic Wiki catalog, configuration, and redaction utilities."""

from __future__ import annotations

import importlib
from types import ModuleType

__all__ = ["catalog", "coercion", "config", "coords", "model", "redaction", "settings"]


def __getattr__(name: str) -> ModuleType:
    if name in __all__:
        mod = importlib.import_module(f"backend.core.{name}")
        globals()[name] = mod
        return mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


from backend.core.env import resolve_webhook_scrubber as _resolve_webhook_scrubber  # noqa: E402
from backend.core.env import scrub_configured_webhook as _scrub_configured_webhook  # noqa: E402
from backend.core.redaction import register_text_scrubber as _register_text_scrubber  # noqa: E402

_register_text_scrubber(_scrub_configured_webhook, resolver=_resolve_webhook_scrubber)
