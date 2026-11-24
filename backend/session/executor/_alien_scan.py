"""Operator and periodic Alien Wave state & Black Hole scanner (`alien_scan`)."""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Protocol, runtime_checkable

from selenium.common.exceptions import WebDriverException

from backend.core.page_purpose import RANK_PAGE_KIND, page_purpose
from backend.parsing.alien import parse_alien_page
from backend.parsing.alien_scanner import parse_alien_scanner
from backend.parsing.models import AlienScannerHole
from backend.session.client import is_server_rate_limit_html
from backend.session.client._frames_inspect import PageFramesSnapshot
from backend.session.client._protocols import call_with_optional_priority
from backend.session.executor._alien_setup import alien_wave_page_to_dict
from backend.session.executor._protocols import BrowserClientLike

_NAVI_ALIEN_ENTRY_RE = re.compile(r"(?:action\s*=\s*internalAlien\b|['\"]internalAlien['\"])", re.IGNORECASE)


@runtime_checkable
class _NaviFramesReader(Protocol):
    def read_page_frames(
        self,
        *,
        frame: str | None = None,
        include_html: bool = False,
    ) -> object: ...


def navi_has_alien_entry(client: object) -> bool | None:
    """Return True/False if `F_Navi` HTML is readable (zero page loads), or None if unavailable."""
    if not isinstance(client, _NaviFramesReader):
        return None
    try:
        snap = client.read_page_frames(frame="F_Navi", include_html=True)
    except WebDriverException:
        return None
    raw_html: object = None
    if isinstance(snap, PageFramesSnapshot):
        raw_html = snap.selected_html
    elif isinstance(snap, Mapping):
        raw_html = snap.get("selected_html")
    if not isinstance(raw_html, str) or not raw_html.strip():
        return None
    return bool(_NAVI_ALIEN_ENTRY_RE.search(raw_html))


def alien_scanner_hole_to_dict(hole: AlienScannerHole) -> dict[str, object]:
    """Serialize `AlienScannerHole` into a JSON-safe dictionary."""
    return {
        "hole_id": hole.hole_id,
        "galaxy": hole.galaxy,
        "system": hole.system,
        "level_class": hole.level_class,
        "required_power": hole.required_power,
        "required_ships": dict(hole.required_ships),
        "required_ship_ids": {str(k): int(v) for k, v in sorted(hole.required_ship_ids.items())},
        "reward_spice": hole.reward_spice,
        "reward_emblems": hole.reward_emblems,
        "other_rewards": dict(hole.other_rewards),
    }


def execute_alien_scan_impl(client: BrowserClientLike, *, priority: str = "interactive") -> dict[str, object]:
    """Open `internalAlien` + `internalAlienScan` and return assembled stats + black holes."""
    prio = "normal" if str(priority).strip().lower() == "normal" else "interactive"
    with page_purpose("alien", rank=RANK_PAGE_KIND):
        call_with_optional_priority(client.ensure_in_game, priority=prio)
        alien_html = client.open_alien_page("internalAlien", priority=prio)
        scan_html = client.open_alien_page("internalAlienScan", priority=prio)
    alien_page = parse_alien_page(alien_html)
    holes = parse_alien_scanner(scan_html)
    alien_partial = is_server_rate_limit_html(alien_html) or (
        not alien_page.wave_window
        and not alien_page.time_left
        and alien_page.attacks_used is None
        and not alien_page.assembled_ships
        and not alien_page.unassembled_explicit
        and not alien_page.ships
    )
    scan_low = scan_html.lower()
    holes_partial = is_server_rate_limit_html(scan_html) or (
        not holes
        and "bh-container" not in scan_low
        and "hole-" not in scan_low
        and "alienscan" not in scan_low
        and "setup your fleet" not in scan_low
    )
    return {
        "alien": alien_wave_page_to_dict(alien_page),
        "alien_partial": alien_partial,
        "holes": [alien_scanner_hole_to_dict(hole) for hole in holes],
        "holes_partial": holes_partial,
        "hole_count": len(holes),
    }


__all__ = [
    "alien_scanner_hole_to_dict",
    "execute_alien_scan_impl",
    "navi_has_alien_entry",
]
