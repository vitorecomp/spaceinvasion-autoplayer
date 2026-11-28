"""Pure HTML parser and post-click safety checks for guarded daily mission card inspection."""

from __future__ import annotations

from dataclasses import dataclass
import re

from bs4 import BeautifulSoup, Tag

from backend.core.redaction import redact_text
from backend.parsing._common import attr_str, collapse_ws, tag_text
from backend.parsing._missions_redact import _extract_visible_panel_text, _visible_tag_hidden

ALLOWED_MISSIONS_OPEN_CARDS: tuple[str, ...] = ("Debris Harvest",)

_COUNTER_RE = re.compile(r"(\d+)\s*/\s*(\d+)", re.ASCII)
_PRICE_OR_URPLASMA_RE = re.compile(
    r"(?:[€$£]|\d[\d.,]*\s*(?:eur|usd|urplasma|up)\b|\b(?:eur|usd|urplasma)\b|"
    r"\b(?:buy|price|cost|purchase|kaufen|preis|kosten|real\s*money|echtgeld)\b|\bspend\s+\d+\b)",
    re.IGNORECASE | re.ASCII,
)
_WEEKLY_HINT_RE = re.compile(r"(?:\bchoose\s+a\s+mission\b|\bweekly\b|\bw[oö]chentlich)", re.IGNORECASE | re.ASCII)
_MODAL_SELECTOR = (
    ".bmu-q-modal, .bmu-modal, [class*='bmu-q-'][class*='modal'], [class*='bmu-q-'][class*='dlg'], "
    "[class*='bmu-q-'][class*='dialog'], [class*='bmu-q-'][class*='pop'], .ui-dialog, "
    "[role='dialog'], .modal, [id*='modal'], [id*='dialog']"
)


@dataclass(frozen=True)
class DailyMissionsCounter:
    """Parsed `Daily missions` progress header (e.g. `0 / 4`)."""

    completed: int | None
    total: int | None
    raw_text: str


@dataclass(frozen=True)
class DailyMissionCardSpec:
    """Metadata for a matched daily mission card inside `#uni-quests`."""

    title: str
    bits_text: str
    tooltip: str
    card_html: str
    card_text: str


@dataclass(frozen=True)
class MissionCardClickTargetInspection:
    """Pre-click verification result for `missions_inspect(open_card=...)`."""

    requested_title: str
    card: DailyMissionCardSpec | None
    daily_counter: DailyMissionsCounter
    match_count: int
    blocked_reason: str | None
    blocked_code: str | None


@dataclass(frozen=True)
class OpenedMissionControlSpec:
    """Clickable submit/confirm/link control discovered in newly opened mission UI."""

    tag: str
    text: str
    input_type: str
    safe_target: str
    has_price_or_currency: bool
    price_reason: str


@dataclass(frozen=True)
class OpenedMissionDialogExtraction:
    """Post-click diff and safety audit after clicking the daily mission card once."""

    opened_detected: bool
    opened_html: str
    opened_text: str
    confirm_controls: tuple[OpenedMissionControlSpec, ...]
    daily_counter_before: DailyMissionsCounter
    daily_counter_after: DailyMissionsCounter
    panel_changed: bool
    has_price_or_currency: bool
    blocked_reason: str | None
    blocked_code: str | None


def text_has_mission_price_or_currency(text: str) -> str | None:
    """Return matched token if `text` references Urplasma, UP, currency, or paid purchase."""
    match = _PRICE_OR_URPLASMA_RE.search(text or "")
    return collapse_ws(match.group(0)) if match else None


def validate_missions_open_card_param(raw: str | None) -> tuple[str, str | None, str | None]:
    """Normalize `open_card` and return `(target, error_code, error_message)`."""
    cleaned = collapse_ws(raw or "")
    if not cleaned:
        return "", None, None
    low = cleaned.lower()
    if "choose a mission" in low or "weekly" in low:
        return cleaned, "weekly_bar_forbidden", "Refused: clicking the weekly 'Choose a mission!' bar is forbidden."
    if "urplasma" in low:
        return cleaned, "urplasma_mission_forbidden", "Refused: 'Urplasma Mission' card is strictly forbidden."
    if cleaned not in ALLOWED_MISSIONS_OPEN_CARDS:
        opts = ", ".join(repr(item) for item in ALLOWED_MISSIONS_OPEN_CARDS)
        return cleaned, "unsupported_mission_open_card", f"Unsupported open_card {cleaned!r}; only {opts} is allowed."
    return cleaned, None, None


def parse_daily_missions_counter(html: str) -> DailyMissionsCounter:
    """Extract the `Daily missions X / Y` counter from `#uni-quests` or full HTML."""
    soup = BeautifulSoup(html or "", "html.parser")
    for hdr in soup.select(".bmu-q-strip-hd"):
        if isinstance(hdr, Tag) and (match := _COUNTER_RE.search(collapse_ws(tag_text(hdr)))):
            done_n, total_n = int(match.group(1)), int(match.group(2))
            return DailyMissionsCounter(done_n, total_n, f"{done_n} / {total_n}")
    return DailyMissionsCounter(None, None, "")


def _card_title_text(card: Tag) -> str:
    title_el = card.select_one(".bmu-q-strip-t")
    if isinstance(title_el, Tag):
        return collapse_ws(tag_text(title_el))
    link = card.find(["a", "button"])
    if isinstance(link, Tag):
        return re.sub(r"\s+\d+\s+bits\b.*$", "", collapse_ws(tag_text(link)), flags=re.IGNORECASE).strip()
    return collapse_ws(tag_text(card))


def _is_weekly_node(node: Tag) -> bool:
    cls = {c.lower() for c in (node.get("class") or [])}
    return bool(
        "bmu-q-strip-w" in cls
        or "bmu-q-bar" in cls
        or node.has_attr("data-weekly")
        or node.find_parent(class_="bmu-q-strip-w") is not None
        or node.find_parent(attrs={"data-weekly": True}) is not None
    )


def _card_price_reason(card: Tag, card_text: str, tooltip: str) -> str | None:
    chunks = [card_text, tooltip, attr_str(card, "onclick"), attr_str(card, "href")]
    for sub in card.find_all(["a", "button", "span", "div"]):
        if isinstance(sub, Tag):
            chunks.extend(attr_str(sub, k) for k in ("title", "href", "onclick", "data-price", "data-cost"))
    return next((hit for chunk in chunks if (hit := text_has_mission_price_or_currency(chunk))), None)


def _blocked_target(
    target: str, counter: DailyMissionsCounter, count: int, reason: str | None, code: str
) -> MissionCardClickTargetInspection:
    return MissionCardClickTargetInspection(target, None, counter, count, reason, code)


def inspect_missions_card_target(panel_html: str, card_title: str) -> MissionCardClickTargetInspection:
    """Locate and safety-check the single whitelisted daily card (`Debris Harvest`) before clicking."""
    target, err_code, err_msg = validate_missions_open_card_param(card_title)
    counter = parse_daily_missions_counter(panel_html)
    if err_code is not None:
        return _blocked_target(target, counter, 0, err_msg, err_code)

    soup = BeautifulSoup(panel_html or "", "html.parser")
    root = soup.select_one("#uni-quests") or soup
    weekly_hits = [
        el
        for el in root.select(".bmu-q-strip-w, [data-weekly], .bmu-q-bar")
        if isinstance(el, Tag) and not _visible_tag_hidden(el, boundary=root) and target.lower() in tag_text(el).lower()
    ]
    if weekly_hits:
        return _blocked_target(
            target,
            counter,
            len(weekly_hits),
            "Refused: matching element sits inside the weekly bar.",
            "weekly_bar_forbidden",
        )
    daily_nodes = [
        c
        for c in root.select(".bmu-q-strip-d .bmu-q-strip-c")
        if isinstance(c, Tag) and not _visible_tag_hidden(c, boundary=root)
    ] or [
        c
        for c in root.select(".bmu-q-card")
        if isinstance(c, Tag) and not _visible_tag_hidden(c, boundary=root) and not _is_weekly_node(c)
    ]
    matches = [c for c in daily_nodes if _card_title_text(c).lower() == target.lower() and not _is_weekly_node(c)]
    if len(matches) != 1:
        code = "mission_card_ambiguous" if len(matches) > 1 else "mission_card_not_found"
        return _blocked_target(
            target, counter, len(matches), f"Expected 1 visible daily card {target!r}, found {len(matches)}.", code
        )

    card = matches[0]
    card_text = _extract_visible_panel_text(card)
    tooltip = collapse_ws(attr_str(card, "title"))
    price_hit = _card_price_reason(card, card_text, tooltip)
    if _WEEKLY_HINT_RE.search(card_text) or _WEEKLY_HINT_RE.search(tooltip):
        return _blocked_target(
            target, counter, 1, "Refused: matched card carries weekly selector wording.", "weekly_bar_forbidden"
        )
    if price_hit is not None:
        return _blocked_target(
            target,
            counter,
            1,
            f"Refused: price/Urplasma marker {price_hit!r} detected on card.",
            "mission_price_or_urplasma_detected",
        )

    bits_el = card.select_one(".bmu-q-strip-bits")
    spec = DailyMissionCardSpec(
        title=_card_title_text(card),
        bits_text=collapse_ws(tag_text(bits_el)) if isinstance(bits_el, Tag) else "",
        tooltip=tooltip,
        card_html=str(card),
        card_text=card_text,
    )
    return MissionCardClickTargetInspection(target, spec, counter, 1, None, None)


def _collect_controls(fragment_soup: BeautifulSoup) -> tuple[OpenedMissionControlSpec, ...]:
    controls: list[OpenedMissionControlSpec] = []
    for node in fragment_soup.select(
        'button, a, input[type="submit"], input[type="button"], [role="button"], [onclick]'
    ):
        if not isinstance(node, Tag) or _visible_tag_hidden(node):
            continue
        if (node.name or "") == "div" and "bmu-q-strip-c" in (node.get("class") or []):
            continue
        input_type = attr_str(node, "type").lower()
        label = collapse_ws(attr_str(node, "value") if (node.name or "") == "input" else tag_text(node))
        href = attr_str(node, "href")
        onclick = attr_str(node, "onclick")
        aria = attr_str(node, "aria-label")
        price_hit = text_has_mission_price_or_currency(" ".join((label, href, onclick, attr_str(node, "title"), aria)))
        target = redact_text(href or onclick or label)
        controls.append(
            OpenedMissionControlSpec(
                tag=node.name or "button",
                text=label,
                input_type=input_type,
                safe_target=target[:220],
                has_price_or_currency=price_hit is not None,
                price_reason=price_hit or "",
            )
        )
    return tuple(controls)


def _find_matching_daily_card(soup: BeautifulSoup, card_title: str) -> Tag | None:
    root = soup.select_one("#uni-quests") or soup
    for card in root.select(".bmu-q-strip-d .bmu-q-strip-c, .bmu-q-card"):
        if isinstance(card, Tag) and not _is_weekly_node(card) and _card_title_text(card).lower() == card_title.lower():
            return card
    return None


def _collect_inline_quests_delta(
    before_quests: Tag | None,
    after_quests: Tag | None,
    *,
    after_card: Tag | None,
    card_mutated: bool,
    counter_changed: bool,
) -> list[str]:
    parts: list[str] = []
    before_children = {
        str(c) for c in (before_quests.find_all(recursive=False) if isinstance(before_quests, Tag) else ())
    }
    if isinstance(after_quests, Tag):
        for ch in after_quests.find_all(recursive=False):
            if not isinstance(ch, Tag) or _visible_tag_hidden(ch, boundary=after_quests):
                continue
            if ch.get("id") in ("uni-q-strip", "uni-q-wait", "uni-q-none") or str(ch) in before_children:
                continue
            parts.append(str(ch))
        if counter_changed and isinstance((hd := after_quests.select_one(".bmu-q-strip-hd")), Tag):
            parts.append(str(hd))
    if card_mutated and isinstance(after_card, Tag):
        parts.append(str(after_card))
    return parts


def _collect_opened_fragment(
    before_soup: BeautifulSoup,
    after_soup: BeautifulSoup,
    *,
    card_title: str,
    counter_changed: bool,
) -> tuple[str, bool, bool]:
    before_modal_htmls = {
        str(m) for m in before_soup.select(_MODAL_SELECTOR) if isinstance(m, Tag) and not _visible_tag_hidden(m)
    }
    new_modals = [
        m
        for m in after_soup.select(_MODAL_SELECTOR)
        if isinstance(m, Tag) and not _visible_tag_hidden(m) and str(m) not in before_modal_htmls
    ]
    before_quests = before_soup.select_one("#uni-quests")
    after_quests = after_soup.select_one("#uni-quests")
    before_card = _find_matching_daily_card(before_soup, card_title)
    after_card = _find_matching_daily_card(after_soup, card_title)
    card_mutated = str(before_card or "") != str(after_card or "")
    quests_changed = str(before_quests or "") != str(after_quests or "")

    fragment_parts: list[str] = [str(m) for m in new_modals]
    if not fragment_parts and after_soup.body is not None:
        before_top = {str(c) for c in (before_soup.body.find_all(recursive=False) if before_soup.body else ())}
        for ch in after_soup.body.find_all(recursive=False):
            if isinstance(ch, Tag) and not _visible_tag_hidden(ch) and ch.name not in ("script", "style"):
                if ch.select_one("#uni-quests") is None and ch.get("id") != "uni-quests" and str(ch) not in before_top:
                    fragment_parts.append(str(ch))
    if not fragment_parts:
        fragment_parts = _collect_inline_quests_delta(
            before_quests,
            after_quests,
            after_card=after_card,
            card_mutated=card_mutated,
            counter_changed=counter_changed,
        )
    panel_changed = bool(quests_changed or counter_changed or card_mutated)
    return "".join(fragment_parts), card_mutated, panel_changed


def extract_opened_mission_content(
    before_html: str,
    after_html: str,
    *,
    card_title: str = "Debris Harvest",
    alert_text: str = "",
) -> OpenedMissionDialogExtraction:
    """Extract newly opened modal/dialog or panel changes and verify zero price/Urplasma markers."""
    before_soup = BeautifulSoup(before_html or "", "html.parser")
    after_soup = BeautifulSoup(after_html or "", "html.parser")
    before_counter = parse_daily_missions_counter(before_html)
    after_counter = parse_daily_missions_counter(after_html)
    counter_changed = before_counter.raw_text != after_counter.raw_text

    opened_html, card_mutated, panel_changed = _collect_opened_fragment(
        before_soup, after_soup, card_title=card_title, counter_changed=counter_changed
    )
    frag_soup = BeautifulSoup(opened_html, "html.parser") if opened_html else BeautifulSoup("", "html.parser")
    vis_frag_text = _extract_visible_panel_text(frag_soup) if opened_html else ""
    alert_clean = collapse_ws(alert_text)
    if alert_clean:
        opened_text = (
            f"Alert dialog: {alert_clean} | {vis_frag_text}" if vis_frag_text else f"Alert dialog: {alert_clean}"
        )
    else:
        opened_text = vis_frag_text

    controls = _collect_controls(frag_soup)
    opened_detected = bool(opened_html or alert_clean or card_mutated or counter_changed)

    # Check opened fragment & controls (never sibling Urplasma Mission card!).
    price_hit = text_has_mission_price_or_currency(opened_text) or next(
        (c.price_reason or c.text for c in controls if c.has_price_or_currency), None
    )
    weekly_hit = bool(
        _WEEKLY_HINT_RE.search(opened_text)
        or any(_WEEKLY_HINT_RE.search(f"{c.text} {c.safe_target}") for c in controls)
    )
    has_bad = price_hit is not None or weekly_hit
    blocked_reason: str | None = None
    blocked_code: str | None = None
    if price_hit is not None:
        blocked_reason = f"Refused post-click: price/Urplasma marker {price_hit!r} detected in opened content/control."
        blocked_code = "mission_price_or_urplasma_detected"
    elif weekly_hit:
        blocked_reason = "Refused post-click: weekly mission bar control appeared in opened content."
        blocked_code = "weekly_bar_forbidden"
    return OpenedMissionDialogExtraction(
        opened_detected,
        opened_html,
        opened_text,
        controls,
        before_counter,
        after_counter,
        panel_changed,
        has_bad,
        blocked_reason,
        blocked_code,
    )


__all__ = [
    "ALLOWED_MISSIONS_OPEN_CARDS",
    "DailyMissionCardSpec",
    "DailyMissionsCounter",
    "MissionCardClickTargetInspection",
    "OpenedMissionControlSpec",
    "OpenedMissionDialogExtraction",
    "extract_opened_mission_content",
    "inspect_missions_card_target",
    "parse_daily_missions_counter",
    "text_has_mission_price_or_currency",
    "validate_missions_open_card_param",
]
