"""Pure HTML parsers for Christmas Event header gift counters and `internalEventShop` Gift-O-Mat / catalog."""

from __future__ import annotations

from dataclasses import dataclass
import re

from bs4 import BeautifulSoup, Tag

from backend.core.christmas_event import GIFT_TIER_TO_COLOR
from backend.core.coercion import coerce_int
from backend.core.redaction import redact_text
from backend.parsing._common import HMS_TIMER_RE, attr_str, collapse_ws, safe_text, tag_text

_GIFT_IMG_TIER_RE = re.compile(r"/gift_([1-4])_(?:25|50|100|200)\b", re.IGNORECASE | re.ASCII)
_FORBIDDEN_ROBOT_RE = re.compile(
    r"\b(?:urplasma|buy_pack|gotoshop|purchase|spend|pay|price|cost|santa)\b|[€$£]",
    re.IGNORECASE | re.ASCII,
)
_COLLECT_LABEL_RE = re.compile(
    r"\b(?:collect|abholen|einsammeln|claim|reward|empty|leeren|haul|finish)\b",
    re.IGNORECASE | re.ASCII,
)
_TREASURE_COUNTER_RE = re.compile(
    r"treasure\s*hunt[^:]*:\s*([\d.,]+)\s*/\s*([\d.,]+)",
    re.IGNORECASE | re.ASCII,
)
_GLOBAL_MAX_RE = re.compile(r"([^\(\n]+?)\(\s*max\.?\s*([\d.,]+)\s*\)", re.IGNORECASE | re.ASCII)
_ALREADY_COLLECTED_RE = re.compile(r"already\s+collected\s*:\s*([\d.,]+)", re.IGNORECASE | re.ASCII)
_BUY_PACK_RE = re.compile(
    r"buy_pack\(\s*(\d+)\s*,\s*(['\"])(.*?)\2\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(['\"])([^'\"]*)\6\s*\)",
    re.IGNORECASE | re.DOTALL | re.ASCII,
)
_JS_SECONDS_RE = re.compile(
    r"(?:countdown|timer|remain(?:ing)?|seconds)\s*(?:=|\(|:)\s*(\d{1,6})\b",
    re.IGNORECASE | re.ASCII,
)
_RATE_LIMIT_MARKERS: tuple[str, ...] = ("too many requests", "zu viele anfragen", "rate limit", "please wait a moment")
_STRIP_REWARD_SELECTORS: tuple[str, ...] = (
    "script",
    "style",
    "#bnews-body",
    "#login-accept",
    ".header-wrapper",
    "#acc-overview",
    "#newMsg",
    "#robot",
)
_COLLECT_REWARD_MARKERS: tuple[str, ...] = ("collect", "gift", "box", "reward", "green", "blue", "yellow", "red")


@dataclass(frozen=True)
class GiftOMatStatus:
    """Parsed Gift-O-Mat (`#robot` / `form[name='hrobot']`) state inside `internalEventShop`."""

    state: str = "unavailable"
    remaining_seconds: float = 0.0
    available_options: tuple[str, ...] = ()
    has_collect_button: bool = False


@dataclass(frozen=True)
class EventShopOffer:
    """Single read-only Gift Shop `buy_pack` reward catalog entry."""

    tier: int
    tier_color: str
    name: str
    cost: int
    idx: int
    input_id: str


@dataclass(frozen=True)
class GlobalCollectCatalog:
    """Read-only `globalCollect` cross-universe goal & gift-select snapshot."""

    target_name: str
    max_amount: int
    already_collected: int
    selectable_counts: dict[str, tuple[int, ...]]


@dataclass(frozen=True)
class ChristmasEventShopStatus:
    """Complete read-only parse of `internalEventShop` + header 4-color gift balances."""

    page_present: bool
    gifts: dict[str, int] | None
    gift_o_mat: GiftOMatStatus
    treasure_hunt_count: int = 0
    treasure_hunt_max: int = 0
    global_collect: GlobalCollectCatalog | None = None
    offers: tuple[EventShopOffer, ...] = ()


def _parse_locale_int(raw: str, default: int = 0) -> int:
    digits = re.sub(r"[^\d]", "", str(raw or ""))
    if not digits:
        return default
    return coerce_int(digits, default)


def _hms_to_seconds(text: str) -> float | None:
    m = HMS_TIMER_RE.search(text or "")
    if m is None:
        return None
    if m.group(5) is not None and m.group(6) is not None:
        return float(int(m.group(5)) * 60 + int(m.group(6)))
    days = int(m.group(1) or 0)
    hours = int(m.group(2) or 0)
    mins = int(m.group(3) or 0)
    secs = int(m.group(4) or 0)
    return float(days * 86400 + hours * 3600 + mins * 60 + secs)


def is_confirmed_event_shop_html(html: object) -> bool:
    """Return True when `html` is a valid logged-in `internalEventShop` page."""
    raw = safe_text(html) if html is not None else ""
    if not raw.strip():
        return False
    low = raw.lower()
    if "bitmeup-login" in low or "sip-tab-universe" in low:
        return False
    if any(tok in low for tok in _RATE_LIMIT_MARKERS) and "hrobot" not in low and "buy_pack" not in low:
        return False
    return (
        'name="hrobot"' in low
        or 'id="robot"' in low
        or "buy_pack(" in low
        or 'name="globalcollect"' in low
        or "treasure hunt" in low
        or "schatzsuche" in low
    )


def parse_header_gift_counters(html: object) -> dict[str, int] | None:
    """Extract the 4-color gift balances (`green/blue/yellow/red`) from the page header with 0 extra views."""
    raw = safe_text(html) if html is not None else ""
    if not raw.strip() or "/img/events/gifts/gift_" not in raw.lower():
        return None
    soup = BeautifulSoup(raw, "html.parser")
    root: BeautifulSoup | Tag = soup.select_one(".header-wrapper") or soup
    counts: dict[str, int] = {}
    for img in root.find_all("img"):
        if not isinstance(img, Tag):
            continue
        m = _GIFT_IMG_TIER_RE.search(attr_str(img, "src"))
        if m is None:
            continue
        tier = int(m.group(1))
        color = GIFT_TIER_TO_COLOR.get(tier)
        if not color or color in counts:
            continue
        td = img.find_parent("td")
        if isinstance(td, Tag):
            nxt = td.find_next_sibling("td")
            if isinstance(nxt, Tag):
                val_txt = tag_text(nxt)
                if re.fullmatch(r"[\d.,]+", val_txt):
                    counts[color] = _parse_locale_int(val_txt, 0)
                    continue
        if isinstance(img.parent, Tag):
            ptxt = tag_text(img.parent)
            m_num = re.search(r"([\d.,]+)", ptxt)
            if m_num is not None:
                counts[color] = _parse_locale_int(m_num.group(1), 0)
    if not counts:
        return None
    return {color: counts.get(color, 0) for color in ("green", "blue", "yellow", "red")}


def _robot_container(soup: BeautifulSoup) -> Tag | None:
    rob = soup.select_one("#robot")
    if isinstance(rob, Tag):
        return rob
    form = soup.find("form", attrs={"name": "hrobot"})
    if isinstance(form, Tag):
        card = form.find_parent("div", class_="nachricht")
        return card if isinstance(card, Tag) else form
    return None


def parse_gift_o_mat_card(html: object) -> GiftOMatStatus:
    """Parse Gift-O-Mat (`#robot` / `form[name='hrobot']`) state cleanly without touching shop/Urplasma forms."""
    raw = safe_text(html) if html is not None else ""
    if not raw.strip():
        return GiftOMatStatus(state="unavailable")
    soup = BeautifulSoup(raw, "html.parser")
    card = _robot_container(soup)
    if card is None:
        return GiftOMatStatus(state="unavailable")

    hrobot = card.find("form", attrs={"name": "hrobot"}) or soup.find("form", attrs={"name": "hrobot"})
    if isinstance(hrobot, Tag) and hrobot.find("select", attrs={"name": "htime"}) is not None:
        sel = hrobot.find("select", attrs={"name": "htime"})
        opts: list[str] = []
        if isinstance(sel, Tag):
            for opt in sel.find_all("option"):
                if isinstance(opt, Tag):
                    val = attr_str(opt, "value").strip()
                    if val in ("1", "2", "3") and val not in opts:
                        opts.append(val)
        return GiftOMatStatus(state="idle", remaining_seconds=0.0, available_options=tuple(opts))

    # Check for safe collect control inside `#robot` only.
    for el in card.find_all(["input", "button", "a", "div"]):
        if not isinstance(el, Tag):
            continue
        el_type = attr_str(el, "type").lower()
        if el.name == "input" and el_type not in ("submit", "button"):
            continue
        label = collapse_ws(f"{attr_str(el, 'value')} {tag_text(el)} {attr_str(el, 'onclick')} {attr_str(el, 'href')}")
        if not label or _FORBIDDEN_ROBOT_RE.search(label):
            continue
        if el.name == "input" and el_type == "submit":
            return GiftOMatStatus(state="ready", has_collect_button=True)
        if _COLLECT_LABEL_RE.search(label):
            return GiftOMatStatus(state="ready", has_collect_button=True)

    card_txt = tag_text(card)
    card_html = str(card)
    sec = _hms_to_seconds(card_txt)
    if sec is None:
        m_js = _JS_SECONDS_RE.search(card_html)
        if m_js is not None:
            sec = float(int(m_js.group(1)))
    if sec is not None:
        if sec <= 0.0:
            return GiftOMatStatus(state="ready", remaining_seconds=0.0)
        return GiftOMatStatus(state="running", remaining_seconds=sec)
    if isinstance(card, Tag):
        return GiftOMatStatus(state="running", remaining_seconds=0.0)
    return GiftOMatStatus(state="unavailable")


def parse_treasure_hunt_counter(html: object) -> tuple[int, int] | None:
    """Parse weekly treasure hunt (`treasure hunt (this week): 0 / 1.400`) counter."""
    raw = safe_text(html) if html is not None else ""
    if not raw.strip():
        return None
    soup = BeautifulSoup(raw, "html.parser")
    pc = soup.select_one(".page-content") or soup
    m = _TREASURE_COUNTER_RE.search(tag_text(pc))
    if m is None:
        return None
    return _parse_locale_int(m.group(1), 0), _parse_locale_int(m.group(2), 0)


def parse_global_collect_catalog(html: object) -> GlobalCollectCatalog | None:
    """Read-only parse of `globalCollect` cross-universe target metadata and available gift select counts."""
    raw = safe_text(html) if html is not None else ""
    if not raw.strip():
        return None
    soup = BeautifulSoup(raw, "html.parser")
    form = soup.find("form", attrs={"action": re.compile(r"globalCollect", re.IGNORECASE)})
    if not isinstance(form, Tag):
        return None
    container = form.parent if isinstance(form.parent, Tag) else form
    txt = tag_text(form) if _GLOBAL_MAX_RE.search(tag_text(form)) is not None else tag_text(container)
    target_name = ""
    max_amount = 0
    already = 0
    m_max = _GLOBAL_MAX_RE.search(txt)
    if m_max is not None:
        target_name = redact_text(m_max.group(1).strip())[:160]
        max_amount = _parse_locale_int(m_max.group(2), 0)
    m_alr = _ALREADY_COLLECTED_RE.search(txt)
    if m_alr is not None:
        already = _parse_locale_int(m_alr.group(1), 0)
    selectable: dict[str, tuple[int, ...]] = {}
    for tier, color in GIFT_TIER_TO_COLOR.items():
        sel = form.find("select", attrs={"name": f"gift{tier}"})
        if isinstance(sel, Tag):
            vals = sorted(
                {
                    max(0, coerce_int(attr_str(opt, "value").strip(), 0))
                    for opt in sel.find_all("option")
                    if isinstance(opt, Tag) and attr_str(opt, "value").strip().isdigit()
                }
            )
            selectable[color] = tuple(vals)
        else:
            selectable[color] = ()
    return GlobalCollectCatalog(
        target_name=target_name,
        max_amount=max_amount,
        already_collected=already,
        selectable_counts=selectable,
    )


def parse_event_shop_offers(html: object) -> tuple[EventShopOffer, ...]:
    """Read-only parse of all `buy_pack(tier, name, cost, idx, input_id)` gift-shop offers."""
    raw = safe_text(html) if html is not None else ""
    if not raw.strip() or "buy_pack" not in raw:
        return ()
    soup = BeautifulSoup(raw, "html.parser")
    out: list[EventShopOffer] = []
    seen: set[tuple[int, int]] = set()
    for el in soup.find_all(True):
        if not isinstance(el, Tag):
            continue
        oc = attr_str(el, "onclick")
        if "buy_pack" not in oc:
            continue
        m = _BUY_PACK_RE.search(oc)
        if m is None:
            continue
        tier = int(m.group(1))
        name = redact_text(collapse_ws(m.group(3)))[:160]
        cost = int(m.group(4))
        idx = int(m.group(5))
        input_id = str(m.group(7) or "").strip()[:64]
        key = (tier, idx)
        if key in seen:
            continue
        seen.add(key)
        out.append(
            EventShopOffer(
                tier=tier,
                tier_color=GIFT_TIER_TO_COLOR.get(tier, "unknown"),
                name=name,
                cost=cost,
                idx=idx,
                input_id=input_id,
            )
        )
    return tuple(out)


def _strip_noise_lines(html: str) -> list[str]:
    if not html.strip():
        return []
    soup = BeautifulSoup(html, "html.parser")
    for sel in _STRIP_REWARD_SELECTORS:
        for node in soup.select(sel):
            node.decompose()
    raw_text = soup.get_text("\n", strip=True)
    return [collapse_ws(ln) for ln in raw_text.splitlines() if collapse_ws(ln)]


def extract_gift_o_mat_reward_text(before_html: object, after_html: object) -> str:
    """Extract sanitized Gift-O-Mat collection banner / confirmation line diff from `after_html`."""
    after_s = safe_text(after_html) if after_html is not None else ""
    before_s = safe_text(before_html) if before_html is not None else ""
    if not after_s.strip():
        return ""
    soup = BeautifulSoup(after_s, "html.parser")
    for sel in ("#bnews-body", "#login-accept", ".header-wrapper", "#acc-overview", "#newMsg"):
        for node in soup.select(sel):
            node.decompose()
    for banner in soup.select(".success, .info, .notice, .alert, .error, .info-box, .error-box"):
        txt = collapse_ws(banner.get_text(" ", strip=True))
        if txt and any(tok in txt.lower() for tok in _COLLECT_REWARD_MARKERS):
            return redact_text(txt)[:240]
    before_lines = set(_strip_noise_lines(before_s))
    diff_lines = [ln for ln in _strip_noise_lines(after_s) if ln not in before_lines and len(ln) <= 200]
    for ln in diff_lines:
        if any(tok in ln.lower() for tok in _COLLECT_REWARD_MARKERS):
            return redact_text(ln)[:240]
    return redact_text(diff_lines[0])[:240] if diff_lines else ""


def parse_christmas_event_shop(html: object) -> ChristmasEventShopStatus:
    """Parse all read-only Gift-O-Mat, 4-color gift balances, treasure hunt, and offer fields."""
    raw = safe_text(html) if html is not None else ""
    present = is_confirmed_event_shop_html(raw)
    if not present:
        return ChristmasEventShopStatus(
            page_present=False, gifts=parse_header_gift_counters(raw), gift_o_mat=GiftOMatStatus(state="unavailable")
        )
    th = parse_treasure_hunt_counter(raw)
    return ChristmasEventShopStatus(
        page_present=True,
        gifts=parse_header_gift_counters(raw),
        gift_o_mat=parse_gift_o_mat_card(raw),
        treasure_hunt_count=th[0] if th is not None else 0,
        treasure_hunt_max=th[1] if th is not None else 0,
        global_collect=parse_global_collect_catalog(raw),
        offers=parse_event_shop_offers(raw),
    )


__all__ = [
    "ChristmasEventShopStatus",
    "EventShopOffer",
    "GiftOMatStatus",
    "GlobalCollectCatalog",
    "extract_gift_o_mat_reward_text",
    "is_confirmed_event_shop_html",
    "parse_christmas_event_shop",
    "parse_event_shop_offers",
    "parse_gift_o_mat_card",
    "parse_global_collect_catalog",
    "parse_header_gift_counters",
    "parse_treasure_hunt_counter",
]
