"""Read-only JS abort-handler inspection and multi-document DOM diffing for `cancel_research`."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re
from typing import Protocol, runtime_checkable

from selenium.common.exceptions import UnexpectedAlertPresentException
from selenium.webdriver.common.by import By

from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.redaction import redact_text
from backend.parsing.models import GameState, RunningResearchRow
from backend.session.auth import AntiBotChallengeError, SpaceInvasionAuthError
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebElementLike
from backend.session.executor._cancel_research_js import (
    DOC_VISIBLE_SNAPSHOT_JS,
    INSPECT_ABORT_HANDLER_JS,
)
from backend.session.executor._protocols import BrowserClientLike
from backend.session.limiter import RateLimitError

ABORT_HANDLER_SOURCE_MAX_CHARS: int = 6000
ABORT_HANDLER_MAX_CALLEES: int = 5
_TEXT_MAX_CHARS: int = 120
_ATTR_MAX_CHARS: int = 240
_INTERACTIVE_TAGS: frozenset[str] = frozenset({"a", "button", "input"})
_FALLBACK_SNAPSHOT_CSS: str = (
    'dialog, [role="dialog"], [role="alertdialog"], '
    "div, section, form, p, span, a, button, input, label, h1, h2, h3, h4, td, th, li"
)
SECURITY_ERRORS: tuple[type[BaseException], ...] = (
    AntiBotChallengeError,
    RateLimitError,
    SpaceInvasionAuthError,
)
ALERT_OR_SECURITY_ERRORS: tuple[type[BaseException], ...] = (
    UnexpectedAlertPresentException,
    AntiBotChallengeError,
    RateLimitError,
    SpaceInvasionAuthError,
)


@runtime_checkable
class _TaggedElement(Protocol):
    @property
    def tag_name(self) -> str: ...


@dataclass(frozen=True)
class AbortHandlerInfo:
    """Redacted JavaScript source of `handleAbortRequest` and up to five named callees."""

    where: str = "missing"
    source: str | None = None
    callees: tuple[tuple[str, str], ...] = ()

    def callees_dict(self) -> dict[str, str]:
        return dict(self.callees)


@dataclass(frozen=True)
class AbortLayerInfo:
    """Read-only visibility and redacted `outerHTML` snapshot of top `#si.abortwarn`."""

    visible: bool = False
    html: str | None = None


@dataclass(frozen=True)
class DocTarget:
    """Identifies either the top document (`frame_id=None, frame_index=None`) or a top-level frame."""

    label: str
    frame_id: str | None = None
    frame_index: int | None = None


ElementSig = tuple[str, str, str, str, str, str]


def el_is_displayed(el: WebElementLike) -> bool:
    """Return True if `el` is displayed, defaulting to True when the stub omits `is_displayed`."""
    try:
        return bool(el.is_displayed())
    except AttributeError:
        return True
    except SELENIUM_NAV_ERRORS:
        return False


def _clean_text(raw: object, *, max_len: int) -> str:
    collapsed = " ".join(str(raw or "").split())
    return redact_text(collapsed)[:max_len]


def _normalize_sig(
    *,
    tag: str,
    el_id: str,
    el_cls: str,
    text: str,
    href: str,
    onclick: str,
) -> ElementSig:
    clean_tag = tag.strip().lower() or "element"
    is_interactive = clean_tag in _INTERACTIVE_TAGS
    return (
        clean_tag,
        _clean_text(el_id, max_len=_TEXT_MAX_CHARS),
        _clean_text(el_cls, max_len=160),
        _clean_text(text, max_len=_TEXT_MAX_CHARS),
        _clean_text(href, max_len=_ATTR_MAX_CHARS) if is_interactive else "",
        _clean_text(onclick, max_len=_ATTR_MAX_CHARS) if is_interactive else "",
    )


def format_element_sig(doc_label: str, sig: ElementSig) -> str:
    """Format one visible-element signature with its document label and redacted attributes."""
    tag, el_id, el_cls, text, href, onclick = sig
    parts: list[str] = [f"<{tag}"]
    if el_id:
        parts.append(f"id={el_id!r}")
    if el_cls:
        parts.append(f"class={el_cls!r}")
    if href:
        parts.append(f"href={href!r}")
    if onclick:
        parts.append(f"onclick={onclick!r}")
    if text:
        parts.append(f"text={text!r}")
    return f"[{doc_label}] {' '.join(parts)}>"


def _el_tag_name(el: WebElementLike) -> str:
    if not isinstance(el, _TaggedElement):
        return "element"
    try:
        return str(el.tag_name or "element").lower()
    except SELENIUM_NAV_ERRORS:
        return "element"


def describe_element_in_doc(doc_label: str, el: WebElementLike) -> str:
    """Describe a Selenium element inside `doc_label` with redacted href/onclick and <=120-char text."""
    tag = _el_tag_name(el)
    attrs: dict[str, str] = {}
    for attr in ("id", "class", "href", "onclick"):
        try:
            attrs[attr] = str(el.get_attribute(attr) or "")
        except SELENIUM_NAV_ERRORS:
            attrs[attr] = ""
    try:
        txt = str(el.text or "")
    except SELENIUM_NAV_ERRORS:
        txt = ""
    sig = _normalize_sig(
        tag=tag,
        el_id=attrs["id"],
        el_cls=attrs["class"],
        text=txt,
        href=attrs["href"],
        onclick=attrs["onclick"],
    )
    return format_element_sig(doc_label, sig)


def inspect_abort_handler(client: BrowserClientLike) -> AbortHandlerInfo:
    """Read `handleAbortRequest` (main or top) and up to five callees without clicking anything."""
    try:
        client._switch_frame("F_Hauptframe")
        raw = client.driver.execute_script(INSPECT_ABORT_HANDLER_JS)
    except ALERT_OR_SECURITY_ERRORS:
        raise
    except SELENIUM_NAV_ERRORS:
        return AbortHandlerInfo()
    if not isinstance(raw, Mapping):
        return AbortHandlerInfo()
    raw_where = str(raw.get("where") or "missing").strip().lower()
    where = raw_where if raw_where in ("main", "top", "missing") else "missing"
    raw_source = raw.get("source")
    source = redact_text(str(raw_source))[:ABORT_HANDLER_SOURCE_MAX_CHARS] if isinstance(raw_source, str) else None
    if source is None:
        where = "missing"
    callees: list[tuple[str, str]] = []
    raw_callees = raw.get("callees")
    if isinstance(raw_callees, Mapping):
        for k, v in raw_callees.items():
            if len(callees) >= ABORT_HANDLER_MAX_CALLEES:
                break
            if not isinstance(v, str) or not v.strip():
                continue
            clean_name = redact_text(str(k)).strip()[:120]
            if clean_name:
                callees.append((clean_name, redact_text(v)[:ABORT_HANDLER_SOURCE_MAX_CHARS]))
    return AbortHandlerInfo(where=where, source=source, callees=tuple(callees))


def discover_document_targets(client: BrowserClientLike) -> list[DocTarget]:
    """Return `[top, frame1, frame2, ...]` for the top document and all top-level frames."""
    targets: list[DocTarget] = [DocTarget(label="top")]
    try:
        client.driver.switch_to.default_content()
        frames = list(client.driver.find_elements(By.CSS_SELECTOR, "iframe, frame"))
    except ALERT_OR_SECURITY_ERRORS:
        raise
    except SELENIUM_NAV_ERRORS:
        return targets
    for idx, frame_el in enumerate(frames):
        try:
            fid = str(frame_el.get_attribute("id") or "").strip()
            fname = str(frame_el.get_attribute("name") or "").strip()
        except SELENIUM_NAV_ERRORS:
            fid, fname = "", ""
        label_name = fid or fname or f"index_{idx}"
        targets.append(DocTarget(label=f"frame:{label_name}", frame_id=fid or None, frame_index=idx))
    return targets


def switch_to_document(client: BrowserClientLike, target: DocTarget) -> bool:
    """Switch driver focus to `target`, returning False if the frame is gone or unreachable."""
    try:
        if target.frame_id is None and target.frame_index is None:
            client.driver.switch_to.default_content()
            return True
        if target.frame_id:
            client._switch_frame(target.frame_id)
            return True
        if target.frame_index is not None:
            client.driver.switch_to.default_content()
            frames = list(client.driver.find_elements(By.CSS_SELECTOR, "iframe, frame"))
            if 0 <= target.frame_index < len(frames):
                client.driver.switch_to.frame(frames[target.frame_index])
                return True
    except ALERT_OR_SECURITY_ERRORS:
        raise
    except SELENIUM_NAV_ERRORS:
        return False
    return False


def _snapshot_current_document(client: BrowserClientLike) -> Counter[ElementSig]:
    counts: Counter[ElementSig] = Counter()
    try:
        raw = client.driver.execute_script(DOC_VISIBLE_SNAPSHOT_JS)
    except ALERT_OR_SECURITY_ERRORS:
        raise
    except SELENIUM_NAV_ERRORS:
        raw = None
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            counts[
                _normalize_sig(
                    tag=str(item.get("tag") or "element"),
                    el_id=str(item.get("id") or ""),
                    el_cls=str(item.get("cls") or ""),
                    text=str(item.get("text") or ""),
                    href=str(item.get("href") or ""),
                    onclick=str(item.get("onclick") or ""),
                )
            ] += 1
        return counts
    try:
        elements = list(client.driver.find_elements(By.CSS_SELECTOR, _FALLBACK_SNAPSHOT_CSS))
    except ALERT_OR_SECURITY_ERRORS:
        raise
    except SELENIUM_NAV_ERRORS:
        return counts
    for el in elements:
        if not el_is_displayed(el):
            continue
        tag = _el_tag_name(el)
        try:
            el_id = str(el.get_attribute("id") or "")
            el_cls = str(el.get_attribute("class") or "")
            txt = str(el.text or "")
            href = str(el.get_attribute("href") or "") if tag in _INTERACTIVE_TAGS else ""
            onclick = str(el.get_attribute("onclick") or "") if tag in _INTERACTIVE_TAGS else ""
        except SELENIUM_NAV_ERRORS:
            continue
        if tag not in _INTERACTIVE_TAGS and not el_id and not el_cls and not txt.strip():
            continue
        counts[_normalize_sig(tag=tag, el_id=el_id, el_cls=el_cls, text=txt, href=href, onclick=onclick)] += 1
    return counts


def snapshot_visible_documents(client: BrowserClientLike) -> dict[str, Counter[ElementSig]]:
    """Capture visible-element multisets across `top` and every reachable same-origin frame."""
    snapshots: dict[str, Counter[ElementSig]] = {}
    for target in discover_document_targets(client):
        if not switch_to_document(client, target):
            continue
        snapshots[target.label] = _snapshot_current_document(client)
    return snapshots


def diff_visible_documents(
    before: Mapping[str, Counter[ElementSig]],
    after: Mapping[str, Counter[ElementSig]],
    *,
    max_entries: int = 40,
) -> tuple[str, ...]:
    """Return formatted entries for visible elements that appeared after the click, labeled by document."""
    doc_order = sorted(
        after.keys(),
        key=lambda d: (0 if d == "top" else (1 if d == "frame:F_Hauptframe" else 2), d),
    )
    interactive: list[str] = []
    other: list[str] = []
    for doc_label in doc_order:
        delta = after[doc_label] - before.get(doc_label, Counter())
        for sig, count in delta.items():
            entry = format_element_sig(doc_label, sig)
            bucket = interactive if sig[0] in _INTERACTIVE_TAGS else other
            for _ in range(min(count, 3)):
                bucket.append(entry)
    return tuple((interactive + other)[:max_entries])


_NEWPLANET_RE: re.Pattern[str] = re.compile(r"newplanet=(\d+)", re.IGNORECASE | re.ASCII)


def resolve_research_planet_id_from_state(state: GameState) -> int | None:
    """Return the planet_id named by `state.active_queues` for an active research job, if any."""
    planets_by_coords = {normalize_coords(p.coords): p.planet_id for p in state.planets if normalize_coords(p.coords)}
    planet_ids = {p.planet_id for p in state.planets}
    for job in state.active_queues:
        if job.category != "research":
            continue
        for candidate in (
            normalize_coords(job.origin_coords),
            extract_coords_from_text(job.name),
            extract_coords_from_text(job.detail),
        ):
            if candidate and candidate in planets_by_coords:
                return planets_by_coords[candidate]
        for text in (job.name, job.detail):
            match = _NEWPLANET_RE.search(text or "")
            if match:
                pid = int(match.group(1))
                if pid in planet_ids:
                    return pid
    return None


def build_cancel_inspection(
    row: RunningResearchRow | None,
    *,
    page_pid: int | None,
    matches_expected: bool,
    confirmation_kind: str | None = None,
    confirmation_detail: str | None = None,
    observed_after_click: Sequence[str] = (),
    abort_handler: AbortHandlerInfo | None = None,
    abort_layer: AbortLayerInfo | None = None,
    abort_layer_candidates: Sequence[str] = (),
) -> dict[str, object]:
    """Assemble the redacted inspection dictionary returned by `cancel_research`."""
    return {
        "running": row is not None,
        "matches_expected": matches_expected,
        "page_planet_id": page_pid,
        "row_planet_id": row.planet_id if row is not None else None,
        "row_planet_coords": row.planet_coords if row is not None else "",
        "row_research_id": row.research_id if row is not None else None,
        "row_name": row.name if row is not None else "",
        "row_level": row.level if row is not None else None,
        "row_text": row.row_text if row is not None else None,
        "remaining_text": row.remaining_text if row is not None else "",
        "progress_text": row.progress_text if row is not None else "",
        "has_cancel_anchor": row.has_cancel_anchor if row is not None else False,
        "cancel_text": row.cancel_text if row is not None else None,
        "cancel_href": row.cancel_href if row is not None else None,
        "other_anchor_hrefs": list(row.other_anchor_hrefs) if row is not None else [],
        "confirmation_kind": confirmation_kind,
        "confirmation_detail": confirmation_detail,
        "observed_after_click": list(observed_after_click),
        "abort_handler_where": abort_handler.where if abort_handler is not None else None,
        "abort_handler_source": abort_handler.source if abort_handler is not None else None,
        "abort_handler_callees": abort_handler.callees_dict() if abort_handler is not None else {},
        "abort_layer_visible": abort_layer.visible if abort_layer is not None else False,
        "abort_layer_html": abort_layer.html if abort_layer is not None else None,
        "abort_layer_candidates": list(abort_layer_candidates),
    }
