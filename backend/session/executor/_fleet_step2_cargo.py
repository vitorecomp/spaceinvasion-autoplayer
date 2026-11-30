"""Step 2 (`internalSendFleet`) cargo input detection and population helpers."""

from __future__ import annotations

from bs4 import BeautifulSoup
from selenium.common.exceptions import NoSuchElementException, WebDriverException
from selenium.webdriver.common.by import By

from backend.core import catalog
from backend.parsing.models import Resources
from backend.session.client._protocols import WebElementLike, supports_direct_dom_selectors
from backend.session.executor._dom import set_text_input_value
from backend.session.executor._fleet_step2_controls import (
    collect_cargo_input_names as collect_cargo_input_names_for_candidates,
)
from backend.session.executor._fleet_step2_controls import (
    resolve_cargo_inputs_from_soup,
)
from backend.session.executor._protocols import BrowserClientLike

TRANSPORT_INPUT_CANDIDATES: dict[str, tuple[str, ...]] = {
    "pig_iron": (
        "fleet_roh",
        "fleet_roheisen",
        "roheisen",
        "roh",
        "pig_iron",
        "pigiron",
        "res1",
        "res_1",
        "resource1",
        "resource_1",
        "r1",
        "eisen",
    ),
    "metal": (
        "fleet_met",
        "fleet_metall",
        "fleet_metal",
        "metall",
        "met",
        "metal",
        "res2",
        "res_2",
        "resource2",
        "resource_2",
        "r2",
    ),
    "kryptonite": (
        "fleet_kry",
        "fleet_krypt",
        "fleet_kryp",
        "fleet_kryptonit",
        "fleet_kryptonite",
        "kryptonit",
        "krypt",
        "kryp",
        "kry",
        "kryptonite",
        "res3",
        "res_3",
        "resource3",
        "resource_3",
        "r3",
    ),
    "spice": (
        "fleet_spi",
        "fleet_spice",
        "spice",
        "spi",
        "res4",
        "res_4",
        "resource4",
        "resource_4",
        "r4",
    ),
}


def _input_is_visible(el: WebElementLike) -> bool:
    try:
        return bool(el.is_displayed())
    except AttributeError:
        return True
    except WebDriverException:
        return False


def _fill_cargo_by_soup_selectors(
    client: BrowserClientLike,
    send_soup: BeautifulSoup,
    form_css: str,
    desired: dict[str, int],
    *,
    require_visible: bool,
) -> tuple[bool, list[str], dict[str, str]] | None:
    specs, seen_names = resolve_cargo_inputs_from_soup(send_soup, form_css, TRANSPORT_INPUT_CANDIDATES)
    if not specs or any(val > 0 and rk not in specs for rk, val in desired.items()):
        return None
    targets: list[tuple[WebElementLike, str, str]] = []
    for rk, val in desired.items():
        spec = specs.get(rk)
        if spec is None:
            continue
        css_sel, ctrl_key, pre_val = spec
        if val <= 0 and pre_val in ("", "0"):
            continue
        try:
            el = client.driver.find_element(By.CSS_SELECTOR, css_sel)
        except NoSuchElementException:
            return None
        if require_visible and not _input_is_visible(el):
            return None
        targets.append((el, ctrl_key, str(max(0, catalog.cap_json_int(val)))))
    filled_values: dict[str, str] = {}
    for el, ctrl_key, target_str in targets:
        confirmed = set_text_input_value(client, el, target_str)
        filled_values[ctrl_key] = confirmed or target_str
    return True, seen_names, filled_values


def fill_cargo_inputs_with_readback(
    client: BrowserClientLike,
    form_css: str,
    cargo_resources: Resources,
    *,
    require_visible: bool = False,
    send_soup: BeautifulSoup | None = None,
) -> tuple[bool, list[str], dict[str, str]]:
    """Populate Step 2 resource inputs and return `(ok, seen_input_names, filled_values_by_input_name)`."""
    desired = {
        "pig_iron": max(0, int(cargo_resources.pig_iron)),
        "metal": max(0, int(cargo_resources.metal)),
        "kryptonite": max(0, int(cargo_resources.kryptonite)),
        "spice": max(0, int(cargo_resources.spice)),
    }
    if sum(desired.values()) <= 0:
        return True, [], {}
    if send_soup is not None and supports_direct_dom_selectors(client.driver):
        fast = _fill_cargo_by_soup_selectors(client, send_soup, form_css, desired, require_visible=require_visible)
        if fast is not None:
            return fast

    form_inputs = client.driver.find_elements(
        By.CSS_SELECTOR,
        f'{form_css} input[type="text"], {form_css} input[type="number"], {form_css} input:not([type])',
    )
    by_key: dict[str, tuple[WebElementLike, str]] = {}
    seen_names: list[str] = []
    for inp in form_inputs:
        raw_nm = str(inp.get_attribute("name") or "").strip()
        raw_id = str(inp.get_attribute("id") or "").strip()
        nm = raw_nm.lower()
        iid = raw_id.lower()
        if nm:
            seen_names.append(nm)
        if nm in ("gal", "sun", "pla", "sid", "todo") or any(k in nm for k in ("ship", "procent", "percent", "speed")):
            continue
        if require_visible and not _input_is_visible(inp):
            continue
        for rk, cands in TRANSPORT_INPUT_CANDIDATES.items():
            if rk in by_key:
                continue
            if nm in cands or iid in cands or any(c in (nm.replace("-", "_"), iid.replace("-", "_")) for c in cands):
                by_key[rk] = (inp, raw_nm or raw_id or rk)
                break

    if any(val > 0 and rk not in by_key for rk, val in desired.items()):
        return False, seen_names, {}

    filled_values: dict[str, str] = {}
    for rk, val in desired.items():
        pair = by_key.get(rk)
        if pair is None:
            continue
        el, ctrl_key = pair
        if val <= 0 and str(el.get_attribute("value") or "").strip() in ("", "0"):
            continue
        target_str = str(max(0, catalog.cap_json_int(val)))
        confirmed = set_text_input_value(client, el, target_str)
        filled_values[ctrl_key] = confirmed or target_str
    return True, seen_names, filled_values


def fill_transport_cargo_inputs(
    client: BrowserClientLike,
    form_css: str,
    cargo_resources: Resources,
    *,
    require_visible: bool = False,
    send_soup: BeautifulSoup | None = None,
) -> tuple[bool, list[str]]:
    """Populate the 4 resource inputs on `internalSendFleet` after selecting the mission radio."""
    cargo_ok, seen_names, _filled = fill_cargo_inputs_with_readback(
        client, form_css, cargo_resources, require_visible=require_visible, send_soup=send_soup
    )
    return cargo_ok, seen_names


def collect_cargo_input_names(eff_soup: BeautifulSoup, eff_form_css: str) -> dict[str, str]:
    """Return `{resource_key: input_name}` for matching cargo inputs present in `eff_form_css`."""
    return collect_cargo_input_names_for_candidates(eff_soup, eff_form_css, TRANSPORT_INPUT_CANDIDATES)
