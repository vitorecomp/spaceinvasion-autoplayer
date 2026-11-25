"""Pure HTML parser for SpaceInvasion Classic Teleporter (`b18`) detail and portal inspection pages."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
import re

from bs4 import BeautifulSoup
from bs4.element import Tag

from backend.core.coercion import parse_game_int
from backend.core.redaction import redact_text
from backend.parsing._common import HMS_TIMER_RE, collapse_ws, tag_text
from backend.parsing._teleporter_candidates import (
    TeleporterCandidate,
    extract_teleporter_candidates,
    teleporter_candidate_to_dict,
)

_MAIN_SELECTORS: tuple[str, ...] = (".page-content", "#page-content", "main", "#content", "body")
_HTML_CAP: int = 24_000
_TEXT_CAP: int = 4_000
_PROSE_NOISE_RE = re.compile(
    r"\b(?:needed|required|to activate|to open|to create|per level|ben[oö]tigt|um .*? zu|pro stufe|cost[s]?|kosten)\b",
    re.IGNORECASE,
)
_LEVEL_RE = re.compile(
    r"(?:Teleporter\s*(?:\(\s*(?:Level|Stufe|Lvl)\s*(\d{1,3})\s*\)|\s+(?:Level|Stufe|Lvl)\s*(\d{1,3}))"
    r"|\b(?:Current\s*level|Aktuelle\s*Stufe|Level|Stufe)\s*[:=]?\s*(\d{1,3})\b)",
    re.IGNORECASE,
)
_PARTICLE_PAIR_RE = re.compile(
    r"(?:(?:particles?|partikel|charge|ladung|stored|loaded|vorrat|capacity|kapazit[äa]t)[^0-9\n]{0,40})?"
    r"(\d[\d.,']*)\s*/\s*(\d[\d.,']*)\s*(?:particles?|partikel)?",
    re.IGNORECASE,
)
_PARTICLE_LABEL_RE = re.compile(
    r"(?:current\s+particles?|loaded\s+particles?|particles?\s+loaded|stored\s+particles?|"
    r"aktuelle\s+partikel|geladene\s+partikel|partikelvorrat|particles?|partikel)\s*[:=]\s*(\d[\d.,']*)",
    re.IGNORECASE,
)
_PARTICLE_UNIT_RE = re.compile(r"\b(\d[\d.,']*)\s*(?:particles?|partikel)\b", re.IGNORECASE)
_PARTICLE_MAX_LABEL_RE = re.compile(
    r"(?:max(?:imum)?\.?\s*(?:particles?|partikel|capacity)|kapazit[äa]t|storage\s*capacity)\s*[:=]?\s*(\d[\d.,']*)",
    re.IGNORECASE,
)
_CHARGE_RATE_RE = re.compile(
    r"([+-]?\s*\d[\d.,']*(?:\.\d+)?)\s*(?:particles?|partikel)?\s*/\s*(?:h|hr|hour|stunde|std)\b",
    re.IGNORECASE,
)
_ENERGY_SURPLUS_RE = re.compile(
    r"(?:surplus\s+energy|free\s+energy|unused\s+energy|energy\s+surplus|[üu]bersch[üu]ssige\s+energie|"
    r"freie\s+energie|energie[üu]berschuss|energy\s+balance|energiebilanz)\s*[:=]?\s*([+-]?\d[\d.,']*)",
    re.IGNORECASE,
)
_ACTIVE_PORTAL_RE = re.compile(
    r"\b(?:wormhole\s+(?:is\s+)?(?:active|open|connected|ready)|wurmloch\s+(?:ist\s+)?(?:aktiv|ge[öo]ffnet)|"
    r"portal\s+(?:is\s+)?(?:active|open)|teleporter\s+(?:is\s+)?active|active\s+wormhole)\b",
    re.IGNORECASE,
)
_INACTIVE_PORTAL_RE = re.compile(
    r"\b(?:not\s+active|inactive|inaktiv|no\s+active\s+wormhole|kein\s+aktives\s+wurmloch|"
    r"wormhole\s+(?:closed|inactive)|wurmloch\s+(?:geschlossen|inaktiv)|offline|not\s+activated|nicht\s+aktiviert)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TeleporterPageData:
    """Tolerantly parsed representation of Teleporter building/detail/economy HTML."""

    level: int
    particles_current: int | None
    particles_max: int | None
    portal_active: bool | None
    portal_countdown_text: str | None
    portal_countdown_seconds: int | None
    charge_rate_text: str | None
    surplus_energy: int | None
    urplasma_detected: bool
    candidates: tuple[TeleporterCandidate, ...]
    page_text: str
    html: str


def _parse_int_token(raw: str) -> int:
    clean = str(raw or "").strip()
    if not clean:
        return 0
    neg = clean.startswith("-")
    val = parse_game_int(clean.lstrip("+-"))
    return -val if neg else val


def _extract_main_scope(soup: BeautifulSoup) -> Tag | BeautifulSoup:
    for sel in _MAIN_SELECTORS:
        found = soup.select_one(sel)
        if isinstance(found, Tag):
            return found
    return soup


def _extract_embedded_json_fields(raw_html: str) -> tuple[int | None, int | None, int | None, bool | None, int | None]:
    level: int | None = None
    cur: int | None = None
    pmax: int | None = None
    active: bool | None = None
    cd_s: int | None = None
    for match in re.finditer(r"(\{[^{}]{2,2000}\})", raw_html):
        blob = match.group(1)
        if not re.search(r"particle|partikel|teleporter|wormhole|wurmloch", blob, re.IGNORECASE):
            continue
        try:
            parsed = json.loads(blob)
        except ValueError:
            continue
        if not isinstance(parsed, Mapping):
            continue
        for key in ("particles", "currentParticles", "particles_current", "partikel"):
            if key in parsed and isinstance(parsed[key], (int, float)) and not isinstance(parsed[key], bool):
                cur = max(0, int(parsed[key]))
                break
        for key in ("maxParticles", "particlesMax", "particles_max", "max_particles", "capacity"):
            if key in parsed and isinstance(parsed[key], (int, float)) and not isinstance(parsed[key], bool):
                pmax = max(0, int(parsed[key]))
                break
        if "level" in parsed and isinstance(parsed["level"], (int, float)) and not isinstance(parsed["level"], bool):
            level = max(0, int(parsed["level"]))
        if "active" in parsed and isinstance(parsed["active"], bool):
            active = bool(parsed["active"])
        for key in ("countdown", "remaining", "timeLeft", "seconds"):
            if key in parsed and isinstance(parsed[key], (int, float)) and not isinstance(parsed[key], bool):
                cd_s = max(0, int(parsed[key]))
                break
    return level, cur, pmax, active, cd_s


def _parse_timer_seconds(text: str) -> tuple[str | None, int | None]:
    m_timer = HMS_TIMER_RE.search(text)
    if not m_timer:
        return None, None
    if m_timer.group(2) is not None and m_timer.group(3) is not None and m_timer.group(4) is not None:
        days = int(m_timer.group(1) or 0)
        hrs = int(m_timer.group(2))
        mins = int(m_timer.group(3))
        secs = int(m_timer.group(4))
        total = ((days * 24 + hrs) * 3600) + mins * 60 + secs
        return m_timer.group(0), total
    if m_timer.group(5) is not None and m_timer.group(6) is not None:
        mins = int(m_timer.group(5))
        secs = int(m_timer.group(6))
        return m_timer.group(0), mins * 60 + secs
    return None, None


def _extract_particles_from_scope(scope: Tag | BeautifulSoup, text: str) -> tuple[int | None, int | None]:
    cur: int | None = None
    pmax: int | None = None

    # 1. Table row or slash pairs mentioning particles/charge (`12.345 / 50.000`).
    for segment in _iter_text_segments(scope, text):
        low = segment.lower()
        has_kw = ("particle" in low) or ("partikel" in low) or ("charge" in low) or ("ladung" in low)
        if not has_kw:
            continue
        m_pair = _PARTICLE_PAIR_RE.search(segment)
        if m_pair and ("/" in m_pair.group(0)):
            c_val = _parse_int_token(m_pair.group(1))
            m_val = _parse_int_token(m_pair.group(2))
            if m_val >= 1000 and c_val <= max(m_val * 10, 10_000_000):
                return c_val, m_val

    # 2. Explicitly labeled particle counters (ignore descriptive requirements prose).
    for segment in _iter_text_segments(scope, text):
        if _PROSE_NOISE_RE.search(segment):
            continue
        m_lbl = _PARTICLE_LABEL_RE.search(segment)
        if m_lbl:
            cur = _parse_int_token(m_lbl.group(1))
            break
    if cur is None:
        for segment in _iter_text_segments(scope, text):
            if _PROSE_NOISE_RE.search(segment):
                continue
            m_unit = _PARTICLE_UNIT_RE.search(segment)
            if m_unit:
                cur = _parse_int_token(m_unit.group(1))
                break

    m_max = _PARTICLE_MAX_LABEL_RE.search(text)
    if m_max:
        pmax = _parse_int_token(m_max.group(1))
    return cur, pmax


def _iter_text_segments(scope: Tag | BeautifulSoup, fallback_text: str) -> list[str]:
    segments: list[str] = []
    for row in scope.find_all(["tr", "li", "p", "div"]):
        txt = tag_text(row)
        if txt and len(txt) <= 240:
            segments.append(txt)
    if fallback_text:
        for line in fallback_text.splitlines():
            clean = collapse_ws(line)
            if clean:
                segments.append(clean)
        segments.append(fallback_text)
    return segments


def _extract_portal_status(scope: Tag | BeautifulSoup, text: str) -> tuple[bool | None, str | None, int | None]:
    portal_active: bool | None = None
    if _INACTIVE_PORTAL_RE.search(text):
        portal_active = False
    elif _ACTIVE_PORTAL_RE.search(text):
        portal_active = True

    cd_text: str | None = None
    cd_secs: int | None = None
    for segment in _iter_text_segments(scope, text):
        low = segment.lower()
        if any(tok in low for tok in ("wormhole", "wurmloch", "portal", "active", "aktiv", "remaining", "restzeit")):
            t_txt, t_secs = _parse_timer_seconds(segment)
            if t_secs is not None:
                cd_text, cd_secs = t_txt, t_secs
                if portal_active is None and t_secs > 0 and not _INACTIVE_PORTAL_RE.search(segment):
                    portal_active = True
                break
    return portal_active, cd_text, cd_secs


def parse_teleporter_detail(
    html: str,
    *,
    economy_html: str = "",
    buildings_level_hint: int | None = None,
) -> TeleporterPageData:
    """Tolerantly parse `internalDetail&type=building&id=18` (+ optional economy/building hints)."""
    raw = html if isinstance(html, str) else ""
    soup = BeautifulSoup(raw, "html.parser")
    scope = _extract_main_scope(soup)
    raw_text = tag_text(scope)
    redacted_text = redact_text(raw_text)[:_TEXT_CAP]
    redacted_html = redact_text(str(scope))[:_HTML_CAP]

    j_lvl, j_cur, j_max, j_active, j_cd = _extract_embedded_json_fields(raw)
    level = j_lvl if j_lvl is not None else 0
    if level <= 0:
        m_lvl = _LEVEL_RE.search(raw_text)
        if m_lvl:
            lvl_tok = next((g for g in m_lvl.groups() if g is not None), "")
            if lvl_tok:
                level = max(0, _parse_int_token(lvl_tok))
    if level <= 0 and buildings_level_hint is not None and buildings_level_hint > 0:
        level = int(buildings_level_hint)

    p_cur, p_max = _extract_particles_from_scope(scope, raw_text)
    if p_cur is None:
        p_cur = j_cur
    if p_max is None:
        p_max = j_max

    portal_active, cd_text, cd_secs = _extract_portal_status(scope, raw_text)
    if portal_active is None:
        portal_active = j_active
    if cd_secs is None and j_cd is not None:
        cd_secs = j_cd

    m_rate = _CHARGE_RATE_RE.search(raw_text)
    charge_rate_text = redact_text(collapse_ws(m_rate.group(0)))[:80] if m_rate else None

    surplus_energy: int | None = None
    for blob in (
        raw_text,
        collapse_ws(BeautifulSoup(economy_html, "html.parser").get_text(" ", strip=True)) if economy_html else "",
    ):
        if not blob:
            continue
        m_eng = _ENERGY_SURPLUS_RE.search(blob)
        if m_eng:
            surplus_energy = _parse_int_token(m_eng.group(1))
            break

    candidates, urplasma_detected = extract_teleporter_candidates(scope)
    return TeleporterPageData(
        level=max(0, level),
        particles_current=p_cur,
        particles_max=p_max,
        portal_active=portal_active,
        portal_countdown_text=cd_text,
        portal_countdown_seconds=cd_secs,
        charge_rate_text=charge_rate_text,
        surplus_energy=surplus_energy,
        urplasma_detected=urplasma_detected,
        candidates=candidates,
        page_text=redacted_text,
        html=redacted_html,
    )


def teleporter_page_to_dict(data: TeleporterPageData) -> dict[str, object]:
    """Serialize `TeleporterPageData` into a redacted JSON-safe inspection payload."""
    return {
        "level": data.level,
        "particles_current": data.particles_current,
        "particles_max": data.particles_max,
        "portal_active": data.portal_active,
        "portal_countdown_text": data.portal_countdown_text,
        "portal_countdown_seconds": data.portal_countdown_seconds,
        "charge_rate_text": data.charge_rate_text,
        "surplus_energy": data.surplus_energy,
        "urplasma_detected": data.urplasma_detected,
        "candidates": [teleporter_candidate_to_dict(c) for c in data.candidates],
        "page_text": data.page_text,
        "html": data.html,
    }


__all__ = [
    "TeleporterCandidate",
    "TeleporterPageData",
    "parse_teleporter_detail",
    "teleporter_candidate_to_dict",
    "teleporter_page_to_dict",
]
