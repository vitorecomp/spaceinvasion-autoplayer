"""Parser for ``action=internalStatistics`` ("My Statistics", overall sheet)."""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import TypedDict

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import cap_json_int
from backend.parsing._common import attr_opt_str, safe_text, tag_text

_DOT_NUM_RE = re.compile(r"\d+(?:\.\d{3})+|\d+", re.ASCII)
_ARROW_NUM_RE = re.compile(r"->\s*(\d+(?:\.\d{3})+|\d+)", re.ASCII)
_START_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}", re.ASCII)


class GameStatistics(TypedDict):
    """Typed counter mapping parsed from the overall ``internalStatistics`` sheet."""

    start_date: str | None
    fleet_points: int | None
    building_points: int | None
    research_points: int | None
    total_points: int | None
    pig_iron_mined: int | None
    metal_produced: int | None
    kryptonite_mined: int | None
    spice_mined: int | None
    non_battle_ships_built: int | None
    battleships_built: int | None
    fuel_costs: int | None
    colonization_flights: int | None
    transported_resources_spice: int | None
    transported_resources: int | None
    spy_missions: int | None
    recycled_resources_spice: int | None
    recycled_resources: int | None
    captured_resources_spice: int | None
    captured_resources: int | None
    involved_battles: int | None
    initiated_battles: int | None
    battles_won: int | None
    battles_lost: int | None
    units_destroyed_attack: int | None
    units_lost_attack: int | None
    alien_attacks: int | None
    war_emblems_received: int | None
    synth_energy: int | None


GAME_STATISTICS_INT_KEYS: tuple[str, ...] = (
    "fleet_points",
    "building_points",
    "research_points",
    "total_points",
    "pig_iron_mined",
    "metal_produced",
    "kryptonite_mined",
    "spice_mined",
    "non_battle_ships_built",
    "battleships_built",
    "fuel_costs",
    "colonization_flights",
    "transported_resources_spice",
    "transported_resources",
    "spy_missions",
    "recycled_resources_spice",
    "recycled_resources",
    "captured_resources_spice",
    "captured_resources",
    "involved_battles",
    "initiated_battles",
    "battles_won",
    "battles_lost",
    "units_destroyed_attack",
    "units_lost_attack",
    "alien_attacks",
    "war_emblems_received",
    "synth_energy",
)

_POINT_LABELS: dict[str, str] = {
    "fleet": "fleet_points",
    "building": "building_points",
    "research": "research_points",
    "total": "total_points",
}

_SINGLE_INT_LABELS: dict[str, str] = {
    "pig iron mined": "pig_iron_mined",
    "metal produced": "metal_produced",
    "kryptonite mined": "kryptonite_mined",
    "spice mined": "spice_mined",
    "non-battle ships built": "non_battle_ships_built",
    "battleships built": "battleships_built",
    "fuel costs": "fuel_costs",
    "colonization flights": "colonization_flights",
    "spy missions": "spy_missions",
    "involved battles": "involved_battles",
    "initiated battles": "initiated_battles",
    "battles won": "battles_won",
    "battles lost": "battles_lost",
    "units destroyed on attack missions": "units_destroyed_attack",
    "units lost during attack missions": "units_lost_attack",
    "alien attacks": "alien_attacks",
    "war emblems received": "war_emblems_received",
    "synth energy": "synth_energy",
}

_PAIR_INT_LABELS: dict[str, tuple[str, str]] = {
    "transported resources": ("transported_resources_spice", "transported_resources"),
    "recycled resources": ("recycled_resources_spice", "recycled_resources"),
    "captured resources": ("captured_resources_spice", "captured_resources"),
}


def empty_game_statistics() -> GameStatistics:
    """Return a `GameStatistics` mapping with every field initialized to `None`."""
    return {
        "start_date": None,
        "fleet_points": None,
        "building_points": None,
        "research_points": None,
        "total_points": None,
        "pig_iron_mined": None,
        "metal_produced": None,
        "kryptonite_mined": None,
        "spice_mined": None,
        "non_battle_ships_built": None,
        "battleships_built": None,
        "fuel_costs": None,
        "colonization_flights": None,
        "transported_resources_spice": None,
        "transported_resources": None,
        "spy_missions": None,
        "recycled_resources_spice": None,
        "recycled_resources": None,
        "captured_resources_spice": None,
        "captured_resources": None,
        "involved_battles": None,
        "initiated_battles": None,
        "battles_won": None,
        "battles_lost": None,
        "units_destroyed_attack": None,
        "units_lost_attack": None,
        "alien_attacks": None,
        "war_emblems_received": None,
        "synth_energy": None,
    }


def _parse_dot_token(token: str) -> int:
    return cap_json_int(int(token.replace(".", "")))


def _extract_ints(text: str) -> list[int]:
    return [_parse_dot_token(m.group(0)) for m in _DOT_NUM_RE.finditer(text)]


def _parse_point_total(text: str) -> int | None:
    arrow = _ARROW_NUM_RE.search(text)
    if arrow is not None:
        return _parse_dot_token(arrow.group(1))
    nums = _extract_ints(text)
    return nums[0] if nums else None


def _is_non_overall_sheet(soup: BeautifulSoup) -> bool:
    for sel in soup.find_all("select"):
        if not isinstance(sel, Tag):
            continue
        opts = [opt for opt in sel.find_all("option") if isinstance(opt, Tag)]
        values = [(attr_opt_str(opt, "value") or "").strip().lower() for opt in opts]
        if "overall" not in values:
            continue
        for opt, val in zip(opts, values, strict=True):
            if opt.has_attr("selected") and val and val != "overall":
                return True
    return False


def _opt_int_from_map(vals: Mapping[str, int | None], key: str) -> int | None:
    val = vals.get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def parse_game_statistics(html: object) -> GameStatistics:
    """Parse overall ``action=internalStatistics`` HTML into a typed counter mapping."""
    raw_html = safe_text(html) if html is not None else ""
    if not raw_html:
        return empty_game_statistics()
    soup = BeautifulSoup(raw_html, "html.parser")
    if _is_non_overall_sheet(soup):
        return empty_game_statistics()

    start_date: str | None = None
    int_vals: dict[str, int | None] = dict.fromkeys(GAME_STATISTICS_INT_KEYS, None)
    for tr in soup.find_all("tr"):
        if not isinstance(tr, Tag):
            continue
        cells = [c for c in tr.find_all(["td", "th"], recursive=False) if isinstance(c, Tag)]
        if len(cells) != 2:
            continue
        label = " ".join(tag_text(cells[0]).split()).rstrip(":").strip().lower()
        if not label:
            continue
        val_txt = tag_text(cells[1])
        if label == "start date":
            m_dt = _START_DATE_RE.search(val_txt)
            cleaned = " ".join(m_dt.group(0).split()) if m_dt is not None else val_txt.strip()
            start_date = cleaned if cleaned else None
        elif label in _POINT_LABELS:
            int_vals[_POINT_LABELS[label]] = _parse_point_total(val_txt)
        elif label in _SINGLE_INT_LABELS:
            nums = _extract_ints(val_txt)
            int_vals[_SINGLE_INT_LABELS[label]] = nums[0] if nums else None
        elif label in _PAIR_INT_LABELS:
            k_spice, k_raw = _PAIR_INT_LABELS[label]
            nums = _extract_ints(val_txt)
            int_vals[k_spice] = nums[0] if len(nums) >= 1 else None
            int_vals[k_raw] = nums[1] if len(nums) >= 2 else None

    return {
        "start_date": start_date,
        "fleet_points": _opt_int_from_map(int_vals, "fleet_points"),
        "building_points": _opt_int_from_map(int_vals, "building_points"),
        "research_points": _opt_int_from_map(int_vals, "research_points"),
        "total_points": _opt_int_from_map(int_vals, "total_points"),
        "pig_iron_mined": _opt_int_from_map(int_vals, "pig_iron_mined"),
        "metal_produced": _opt_int_from_map(int_vals, "metal_produced"),
        "kryptonite_mined": _opt_int_from_map(int_vals, "kryptonite_mined"),
        "spice_mined": _opt_int_from_map(int_vals, "spice_mined"),
        "non_battle_ships_built": _opt_int_from_map(int_vals, "non_battle_ships_built"),
        "battleships_built": _opt_int_from_map(int_vals, "battleships_built"),
        "fuel_costs": _opt_int_from_map(int_vals, "fuel_costs"),
        "colonization_flights": _opt_int_from_map(int_vals, "colonization_flights"),
        "transported_resources_spice": _opt_int_from_map(int_vals, "transported_resources_spice"),
        "transported_resources": _opt_int_from_map(int_vals, "transported_resources"),
        "spy_missions": _opt_int_from_map(int_vals, "spy_missions"),
        "recycled_resources_spice": _opt_int_from_map(int_vals, "recycled_resources_spice"),
        "recycled_resources": _opt_int_from_map(int_vals, "recycled_resources"),
        "captured_resources_spice": _opt_int_from_map(int_vals, "captured_resources_spice"),
        "captured_resources": _opt_int_from_map(int_vals, "captured_resources"),
        "involved_battles": _opt_int_from_map(int_vals, "involved_battles"),
        "initiated_battles": _opt_int_from_map(int_vals, "initiated_battles"),
        "battles_won": _opt_int_from_map(int_vals, "battles_won"),
        "battles_lost": _opt_int_from_map(int_vals, "battles_lost"),
        "units_destroyed_attack": _opt_int_from_map(int_vals, "units_destroyed_attack"),
        "units_lost_attack": _opt_int_from_map(int_vals, "units_lost_attack"),
        "alien_attacks": _opt_int_from_map(int_vals, "alien_attacks"),
        "war_emblems_received": _opt_int_from_map(int_vals, "war_emblems_received"),
        "synth_energy": _opt_int_from_map(int_vals, "synth_energy"),
    }


def has_game_statistics(stats: Mapping[str, object] | None) -> bool:
    """Return True when at least one statistics field was parsed from the page."""
    if not isinstance(stats, Mapping):
        return False
    return any(stats.get(k) is not None for k in ("start_date", *GAME_STATISTICS_INT_KEYS))


def normalize_game_statistics_record(
    raw: object,
    *,
    read_ts: float | None = None,
) -> dict[str, object] | None:
    """Normalize a stored or freshly parsed `game_statistics` mapping with `read_ts`."""
    if not isinstance(raw, Mapping):
        return None
    raw_sd = raw.get("start_date")
    sd_val = str(raw_sd).strip()[:32] if isinstance(raw_sd, str) and raw_sd.strip() else None
    out: dict[str, object] = {"start_date": sd_val}
    has_val = sd_val is not None
    for ik in GAME_STATISTICS_INT_KEYS:
        iv = raw.get(ik)
        if isinstance(iv, int) and not isinstance(iv, bool):
            out[ik] = cap_json_int(iv)
            has_val = True
        else:
            out[ik] = None
    raw_ts = read_ts if read_ts is not None else raw.get("read_ts")
    ts_val = float(raw_ts) if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) else 0.0
    if not has_val and ts_val <= 0.0:
        return None
    out["read_ts"] = round(ts_val, 3) if ts_val > 0.0 else None
    return out


def extract_game_statistics_counters(raw: object) -> dict[str, int | float] | None:
    """Extract present integer counters (plus `read_ts`) for `plan_eval_samples.empire_json['game_stats']`."""
    if not isinstance(raw, Mapping):
        return None
    counters: dict[str, int | float] = {}
    for ik in GAME_STATISTICS_INT_KEYS:
        iv = raw.get(ik)
        if isinstance(iv, int) and not isinstance(iv, bool):
            counters[ik] = cap_json_int(iv)
    if not counters:
        return None
    raw_ts = raw.get("read_ts")
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) and float(raw_ts) > 0.0:
        counters["read_ts"] = round(float(raw_ts), 3)
    return counters


__all__ = [
    "GAME_STATISTICS_INT_KEYS",
    "GameStatistics",
    "empty_game_statistics",
    "extract_game_statistics_counters",
    "has_game_statistics",
    "normalize_game_statistics_record",
    "parse_game_statistics",
]
