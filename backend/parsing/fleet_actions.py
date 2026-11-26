"""Pure HTML parser and strict row matcher for SpaceInvasion Classic `internalFleet` movements."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re

from bs4 import BeautifulSoup, Tag

from backend.core._inflight import parse_ship_counts_text
from backend.core.coercion import coerce_int, parse_game_int
from backend.core.coords import normalize_coords
from backend.parsing._common import parse_hms_seconds

_UNIT_COUNT_RE = re.compile(r"\b([0-9][0-9.,']*)\s*unit\(?s\)?", re.IGNORECASE | re.ASCII)
_OUTBOUND_RE = re.compile(r"\(\s*o\s*\)", re.IGNORECASE | re.ASCII)
_RETURNING_RE = re.compile(r"\(\s*r\s*\)", re.IGNORECASE | re.ASCII)
_RESOURCE_LINE_RE = re.compile(
    r"^\s*([0-9][0-9.,']*)\s+(pig\s*iron|roheisen|metal|metall|kryptonite|kryptonit|spice)\s*$",
    re.IGNORECASE | re.ASCII,
)
_RESOURCE_KEY_MAP: dict[str, str] = {
    "pig iron": "pig_iron",
    "pigiron": "pig_iron",
    "roheisen": "pig_iron",
    "metal": "metal",
    "metall": "metal",
    "kryptonite": "kryptonite",
    "kryptonit": "kryptonite",
    "spice": "spice",
}


@dataclass(frozen=True)
class FleetActionRow:
    """Structured representation of one row inside `internalFleet` `tbody[id='fleetactions.body']`."""

    flight_id: str
    row_no: int
    mission: str
    outbound: bool
    returning: bool
    origin_coords: str
    dest_coords: str
    start_time_text: str
    arrival_time_text: str
    ships: dict[str, int]
    cargo: dict[str, int]
    unit_count: int
    countdown_remaining_seconds: float | None
    countdown_target_ts: float | None
    has_recall_form: bool


def _normalize_mission_label(raw: str) -> str:
    txt = " ".join(str(raw or "").split()).strip()
    low = txt.lower()
    if any(low.startswith(tok) for tok in ("escape", "tarnflug", "save", "flucht")):
        return "Escape flight"
    return txt


def _extract_mission_cell_text(mission_td: Tag | None) -> str:
    if not isinstance(mission_td, Tag):
        return ""
    parts: list[str] = []
    for child in mission_td.children:
        if isinstance(child, Tag) and child.name in ("br", "a"):
            break
        txt = child.get_text(" ", strip=True) if isinstance(child, Tag) else str(child).strip()
        if txt:
            parts.append(txt)
    if parts:
        return " ".join(parts)
    return mission_td.get_text(" ", strip=True)


def _parse_tooltip_ships_and_cargo(count_td: Tag | None) -> tuple[dict[str, int], dict[str, int]]:
    if count_td is None:
        return {}, {}
    tooltip = count_td.select_one(".fa-tooltip")
    if tooltip is None:
        return {}, {}
    ship_lines: list[str] = []
    cargo_lines: list[str] = []
    seen_hr = False
    for node in tooltip.children:
        if isinstance(node, Tag) and node.name == "hr":
            seen_hr = True
            continue
        if isinstance(node, Tag) and node.name == "br":
            continue
        txt = node.get_text(" ", strip=True) if isinstance(node, Tag) else str(node).strip()
        if not txt or txt.lower() == "none":
            continue
        if seen_hr:
            cargo_lines.append(txt)
        else:
            ship_lines.append(txt)
    ships = parse_ship_counts_text("; ".join(ship_lines)) if ship_lines else {}
    cargo: dict[str, int] = {}
    for line in cargo_lines:
        m_res = _RESOURCE_LINE_RE.match(line)
        if m_res is None:
            continue
        qty = max(0, parse_game_int(m_res.group(1)))
        rkey = _RESOURCE_KEY_MAP.get(" ".join(m_res.group(2).lower().split()))
        if rkey and qty > 0:
            cargo[rkey] = cargo.get(rkey, 0) + qty
    return ships, cargo


def _parse_abort_cell(abort_td: Tag | None) -> tuple[str, bool, float | None, float | None]:
    if abort_td is None:
        return "", False, None, None
    form = abort_td.find("form")
    flight_id = ""
    has_recall_form = False
    if isinstance(form, Tag):
        inp_abort = form.find("input", {"name": "abort"})
        if isinstance(inp_abort, Tag):
            raw_val = str(inp_abort.get("value") or "").strip()
            if raw_val.isdigit():
                flight_id = raw_val
        inp_sub = form.find("input", {"type": "submit"})
        if isinstance(inp_sub, Tag) and flight_id:
            has_recall_form = True
    cd = abort_td.select_one(".fa-countdown")
    rem_s: float | None = None
    target_ts: float | None = None
    if isinstance(cd, Tag):
        rem_parsed = parse_hms_seconds(cd.get_text(" ", strip=True))
        if rem_parsed is not None and rem_parsed >= 0.0:
            rem_s = float(rem_parsed)
        raw_ms = str(cd.get("data-fa-countdown") or "").strip()
        if raw_ms.isdigit():
            ms_val = int(raw_ms)
            if ms_val > 0:
                target_ts = round(ms_val / 1000.0, 3)
    return flight_id, has_recall_form, rem_s, target_ts


def parse_internal_fleet_actions(html: str) -> tuple[FleetActionRow, ...]:
    """Parse all active fleet movement rows from SpaceInvasion Classic `internalFleet` HTML."""
    if not isinstance(html, str) or not html.strip():
        return ()
    soup = BeautifulSoup(html, "html.parser")
    tbody = soup.find("tbody", id="fleetactions.body")
    if isinstance(tbody, Tag):
        tr_nodes = [tr for tr in tbody.find_all("tr") if tr.select_one("td.fa-c-mission") is not None]
    else:
        tr_nodes = []
        for cell_abort in soup.select("td.fa-c-abort"):
            parent_tr = cell_abort.find_parent("tr")
            if isinstance(parent_tr, Tag):
                tr_nodes.append(parent_tr)

    rows: list[FleetActionRow] = []
    for tr in tr_nodes:
        no_td = tr.select_one("td.fa-c-no")
        count_td = tr.select_one("td.fa-c-count")
        mission_td = tr.select_one("td.fa-c-mission")
        start_td = tr.select_one("td.fa-c-start")
        starttime_td = tr.select_one("td.fa-c-starttime")
        dest_td = tr.select_one("td.fa-c-dest")
        arrival_td = tr.select_one("td.fa-c-arrival")
        abort_td = tr.select_one("td.fa-c-abort")

        anchor_txt = ""
        if isinstance(count_td, Tag):
            anchor = count_td.find("a")
            anchor_txt = (
                anchor.get_text(" ", strip=True) if isinstance(anchor, Tag) else count_td.get_text(" ", strip=True)
            )
        m_units = _UNIT_COUNT_RE.search(anchor_txt)
        unit_count = max(0, parse_game_int(m_units.group(1))) if m_units else 0
        has_o = _OUTBOUND_RE.search(anchor_txt) is not None
        has_r = _RETURNING_RE.search(anchor_txt) is not None
        flight_id, has_recall_form, rem_s, target_ts = _parse_abort_cell(abort_td)
        ships, cargo = _parse_tooltip_ships_and_cargo(count_td)
        if unit_count <= 0 and ships:
            unit_count = sum(ships.values())

        rows.append(
            FleetActionRow(
                flight_id=flight_id,
                row_no=max(0, coerce_int(no_td.get_text(" ", strip=True) if isinstance(no_td, Tag) else 0, 0)),
                mission=_normalize_mission_label(_extract_mission_cell_text(mission_td)),
                outbound=bool(has_o or (has_recall_form and not has_r)),
                returning=bool(has_r and not has_recall_form),
                origin_coords=normalize_coords(start_td.get_text(" ", strip=True) if isinstance(start_td, Tag) else ""),
                dest_coords=normalize_coords(dest_td.get_text(" ", strip=True) if isinstance(dest_td, Tag) else ""),
                start_time_text=starttime_td.get_text(" ", strip=True) if isinstance(starttime_td, Tag) else "",
                arrival_time_text=arrival_td.get_text(" ", strip=True) if isinstance(arrival_td, Tag) else "",
                ships=ships,
                cargo=cargo,
                unit_count=unit_count,
                countdown_remaining_seconds=rem_s,
                countdown_target_ts=target_ts,
                has_recall_form=has_recall_form,
            )
        )
    return tuple(rows)


def _clean_expected_ships(raw: Mapping[str, int] | None) -> dict[str, int] | None:
    if raw is None:
        return None
    return {str(k).strip().lower(): int(v) for k, v in raw.items() if str(k).strip() and int(v) > 0}


def _row_matches_expectations(
    row: FleetActionRow,
    *,
    expected_mission: str | None,
    expected_origin: str | None,
    expected_dest: str | None,
    expected_ships: dict[str, int] | None,
) -> str | None:
    if expected_mission is not None:
        exp_m = _normalize_mission_label(expected_mission).lower()
        if row.mission.lower() != exp_m:
            return f"mission mismatch (expected {exp_m!r}, saw {row.mission!r})"
    if expected_origin is not None:
        exp_o = normalize_coords(expected_origin)
        if exp_o and row.origin_coords != exp_o:
            return f"origin mismatch (expected {exp_o}, saw {row.origin_coords or 'none'})"
    if expected_dest is not None:
        exp_d = normalize_coords(expected_dest)
        if exp_d and row.dest_coords != exp_d:
            return f"destination mismatch (expected {exp_d}, saw {row.dest_coords or 'none'})"
    if expected_ships is not None and row.ships != expected_ships:
        return f"ships mismatch (expected {expected_ships}, saw {row.ships})"
    return None


def match_fleet_action_row(
    rows: Sequence[FleetActionRow],
    *,
    flight_id: str | None = None,
    expected_mission: str | None = "Escape flight",
    expected_origin: str | None = None,
    expected_dest: str | None = None,
    expected_ships: Mapping[str, int] | None = None,
    require_outbound: bool = True,
) -> tuple[FleetActionRow | None, str | None, bool]:
    """Strictly match ONE `FleetActionRow` by `flight_id` + live attributes; refuse any mismatch or ambiguity.

    Returns ``(matched_row, error_message, already_returning)``.
    """
    fid = str(flight_id or "").strip()
    exp_ships = _clean_expected_ships(expected_ships)

    if fid:
        by_id = [r for r in rows if r.flight_id == fid]
        if len(by_id) > 1:
            return None, f"Refused: ambiguous flight_id {fid!r} matched {len(by_id)} rows on internalFleet.", False
        if len(by_id) == 1:
            row = by_id[0]
            if require_outbound and not (row.outbound and row.has_recall_form):
                return row, f"Flight {fid} is already returning or has no Recall form.", bool(row.returning)
            mismatch = _row_matches_expectations(
                row,
                expected_mission=expected_mission,
                expected_origin=expected_origin,
                expected_dest=expected_dest,
                expected_ships=exp_ships,
            )
            if mismatch is not None:
                return None, f"Refused: flight {fid} failed live verification ({mismatch}).", False
            return row, None, False
        # Not found among outbound abort inputs -> check if already turned (R) with exact matching signature.
        ret_matches = [
            r
            for r in rows
            if r.returning
            and _row_matches_expectations(
                r,
                expected_mission=expected_mission,
                expected_origin=expected_origin,
                expected_dest=expected_dest,
                expected_ships=exp_ships,
            )
            is None
        ]
        if ret_matches:
            return ret_matches[0], f"Flight {fid} is already returning (R).", True
        return None, f"Refused: flight_id {fid!r} not found on internalFleet.", False

    # Fallback when flight_id is omitted: match ONLY when a single unique outbound row satisfies all expectations.
    cands = [
        r
        for r in rows
        if (not require_outbound or (r.outbound and r.has_recall_form))
        and _row_matches_expectations(
            r,
            expected_mission=expected_mission,
            expected_origin=expected_origin,
            expected_dest=expected_dest,
            expected_ships=exp_ships,
        )
        is None
    ]
    if len(cands) == 1:
        return cands[0], None, False
    if len(cands) > 1:
        return None, f"Refused: ambiguous match ({len(cands)} outbound rows matched expectations).", False
    ret_cands = [
        r
        for r in rows
        if r.returning
        and _row_matches_expectations(
            r,
            expected_mission=expected_mission,
            expected_origin=expected_origin,
            expected_dest=expected_dest,
            expected_ships=exp_ships,
        )
        is None
    ]
    if ret_cands:
        return ret_cands[0], "Matching escape flight is already returning (R).", True
    return None, "Refused: no matching outbound fleet row found on internalFleet.", False


def find_newly_dispatched_escape_flight_id(
    confirm_html: str,
    *,
    origin_coords: str,
    dest_coords: str,
    ships: Mapping[str, int],
) -> str | None:
    """Extract the unique `abort` flight ID of a newly launched Escape flight from `confirm_html`."""
    rows = parse_internal_fleet_actions(confirm_html)
    if not rows:
        return None
    row, err, _ret = match_fleet_action_row(
        rows,
        flight_id=None,
        expected_mission="Escape flight",
        expected_origin=origin_coords,
        expected_dest=dest_coords,
        expected_ships=ships,
        require_outbound=True,
    )
    if err is None and row is not None and row.flight_id:
        return row.flight_id
    return None


__all__ = [
    "FleetActionRow",
    "find_newly_dispatched_escape_flight_id",
    "match_fleet_action_row",
    "parse_internal_fleet_actions",
]
