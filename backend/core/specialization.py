"""Environment configuration, path constants, deny-list guards, and pure models for Specialization."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re

from backend.core.coercion import coerce_int
from backend.core.env import get_env
from backend.core.redaction import redact_text

SPECIALIZATION_ENV_VAR: str = "SPACEINVASION_SPECIALIZATION"
VALID_SPECIALIZATION_PATHS: tuple[str, ...] = ("miner", "fleeter", "researcher", "alien")
SPECIALIZATION_MAX_TIER: int = 4
SPECIALIZATION_POINT_MILESTONES: tuple[int, ...] = (
    2_000_000,
    10_000_000,
    20_000_000,
    30_000_000,
    50_000_000,
)
SPECIALIZATION_FAILURE_PAUSE_SECONDS: float = 24.0 * 3600.0

# Deny-list terms that must never be clicked on internalSpecs (reset, shop, premium, Urplasma, boosters).
SPECIALIZATION_DENY_TERMS: tuple[str, ...] = (
    "shop",
    "urplasma",
    "premium",
    "buy",
    "booster",
    "reset",
    "reest",
    "kaufen",
    "zurücksetzen",
    "zuruecksetzen",
    "vip",
    "checkout",
    "payment",
)

_CURRENCY_SYMBOL_RE: re.Pattern[str] = re.compile(r"[€$£¥₹]")
_CURRENCY_CODE_PRICE_RE: re.Pattern[str] = re.compile(
    r"(?:\b(?:eur|usd|gbp|chf)\s*\d|\d[\d.,\s]*(?:eur|usd|gbp|chf)\b)",
    re.IGNORECASE | re.ASCII,
)
_PAID_UNIT_RE: re.Pattern[str] = re.compile(
    r"\d[\d.,\s]*(?:urplasma|up\b|credits?\b|coins?\b|gold\b)",
    re.IGNORECASE | re.ASCII,
)
_EXPLICIT_PRICE_RE: re.Pattern[str] = re.compile(r"\b(?:price|preis)\s*[:=]", re.IGNORECASE | re.ASCII)
_DECIMAL_PRICE_RE: re.Pattern[str] = re.compile(r"\b\d+[.,]\d{2}\s*(?:€|eur|usd|\$|£)", re.IGNORECASE)


@dataclass(frozen=True)
class SpecializationEnvConfig:
    """Parsed `SPACEINVASION_SPECIALIZATION` configuration."""

    configured: tuple[str, ...]
    invalid_tokens: tuple[str, ...]
    enabled: bool
    raw: str


@dataclass(frozen=True)
class SpecializationCandidate:
    """Single clickable element observed inside a specialization path block."""

    index: int
    doc_index: int
    path: str
    tier_hint: int | None
    tag: str
    text: str
    href: str | None = None
    onclick: str | None = None
    form_action: str | None = None
    denied: bool = False
    deny_reason: str | None = None


@dataclass(frozen=True)
class SpecializationPathBlock:
    """Parsed block for one of the four specialization paths."""

    path: str
    title: str
    tier: int
    candidates: tuple[SpecializationCandidate, ...]
    denied_candidates: tuple[SpecializationCandidate, ...]


@dataclass(frozen=True)
class SpecializationPageData:
    """Complete parsed representation of `internalSpecs`."""

    tiers: dict[str, int]
    free_points: int
    earned_milestones: int
    total_milestones: int
    reset_countdown_text: str | None
    paths: dict[str, SpecializationPathBlock]


def empty_specialization_tiers() -> dict[str, int]:
    """Return a fresh zeroed tier map for all four specialization paths."""
    return {path: 0 for path in VALID_SPECIALIZATION_PATHS}


def normalize_specialization_path(raw: object) -> str | None:
    """Normalize a single specialization path name, returning None when unknown."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    return cleaned if cleaned in VALID_SPECIALIZATION_PATHS else None


def parse_specialization_env(raw: str | None) -> SpecializationEnvConfig:
    """Parse `SPACEINVASION_SPECIALIZATION` into an ordered list of valid paths (fail-closed on unknown names)."""
    cleaned_raw = str(raw or "").strip()
    if not cleaned_raw:
        return SpecializationEnvConfig(configured=(), invalid_tokens=(), enabled=False, raw="")
    valid: list[str] = []
    invalid: list[str] = []
    for part in cleaned_raw.split(","):
        tok = part.strip()
        if not tok:
            continue
        norm = normalize_specialization_path(tok)
        if norm is None:
            if tok not in invalid:
                invalid.append(tok)
        elif norm not in valid:
            valid.append(norm)
    if invalid:
        return SpecializationEnvConfig(
            configured=(),
            invalid_tokens=tuple(invalid),
            enabled=False,
            raw=cleaned_raw,
        )
    return SpecializationEnvConfig(
        configured=tuple(valid),
        invalid_tokens=(),
        enabled=bool(valid),
        raw=cleaned_raw,
    )


def load_specialization_env() -> SpecializationEnvConfig:
    """Read and parse `SPACEINVASION_SPECIALIZATION` via `backend.core.env.get_env`."""
    return parse_specialization_env(get_env(SPECIALIZATION_ENV_VAR))


def choose_next_specialization_path(
    configured: Sequence[str],
    tiers: Mapping[str, object],
) -> str | None:
    """Return the first configured specialization path currently below Tier 4, or None."""
    for raw_path in configured:
        path = normalize_specialization_path(raw_path)
        if path is None:
            continue
        cur_tier = max(0, min(SPECIALIZATION_MAX_TIER, coerce_int(tiers.get(path, 0), 0)))
        if cur_tier < SPECIALIZATION_MAX_TIER:
            return path
    return None


def crossed_specialization_milestones(
    prev_points: int | None,
    current_points: int | None,
) -> tuple[int, ...]:
    """Return point milestone thresholds crossed strictly between `prev_points` and `current_points`."""
    if prev_points is None or current_points is None:
        return ()
    if isinstance(prev_points, bool) or isinstance(current_points, bool):
        return ()
    if current_points <= prev_points:
        return ()
    return tuple(m for m in SPECIALIZATION_POINT_MILESTONES if prev_points < m <= current_points)


def specialization_deny_reason(
    *,
    text: str = "",
    href: str | None = None,
    onclick: str | None = None,
    form_action: str | None = None,
    extra_attrs: str = "",
    context_text: str = "",
) -> str | None:
    """Return a non-empty deny reason iff a control/prompt matches deny terms or shows a price."""
    haystack = redact_text(
        " ".join(
            part for part in (text, href or "", onclick or "", form_action or "", extra_attrs, context_text) if part
        )
    )
    low = haystack.lower()
    for term in SPECIALIZATION_DENY_TERMS:
        if term in low:
            return f"deny_term:{term}"
    if (
        _CURRENCY_SYMBOL_RE.search(haystack)
        or _CURRENCY_CODE_PRICE_RE.search(haystack)
        or _PAID_UNIT_RE.search(haystack)
        or _EXPLICIT_PRICE_RE.search(haystack)
        or _DECIMAL_PRICE_RE.search(haystack)
    ):
        return "price_pattern"
    return None


def is_denied_specialization_control(
    *,
    text: str = "",
    href: str | None = None,
    onclick: str | None = None,
    form_action: str | None = None,
    extra_attrs: str = "",
    context_text: str = "",
) -> bool:
    """Return True iff the control matches the specialization deny-list or displays a price."""
    return (
        specialization_deny_reason(
            text=text,
            href=href,
            onclick=onclick,
            form_action=form_action,
            extra_attrs=extra_attrs,
            context_text=context_text,
        )
        is not None
    )


def is_safe_specialization_confirm_text(text: str) -> bool:
    """Return True iff a JS `confirm()` dialog text mentions no reset/shop/paid/price terms."""
    return specialization_deny_reason(text=str(text or "")) is None


def specialization_candidate_to_dict(candidate: SpecializationCandidate) -> dict[str, object]:
    """Serialize a `SpecializationCandidate` with redacted fields for API responses and alerts."""
    return {
        "index": int(candidate.index),
        "doc_index": int(candidate.doc_index),
        "path": candidate.path,
        "tier_hint": candidate.tier_hint,
        "tag": candidate.tag,
        "text": redact_text(candidate.text),
        "href": redact_text(candidate.href) if candidate.href is not None else None,
        "onclick": redact_text(candidate.onclick) if candidate.onclick is not None else None,
        "form_action": redact_text(candidate.form_action) if candidate.form_action is not None else None,
        "denied": bool(candidate.denied),
        "deny_reason": candidate.deny_reason,
    }


__all__ = [
    "SPECIALIZATION_DENY_TERMS",
    "SPECIALIZATION_ENV_VAR",
    "SPECIALIZATION_FAILURE_PAUSE_SECONDS",
    "SPECIALIZATION_MAX_TIER",
    "SPECIALIZATION_POINT_MILESTONES",
    "VALID_SPECIALIZATION_PATHS",
    "SpecializationCandidate",
    "SpecializationEnvConfig",
    "SpecializationPageData",
    "SpecializationPathBlock",
    "choose_next_specialization_path",
    "crossed_specialization_milestones",
    "empty_specialization_tiers",
    "is_denied_specialization_control",
    "is_safe_specialization_confirm_text",
    "load_specialization_env",
    "normalize_specialization_path",
    "parse_specialization_env",
    "specialization_candidate_to_dict",
    "specialization_deny_reason",
]
