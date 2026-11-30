"""Step 1 (`internalFleet`) form parsing and field-scoping DOM helpers."""

from __future__ import annotations

from dataclasses import dataclass
import re

from bs4 import BeautifulSoup, Tag
from selenium.common.exceptions import NoSuchElementException, StaleElementReferenceException, WebDriverException

from backend.core.model import PlannedAction
from backend.session.executor._protocols import BrowserClientLike
from backend.session.executor._types import ExecutionResult

_SAFE_DOM_ID_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")


@dataclass(frozen=True)
class Step1Dom:
    """Parsed `internalFleet` Step 1 DOM structure and form-scoping selectors."""

    fleet_soup: BeautifulSoup
    step1_form_soup: Tag | None
    step1_form_css: str
    soup_input_names: set[str]
    step1_submit_css: str


def parse_step1_dom(raw_fhtml: str) -> Step1Dom:
    """Locate the Step 1 `internalFleet` form, its CSS scope, input names, and submit selector."""
    f_soup = BeautifulSoup(raw_fhtml or "", "html.parser")
    s_form = f_soup.select_one('form[action*="internalSendFleet"]')
    n_form = f_soup.select_one('form[name="fleet"]')
    st1_soup = s_form or n_form
    if st1_soup is None:
        for cand_f in f_soup.find_all("form"):
            if all(cand_f.select_one(f'[name="{fn}"]') is not None for fn in ("gal", "sun", "pla")):
                st1_soup = cand_f
                break
    st1_css = ""
    if s_form is not None:
        st1_css = 'form[action*="internalSendFleet"]'
    elif n_form is not None:
        st1_css = 'form[name="fleet"]'
    elif st1_soup is not None:
        fid = str(st1_soup.get("id") or "").strip()
        faction = str(st1_soup.get("action") or "").strip()
        if fid and _SAFE_DOM_ID_RE.fullmatch(fid):
            st1_css = f"form#{fid}"
        elif faction:
            st1_css = f'form[action="{faction.replace(chr(34), chr(92) + chr(34))}"]'
    sc_soup = st1_soup if st1_soup is not None else f_soup
    in_names = {str(inp.get("name") or "") for inp in sc_soup.find_all("input") if inp.get("name")}
    sub_css = (
        f'{st1_css} input[type="submit"], {st1_css} button[type="submit"]'
        if st1_css
        else 'form[name="fleet"] input[type="submit"], form[name="fleet"] button[type="submit"]'
    )
    return Step1Dom(f_soup, st1_soup, st1_css, in_names, sub_css)


def field_needs_scoping(dom: Step1Dom, fname: str) -> bool:
    """Return True when `fname` collides with elements outside Step 1's `<form>`."""
    if not dom.step1_form_css or dom.step1_form_soup is None:
        return False
    esc_fn = fname.replace("\\", "\\\\").replace('"', '\\"')
    sel = f'[name="{esc_fn}"]'
    all_matches = dom.fleet_soup.select(sel)
    if len(all_matches) > 1:
        return True
    return bool(all_matches and len(dom.step1_form_soup.select(sel)) != len(all_matches))


def scoped_field_css(dom: Step1Dom, fname: str) -> str:
    """Build a form-scoped CSS selector for `fname` inside `dom.step1_form_css`."""
    esc_fn = fname.replace('"', '\\"')
    inp_css = f'{dom.step1_form_css} input[name="{esc_fn}"]'
    return inp_css if dom.fleet_soup.select_one(inp_css) is not None else f'{dom.step1_form_css} [name="{esc_fn}"]'


def map_step1_submit_exception(
    client: BrowserClientLike,
    action: PlannedAction,
    exc: WebDriverException,
    *,
    attempt: int,
) -> ExecutionResult | None:
    """Handle `submit_step1_form` WebDriver errors; returns `None` when a stale retry should continue."""
    if isinstance(exc, StaleElementReferenceException):
        if attempt == 1:
            return ExecutionResult(False, False, action, "Aborted: internalFleet form controls became stale.")
        client._switch_frame("F_Hauptframe")
        return None
    if isinstance(exc, NoSuchElementException):
        return ExecutionResult(False, False, action, "Aborted: internalFleet target or submit controls not found.")
    msg = f"Aborted: internalFleet form controls not interactable ({type(exc).__name__})."
    return ExecutionResult(False, False, action, msg)


__all__ = [
    "Step1Dom",
    "field_needs_scoping",
    "map_step1_submit_exception",
    "parse_step1_dom",
    "scoped_field_css",
]
