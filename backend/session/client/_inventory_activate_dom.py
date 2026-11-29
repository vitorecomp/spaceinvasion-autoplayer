"""DOM matching, confirm-dialog guard, and result dataclasses for ``inventory_activate``."""

from __future__ import annotations

from dataclasses import dataclass

from bs4 import BeautifulSoup
from selenium.common.exceptions import NoAlertPresentException
from selenium.webdriver.common.by import By

from backend.core.redaction import redact_text
from backend.parsing._inventory_match import is_safe_inventory_activate_control
from backend.parsing._inventory_rows import InventoryItemRow, parse_item_row
from backend.parsing._inventory_timers import EcoOverviewTimers
from backend.parsing.inventory import BonusInventoryPanelState
from backend.session.client._protocols import WebDriverLike, WebElementLike
from backend.session.client._shop_claim_modal import is_shop_el_visible

_FORBIDDEN_ALERT_WORDS: tuple[str, ...] = (
    "urplasma",
    "buy",
    "purchase",
    "kaufen",
    "eur",
    "usd",
    "€",
    "$",
    "bits",
    "shop",
)
_SAFE_ACTIVATE_ALERT_HINTS: tuple[str, ...] = ("activate", "aktivieren", "bonus", "multi", "spice", "prod")


class InventoryActivateError(RuntimeError):
    """Explicit guardrail refusal or browser failure during ``inventory_activate``."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "inventory_activate_failed",
        status_code: int = 409,
        clicked: bool = False,
        after_html: str = "",
        alert_text: str = "",
        matched_title: str = "",
        control_text: str = "",
        control_target: str = "",
        action_param: str = "",
        preferred_planet_id: int | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code
        self.clicked = clicked
        self.after_html = after_html
        self.alert_text = alert_text
        self.matched_title = matched_title
        self.control_text = control_text
        self.control_target = control_target
        self.action_param = action_param
        self.preferred_planet_id = preferred_planet_id


@dataclass(frozen=True)
class InventoryActivateResult:
    """Complete pre/post state for a dry-run or live ``inventory_activate`` call."""

    executed: bool
    dry_run: bool
    item: str
    matched_row: InventoryItemRow
    control_text: str
    control_target: str
    action_param: str
    before_parsed: BonusInventoryPanelState
    after_parsed: BonusInventoryPanelState
    eco_before: EcoOverviewTimers
    eco_after: EcoOverviewTimers
    count_before: int | None
    count_after: int | None
    consumed_or_decremented: bool
    timer_started: bool
    confirm_handled: str
    confirm_text: str
    after_html: str = ""
    preferred_planet_id: int | None = None


def locate_live_activate_control(driver: WebDriverLike, row: InventoryItemRow) -> WebElementLike:
    """Locate and safety-verify the single visible ``activate`` control matching ``row`` inside ``#setting-multi``."""
    candidates = driver.find_elements(
        By.CSS_SELECTOR,
        '#setting-multi a, #setting-multi button, #setting-multi input[type="submit"], '
        '#setting-multi input[type="button"], #setting-multi [onclick]',
    )
    verified: list[WebElementLike] = []
    for el in candidates:
        if not is_shop_el_visible(el) or not el.is_enabled():
            continue
        lbl = " ".join(str(el.get_attribute("value") or el.text or "").split())
        href = str(el.get_attribute("href") or "")
        onclick = str(el.get_attribute("onclick") or "")
        target = href or onclick
        if row.action_param and row.action_param.lower() not in target.lower():
            continue
        safe, _ = is_safe_inventory_activate_control(control_text=lbl, target=target, row_text=row.title)
        if not safe:
            continue
        if not row.action_param and (not target or (row.control_text and lbl.lower() != row.control_text.lower())):
            continue
        verified.append(el)

    if not row.action_param and len(verified) > 1:
        narrowed: list[WebElementLike] = []
        for tr_el in driver.find_elements(By.CSS_SELECTOR, "#setting-multi tr"):
            tr_html = str(tr_el.get_attribute("outerHTML") or "")
            if not tr_html:
                continue
            tag = BeautifulSoup(tr_html, "html.parser").find("tr")
            if tag is None:
                continue
            parsed_tr = parse_item_row(row.kind, tag, subsection=row.subsection)
            if parsed_tr is not None and parsed_tr.title == row.title:
                for btn in tr_el.find_elements(By.CSS_SELECTOR, 'a, button, input[type="button"], [onclick]'):
                    if is_shop_el_visible(btn) and btn.is_enabled():
                        narrowed.append(btn)
        if narrowed:
            verified = narrowed

    if len(verified) == 1:
        return verified[0]
    code = "inventory_control_ambiguous" if len(verified) > 1 else "inventory_control_not_found"
    raise InventoryActivateError(
        f"Expected 1 live 'activate' control for {row.title!r}, found {len(verified)}.",
        error_code=code,
        status_code=409,
        clicked=False,
        matched_title=row.title,
        control_text=row.control_text,
        control_target=row.control_target,
        action_param=row.action_param,
    )


def check_activate_js_confirm(
    driver: WebDriverLike,
    snap_box: dict[str, str],
    *,
    row: InventoryItemRow,
    preferred_pid: int | None,
) -> tuple[str, str] | None:
    """Inspect any JS alert/confirm after clicking ``activate``; refuse paid/unexpected dialogs."""
    try:
        alert = driver.switch_to.alert
    except (NoAlertPresentException, AttributeError):
        return None
    raw_txt = redact_text(str(alert.text or ""))
    snap_box["alert"] = raw_txt
    low = raw_txt.lower()
    if not any(bad in low for bad in _FORBIDDEN_ALERT_WORDS) and any(
        hint in low for hint in _SAFE_ACTIVATE_ALERT_HINTS
    ):
        alert.accept()
        return "accepted_alert", raw_txt
    alert.dismiss()
    raise InventoryActivateError(
        f"Aborted unexpected JS confirm during inventory_activate: {raw_txt}",
        error_code="inventory_unsafe_confirm",
        status_code=409,
        clicked=True,
        after_html=snap_box["html"],
        alert_text=raw_txt,
        matched_title=row.title,
        control_text=row.control_text,
        control_target=row.control_target,
        action_param=row.action_param,
        preferred_planet_id=preferred_pid,
    )


def find_matching_after_row(
    after_parsed: BonusInventoryPanelState, before_row: InventoryItemRow
) -> InventoryItemRow | None:
    """Locate the matching row in post-activation ``#setting-multi`` stock."""
    if before_row.action_param:
        hit = next((r for r in after_parsed.rows if r.action_param == before_row.action_param), None)
        if hit is not None:
            return hit
    for cand in after_parsed.rows:
        if (
            cand.kind == before_row.kind
            and cand.subsection == before_row.subsection
            and cand.factor == before_row.factor
            and cand.percent == before_row.percent
            and cand.hours == before_row.hours
        ):
            return cand
    return None


def build_activate_outcome(
    *,
    item: str,
    target_row: InventoryItemRow,
    before_parsed: BonusInventoryPanelState,
    after_parsed: BonusInventoryPanelState,
    confirm_handled: str,
    confirm_text: str,
    after_html: str,
    preferred_pid: int | None,
) -> InventoryActivateResult:
    """Compute pre/post quantity and timer transition fields after live ``activate`` click."""
    after_row = find_matching_after_row(after_parsed, target_row)
    count_before = target_row.quantity
    count_after = after_row.quantity if after_row is not None else 0
    consumed = (after_row is None) or (
        count_before is not None and count_after is not None and count_after < count_before
    )
    eco_b = before_parsed.eco_overview
    eco_a = after_parsed.eco_overview
    timer_started = (eco_a.prod_left is not None and eco_a.prod_left != eco_b.prod_left) or (
        eco_a.event_left is not None and eco_a.event_left != eco_b.event_left
    )
    return InventoryActivateResult(
        executed=True,
        dry_run=False,
        item=item,
        matched_row=target_row,
        control_text=target_row.control_text,
        control_target=target_row.control_target,
        action_param=target_row.action_param,
        before_parsed=before_parsed,
        after_parsed=after_parsed,
        eco_before=eco_b,
        eco_after=eco_a,
        count_before=count_before,
        count_after=count_after,
        consumed_or_decremented=consumed,
        timer_started=timer_started,
        confirm_handled=confirm_handled,
        confirm_text=confirm_text,
        after_html=after_html,
        preferred_planet_id=preferred_pid,
    )


__all__ = [
    "InventoryActivateError",
    "InventoryActivateResult",
    "build_activate_outcome",
    "check_activate_js_confirm",
    "find_matching_after_row",
    "locate_live_activate_control",
]
