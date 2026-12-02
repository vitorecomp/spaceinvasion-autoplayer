"""Pure BeautifulSoup parser for SpaceInvasion Classic `internalSpecs` (Specialization)."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, Tag

from backend.core.redaction import redact_text
from backend.core.specialization import (
    SPECIALIZATION_MAX_TIER,
    VALID_SPECIALIZATION_PATHS,
    SpecializationCandidate,
    SpecializationPageData,
    SpecializationPathBlock,
    empty_specialization_tiers,
    specialization_deny_reason,
)

SPECIALIZATION_CONTROL_SELECTOR: str = "a, button, input, form, [onclick]"
_INTERACTIVE_INPUT_TYPES: frozenset[str] = frozenset({"submit", "button", "image"})
_HIDDEN_STYLE_RE: re.Pattern[str] = re.compile(
    r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", re.IGNORECASE | re.ASCII
)
_TIER_NUM_RE: re.Pattern[str] = re.compile(r"\b(?:tier|stufe)\s*([1-4])\b", re.IGNORECASE | re.ASCII)
_FREE_POINTS_AFTER_RE: re.Pattern[str] = re.compile(
    r"\b(?:free|available|unspent|remaining|freie|verfügbare|verfuegbare)\s+"
    r"(?:specialization\s+|spezialisierungs\s*)?points?(?:e)?\s*[:=]?\s*(\d{1,3})\b",
    re.IGNORECASE,
)
_FREE_POINTS_BEFORE_RE: re.Pattern[str] = re.compile(
    r"\b(\d{1,3})\s+(?:free|available|unspent|remaining|freie|verfügbare|verfuegbare)\s+"
    r"(?:specialization\s+|spezialisierungs\s*)?points?(?:e)?\b",
    re.IGNORECASE,
)


def _norm_ws(raw: object) -> str:
    return " ".join(str(raw or "").split())


def _class_tokens(tag: Tag) -> list[str]:
    cls_raw = tag.get("class")
    return [str(c) for c in cls_raw] if isinstance(cls_raw, list) else str(cls_raw or "").split()


def _match_path_title(title_text: str) -> str | None:
    low = _norm_ws(title_text).lower()
    if not low or len(low) > 64:
        return None
    if "miner" in low or "minen" in low:
        return "miner"
    if "fleeter" in low or "flotten" in low:
        return "fleeter"
    if "researcher" in low or "forscher" in low:
        return "researcher"
    if "alien" in low:
        return "alien"
    return None


def _extract_block_title(block: Tag) -> tuple[str | None, str]:
    raw_attr = block.get("data-spec-path")
    if isinstance(raw_attr, str) and (matched := _match_path_title(raw_attr)) is not None:
        return matched, _norm_ws(raw_attr)
    title_el = block.select_one(".spec-cl__title")
    if isinstance(title_el, Tag):
        txt = _norm_ws(title_el.get_text(" ", strip=True))
        if (matched := _match_path_title(txt)) is not None:
            return matched, txt
    for tok in _class_tokens(block):
        if tok.lower().startswith("spec-cl--"):
            slug = tok[9:]
            if (matched := _match_path_title(slug)) is not None:
                return matched, _norm_ws(title_el.get_text(" ", strip=True)) if isinstance(title_el, Tag) else slug
    for child in block.find_all(["div", "h1", "h2", "h3", "h4", "span", "th", "legend"], recursive=True):
        if not isinstance(child, Tag):
            continue
        if child.find(class_=["enabled-yes", "enabled-no", "spec-tier"]) is not None:
            continue
        if child.find("table") is not None:
            continue
        txt = _norm_ws(child.get_text(" ", strip=True))
        if (matched := _match_path_title(txt)) is not None:
            return matched, txt
    return None, ""


def _find_path_blocks(soup: BeautifulSoup) -> dict[str, tuple[Tag, str]]:
    candidates: list[tuple[Tag, str, str]] = []
    for elem in soup.find_all(["div", "section"]):
        if not isinstance(elem, Tag):
            continue
        cls_list = {c.lower() for c in _class_tokens(elem)}
        has_tiers = "spec-cl" in cls_list or bool(elem.select("div.enabled-yes, div.enabled-no, .spec-tier"))
        if not has_tiers:
            raw_attr = elem.get("data-spec-path")
            if not (isinstance(raw_attr, str) and _match_path_title(raw_attr) is not None):
                continue
        path_key, title_txt = _extract_block_title(elem)
        if path_key is not None:
            candidates.append((elem, path_key, title_txt))

    candidate_ids = {id(elem) for elem, _, _ in candidates}
    leaf_blocks: dict[str, tuple[Tag, str]] = {}
    for elem, path_key, title_txt in candidates:
        has_nested_candidate = any(
            id(desc) in candidate_ids for desc in elem.find_all(["div", "section"]) if desc is not elem
        )
        if has_nested_candidate:
            continue
        if path_key not in leaf_blocks:
            leaf_blocks[path_key] = (elem, title_txt)
    return leaf_blocks


def _is_hidden_or_disabled(tag: Tag) -> bool:
    if tag.has_attr("disabled"):
        return True
    style = str(tag.get("style") or "")
    return bool(style and _HIDDEN_STYLE_RE.search(style))


def _has_interactive_descendant(container: Tag) -> bool:
    for desc in container.find_all(["a", "button", "input"]):
        if not isinstance(desc, Tag) or desc is container or _is_hidden_or_disabled(desc):
            continue
        dname = str(desc.name or "").lower()
        if dname == "button":
            return True
        if dname == "input" and str(desc.get("type") or "").strip().lower() in _INTERACTIVE_INPUT_TYPES:
            return True
        if dname == "a" and (str(desc.get("href") or "").strip() or str(desc.get("onclick") or "").strip()):
            return True
    return False


def _is_clickable_candidate(tag: Tag) -> bool:
    if _is_hidden_or_disabled(tag):
        return False
    tname = str(tag.name or "").lower()
    href = str(tag.get("href") or "").strip()
    onclick = str(tag.get("onclick") or "").strip()
    if tname == "input":
        itype = str(tag.get("type") or "").strip().lower()
        return itype in _INTERACTIVE_INPUT_TYPES
    if tname == "button":
        return True
    if tname == "a":
        return bool(href or onclick)
    if tname == "form":
        if _has_interactive_descendant(tag):
            return False
        return bool(str(tag.get("action") or "").strip() or onclick)
    if onclick:
        return not _has_interactive_descendant(tag)
    return False


def _extract_tier_hint(tag: Tag, block: Tag) -> int | None:
    cur: Tag | None = tag
    while cur is not None and cur is not block:
        cls_list = [c.lower() for c in _class_tokens(cur)]
        if "spec-tier" in cls_list:
            name_el = cur.select_one(".spec-tier__name")
            txt = (
                _norm_ws(name_el.get_text(" ", strip=True))
                if isinstance(name_el, Tag)
                else _norm_ws(cur.get_text(" ", strip=True))
            )
            m = _TIER_NUM_RE.search(txt)
            return int(m.group(1)) if m is not None else None
        if any(c in ("enabled-yes", "enabled-no") for c in cls_list):
            m = _TIER_NUM_RE.search(_norm_ws(cur.get_text(" ", strip=True)))
            if m is not None:
                return int(m.group(1))
            return None
        cur = cur.parent if isinstance(cur.parent, Tag) else None
    return None


def _extract_control_text(tag: Tag) -> str:
    txt = _norm_ws(tag.get_text(" ", strip=True))
    if txt:
        return txt
    for attr in ("value", "title", "aria-label", "alt"):
        val = _norm_ws(tag.get(attr))
        if val:
            return val
    return ""


def _extract_local_context(tag: Tag, block: Tag) -> str:
    container: Tag | None = None
    cur: Tag | None = tag.parent if isinstance(tag.parent, Tag) else None
    while cur is not None and cur is not block:
        if str(cur.name or "").lower() in ("td", "form"):
            container = cur
            break
        cur = cur.parent if isinstance(cur.parent, Tag) else None
    if container is None:
        return ""
    if container.find("ul") is not None or container.find("table") is not None:
        return ""
    # Collect only non-control text inside the immediate cell/form so sibling controls do not bleed into each other.
    chunks: list[str] = []
    for node in container.find_all(string=True):
        parent = node.parent
        if not isinstance(parent, Tag):
            continue
        anc: Tag | None = parent
        inside_other_ctrl = False
        while anc is not None and anc is not container:
            if anc is not tag and str(anc.name or "").lower() in ("a", "button", "input", "script", "style"):
                inside_other_ctrl = True
                break
            anc = anc.parent if isinstance(anc.parent, Tag) else None
        if not inside_other_ctrl and (piece := _norm_ws(node)):
            chunks.append(piece)
    return " ".join(chunks)[:200]


def _extract_form_action(tag: Tag, block: Tag) -> str | None:
    if str(tag.name or "").lower() == "form":
        raw_act = str(tag.get("action") or "").strip()
        return raw_act or None
    cur: Tag | None = tag.parent if isinstance(tag.parent, Tag) else None
    while cur is not None and cur is not block:
        if str(cur.name or "").lower() == "form":
            raw_act = str(cur.get("action") or "").strip()
            return raw_act or None
        cur = cur.parent if isinstance(cur.parent, Tag) else None
    return None


def _collect_block_candidates(
    block: Tag,
    path: str,
    doc_index_map: dict[int, int],
) -> tuple[tuple[SpecializationCandidate, ...], tuple[SpecializationCandidate, ...]]:
    eligible: list[SpecializationCandidate] = []
    denied: list[SpecializationCandidate] = []
    for elem in block.select(SPECIALIZATION_CONTROL_SELECTOR):
        if not isinstance(elem, Tag) or not _is_clickable_candidate(elem):
            continue
        doc_idx = doc_index_map.get(id(elem), -1)
        if doc_idx < 0:
            continue
        tname = str(elem.name or "").lower()
        raw_text = _extract_control_text(elem)
        raw_href = str(elem.get("href") or "").strip() or None
        raw_onclick = str(elem.get("onclick") or "").strip() or None
        raw_form_action = _extract_form_action(elem, block)
        cls_txt = " ".join(_class_tokens(elem))
        extra_attrs = " ".join(
            part
            for part in (
                str(elem.get("id") or ""),
                str(elem.get("name") or ""),
                str(elem.get("title") or ""),
                str(elem.get("aria-label") or ""),
                str(elem.get("value") or ""),
                cls_txt,
            )
            if part
        )
        local_ctx = _extract_local_context(elem, block)
        reason = specialization_deny_reason(
            text=raw_text,
            href=raw_href,
            onclick=raw_onclick,
            form_action=raw_form_action,
            extra_attrs=extra_attrs,
            context_text=local_ctx,
        )
        cand = SpecializationCandidate(
            index=-1 if reason is not None else len(eligible),
            doc_index=doc_idx,
            path=path,
            tier_hint=_extract_tier_hint(elem, block),
            tag=tname,
            text=redact_text(raw_text)[:200],
            href=redact_text(raw_href)[:400] if raw_href is not None else None,
            onclick=redact_text(raw_onclick)[:400] if raw_onclick is not None else None,
            form_action=redact_text(raw_form_action)[:400] if raw_form_action is not None else None,
            denied=reason is not None,
            deny_reason=reason,
        )
        (denied if reason is not None else eligible).append(cand)
    return tuple(eligible), tuple(denied)


def _extract_explicit_free_points(soup: BeautifulSoup, path_block_ids: set[int]) -> int | None:
    chunks: list[str] = []
    for node in soup.find_all(string=True):
        parent = node.parent
        if not isinstance(parent, Tag):
            continue
        if str(parent.name or "").lower() in ("script", "style", "noscript"):
            continue
        cur: Tag | None = parent
        inside_path = False
        while cur is not None:
            if id(cur) in path_block_ids:
                inside_path = True
                break
            cur = cur.parent if isinstance(cur.parent, Tag) else None
        if inside_path:
            continue
        txt = _norm_ws(node)
        if txt:
            chunks.append(txt)
    joined = " ".join(chunks)
    for rx in (_FREE_POINTS_AFTER_RE, _FREE_POINTS_BEFORE_RE):
        m = rx.search(joined)
        if m is not None:
            return max(0, int(m.group(1)))
    return None


def parse_specialization_page(html: str | None) -> SpecializationPageData | None:
    """Parse `internalSpecs` HTML into tiers, free points, and per-path clickable candidates. Never raises."""
    if not isinstance(html, str) or not html.strip():
        return None
    try:
        soup = BeautifulSoup(html, "html.parser")
        doc_index_map = {id(el): idx for idx, el in enumerate(soup.select(SPECIALIZATION_CONTROL_SELECTOR))}
        matched_blocks = _find_path_blocks(soup)
        earned_milestones = len(soup.select(".glyphicons-ok-circle"))
        missing_milestones = len(soup.select(".glyphicons-remove-circle"))
        total_milestones = earned_milestones + missing_milestones
        path_block_ids = {id(block) for block, _ in matched_blocks.values()}
        explicit_free = _extract_explicit_free_points(soup, path_block_ids)

        if not matched_blocks and total_milestones == 0 and explicit_free is None:
            return None

        tiers = empty_specialization_tiers()
        paths: dict[str, SpecializationPathBlock] = {}
        for path in VALID_SPECIALIZATION_PATHS:
            entry = matched_blocks.get(path)
            if entry is None:
                paths[path] = SpecializationPathBlock(
                    path=path,
                    title=path,
                    tier=0,
                    candidates=(),
                    denied_candidates=(),
                )
                continue
            block_tag, title_txt = entry
            if block_tag.select(".spec-tier"):
                active_cnt = len(block_tag.select(".spec-tier.is-done, .spec-tier.is-active"))
            else:
                active_cnt = len(block_tag.select("div.enabled-yes"))
            tier_val = max(0, min(SPECIALIZATION_MAX_TIER, active_cnt))
            tiers[path] = tier_val
            elig, den = _collect_block_candidates(block_tag, path, doc_index_map)
            paths[path] = SpecializationPathBlock(
                path=path,
                title=title_txt or path,
                tier=tier_val,
                candidates=elig,
                denied_candidates=den,
            )

        spent_points = sum(tiers.values())
        if explicit_free is not None:
            free_points = explicit_free
        elif total_milestones > 0:
            free_points = max(0, earned_milestones - spent_points)
        else:
            free_points = 0

        reset_el = soup.find(id="counter-reset")
        reset_txt = _norm_ws(reset_el.get_text(" ", strip=True)) if isinstance(reset_el, Tag) else None

        return SpecializationPageData(
            tiers=tiers,
            free_points=free_points,
            earned_milestones=earned_milestones,
            total_milestones=total_milestones,
            reset_countdown_text=reset_txt or None,
            paths=paths,
        )
    except (TypeError, ValueError, AttributeError, LookupError):
        return None


__all__ = [
    "SPECIALIZATION_CONTROL_SELECTOR",
    "parse_specialization_page",
]
