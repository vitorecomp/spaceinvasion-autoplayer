"""Candidate link/form extraction and Urplasma safety markers for `backend.parsing.teleporter`."""

from __future__ import annotations

from dataclasses import dataclass
import re

from bs4 import BeautifulSoup
from bs4.element import Tag

from backend.core.redaction import redact_text
from backend.parsing._common import attr_opt_str, attr_str, collapse_ws, tag_text

_URPLASMA_RE = re.compile(
    r"\b(?:urplasma|premium|buy|kaufen|shop|boost)\b|\b\d+\s*(?:up|urplasma)\b",
    re.IGNORECASE,
)
_ACTIVATE_HINT_RE = re.compile(
    r"\b(?:activate|activation|open\s*wormhole|create\s*wormhole|aktivieren|wurmloch|portal)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TeleporterCandidate:
    """Interactive link, button, or form found on `internalDetail&type=building&id=18`."""

    kind: str
    index: int
    text: str
    href: str | None
    onclick: str | None
    form_id: str | None
    action: str | None
    input_names: tuple[str, ...]
    urplasma_risk: bool
    activation_like: bool


def _has_urplasma_marker(text: str, attrs_blob: str, tag: Tag | None = None) -> bool:
    combined = f"{text} {attrs_blob}".lower()
    if _URPLASMA_RE.search(combined) or "urplasma" in combined:
        return True
    if tag is not None:
        for img in tag.find_all("img"):
            img_blob = f"{attr_str(img, 'src')} {attr_str(img, 'alt')} {attr_str(img, 'title')} {attr_str(img, 'class')}".lower()
            if "urplasma" in img_blob or "premium" in img_blob or "coin" in img_blob:
                return True
        if "urplasma" in attr_str(tag, "class").lower():
            return True
    return False


def _collect_form_candidates(scope: Tag | BeautifulSoup, idx_start: int) -> tuple[list[TeleporterCandidate], int, bool]:
    out: list[TeleporterCandidate] = []
    idx = idx_start
    found_urplasma = False
    for form in scope.find_all("form"):
        form_id = attr_opt_str(form, "id") or attr_opt_str(form, "name")
        action = attr_opt_str(form, "action")
        input_names = tuple(
            nm for el in form.find_all(["input", "select", "textarea"]) if (nm := attr_str(el, "name").strip())
        )
        btn_texts = [
            collapse_ws(attr_str(b, "value") or tag_text(b))
            for b in form.find_all(["button", "input"])
            if b.name == "button" or attr_str(b, "type").lower() in ("submit", "button", "")
        ]
        form_txt = collapse_ws(" ".join([t for t in btn_texts if t]) or tag_text(form))[:240]
        attrs_blob = f"{action or ''} {form_id or ''} {attr_str(form, 'class')}"
        u_risk = _has_urplasma_marker(f"{tag_text(form)} {form_txt}", attrs_blob, form)
        if u_risk:
            found_urplasma = True
        act_like = bool(_ACTIVATE_HINT_RE.search(f"{form_txt} {action or ''} {form_id or ''}"))
        out.append(
            TeleporterCandidate(
                kind="form",
                index=idx,
                text=redact_text(form_txt),
                href=None,
                onclick=None,
                form_id=redact_text(form_id) if form_id else None,
                action=redact_text(action) if action else None,
                input_names=input_names,
                urplasma_risk=u_risk,
                activation_like=act_like,
            )
        )
        idx += 1
    return out, idx, found_urplasma


def _collect_button_and_link_candidates(
    scope: Tag | BeautifulSoup,
    idx_start: int,
) -> tuple[list[TeleporterCandidate], bool]:
    out: list[TeleporterCandidate] = []
    idx = idx_start
    found_urplasma = False
    for el in scope.find_all(["a", "button"]):
        if el.name == "a":
            href = attr_opt_str(el, "href")
            onclick = attr_opt_str(el, "onclick")
            if not href and not onclick:
                continue
        else:
            if el.find_parent("form") is not None:
                continue
            href = None
            onclick = attr_opt_str(el, "onclick")
        el_text = collapse_ws(tag_text(el) or attr_str(el, "value") or attr_str(el, "title"))[:200]
        parent_row = el.find_parent(["tr", "li", "form", "p"])
        if parent_row is None:
            div_cand = el.find_parent("div")
            if div_cand is not None and div_cand is not scope and len(tag_text(div_cand)) <= 220:
                parent_row = div_cand
        ctx_text = tag_text(parent_row)[:400] if isinstance(parent_row, Tag) else el_text
        attrs_blob = f"{href or ''} {onclick or ''} {attr_str(el, 'class')} {attr_str(el, 'id')}"
        u_risk = _has_urplasma_marker(ctx_text, attrs_blob, parent_row if isinstance(parent_row, Tag) else el)
        if u_risk:
            found_urplasma = True
        act_like = bool(_ACTIVATE_HINT_RE.search(f"{el_text} {href or ''} {onclick or ''}"))
        out.append(
            TeleporterCandidate(
                kind="link" if el.name == "a" else "button",
                index=idx,
                text=redact_text(el_text),
                href=redact_text(href) if href else None,
                onclick=redact_text(onclick) if onclick else None,
                form_id=None,
                action=None,
                input_names=(),
                urplasma_risk=u_risk,
                activation_like=act_like,
            )
        )
        idx += 1
    return out, found_urplasma


def extract_teleporter_candidates(scope: Tag | BeautifulSoup) -> tuple[tuple[TeleporterCandidate, ...], bool]:
    """Collect redacted forms, links, and buttons from the scoped Teleporter detail fragment."""
    page_urplasma = _has_urplasma_marker(tag_text(scope), "", scope if isinstance(scope, Tag) else None)
    form_cands, next_idx, form_urplasma = _collect_form_candidates(scope, 0)
    link_cands, link_urplasma = _collect_button_and_link_candidates(scope, next_idx)
    return tuple([*form_cands, *link_cands]), (page_urplasma or form_urplasma or link_urplasma)


def teleporter_candidate_to_dict(candidate: TeleporterCandidate) -> dict[str, object]:
    """Serialize one `TeleporterCandidate` into a redacted JSON-safe dictionary."""
    return {
        "kind": candidate.kind,
        "index": candidate.index,
        "text": candidate.text,
        "href": candidate.href,
        "onclick": candidate.onclick,
        "form_id": candidate.form_id,
        "action": candidate.action,
        "input_names": list(candidate.input_names),
        "urplasma_risk": candidate.urplasma_risk,
        "activation_like": candidate.activation_like,
    }


__all__ = [
    "TeleporterCandidate",
    "extract_teleporter_candidates",
    "teleporter_candidate_to_dict",
]
