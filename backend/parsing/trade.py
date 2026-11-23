"""Pure parser for SpaceInvasion Classic Merchant page (`internalTrade`)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import math
import re

from bs4 import BeautifulSoup, Tag

TRADE_RES_ID_TO_KEY: dict[int, str] = {
    1: "pig_iron",
    2: "metal",
    3: "kryptonite",
    4: "spice",
}
TRADE_RES_KEY_TO_ID: dict[str, int] = {key: rid for rid, key in TRADE_RES_ID_TO_KEY.items()}
TRADE_RES_LABELS: dict[int, str] = {
    1: "Pig iron",
    2: "Metal",
    3: "Kryptonite",
    4: "Spice",
}
TRADE_RES_KEYS: tuple[str, ...] = ("pig_iron", "metal", "kryptonite", "spice")
DEFAULT_TRADE_RATES: dict[str, float] = {
    "pig_iron": 6.0,
    "metal": 2.5,
    "kryptonite": 3.0,
    "spice": 1.0,
}

_RESOURCE_ALIASES: dict[str, int] = {
    "1": 1,
    "pig_iron": 1,
    "pig iron": 1,
    "pigiron": 1,
    "pig": 1,
    "2": 2,
    "metal": 2,
    "3": 3,
    "kryptonite": 3,
    "kryp": 3,
    "krypt": 3,
    "4": 4,
    "spice": 4,
}

_TRADE_OBJ_RE = re.compile(r"SI_TPL\s*\.\s*trade\s*=\s*\{(?P<body>[^}]*)\}", re.IGNORECASE | re.DOTALL)
_TRADE_RATE_ENTRY_RE = re.compile(
    r"(?:['\"])?m([1-4])(?:['\"])?\s*:\s*([0-9]+(?:\.[0-9]+)?)",
    re.IGNORECASE,
)
_TRADE_NAME_ENTRY_RE = re.compile(
    r"(?:['\"])?n([1-4])(?:['\"])?\s*:\s*(['\"])([^'\"]*)\2",
    re.IGNORECASE,
)
_JS_ARRAY_RESS_RE = re.compile(r"(?:^|[;,\s(])(?:var\s+|let\s+|const\s+)?ress\s*=\s*\[([^\]]+)\]", re.IGNORECASE)
_JS_ARRAY_MAX_RE = re.compile(r"(?:^|[;,\s(])(?:var\s+|let\s+|const\s+)?max\s*=\s*\[([^\]]+)\]", re.IGNORECASE)
_JS_ARRAY_PROD_RE = re.compile(
    r"(?:^|[;,\s(])(?:var\s+|let\s+|const\s+)?production\s*=\s*\[([^\]]+)\]",
    re.IGNORECASE,
)
_ACTIVE_PLANET_RE = re.compile(
    r"(?:_myActivePlanet|headerLoad\s*\.\s*planetID)\s*=\s*(\d+)",
    re.IGNORECASE,
)
_NEW_PLANET_QUERY_RE = re.compile(r"\bnewPlanet=(\d+)", re.IGNORECASE)
_URPLASMA_RE = re.compile(r"urplasma", re.IGNORECASE)


@dataclass(frozen=True)
class TradePageData:
    """Typed snapshot parsed from `indexInternal.es?action=internalTrade`."""

    planet_id: int | None
    rates: dict[str, float]
    stocks: dict[str, int]
    key_present: bool
    fee_detected: bool
    submit_text: str = ""
    mode: int = 1
    storage_max: dict[str, int] = field(default_factory=dict)
    production_per_sec: dict[str, float] = field(default_factory=dict)
    resource_names: dict[str, str] = field(default_factory=dict)


def parse_trade_resource_id(raw: object) -> int | None:
    """Resolve a Merchant resource identifier (`1..4` or canonical/display name) into `1..4`."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw in TRADE_RES_ID_TO_KEY else None
    if isinstance(raw, str):
        cleaned = " ".join(raw.strip().lower().replace("-", "_").split())
        if cleaned in _RESOURCE_ALIASES:
            return _RESOURCE_ALIASES[cleaned]
    return None


def encode_merchant_target_id(from_id: int, to_id: int) -> int:
    """Encode `(from_id, to_id)` in `1..4` (`from_id != to_id`) into a stable integer target ID."""
    if from_id not in TRADE_RES_ID_TO_KEY or to_id not in TRADE_RES_ID_TO_KEY or from_id == to_id:
        raise ValueError(f"Invalid merchant resource pair: {from_id} -> {to_id}")
    return from_id * 10 + to_id


def decode_merchant_target_id(target_id: int | None) -> tuple[int, int] | None:
    """Decode `PlannedAction.target_id` back into `(from_id, to_id)` or `None` if invalid."""
    if isinstance(target_id, bool) or not isinstance(target_id, int):
        return None
    from_id, to_id = divmod(target_id, 10)
    if from_id in TRADE_RES_ID_TO_KEY and to_id in TRADE_RES_ID_TO_KEY and from_id != to_id:
        return (from_id, to_id)
    return None


def _lookup_rate(rates: Mapping[str, float] | Mapping[int, float] | None, res_id: int) -> float | None:
    if not isinstance(rates, Mapping):
        return None
    key = TRADE_RES_ID_TO_KEY.get(res_id)
    for candidate in (key, res_id, str(res_id)):
        if candidate is None or candidate not in rates:
            continue
        raw = rates[candidate]  # type: ignore[index]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            continue
        val = float(raw)
        if math.isfinite(val) and val > 0.0:
            return val
    return None


def expected_trade_receive(
    amount: int,
    from_res: int | str,
    to_res: int | str,
    rates: Mapping[str, float] | Mapping[int, float] | None = None,
) -> int:
    """Compute Offer-mode received units: `floor(amount * (m_to / m_from))` matching `js_internalTrade.js`."""
    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        return 0
    from_id = parse_trade_resource_id(from_res)
    to_id = parse_trade_resource_id(to_res)
    if from_id is None or to_id is None or from_id == to_id:
        return 0
    rate_map: Mapping[str, float] | Mapping[int, float] = rates if rates is not None else DEFAULT_TRADE_RATES
    m_from = _lookup_rate(rate_map, from_id)
    m_to = _lookup_rate(rate_map, to_id)
    if m_from is None or m_to is None or m_from <= 0.0 or m_to <= 0.0:
        return 0
    return max(0, math.floor(float(amount) * (m_to / m_from)))


def _parse_js_float_array(text: str, pattern: re.Pattern[str]) -> list[float] | None:
    match = pattern.search(text)
    if not match:
        return None
    items: list[float] = []
    for raw_part in match.group(1).split(","):
        cleaned = raw_part.strip()
        if not cleaned:
            continue
        try:
            val = float(cleaned)
        except ValueError:
            return None
        if not math.isfinite(val):
            return None
        items.append(val)
    return items if len(items) >= 4 else None


def _parse_display_int(raw: str) -> int | None:
    digits = re.sub(r"[^0-9]", "", raw or "")
    if not digits:
        return None
    try:
        return int(digits)
    except ValueError:
        return None


def _extract_planet_id(html: str, soup: BeautifulSoup) -> int | None:
    match = _ACTIVE_PLANET_RE.search(html)
    if match:
        try:
            pid = int(match.group(1))
            if pid > 0:
                return pid
        except ValueError:
            pass
    select = soup.find("select", attrs={"name": "planet"})
    if isinstance(select, Tag):
        selected = select.find("option", attrs={"selected": True})
        if isinstance(selected, Tag):
            val = str(selected.get("value") or "")
            m_q = _NEW_PLANET_QUERY_RE.search(val)
            if m_q:
                try:
                    pid = int(m_q.group(1))
                    if pid > 0:
                        return pid
                except ValueError:
                    pass
    return None


def _extract_rates_and_names(html: str) -> tuple[dict[str, float], dict[str, str], bool]:
    rates: dict[str, float] = {}
    names: dict[str, str] = {}
    match = _TRADE_OBJ_RE.search(html)
    if not match:
        return rates, names, False
    body = match.group("body")
    for m_rate in _TRADE_RATE_ENTRY_RE.finditer(body):
        rid = int(m_rate.group(1))
        key = TRADE_RES_ID_TO_KEY.get(rid)
        if key is None:
            continue
        try:
            val = float(m_rate.group(2))
        except ValueError:
            continue
        if math.isfinite(val) and val > 0.0:
            rates[key] = val
    for m_name in _TRADE_NAME_ENTRY_RE.finditer(body):
        rid = int(m_name.group(1))
        key = TRADE_RES_ID_TO_KEY.get(rid)
        if key is not None:
            label = m_name.group(3).strip()
            if label:
                names[key] = label
    return rates, names, True


def _extract_stocks(html: str, soup: BeautifulSoup) -> dict[str, int]:
    arr = _parse_js_float_array(html, _JS_ARRAY_RESS_RE)
    if arr is not None:
        return {TRADE_RES_ID_TO_KEY[idx + 1]: max(0, math.floor(arr[idx])) for idx in range(4)}
    stocks: dict[str, int] = {}
    for rid, key in TRADE_RES_ID_TO_KEY.items():
        node = soup.find(id=f"step1Amt-{rid}")
        if isinstance(node, Tag):
            parsed = _parse_display_int(node.get_text(" ", strip=True))
            if parsed is not None:
                stocks[key] = parsed
    return stocks


def _inspect_trade_form(form: Tag | None) -> tuple[bool, bool, str, int]:
    if form is None:
        return False, True, "", 1
    key_input = form.find("input", attrs={"name": "key"})
    key_val = str(key_input.get("value") or "").strip() if isinstance(key_input, Tag) else ""
    key_present = bool(key_val)

    submit = form.find(id="tradeSubmit")
    if not isinstance(submit, Tag):
        submit = form.find("button", attrs={"type": "submit"})
    if not isinstance(submit, Tag):
        submit = form.find("input", attrs={"type": "submit"})
    if isinstance(submit, Tag):
        if submit.name == "input":
            submit_text = str(submit.get("value") or "").strip()
        else:
            submit_text = " ".join(submit.get_text(" ", strip=True).split())
    else:
        submit_text = ""

    has_urplasma_class = False
    for el in form.find_all(True):
        raw_classes = el.get("class")
        if isinstance(raw_classes, (list, tuple)):
            cls_text = " ".join(str(c) for c in raw_classes)
        elif raw_classes is not None:
            cls_text = str(raw_classes)
        else:
            cls_text = ""
        if cls_text and _URPLASMA_RE.search(cls_text):
            has_urplasma_class = True
            break

    has_urplasma_word = bool(_URPLASMA_RE.search(str(form)))
    fee_detected = submit_text.strip().lower() != "trade" or has_urplasma_class or has_urplasma_word

    mode = 1
    checked_mode = form.find("input", attrs={"name": "mode", "checked": True})
    if isinstance(checked_mode, Tag):
        raw_mode = str(checked_mode.get("value") or "").strip()
        if raw_mode in ("1", "2"):
            mode = int(raw_mode)
    return key_present, fee_detected, submit_text, mode


def parse_trade_page(html: str) -> TradePageData | None:
    """Parse `internalTrade` HTML into `TradePageData`, or `None` if not a Merchant page."""
    if not isinstance(html, str) or not html.strip():
        return None
    try:
        soup = BeautifulSoup(html, "html.parser")
    except (ValueError, TypeError, AttributeError, RuntimeError):
        return None

    form = soup.find("form", id="tradeForm")
    rates, names, has_tpl_trade = _extract_rates_and_names(html)
    if not isinstance(form, Tag) and not has_tpl_trade:
        return None

    planet_id = _extract_planet_id(html, soup)
    stocks = _extract_stocks(html, soup)
    raw_max = _parse_js_float_array(html, _JS_ARRAY_MAX_RE)
    storage_max = (
        {TRADE_RES_ID_TO_KEY[idx + 1]: max(0, math.floor(raw_max[idx])) for idx in range(4)}
        if raw_max is not None
        else {}
    )
    raw_prod = _parse_js_float_array(html, _JS_ARRAY_PROD_RE)
    production_per_sec = (
        {TRADE_RES_ID_TO_KEY[idx + 1]: float(raw_prod[idx]) for idx in range(4)} if raw_prod is not None else {}
    )
    key_present, fee_detected, submit_text, mode = _inspect_trade_form(form if isinstance(form, Tag) else None)
    for rid, label in TRADE_RES_LABELS.items():
        names.setdefault(TRADE_RES_ID_TO_KEY[rid], label)

    return TradePageData(
        planet_id=planet_id,
        rates=rates,
        stocks=stocks,
        key_present=key_present,
        fee_detected=fee_detected,
        submit_text=submit_text,
        mode=mode,
        storage_max=storage_max,
        production_per_sec=production_per_sec,
        resource_names=names,
    )


def trade_page_to_dict(page: TradePageData) -> dict[str, object]:
    """Serialize `TradePageData` into a deterministic JSON-safe dictionary."""
    return {
        "planet_id": page.planet_id,
        "rates": {k: float(page.rates[k]) for k in TRADE_RES_KEYS if k in page.rates},
        "stocks": {k: int(page.stocks[k]) for k in TRADE_RES_KEYS if k in page.stocks},
        "storage_max": {k: int(page.storage_max[k]) for k in TRADE_RES_KEYS if k in page.storage_max},
        "production_per_sec": {
            k: round(float(page.production_per_sec[k]), 6) for k in TRADE_RES_KEYS if k in page.production_per_sec
        },
        "key_present": bool(page.key_present),
        "fee_detected": bool(page.fee_detected),
        "submit_text": str(page.submit_text),
        "mode": int(page.mode),
        "resource_names": {k: str(page.resource_names[k]) for k in TRADE_RES_KEYS if k in page.resource_names},
    }


__all__ = [
    "DEFAULT_TRADE_RATES",
    "TRADE_RES_ID_TO_KEY",
    "TRADE_RES_KEYS",
    "TRADE_RES_KEY_TO_ID",
    "TRADE_RES_LABELS",
    "TradePageData",
    "decode_merchant_target_id",
    "encode_merchant_target_id",
    "expected_trade_receive",
    "parse_trade_page",
    "parse_trade_resource_id",
    "trade_page_to_dict",
]
