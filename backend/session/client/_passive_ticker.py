"""Passive `<form id="ress">` Metal ticker extraction with post-build and non-ticker page guards."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
import re
from urllib.parse import parse_qs, urlparse

from backend.core.model import normalize_planet_type
from backend.parsing.models import PlanetState
from backend.parsing.overview import parse_ticker_rates
from backend.parsing.pages import parse_economy_rates

_TPL_PLANET_ID_RE: re.Pattern[str] = re.compile(r"\bplanetID\s*:\s*(\d+)", re.ASCII)
_PASSIVE_TICKER_MAIN_ACTIONS: frozenset[str] = frozenset(
    {"internalhome", "internalbuildings", "internalresearch", "internalweaponfactory"}
)


def _main_url_action(main_url: str) -> str:
    if not main_url:
        return ""
    try:
        vals = parse_qs(urlparse(main_url).query, keep_blank_values=False).get("action") or []
    except ValueError:
        return ""
    return str(vals[0]).strip().lower() if vals else ""


def _extract_page_planet_id(
    html: str,
    url: str,
    extract_selected_fn: Callable[[str, str], int | None],
) -> int | None:
    sel_pid = extract_selected_fn(html, url)
    if sel_pid is not None:
        return sel_pid
    m_tpl = _TPL_PLANET_ID_RE.search(html or "")
    if m_tpl:
        pid_s = m_tpl.group(1)
        return int(pid_s) if (pid_s.isascii() and pid_s.isdigit() and len(pid_s) <= 18) else None
    return None


def _resolve_passive_ticker_source(
    cur_ap: PlanetState,
    b_html: str,
    home_html: str,
    raw_main_html: str,
    main_url: str,
    extract_selected_fn: Callable[[str, str], int | None],
) -> str:
    if b_html or home_html:
        src = b_html or home_html
        if parse_economy_rates(src):
            return ""
        sel_pid = _extract_page_planet_id(src, main_url, extract_selected_fn)
        return "" if (sel_pid is not None and sel_pid != cur_ap.planet_id) else src
    if not raw_main_html or _main_url_action(main_url) not in _PASSIVE_TICKER_MAIN_ACTIONS:
        return ""
    if parse_economy_rates(raw_main_html):
        return ""
    return (
        raw_main_html
        if _extract_page_planet_id(raw_main_html, main_url, extract_selected_fn) == cur_ap.planet_id
        else ""
    )


def _has_corroborating_other_mine_ticker(cur_ap: PlanetState, ticker: Mapping[str, float]) -> bool:
    other_expected = (
        (
            cur_ap.building_level(1) >= 1
            and not (cur_ap.storage.pig_iron > 0 and cur_ap.resources.pig_iron >= cur_ap.storage.pig_iron)
        )
        or (
            cur_ap.building_level(3) >= 1
            and not (cur_ap.storage.kryptonite > 0 and cur_ap.resources.kryptonite >= cur_ap.storage.kryptonite)
        )
        or (
            cur_ap.building_level(4) >= 1
            and not (cur_ap.storage.spice > 0 and cur_ap.resources.spice >= cur_ap.storage.spice)
        )
    )
    if not other_expected:
        return True
    return any(ticker.get(k, 0.0) > 0.0 for k in ("pig_iron", "kryptonite", "spice"))


def apply_passive_metal_ticker_impl(
    planets: list[PlanetState],
    active_idx: int | None,
    b_html: str,
    home_html: str,
    raw_main_html: str,
    main_url: str,
    *,
    extract_selected_fn: Callable[[str, str], int | None],
) -> None:
    """Detect Metal production enabled/disabled from `<form id="ress">` ticker on zero extra views."""
    if active_idx is None or not planets:
        return
    cur_ap = planets[active_idx]
    if normalize_planet_type(cur_ap) in ("asteroid", "raid") or cur_ap.building_level(2) < 1:
        return
    ticker_src = _resolve_passive_ticker_source(cur_ap, b_html, home_html, raw_main_html, main_url, extract_selected_fn)
    if not ticker_src:
        return
    ticker = parse_ticker_rates(ticker_src)
    if "metal" not in ticker:
        return
    econ = dict(cur_ap.economy_rates or {})
    metal_storage_full = cur_ap.storage.metal > 0 and cur_ap.resources.metal >= cur_ap.storage.metal
    has_pig_feed = cur_ap.resources.pig_iron > 0 or ticker.get("pig_iron", 0.0) > 0.0 or cur_ap.building_level(1) >= 1
    if (
        ticker["metal"] <= 0.0
        and cur_ap.energy.produced > 0
        and not metal_storage_full
        and has_pig_feed
        and _has_corroborating_other_mine_ticker(cur_ap, ticker)
    ):
        if econ.get("resource2") != 0:
            econ["resource2"] = 0
            planets[active_idx] = replace(cur_ap, economy_rates=econ)
    elif ticker["metal"] > 0.0 and econ.get("resource2", 0) == 0:
        econ["resource2"] = 100
        planets[active_idx] = replace(cur_ap, economy_rates=econ)
