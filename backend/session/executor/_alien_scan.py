"""Operator-only Alien Wave state & Black Hole scanner (`alien_scan`)."""

from __future__ import annotations

from backend.core.page_purpose import RANK_PAGE_KIND, page_purpose
from backend.parsing.alien import parse_alien_page
from backend.parsing.alien_scanner import parse_alien_scanner
from backend.parsing.models import AlienScannerHole
from backend.session.executor._alien_setup import alien_wave_page_to_dict
from backend.session.executor._protocols import BrowserClientLike
from backend.session.executor._types import call_with_interactive_priority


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


def execute_alien_scan_impl(client: BrowserClientLike) -> dict[str, object]:
    """Open `internalAlien` + `internalAlienScan` and return assembled stats + black holes."""
    with page_purpose("alien", rank=RANK_PAGE_KIND):
        call_with_interactive_priority(client.ensure_in_game)
        alien_html = client.open_alien_page("internalAlien", priority="interactive")
        scan_html = client.open_alien_page("internalAlienScan", priority="interactive")
    alien_page = parse_alien_page(alien_html)
    holes = parse_alien_scanner(scan_html)
    return {
        "alien": alien_wave_page_to_dict(alien_page),
        "holes": [alien_scanner_hole_to_dict(hole) for hole in holes],
        "hole_count": len(holes),
    }


__all__ = [
    "alien_scanner_hole_to_dict",
    "execute_alien_scan_impl",
]
