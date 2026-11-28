"""Pure HTML parsers for safe mission dialog close detection and header planet-switch inspection."""

from __future__ import annotations

from dataclasses import dataclass
import re

from bs4 import BeautifulSoup, Tag

from backend.parsing._common import attr_str, collapse_ws, tag_text
from backend.parsing._missions_redact import _visible_tag_hidden

_MODAL_CSS = (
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
_CLOSE_CLASS_RE = re.compile(r"(?:^|[-_\s])(?:close|dismiss)(?:$|[-_\s])", re.IGNORECASE | re.ASCII)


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


def has_visible_mission_modal(html: str) -> bool:
    """Return True if any visible dialog/modal container is present in `html`."""
    soup = BeautifulSoup(html or "", "html.parser")
    return any(isinstance(node, Tag) and not _visible_tag_hidden(node) for node in soup.select(_MODAL_CSS))


def is_safe_dialog_close_tag(node: Tag) -> bool:
    """Return True only when `node` explicitly denotes close/cancel and carries no submit/price wording."""
    if node.attrs is None or _visible_tag_hidden(node):
        return False
    cls = " ".join(str(c) for c in (node.get("class") or []))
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
    return bool(
        txt in _CLOSE_TEXT_TOKENS
        or aria in _CLOSE_TEXT_TOKENS
        or title in _CLOSE_TEXT_TOKENS
        or has_dismiss
        or _CLOSE_CLASS_RE.search(cls)
    )


def inspect_dialog_close_candidates(html: str) -> DialogCloseInspection:
    """Inspect visible modals in `html`; return `unambiguous=True` iff exactly one safe close control exists."""
    soup = BeautifulSoup(html or "", "html.parser")
    modals = [node for node in soup.select(_MODAL_CSS) if isinstance(node, Tag) and not _visible_tag_hidden(node)]
    if not modals:
        return DialogCloseInspection(False, False, 0, "", "", "", "")
    seen: set[int] = set()
    matches: list[Tag] = []
    for modal in modals:
        for ctrl in modal.select(
            'button, a, input[type="button"], [role="button"], '
            "[data-dismiss], [data-bs-dismiss], [data-close], [data-oddsclose], .ui-dialog-titlebar-close"
        ):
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


def parse_header_planet_options(html: str) -> tuple[HeaderPlanetOption, ...]:
    """Parse header `<select name='planet'>` options (`newPlanet=<id>`) cleanly from page HTML."""
    soup = BeautifulSoup(html or "", "html.parser")
    sel = soup.select_one('form[name="fselect"] select[name="planet"]') or soup.select_one('select[name="planet"]')
    if not isinstance(sel, Tag):
        return ()
    out: list[HeaderPlanetOption] = []
    seen_pids: set[int] = set()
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
    "has_visible_mission_modal",
    "inspect_dialog_close_candidates",
    "is_safe_dialog_close_tag",
    "parse_header_planet_options",
    "truncate_redacted_html",
]
