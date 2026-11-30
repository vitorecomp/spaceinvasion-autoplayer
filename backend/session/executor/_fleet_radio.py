"""DOM mission-radio candidate filtering and matching for `internalSendFleet`."""

from __future__ import annotations

from collections.abc import Sequence

from bs4 import BeautifulSoup

from backend.session.client._protocols import WebElementLike
from backend.session.executor._dom import escape_css_attr
from backend.session.executor._fleet_radio_labels import collect_radio_labels

_SPEED_OR_ROUTE_NAME_TOKENS: tuple[str, ...] = ("procent", "percent", "geschwindigkeit", "speed", "route")
_RAID_COLONIZE_RADIO_VALUE: str = "colonize-rk"
_RAID_COLONIZE_KINDS: frozenset[str] = frozenset({"COLONIZE-RK", "COLONIZE_RK", "COLONIZE_RAID"})
_RAID_COLONIZE_MARKERS: tuple[str, ...] = (
    "colonize-rk",
    "colonize_rk",
    "raid-colony",
    "raid colony",
    "raidkolonie",
    "raid-kolonie",
    "[rk]",
)
_PLAIN_COLONIZE_VALUES: frozenset[str] = frozenset({"", "colonize", "kolo", "kolonisieren"})

_MISSION_WANT_TOKENS: dict[str, tuple[str, ...]] = {
    "ATTACK": ("attack", "angriff", "angreif"),
    "ESCAPE": ("escape", "flucht", "save"),
    "RECYCLE": (
        "recycle",
        "recycl",
        "rubble",
        "debris",
        "trümmer",
        "truemmer",
        "abbau",
        "harvest",
        "sammeln",
        "tf",
    ),
    "COLONIZE": ("colonize", "colonisation", "colonization", "kolonisier", "colony", "siedel"),
    "TRANSPORT": ("transport", "transportier", "liefer"),
    "STATION": ("station", "stationier", "deploy", "verleg"),
    "TELEPORT": ("teleport", "teleportier", "teleporter", "jump", "sprung", "wormhole", "wurmloch"),
}
_DEFAULT_SPY_TOKENS: tuple[str, ...] = ("spy", "spio", "spionier", "espionage")
_OTHER_ATTACK_MISSIONS: tuple[str, ...] = (
    "transport",
    "transportier",
    "teleport",
    "teleportier",
    "teleporter",
    "wormhole",
    "wurmloch",
    "sprung",
    "station",
    "stationier",
    "spy",
    "spio",
    "spionier",
    "espionage",
    "colonize",
    "kolonisier",
    "recycle",
    "recycl",
    "harvest",
    "sammeln",
    "sammel",
    "abbau",
    "escape",
    "flucht",
    "halt",
    "hold",
    "defend",
    "verteidig",
    "escort",
    "eskort",
    "deploy",
    "expedition",
    "explore",
    "erkund",
)


def _is_speed_or_route(r_name: str, lbl: str) -> bool:
    return "%" in lbl or any(tok in r_name for tok in _SPEED_OR_ROUTE_NAME_TOKENS)


def _build_radio_candidates(
    radios: Sequence[WebElementLike],
    radio_labels: Sequence[tuple[str, str, str, str, bool]],
) -> list[tuple[WebElementLike, str, str, str, str]]:
    candidates: list[tuple[WebElementLike, str, str, str, str]] = []
    for idx, r in enumerate(radios):
        r_val = str(r.get_attribute("value") or "").strip().lower()
        r_id = str(r.get_attribute("id") or "").strip().lower()
        r_name = str(r.get_attribute("name") or "").strip().lower()
        raw_dis: object = r.get_attribute("disabled")
        is_dis = (isinstance(raw_dis, str) and raw_dis.strip().lower() in ("true", "disabled", "1")) or raw_dis is True
        label_txt = ""
        matched_label = False
        if len(radios) == len(radio_labels) and idx < len(radio_labels):
            b_val, b_id, b_name, b_lbl, b_dis = radio_labels[idx]
            if (
                (not r_id or not b_id or r_id == b_id)
                and (not r_name or not b_name or r_name == b_name)
                and (not r_val or not b_val or r_val == b_val)
            ):
                label_txt = b_lbl
                is_dis = is_dis or b_dis
                matched_label = True
        if not matched_label:
            for b_val, b_id, b_name, b_lbl, b_dis in radio_labels:
                if r_id and b_id and r_id != b_id:
                    continue
                if (r_id and r_id == b_id) or (
                    r_val and r_val == b_val and (not r_name or not b_name or r_name == b_name)
                ):
                    label_txt = b_lbl
                    is_dis = is_dis or b_dis
                    matched_label = True
                    break
        if not matched_label and idx < len(radio_labels):
            label_txt = radio_labels[idx][3]
            is_dis = is_dis or radio_labels[idx][4]
        if is_dis or _is_speed_or_route(r_name, label_txt):
            continue
        candidates.append((r, r_val, r_id, r_name, label_txt))
    return candidates


def _is_raid_colonize_candidate(r_val: str, r_id: str, label_txt: str) -> bool:
    if r_val == _RAID_COLONIZE_RADIO_VALUE or r_val.endswith("-rk") or r_val.endswith("_rk"):
        return True
    return any(tok in r_val or tok in r_id or tok in label_txt for tok in _RAID_COLONIZE_MARKERS)


def _pick_mission_candidate[T](
    candidates: Sequence[tuple[T, str, str, str, str]],
    mission_kind: str,
) -> T | None:
    mk = str(mission_kind or "").strip().upper()
    if mk in _RAID_COLONIZE_KINDS:
        for obj, r_val, _r_id, _r_name, _label_txt in candidates:
            if r_val == _RAID_COLONIZE_RADIO_VALUE:
                return obj
        return None
    if mk == "COLONIZE":
        for obj, r_val, _r_id, _r_name, _label_txt in candidates:
            if r_val == "colonize":
                return obj
        want_col = _MISSION_WANT_TOKENS["COLONIZE"]
        for obj, r_val, r_id, _r_name, label_txt in candidates:
            if _is_raid_colonize_candidate(r_val, r_id, label_txt):
                continue
            if r_val not in _PLAIN_COLONIZE_VALUES and not r_val.isdigit():
                continue
            if any(tok in r_val or tok in r_id or tok in label_txt for tok in want_col):
                return obj
        return None
    want_tokens = _MISSION_WANT_TOKENS.get(mk, _DEFAULT_SPY_TOKENS)
    for obj, r_val, r_id, _r_name, label_txt in candidates:
        if any(tok in r_val or tok in r_id or tok in label_txt for tok in want_tokens):
            return obj
    if mk == "ATTACK":
        for obj, r_val, r_id, r_name, label_txt in candidates:
            if (r_val == "1" or ("mission" in r_name and r_val == "1")) and not any(
                m in label_txt or m in r_id for m in _OTHER_ATTACK_MISSIONS
            ):
                return obj
    return None


def resolve_mission_radio_selector(
    send_soup: BeautifulSoup,
    form_css: str,
    mission_kind: str,
) -> str | None:
    """Return a single CSS selector matching `mission_kind` radio from already-parsed Step 2 HTML."""
    scoped_form = send_soup.select_one(form_css) if form_css else send_soup
    if scoped_form is None:
        return None
    raw_radios = scoped_form.select('input[type="radio"]')
    radio_labels = collect_radio_labels(send_soup, form_css)
    if len(raw_radios) != len(radio_labels):
        return None
    prefix = f"{form_css} " if form_css else ""
    candidates: list[tuple[str, str, str, str, str]] = []
    for raw_inp, (b_val, b_id, b_name, b_lbl, b_dis) in zip(raw_radios, radio_labels, strict=True):
        if b_dis or _is_speed_or_route(b_name, b_lbl):
            continue
        raw_id = str(raw_inp.get("id") or "").strip()
        raw_name = str(raw_inp.get("name") or "").strip()
        raw_val = str(raw_inp.get("value") or "").strip()
        if raw_id:
            sel = f'{prefix}input[type="radio"][id="{escape_css_attr(raw_id)}"]'
        elif raw_name and raw_val:
            sel = f'{prefix}input[type="radio"][name="{escape_css_attr(raw_name)}"][value="{escape_css_attr(raw_val)}"]'
        elif raw_val:
            sel = f'{prefix}input[type="radio"][value="{escape_css_attr(raw_val)}"]'
        else:
            continue
        candidates.append((sel, b_val, b_id, b_name, b_lbl))
    return _pick_mission_candidate(candidates, mission_kind)


def match_mission_radio(
    send_soup: BeautifulSoup,
    form_css: str,
    radios: Sequence[WebElementLike],
    mission_kind: str,
) -> WebElementLike | None:
    """Select the DOM radio input matching `mission_kind` without colliding with speed/route radios."""
    radio_labels = collect_radio_labels(send_soup, form_css)
    candidates = _build_radio_candidates(radios, radio_labels)
    return _pick_mission_candidate(candidates, mission_kind)


def collect_available_mission_radio_values(send_soup: BeautifulSoup) -> list[str]:
    """Return distinct non-speed/non-route radio values present on `internalSendFleet`."""
    avail_vals: list[str] = []
    for r_el in send_soup.select('input[type="radio"]'):
        r_nm = str(r_el.get("name") or "").strip().lower()
        r_vl = str(r_el.get("value") or "").strip()
        if r_vl and not any(tok in r_nm for tok in _SPEED_OR_ROUTE_NAME_TOKENS) and r_vl not in avail_vals:
            avail_vals.append(r_vl)
    return avail_vals
