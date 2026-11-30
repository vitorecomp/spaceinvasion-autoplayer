"""Zero-Urplasma free building-upgrade slot executor collaborator."""

from __future__ import annotations

from collections.abc import Mapping
import contextlib

from selenium.common.exceptions import (
    ElementClickInterceptedException,
    ElementNotInteractableException,
    NoAlertPresentException,
)
from selenium.webdriver.common.by import By

from backend.core import catalog
from backend.core.model import PlannedAction
from backend.core.page_timing import begin_page_load, page_nav_trigger_scope
from backend.core.redaction import redact_text
from backend.parsing.models import GameState
from backend.parsing.pages import (
    BUY_UPGRADE_CALL_RE,
    extract_economy_page_text,
    parse_building_upgrades,
    parse_economy_rates,
)
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebElementLike
from backend.session.executor._dom import mark_frame_nav
from backend.session.executor._planet_state import (
    ActionInput,
    as_planned_action,
    read_planets_overview_safe,
)
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import ExecutionResult, call_with_interactive_priority
from backend.session.executor.planet_select import PlanetSelector

_BUILDING_LABELS: dict[int, str] = {
    1: "Pig iron mine",
    2: "Blast furnace",
    3: "Kryptonite mine",
    4: "Spice mine",
    5: "Fusion plant",
}
_ALERT_ACCESS_ERRORS: tuple[type[BaseException], ...] = (NoAlertPresentException, AttributeError, *SELENIUM_NAV_ERRORS)


def _bu_abort(
    action: PlannedAction,
    reason: str,
    *,
    details: dict[str, object] | None = None,
) -> ExecutionResult:
    return ExecutionResult(
        executed=False,
        dry_run=False,
        action=action,
        message=f"Aborted: {reason}",
        validated=False,
        validation_error=reason,
        details=details,
    )


def _find_free_upgrade_anchor(client: BrowserClientLike, bid: int) -> WebElementLike | None:
    """Return ONLY a DOM anchor invoking `buyUpgrade(..., <bid>, 0)` without Urplasma text."""
    candidates: list[WebElementLike] = []
    with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError):
        candidates = list(client.driver.find_elements(By.CSS_SELECTOR, "a[href*='buyUpgrade']"))
    if not candidates:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError):
            candidates = list(client.driver.find_elements(By.TAG_NAME, "a"))
    for anchor in candidates:
        href = ""
        with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError):
            href = str(anchor.get_attribute("href") or "")
        match = BUY_UPGRADE_CALL_RE.search(href)
        if match is None:
            continue
        link_bid = int(match.group(1))
        link_opt = int(match.group(2))
        link_txt = ""
        with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError):
            link_txt = str(anchor.text or "").lower()
        if link_bid == bid and link_opt == 0 and "urplasma" not in link_txt:
            return anchor
    return None


def _ensure_upgrade_tab_visible(client: BrowserClientLike, anchor: WebElementLike) -> None:
    displayed = True
    with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError):
        displayed = bool(anchor.is_displayed())
    if displayed:
        return
    with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError):
        toggles = list(client.driver.find_elements(By.CSS_SELECTOR, 'button[data-targetid="setting-upgrade"]'))
        if toggles:
            try:
                toggles[0].click()
            except (ElementClickInterceptedException, ElementNotInteractableException):
                client.driver.execute_script("arguments[0].click();", toggles[0])


def _click_upgrade_anchor(client: BrowserClientLike, anchor: WebElementLike) -> None:
    with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError):
        client.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", anchor)
    try:
        anchor.click()
    except (ElementClickInterceptedException, ElementNotInteractableException):
        client.driver.execute_script("arguments[0].click();", anchor)


def _handle_confirm_dialog(client: BrowserClientLike, bid: int) -> tuple[bool, str]:
    try:
        alert = client.driver.switch_to.alert
        alert_text = str(alert.text or "")
    except _ALERT_ACCESS_ERRORS as exc:
        return False, (
            f"Expected confirmation dialog ending with ': 0' for building {bid}, "
            f"but no alert was accessible ({type(exc).__name__})."
        )
    if not alert_text.rstrip().endswith(": 0"):
        with contextlib.suppress(*SELENIUM_NAV_ERRORS, AttributeError):
            alert.dismiss()
        redacted = redact_text(alert_text)
        return False, f"Confirmation dialog refused for building {bid} (must end with ': 0'): {redacted}"
    alert.accept()
    return True, ""


def _wait_economy_reload(client: BrowserClientLike, nav_token: str | None) -> str:
    try:
        after_raw = client._wait_frame_ready(
            "F_Hauptframe",
            expected_action="internalEconomy",
            nav_token=nav_token,
        )
    except AttributeError:
        after_raw = str(client.driver.page_source or "")
    return after_raw if isinstance(after_raw, str) else ""


class BuildingUpgradeOps:
    """Explicit collaborator owning free (`o=0`) `internalEconomy` building upgrades."""

    def __init__(self, ctx: ExecutorContext, selector: PlanetSelector) -> None:
        self._ctx = ctx
        self._selector = selector
        self.last_building_upgrade_info: dict[str, object] | None = None
        self.last_building_upgrades: dict[int, dict[str, object]] | None = None

    def _navigate_economy(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: PlannedAction,
    ) -> tuple[str, ExecutionResult | None]:
        if state.planets and action.planet_id > 0 and any(p.planet_id == action.planet_id for p in state.planets):
            html = self._selector.navigate_and_select_planet(client, state, "internalEconomy", action.planet_id)
            mismatch = self._selector.planet_mismatch_abort(action)
            if mismatch is not None:
                return "", mismatch
            return html, None
        raw = call_with_interactive_priority(client.navigate_menu, "internalEconomy")
        return (raw if isinstance(raw, str) else ""), None

    def _record_attempt(self, payload: dict[str, object]) -> None:
        self.last_building_upgrade_info = payload

    def _cache_parsed(
        self,
        html: str,
        planet_id: int,
    ) -> dict[int, dict[str, object]] | None:
        upgrades = parse_building_upgrades(html)
        if upgrades is not None:
            self.last_building_upgrades = upgrades
            self._selector.last_building_upgrades = upgrades
        rates = parse_economy_rates(html)
        if rates and planet_id > 0:
            self._selector.last_economy_rates[planet_id] = dict(rates)
        return upgrades

    def _fail(
        self,
        action: PlannedAction,
        *,
        bid: int,
        reason: str,
        html: str,
        active_before: int | None = None,
        active_after: int | None = None,
        max_slots: int | None = None,
        upgrades: dict[int, dict[str, object]] | None = None,
    ) -> ExecutionResult:
        page_text = extract_economy_page_text(html)
        full_reason = f"{reason} | page={page_text}" if page_text else reason
        info: dict[str, object] = {
            "attempted": True,
            "activated": False,
            "building_id": bid,
            "active_before": active_before,
            "active_after": active_after,
            "max_slots": max_slots,
            "upgrades": upgrades,
            "page_text": page_text,
            "reason": full_reason,
        }
        self._record_attempt(info)
        return _bu_abort(
            action,
            full_reason,
            details={
                "building_id": bid,
                "active_before": active_before,
                "active_after": active_after,
                "max_slots": max_slots,
                "page_text": page_text,
            },
        )

    def _verify_and_finalize(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: PlannedAction,
        *,
        bid: int,
        active_before: int,
        max_slots: int,
        after_html: str,
        before_html: str,
    ) -> ExecutionResult:
        after_upgrades = self._cache_parsed(after_html, action.planet_id)
        after_entry: Mapping[str, object] | None = (
            after_upgrades.get(bid) if isinstance(after_upgrades, Mapping) else None
        )
        active_after = (
            int(catalog.safe_int(after_entry.get("active"), -1)) if isinstance(after_entry, Mapping) else None
        )
        if active_after is None or active_after != active_before + 1:
            return self._fail(
                action,
                bid=bid,
                reason=(
                    f"Free upgrade for {_BUILDING_LABELS.get(bid, f'building {bid}')} did not increase "
                    f"active count by 1 (before={active_before}, after={active_after})"
                ),
                html=after_html or before_html,
                active_before=active_before,
                active_after=active_after,
                max_slots=max_slots,
                upgrades=after_upgrades,
            )

        self._ctx.executed_timestamps.append(self._ctx.clock())
        final_max = int(catalog.safe_int(after_entry.get("max"), max_slots)) if after_entry is not None else max_slots
        self._record_attempt(
            {
                "attempted": True,
                "activated": True,
                "building_id": bid,
                "active_before": active_before,
                "active_after": active_after,
                "max_slots": final_max,
                "upgrades": after_upgrades,
                "page_text": extract_economy_page_text(after_html),
                "reason": "",
            }
        )
        updated = read_planets_overview_safe(client)
        updated_state = self._selector.build_updated_state(
            client,
            state,
            action,
            updated,
            page_html=after_html,
        )
        label = _BUILDING_LABELS.get(bid, f"building {bid}")
        return ExecutionResult(
            executed=True,
            dry_run=False,
            action=action,
            message=f"Activated free building upgrade for {label} ({active_before} -> {active_after}/{final_max}).",
            updated_state=updated_state,
            validated=True,
        )

    def execute_activate_building_upgrade(
        self,
        client: BrowserClientLike,
        state: GameState,
        action: ActionInput,
    ) -> ExecutionResult:
        """Activate a single free (`o=0`) Building Upgrade slot on `internalEconomy` without spending Urplasma."""
        act = as_planned_action(action)
        self.last_building_upgrade_info = None
        bid = catalog.safe_optional_int(act.target_id, None)
        if bid not in _BUILDING_LABELS:
            return _bu_abort(
                act, f"ACTIVATE_BUILDING_UPGRADE requires valid building_id (1..5), got {act.target_id!r}."
            )

        call_with_interactive_priority(client.ensure_in_game)
        html, nav_err = self._navigate_economy(client, state, act)
        if nav_err is not None:
            self._record_attempt(
                {
                    "attempted": True,
                    "activated": False,
                    "building_id": bid,
                    "reason": nav_err.validation_error or nav_err.message,
                }
            )
            return nav_err

        before_upgrades = self._cache_parsed(html, act.planet_id)
        if not html.strip() or before_upgrades is None or bid not in before_upgrades:
            return self._fail(
                act,
                bid=bid,
                reason=f"Building Upgrade panel/slot for building {bid} not found on internalEconomy",
                html=html,
                upgrades=before_upgrades,
            )

        entry = before_upgrades[bid]
        active_before = int(catalog.safe_int(entry.get("active"), 0))
        max_slots = int(catalog.safe_int(entry.get("max"), 0))
        if not bool(entry.get("has_free_link", False)):
            return self._fail(
                act,
                bid=bid,
                reason=f"No free (o=0) upgrade link present for {_BUILDING_LABELS[bid]} ({active_before}/{max_slots})",
                html=html,
                active_before=active_before,
                max_slots=max_slots,
                upgrades=before_upgrades,
            )

        with contextlib.suppress(AttributeError):
            client._switch_frame("F_Hauptframe")
        anchor = _find_free_upgrade_anchor(client, bid)
        if anchor is None:
            return self._fail(
                act,
                bid=bid,
                reason=f"Free buyUpgrade(..., {bid}, 0) link missing in live DOM for {_BUILDING_LABELS[bid]}",
                html=html,
                active_before=active_before,
                max_slots=max_slots,
                upgrades=before_upgrades,
            )

        _ensure_upgrade_tab_visible(client, anchor)
        begin_page_load("internalEconomy")
        self._ctx.pace_action(client, cost=1, priority="interactive")
        nav_token = mark_frame_nav(client, "F_Hauptframe")
        with page_nav_trigger_scope("internalEconomy", clock_fn=self._ctx.clock):
            _click_upgrade_anchor(client, anchor)

        dialog_ok, dialog_err = _handle_confirm_dialog(client, bid)
        if not dialog_ok:
            return self._fail(
                act,
                bid=bid,
                reason=dialog_err,
                html=html,
                active_before=active_before,
                max_slots=max_slots,
                upgrades=before_upgrades,
            )

        after_html = _wait_economy_reload(client, nav_token)
        return self._verify_and_finalize(
            client,
            state,
            act,
            bid=bid,
            active_before=active_before,
            max_slots=max_slots,
            after_html=after_html,
            before_html=html,
        )
