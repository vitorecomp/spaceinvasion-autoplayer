"""HTML candidate parsing and refusal checks for `alien_explore`."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, Tag

from backend.core.redaction import redact_text

ALLOWED_ALIEN_EXPLORE_PAGES: tuple[str, ...] = (
    "internalAlien",
    "internalAlienScan",
    "internalAlienShop",
    "internalAlienBossRanking",
)

_FORBIDDEN_WORDS: tuple[str, ...] = (
    "urplasma",
    "shop",
    "buy",
    "premium",
    "vip",
    "extended",
    "invisible",
    "abort",
    "delete",
)

_ALLOWED_ACTION_RE = re.compile(
    r"(?:^|[?&#'\"\s])action\s*=\s*(internalAlien[A-Za-z0-9_]*|internalSendFleet[A-Za-z0-9_]*|internalFleet[A-Za-z0-9_]*)(?:$|[&#'\"\s;])",
    re.IGNORECASE,
)
_HIDDEN_STYLE_RE = re.compile(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", re.IGNORECASE)


def _strip_chrome_nodes(soup: BeautifulSoup) -> Tag | BeautifulSoup:
    for tag_name in ("script", "style", "noscript"):
        for node in soup.find_all(tag_name):
            node.decompose()
    for chrome_sel in (".header-wrapper", ".teaser-outer", "#acc-overview", "#planet-overview"):
        for node in soup.select(chrome_sel):
            node.decompose()
    for selector in (".page-content", "#page-content", "main"):
        match = soup.select_one(selector)
        if isinstance(match, Tag):
            return match
    return soup.body if isinstance(soup.body, Tag) else soup


def _has_urplasma_class(tag: Tag) -> bool:
    nodes: list[Tag] = [tag]
    nodes.extend(child for child in tag.find_all(True) if isinstance(child, Tag))
    for node in nodes:
        raw_cls = node.get("class")
        if isinstance(raw_cls, list):
            joined = " ".join(str(c) for c in raw_cls)
        elif isinstance(raw_cls, str):
            joined = raw_cls
        else:
            joined = ""
        if "urplasma" in joined.lower():
            return True
    return False


def _element_is_hidden(tag: Tag) -> bool:
    cur: Tag | None = tag
    while isinstance(cur, Tag):
        if cur.has_attr("hidden"):
            return True
        if cur.name == "input" and str(cur.get("type") or "").lower() == "hidden":
            return True
        style = str(cur.get("style") or "")
        if style and _HIDDEN_STYLE_RE.search(style):
            return True
        parent = cur.parent
        cur = parent if isinstance(parent, Tag) else None
    return False


def evaluate_refusal(
    *,
    texts: tuple[str, ...],
    target_action_str: str,
    urplasma_class: bool,
) -> list[str]:
    """Return refusal reasons for an element based on text/action/class rules."""
    reasons: list[str] = []
    haystack = " ".join(t for t in texts if t).lower()
    for word in _FORBIDDEN_WORDS:
        if word in haystack:
            reasons.append(f"contains forbidden term {word!r}")
    if urplasma_class:
        reasons.append("contains urplasma icon class")
    if _ALLOWED_ACTION_RE.search(target_action_str or "") is None:
        reasons.append("does not target internalAlien*, internalSendFleet*, or internalFleet*")
    return reasons


def _extract_form_inputs(form: Tag) -> tuple[dict[str, str], list[str]]:
    inputs: dict[str, str] = {}
    extra_texts: list[str] = []
    for ctrl in form.find_all(["input", "select", "textarea"]):
        if not isinstance(ctrl, Tag):
            continue
        title = str(ctrl.get("title") or "")
        if title:
            extra_texts.append(title)
        ctrl_type = str(ctrl.get("type") or "").lower()
        if ctrl.name == "input" and ctrl_type in ("submit", "button"):
            val_txt = str(ctrl.get("value") or "")
            if val_txt:
                extra_texts.append(val_txt)
        name = str(ctrl.get("name") or "").strip()
        if not name:
            continue
        if name.lower() == "sid":
            inputs[name] = "[REDACTED]"
            continue
        if ctrl.name == "select":
            opt = ctrl.find("option", selected=True) or ctrl.find("option")
            raw_val = (
                str(opt.get("value"))
                if isinstance(opt, Tag) and opt.has_attr("value")
                else (opt.get_text(strip=True) if isinstance(opt, Tag) else "")
            )
        elif ctrl.name == "textarea":
            raw_val = ctrl.get_text()
        else:
            raw_val = str(ctrl.get("value") or "")
        inputs[name] = redact_text(raw_val)
    for btn in form.find_all("button"):
        if isinstance(btn, Tag):
            extra_texts.append(str(btn.get("title") or ""))
            extra_texts.append(btn.get_text(" ", strip=True))
    return (inputs, extra_texts)


def _extract_links(root: Tag | BeautifulSoup, *, href_contains: str | None) -> list[dict[str, object]]:
    links: list[dict[str, object]] = []
    for idx, link in enumerate(root.find_all("a")):
        if not isinstance(link, Tag):
            continue
        text = " ".join(link.get_text(" ", strip=True).split())
        raw_href = str(link.get("href") or "")
        raw_onclick = str(link.get("onclick") or "")
        title = str(link.get("title") or "")
        img_texts = tuple(
            f"{img.get('alt', '')} {img.get('title', '')}" for img in link.find_all("img") if isinstance(img, Tag)
        )
        reasons = evaluate_refusal(
            texts=(text, raw_href, raw_onclick, title, *img_texts),
            target_action_str=f"{raw_href} {raw_onclick}",
            urplasma_class=_has_urplasma_class(link),
        )
        matched = href_contains is not None and (href_contains in raw_href or href_contains in raw_onclick)
        links.append(
            {
                "index": idx,
                "text": redact_text(text),
                "href": redact_text(raw_href),
                "onclick": redact_text(raw_onclick),
                "title": redact_text(title),
                "matched": matched,
                "refused": bool(reasons),
                "refuse_reason": "; ".join(reasons) if reasons else None,
            }
        )
    return links


def _extract_forms(root: Tag | BeautifulSoup, *, form_id: str | None) -> list[dict[str, object]]:
    forms: list[dict[str, object]] = []
    for idx, form in enumerate(root.find_all("form")):
        if not isinstance(form, Tag):
            continue
        fid = str(form.get("id") or "")
        raw_action = str(form.get("action") or "")
        raw_onclick = str(form.get("onclick") or "")
        title = str(form.get("title") or "")
        method = str(form.get("method") or "GET").upper()
        form_text = " ".join(form.get_text(" ", strip=True).split())
        inputs, extra_texts = _extract_form_inputs(form)
        reasons = evaluate_refusal(
            texts=(form_text, raw_action, raw_onclick, title, *extra_texts),
            target_action_str=raw_action,
            urplasma_class=_has_urplasma_class(form),
        )
        matched = form_id is not None and bool(fid and fid == form_id)
        forms.append(
            {
                "index": idx,
                "id": fid,
                "action": redact_text(raw_action),
                "method": method,
                "inputs": inputs,
                "matched": matched,
                "refused": bool(reasons),
                "refuse_reason": "; ".join(reasons) if reasons else None,
            }
        )
    return forms


def _extract_buttons(root: Tag | BeautifulSoup) -> list[dict[str, object]]:
    buttons: list[dict[str, object]] = []
    seen_ids: set[int] = set()
    for btn in root.select('button, input[type="button"], input[type="submit"], [role="button"]'):
        if not isinstance(btn, Tag) or id(btn) in seen_ids or _element_is_hidden(btn):
            continue
        seen_ids.add(id(btn))
        btn_text = (
            str(btn.get("value") or "") if btn.name == "input" else " ".join(btn.get_text(" ", strip=True).split())
        )
        raw_onclick = str(btn.get("onclick") or "")
        title = str(btn.get("title") or "")
        parent_form = btn.find_parent("form")
        parent_fid = str(parent_form.get("id") or "") if isinstance(parent_form, Tag) else ""
        parent_action = str(parent_form.get("action") or "") if isinstance(parent_form, Tag) else ""
        raw_type = str(btn.get("type") or "").strip().lower()
        is_submit_btn = (btn.name == "input" and raw_type == "submit") or (
            btn.name == "button" and raw_type in ("", "submit")
        )
        target_str = (
            raw_onclick if "action=" in raw_onclick.lower() else (parent_action if is_submit_btn else raw_onclick)
        )
        reasons = evaluate_refusal(
            texts=(btn_text, raw_onclick, title, parent_action),
            target_action_str=target_str,
            urplasma_class=_has_urplasma_class(btn),
        )
        buttons.append(
            {
                "index": len(buttons),
                "id": str(btn.get("id") or ""),
                "name": str(btn.get("name") or ""),
                "text": redact_text(btn_text),
                "onclick": redact_text(raw_onclick),
                "title": redact_text(title),
                "form_id": parent_fid,
                "refused": bool(reasons),
                "refuse_reason": "; ".join(reasons) if reasons else None,
            }
        )
    return buttons


def extract_alien_explore_candidates(
    html: str,
    *,
    href_contains: str | None = None,
    form_id: str | None = None,
) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
    """Return `(links, forms, buttons)` candidate dictionaries with refusal metadata."""
    soup = BeautifulSoup(html or "", "html.parser")
    root = _strip_chrome_nodes(soup)
    return (
        _extract_links(root, href_contains=href_contains),
        _extract_forms(root, form_id=form_id),
        _extract_buttons(root),
    )


def build_explore_dry_run_result(
    *,
    page: str,
    url: str,
    links: list[dict[str, object]],
    forms: list[dict[str, object]],
    buttons: list[dict[str, object]],
    matched_count: int,
    dry_run: bool = True,
    message: str,
) -> dict[str, object]:
    """Assemble the structured dry-run or pre-click refusal payload for `alien_explore`."""
    return {
        "executed": False,
        "dry_run": dry_run,
        "page": page,
        "url": redact_text(url),
        "links": links,
        "forms": forms,
        "buttons": buttons,
        "matched_count": matched_count,
        "message": message,
    }


__all__ = [
    "ALLOWED_ALIEN_EXPLORE_PAGES",
    "build_explore_dry_run_result",
    "evaluate_refusal",
    "extract_alien_explore_candidates",
]
