"""Pure parser for ``internalEconomy`` production breakdown & stacking-check fields (Page 18 Section 1.3)."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, Tag

from backend.core.catalog import cap_json_int
from backend.core.coercion import coerce_int
from backend.core.economy_stacking import RES_KEYS
from backend.parsing._common import attr_opt_str, attr_str, collapse_ws, tag_text
from backend.parsing._inventory_timers import parse_eco_overview_timers

_SIGNED_NUM_RE: re.Pattern[str] = re.compile(r"([+-]?\s*\d[\d.,']*)", re.ASCII)
_PCT_VAL_RE: re.Pattern[str] = re.compile(r"(?:(\d{1,3})\s*%\s*)?([+-]?\s*\d[\d.,']*)", re.ASCII)
_FACTOR_X_RE: re.Pattern[str] = re.compile(r"(?:\b[x×]\s*(\d{1,3})\b|\b(\d{1,3})\s*[x×]\b)", re.IGNORECASE | re.ASCII)
_PROD_FACTOR_RE: re.Pattern[str] = re.compile(
    r"(?:production\s*factor|produktionsfaktor)\s*[=:]\s*(\d{1,3})\s*%",
    re.IGNORECASE,
)
_NEW_PLANET_RE: re.Pattern[str] = re.compile(r"\bnewPlanet=(\d+)\b", re.IGNORECASE | re.ASCII)
_HEADER_PID_RE: re.Pattern[str] = re.compile(r"SI_TPL\.headerLoad\s*=\s*\{[^}]*\bplanetID\s*:\s*(\d+)", re.ASCII)
_BLAST_LVL_RE: re.Pattern[str] = re.compile(
    r"(?:blast\s*furnace|hochofen)\b[^0-9]{0,20}(?:level|lvl|stufe)\s*(\d+)",
    re.IGNORECASE,
)


def _parse_signed_game_int(raw: object) -> int:
    txt = collapse_ws(str(raw or "")).strip()
    if not txt or txt == "-":
        return 0
    neg = txt.startswith("-")
    digits = re.sub(r"[^\d]", "", txt, flags=re.ASCII)
    if not digits:
        return 0
    val = int(digits)
    return -cap_json_int(val) if neg else cap_json_int(val)


def _extract_res_four_from_cells(
    cells: list[str], *, start_idx: int = 1, allow_pct_prefix: bool = False
) -> dict[str, int] | None:
    vals: list[int] = []
    for cell in cells[start_idx:]:
        c = cell.strip()
        if allow_pct_prefix and "%" in c:
            after_pct = c.split("%", 1)[1].strip()
            m_v = _SIGNED_NUM_RE.search(after_pct)
            vals.append(_parse_signed_game_int(m_v.group(1)) if m_v else 0)
            continue
        if c == "-":
            vals.append(0)
            continue
        m_v = _SIGNED_NUM_RE.search(c)
        if m_v:
            vals.append(_parse_signed_game_int(m_v.group(1)))
    if len(vals) < 4:
        return None
    return dict(zip(RES_KEYS, vals[:4], strict=True))


def _extract_planet_id_and_bf_pct(
    soup: BeautifulSoup, html: str, explicit_pid: int | None
) -> tuple[int | None, int | None]:
    pid = explicit_pid if (explicit_pid is not None and explicit_pid > 0) else None
    if pid is None:
        m_hdr = _HEADER_PID_RE.search(html)
        if m_hdr:
            pid = coerce_int(m_hdr.group(1), 0) or None
    if pid is None:
        for opt in soup.select(
            'form[name="fselect"] select[name="planet"] option[selected], select[name="planet"] option[selected]'
        ):
            if isinstance(opt, Tag):
                m_np = _NEW_PLANET_RE.search(attr_str(opt, "value"))
                if m_np:
                    pid = coerce_int(m_np.group(1), 0) or None
                    break
    bf_pct: int | None = None
    sel_bf = soup.find("select", attrs={"name": "resource2"})
    if isinstance(sel_bf, Tag):
        chosen = sel_bf.find("option", selected=True)
        if chosen is None:
            opts = [o for o in sel_bf.find_all("option") if isinstance(o, Tag)]
            chosen = opts[0] if opts else None
        if isinstance(chosen, Tag):
            raw_v = attr_opt_str(chosen, "value") or tag_text(chosen)
            bf_pct = max(0, min(100, _parse_signed_game_int(raw_v)))
    return pid, bf_pct


def _parse_x_factor(cells: list[str]) -> int | None:
    for c in cells[:3]:
        m = _FACTOR_X_RE.search(c)
        if m:
            raw_n = m.group(1) or m.group(2) or ""
            val = coerce_int(raw_n, 0)
            if val >= 1:
                return val
    return None


def _is_multi_prod_row_label(label_low: str) -> bool:
    if any(
        skip in label_low
        for skip in (
            "base production",
            "grundproduktion",
            "speedup",
            "intermediate",
            "zwischenergebnis",
            "building upgrade",
            "geb",
            "synth",
            "total production",
            "gesamtproduktion",
            "production per",
            "produktion pro",
            "storage",
            "lager",
            "basic income",
            "grundeinkommen",
            "mining",
            "energy",
            "blast furnace",
            "hochofen",
            "pig iron",
            "kryptonite",
            "spice",
        )
    ):
        return False
    return any(tok in label_low for tok in ("multi", "mehrfach", "production bonus", "produktionsbonus", "event bonus"))


def _assign_breakdown_row(out: dict[str, object], cells: list[str]) -> bool:
    lbl = cells[0].strip().lower()
    if not lbl:
        return False
    if "base production" in lbl or "grundproduktion" in lbl or "basisproduktion" in lbl:
        res = _extract_res_four_from_cells(cells, start_idx=1)
        if res is not None:
            out["base_production"] = res
            return True
    elif "speedup" in lbl:
        fac = _parse_x_factor(cells)
        start = 2 if (len(cells) >= 6 and _FACTOR_X_RE.search(cells[1])) else 1
        res = _extract_res_four_from_cells(cells, start_idx=start)
        if fac is not None:
            out["speedup_factor"] = fac
        if res is not None:
            out["speedup_bonus"] = res
            return True
    elif "intermediate result" in lbl or "zwischenergebnis" in lbl:
        res = _extract_res_four_from_cells(cells, start_idx=1)
        if res is not None:
            out["intermediate_result"] = res
            return True
    elif "building upgrade" in lbl or "gebäude-upgrade" in lbl or "gebaeude-upgrade" in lbl:
        res = _extract_res_four_from_cells(cells, start_idx=1, allow_pct_prefix=True)
        if res is not None:
            out["building_upgrades_bonus"] = res
            return True
    elif "synth bonus" in lbl or "synth-bonus" in lbl:
        res = _extract_res_four_from_cells(cells, start_idx=1, allow_pct_prefix=True)
        if res is not None:
            out["synth_bonus"] = res
            return True
    elif "total production" in lbl or "gesamtproduktion" in lbl:
        res = _extract_res_four_from_cells(cells, start_idx=1)
        if res is not None:
            out["total_production"] = res
            return True
    elif _is_multi_prod_row_label(lbl):
        fac = _parse_x_factor(cells)
        start = 2 if (len(cells) >= 6 and _FACTOR_X_RE.search(cells[1])) else 1
        res = _extract_res_four_from_cells(cells, start_idx=start)
        if res is not None or fac is not None:
            out["multi_production_row"] = {
                "label": cells[0].strip()[:80],
                "factor": fac,
                **(res or {}),
            }
            return True
    return False


def parse_economy_stacking_reading(html: object, *, planet_id: int | None = None) -> dict[str, object] | None:
    """Parse ``SI_TPL.ecoOverview`` and production breakdown rows from ``internalEconomy`` HTML."""
    raw_html = str(html or "").strip()
    if not raw_html:
        return None
    soup = BeautifulSoup(raw_html, "html.parser")
    eco = parse_eco_overview_timers(raw_html)
    eff_pid, bf_pct = _extract_planet_id_and_bf_pct(soup, raw_html, planet_id)

    out: dict[str, object] = {
        "planet_id": eff_pid,
        "blast_furnace_pct": bf_pct,
        "blast_furnace_level": None,
        "blast_furnace_pig_burn": None,
        "blast_furnace_metal": None,
        "production_factor_pct": None,
        "production_per_hour": None,
        "base_production": None,
        "speedup_factor": None,
        "speedup_bonus": None,
        "intermediate_result": None,
        "multi_production_row": None,
        "building_upgrades_bonus": None,
        "synth_bonus": None,
        "total_production": None,
        "eco_overview": {
            "found": eco.found,
            "global_time": eco.global_time,
            "prod_left": eco.prod_left,
            "event_left": eco.event_left,
        },
    }

    matched_rows = 0
    for tr in soup.find_all("tr"):
        if not isinstance(tr, Tag):
            continue
        cells = [tag_text(td) for td in tr.find_all(["td", "th"], recursive=False)]
        if not cells:
            continue
        first_low = cells[0].strip().lower()
        if ("blast furnace" in first_low or "hochofen" in first_low) and len(cells) >= 5:
            m_lvl = _BLAST_LVL_RE.search(cells[0])
            if m_lvl:
                out["blast_furnace_level"] = coerce_int(m_lvl.group(1), 0)
            out["blast_furnace_pig_burn"] = _parse_signed_game_int(cells[1])
            out["blast_furnace_metal"] = _parse_signed_game_int(cells[2])
            matched_rows += 1
            continue
        if ("production per hour" in first_low or "produktion pro stunde" in first_low) and len(cells) >= 5:
            pph = _extract_res_four_from_cells(cells, start_idx=1)
            if pph is not None:
                out["production_per_hour"] = pph
                matched_rows += 1
            continue
        m_pf = _PROD_FACTOR_RE.search(first_low)
        if m_pf:
            out["production_factor_pct"] = max(0, min(200, coerce_int(m_pf.group(1), 100)))
            continue
        if _assign_breakdown_row(out, cells):
            matched_rows += 1

    if matched_rows == 0 and not eco.found:
        return None
    return out


__all__ = ["parse_economy_stacking_reading"]
