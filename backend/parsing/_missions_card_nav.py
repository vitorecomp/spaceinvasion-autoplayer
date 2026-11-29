"""Pure HTML parsers for safe mission dialog close detection and header planet-switch inspection."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re

from bs4 import BeautifulSoup, Tag

from backend.parsing._common import attr_str, collapse_ws, tag_text
from backend.parsing._missions_redact import _visible_tag_hidden

_MODAL_CSS = (
    "#bmu-q-overlay, .bmu-q-win, #bmu-q-confirm, "
    ".bmu-q-modal, .bmu-modal, [class*='bmu-q-'][class*='modal'], [class*='bmu-q-'][class*='dlg'], "
    "[class*='bmu-q-'][class*='dialog'], [class*='bmu-q-'][class*='pop'], .se-modal, #se-modal, "
    ".ui-dialog, [role='dialog'], .modal, [id*='modal'], [id*='dialog']"
)
_NEW_PLANET_RE = re.compile(r"newplanet=(\d+)", re.IGNORECASE | re.ASCII)
_FORBIDDEN_CLOSE_RE = re.compile(
    r"(?:\b(?:confirm|start|accept|pick|choose|submit|ok|yes|ja|buy|price|cost|urplasma|bits|weekly|spend|claim)\b|[€$£])",
    re.IGNORECASE | re.ASCII,
)
_CLOSE_TEXT_TOKENS: frozenset[str] = frozenset(
    {"close", "schließen", "schliessen", "cancel", "abbrechen", "abort", "dismiss", "×", "✕", "✖", "x"}
)
_CONFIRM_NO_TEXT_TOKENS: frozenset[str] = frozenset({"no", "nein"})
_SAFE_CLOSE_CLASSES: frozenset[str] = frozenset({"bmu-q-win-x", "bmu-q-cf-no"})
_CLOSE_CLASS_RE = re.compile(r"(?:^|[-_\s])(?:close|dismiss)(?:$|[-_\s])", re.IGNORECASE | re.ASCII)
_MODAL_CLOSE_SCAN_CSS = (
    'button, a, input[type="button"], [role="button"], .bmu-q-win-x, .bmu-q-cf-no, '
    "[data-dismiss], [data-bs-dismiss], [data-close], [data-oddsclose], .ui-dialog-titlebar-close"
)
_TOP_CONTAINER_SKIP: frozenset[str] = frozenset(
    {"head", "body", "frameset", "frame", "noframes", "script", "style", "link"}
)


@dataclass(frozen=True)
class HeaderPlanetOption:
    """Single `<option>` in header `form[name='fselect'] select[name='planet']`."""

    planet_id: int
    option_value: str
    label: str
    selected: bool


@dataclass(frozen=True)
class DialogCloseInspection:
    """Result of checking opened modals for one unambiguous, non-mutating close control."""

    modal_present: bool
    unambiguous: bool
    candidate_count: int
    close_label: str
    close_class: str
    close_id: str
    dismiss_attr: str


def deduplicate_outer_tags(tags: Sequence[Tag]) -> list[Tag]:
    """Keep only outermost matched tags so nested overlay containers do not duplicate fragments."""
    tag_ids = {id(tag) for tag in tags}
    return [tag for tag in tags if not any(isinstance(p, Tag) and id(p) in tag_ids for p in tag.parents)]


def find_new_visible_modals(before_soup: BeautifulSoup, after_soup: BeautifulSoup) -> list[Tag]:
    """Return newly visible outermost modal/overlay tags present in `after_soup` but not `before_soup`."""
    before_modal_htmls = {
        str(m) for m in before_soup.select(_MODAL_CSS) if isinstance(m, Tag) and not _visible_tag_hidden(m)
    }
    matched = [
        m
        for m in after_soup.select(_MODAL_CSS)
        if isinstance(m, Tag) and not _visible_tag_hidden(m) and str(m) not in before_modal_htmls
    ]
    return deduplicate_outer_tags(matched)


def collect_top_overlay_fragment(before_top_html: str, after_top_html: str) -> str:
    """Extract newly visible `#bmu-q-overlay` / modal / non-frameset elements from top `default_content()` HTML."""
    if not after_top_html:
        return ""
    before_soup = BeautifulSoup(before_top_html or "", "html.parser")
    after_soup = BeautifulSoup(after_top_html, "html.parser")
    new_modals = find_new_visible_modals(before_soup, after_soup)
    if new_modals:
        return "".join(str(m) for m in new_modals)
    before_root = before_soup.body or before_soup.find("html") or before_soup
    after_root = after_soup.body or after_soup.find("html") or after_soup
    before_top = {str(c) for c in before_root.find_all(recursive=False) if isinstance(c, Tag)}
    parts = [
        str(ch)
        for ch in after_root.find_all(recursive=False)
        if isinstance(ch, Tag)
        and not _visible_tag_hidden(ch)
        and (ch.name or "") not in _TOP_CONTAINER_SKIP
        and str(ch) not in before_top
    ]
    return "".join(parts)


def has_visible_mission_modal(html: str) -> bool:
    """Return True if any visible dialog/modal/overlay container is present in `html`."""
    soup = BeautifulSoup(html or "", "html.parser")
    return any(isinstance(node, Tag) and not _visible_tag_hidden(node) for node in soup.select(_MODAL_CSS))


def is_safe_dialog_close_tag(node: Tag) -> bool:
    """Return True only when `node` explicitly denotes close/cancel and carries no submit/price wording."""
    if node.attrs is None or _visible_tag_hidden(node):
        return False
    cls_list = [str(c) for c in (node.get("class") or [])]
    cls = " ".join(cls_list)
    cls_tokens = {c.lower() for c in cls_list}
    aria = collapse_ws(attr_str(node, "aria-label")).lower()
    title = collapse_ws(attr_str(node, "title")).lower()
    txt = collapse_ws(attr_str(node, "value") if (node.name or "") == "input" else tag_text(node)).lower()
    href = attr_str(node, "href")
    onclick = attr_str(node, "onclick")
    combined = " ".join(p for p in (txt, aria, title, href, onclick) if p)
    if _FORBIDDEN_CLOSE_RE.search(combined):
        return False
    has_dismiss = bool(
        attr_str(node, "data-dismiss")
        or attr_str(node, "data-bs-dismiss")
        or attr_str(node, "data-close")
        or attr_str(node, "data-oddsclose")
    )
    in_confirm_box = node.find_parent(id="bmu-q-confirm") is not None
    is_confirm_no = bool("bmu-q-cf-no" in cls_tokens or (in_confirm_box and txt in _CONFIRM_NO_TEXT_TOKENS))
    return bool(
        txt in _CLOSE_TEXT_TOKENS
        or aria in _CLOSE_TEXT_TOKENS
        or title in _CLOSE_TEXT_TOKENS
        or has_dismiss
        or _CLOSE_CLASS_RE.search(cls)
        or bool(cls_tokens & _SAFE_CLOSE_CLASSES)
        or is_confirm_no
    )


def inspect_dialog_close_candidates(html: str) -> DialogCloseInspection:
    """Inspect visible modals in `html`; return `unambiguous=True` iff exactly one safe close control exists."""
    soup = BeautifulSoup(html or "", "html.parser")
    modals = [node for node in soup.select(_MODAL_CSS) if isinstance(node, Tag) and not _visible_tag_hidden(node)]
    if not modals:
        return DialogCloseInspection(False, False, 0, "", "", "", "")
    # `#bmu-q-confirm` sits above `#bmu-q-overlay` (z-index 2147483005 > 2147483000); dismiss it first.
    confirm_modals = [node for node in modals if attr_str(node, "id").lower() == "bmu-q-confirm"]
    target_modals = confirm_modals or deduplicate_outer_tags(modals)
    seen: set[int] = set()
    matches: list[Tag] = []
    for modal in target_modals:
        for ctrl in modal.select(_MODAL_CLOSE_SCAN_CSS):
            if not isinstance(ctrl, Tag) or id(ctrl) in seen or _visible_tag_hidden(ctrl, boundary=modal):
                continue
            seen.add(id(ctrl))
            if is_safe_dialog_close_tag(ctrl):
                matches.append(ctrl)
    if len(matches) != 1:
        return DialogCloseInspection(True, False, len(matches), "", "", "", "")
    one = matches[0]
    label = collapse_ws(attr_str(one, "value") if (one.name or "") == "input" else tag_text(one))
    return DialogCloseInspection(
        modal_present=True,
        unambiguous=True,
        candidate_count=1,
        close_label=label,
        close_class=" ".join(str(c) for c in (one.get("class") or [])),
        close_id=attr_str(one, "id"),
        dismiss_attr=(
            attr_str(one, "data-dismiss")
            or attr_str(one, "data-bs-dismiss")
            or attr_str(one, "data-close")
            or attr_str(one, "data-oddsclose")
        ),
    )


def _is_fleet_target_select(sel: Tag) -> bool:
    for parent in sel.parents:
        if not isinstance(parent, Tag) or parent.name != "form":
            continue
        fname = attr_str(parent, "name").strip().lower()
        faction = attr_str(parent, "action").strip().lower()
        if fname == "fleet" or "internalsendfleet" in faction:
            return True
    return False


def _header_select_tag(soup: BeautifulSoup) -> Tag | None:
    fselect_tag = soup.select_one('form[name="fselect"] select[name="planet"]')
    if isinstance(fselect_tag, Tag):
        return fselect_tag
    for cand in soup.select('select[name="planet"]'):
        if not isinstance(cand, Tag) or _is_fleet_target_select(cand):
            continue
        if any(
            _NEW_PLANET_RE.search(attr_str(opt, "value")) for opt in cand.find_all("option") if isinstance(opt, Tag)
        ):
            return cand
    return None


def parse_header_planet_options(html: str) -> tuple[HeaderPlanetOption, ...]:
    """Parse header `<select name='planet'>` or `#planet-chooser` options (`newPlanet=<id>`) cleanly."""
    soup = BeautifulSoup(html or "", "html.parser")
    out: list[HeaderPlanetOption] = []
    seen_pids: set[int] = set()
    sel = _header_select_tag(soup)
    if isinstance(sel, Tag):
        for opt in sel.find_all("option"):
            if not isinstance(opt, Tag):
                continue
            val = attr_str(opt, "value")
            match = _NEW_PLANET_RE.search(val)
            if not match:
                continue
            pid = int(match.group(1))
            if pid in seen_pids:
                continue
            seen_pids.add(pid)
            out.append(HeaderPlanetOption(pid, val, collapse_ws(tag_text(opt)), opt.has_attr("selected")))
        if out:
            return tuple(out)
    box = soup.select_one('table[onmouseover*="planet-chooser"] .chat_background')
    box_coords = re.search(r"(\d{1,2}:\d{1,3}:\d{1,2})", collapse_ws(tag_text(box)), re.ASCII) if box else None
    href_re = re.compile(r"location\.href\s*=\s*(['\"])(.*?)\1", re.IGNORECASE | re.DOTALL)
    for cell in soup.select("#planet-chooser [onclick]"):
        if not isinstance(cell, Tag):
            continue
        oc = attr_str(cell, "onclick")
        m_pid = _NEW_PLANET_RE.search(oc)
        if not m_pid:
            continue
        pid = int(m_pid.group(1))
        if pid in seen_pids:
            continue
        m_href = href_re.search(oc)
        val = m_href.group(2).strip() if m_href else oc.strip()
        row = cell.find_parent("tr")
        row_classes = " ".join(str(c) for c in (row.get("class") or [])) if isinstance(row, Tag) else ""
        label = collapse_ws(tag_text(row if isinstance(row, Tag) else cell))
        is_sel = "bg-sel-grad-green" in row_classes.lower() or (box_coords is not None and box_coords.group(1) in label)
        seen_pids.add(pid)
        out.append(HeaderPlanetOption(pid, val, label, is_sel))
    return tuple(out)


def truncate_redacted_html(html: str, *, max_chars: int = 32768) -> str:
    """Bound persisted redacted HTML payload size while marking truncation clearly."""
    cleaned = html or ""
    if len(cleaned) <= max_chars:
        return cleaned
    return f"{cleaned[:max_chars]}\n<!-- truncated:{len(cleaned) - max_chars}_chars -->"


__all__ = [
    "DialogCloseInspection",
    "HeaderPlanetOption",
    "collect_top_overlay_fragment",
    "deduplicate_outer_tags",
    "find_new_visible_modals",
    "has_visible_mission_modal",
    "inspect_dialog_close_candidates",
    "is_safe_dialog_close_tag",
    "parse_header_planet_options",
    "truncate_redacted_html",
]
