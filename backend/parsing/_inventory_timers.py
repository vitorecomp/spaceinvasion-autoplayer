"""Parser for ``SI_TPL.ecoOverview`` timers inside ``internalEconomy``."""

from __future__ import annotations

from dataclasses import dataclass
import re

from backend.core.coercion import cap_json_int
from backend.core.redaction import redact_text
from backend.parsing._common import collapse_ws

_ECO_OVERVIEW_RE = re.compile(r"SI_TPL\s*\.\s*ecoOverview\s*=\s*\{(?P<body>[^}]*)\}", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class EcoOverviewTimers:
    """Extracted ``SI_TPL.ecoOverview`` fields (``globalTime`` = overview refresh countdown s; ``prodLeft``/``eventLeft`` = boosts)."""

    found: bool
    global_time: int | None
    prod_left: int | float | str | None
    event_left: int | float | str | None
    raw_redacted_js: str


def _parse_js_field(body: str, key: str) -> int | float | str | None:
    pat = re.compile(rf"(?:^|,)\s*[\"']?{re.escape(key)}[\"']?\s*:\s*([^,\}}]+)", re.IGNORECASE | re.ASCII)
    m = pat.search(body)
    if m is None:
        return None
    raw = m.group(1).strip()
    if not raw or raw.lower() in ("null", "undefined", "false"):
        return None
    if raw[0] in ("'", '"') and len(raw) >= 2 and raw[-1] == raw[0]:
        inner = redact_text(raw[1:-1]).strip()
        if not inner:
            return None
        if inner.isdigit():
            return cap_json_int(int(inner))
        return inner
    try:
        if "." in raw:
            val_f = float(raw)
            return val_f if val_f >= 0 else None
        val_i = int(raw)
        return cap_json_int(val_i) if val_i >= 0 else None
    except ValueError:
        return redact_text(raw)


def parse_eco_overview_timers(html: str) -> EcoOverviewTimers:
    """Parse ``SI_TPL.ecoOverview`` fields (``globalTime``, ``prodLeft``, ``eventLeft``) safely."""
    match = _ECO_OVERVIEW_RE.search(html or "")
    if match is None:
        return EcoOverviewTimers(found=False, global_time=None, prod_left=None, event_left=None, raw_redacted_js="")
    body = match.group("body")
    gt_raw = _parse_js_field(body, "globalTime")
    global_time = int(gt_raw) if isinstance(gt_raw, (int, float)) and not isinstance(gt_raw, bool) else None
    prod_left = _parse_js_field(body, "prodLeft")
    event_left = _parse_js_field(body, "eventLeft")
    scrubbed_body = re.sub(
        r"([\"']?sid[\"']?\s*:\s*)([\"'])[^\"']*\2",
        r"\1\2REDACTED\2",
        body,
        flags=re.IGNORECASE | re.ASCII,
    )
    raw_js = redact_text(f"SI_TPL.ecoOverview={{{collapse_ws(scrubbed_body)}}}")
    return EcoOverviewTimers(
        found=True,
        global_time=global_time,
        prod_left=prod_left,
        event_left=event_left,
        raw_redacted_js=raw_js,
    )


__all__ = ["EcoOverviewTimers", "parse_eco_overview_timers"]
