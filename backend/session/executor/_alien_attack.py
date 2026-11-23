"""Guarded operator-only Black Hole attack executor (`alien_attack` / `ALIEN_ATTACK`)."""

from __future__ import annotations

from collections.abc import Mapping
import re

from selenium.common.exceptions import (
    ElementClickInterceptedException,
    ElementNotInteractableException,
    NoSuchElementException,
    StaleElementReferenceException,
    WebDriverException,
)
from selenium.webdriver.common.by import By

from backend.core.coords import normalize_coords
from backend.core.page_purpose import RANK_ACTION, page_purpose
from backend.core.redaction import redact_text
from backend.parsing.fleet_page import extract_internal_fleet_planet_coords, parse_internal_fleet_slot_status
from backend.parsing.models import GameState, PlanetState
from backend.session.client._protocols import WebElementLike
from backend.session.executor._alien_attack_helpers import (
    POLL_FLIGHT_OUTCOME_JS,
    READ_HOLE_STATE_JS,
    READ_PLAN_STATE_JS,
    build_missing_hole_diagnostics,
    coerce_int,
    evaluate_hole_snapshot,
    format_alien_attack_spec,
    hole_snapshot_is_ready,
    parse_alien_attack_spec,
)
from backend.session.executor._planet_nav import navigate_and_select_planet_impl
from backend.session.executor._protocols import (
    BrowserClientLike,
    ExecutorContext,
    PlannedActionLike,
    _exec_monotonic,
    _exec_sleep,
    coerce_planned_action,
)
from backend.session.executor._types import ExecutionResult, call_with_interactive_priority

_FORBIDDEN_CONTROL_TOKENS: tuple[str, ...] = ("urplasma", "pay", "extended", "explode", "startflight")
_PLAN_INPUT_ID_RE = re.compile(r"^plan-ship-(\d+)$")
_HOLE_WAIT_TIMEOUT_S: float = 8.0
_HOLE_POLL_STEP_S: float = 0.25
_CLICK_ERRORS = (
    ElementClickInterceptedException,
    ElementNotInteractableException,
    NoSuchElementException,
    StaleElementReferenceException,
    WebDriverException,
)


def _control_forbidden_reason(el: WebElementLike, label: str) -> str | None:
    parts = [
        str(el.text or ""),
        str(el.get_attribute("value") or ""),
        str(el.get_attribute("onclick") or ""),
        str(el.get_attribute("href") or ""),
        str(el.get_attribute("title") or ""),
        str(el.get_attribute("id") or ""),
        str(el.get_attribute("class") or ""),
    ]
    blob = " ".join(parts).lower()
    for token in _FORBIDDEN_CONTROL_TOKENS:
        if token in blob:
            return f"Refused to click {label}: matched forbidden control marker {token!r}."
    return None


def _click_native_checked(el: WebElementLike, label: str) -> str | None:
    reason = _control_forbidden_reason(el, label)
    if reason is not None:
        return reason
    try:
        el.click()
    except _CLICK_ERRORS as exc:
        return f"Aborted: native click on {label} failed: {exc}"
    return None


def _find_visible_or_first(client: BrowserClientLike, selector: str) -> WebElementLike | None:
    try:
        els = list(client.driver.find_elements(By.CSS_SELECTOR, selector))
    except _CLICK_ERRORS:
        return None
    for el in els:
        try:
            if el.is_displayed():
                return el
        except _CLICK_ERRORS:
            return el
    return els[0] if els else None


def _fill_and_verify_plan_ships(client: BrowserClientLike, planned_ships: Mapping[int, int]) -> str | None:
    try:
        panel = client.driver.find_element(By.ID, "blackhole-attack")
        inputs = list(panel.find_elements(By.CSS_SELECTOR, "input[id^='plan-ship-']"))
    except _CLICK_ERRORS as exc:
        return f"Aborted: #blackhole-attack ship inputs unavailable: {exc}"

    seen_sids: set[int] = set()
    for inp in inputs:
        el_id = str(inp.get_attribute("id") or "")
        m = _PLAN_INPUT_ID_RE.match(el_id)
        if m is None:
            continue
        sid = int(m.group(1))
        seen_sids.add(sid)
        try:
            inp.clear()
            inp.send_keys(str(int(planned_ships.get(sid, 0))))
        except _CLICK_ERRORS as exc:
            return f"Aborted: typing #plan-ship-{sid} failed: {exc}"

    missing_inputs = sorted(sid for sid, cnt in planned_ships.items() if cnt > 0 and sid not in seen_sids)
    if missing_inputs:
        return f"Aborted: missing #plan-ship-<id> inputs for planned ship ids {missing_inputs}."

    try:
        plan_state = client.driver.execute_script(READ_PLAN_STATE_JS)
    except WebDriverException as exc:
        return f"Aborted: failed to read back si.planShips: {exc}"
    if not isinstance(plan_state, Mapping) or not isinstance(plan_state.get("planShips"), Mapping):
        return "Aborted: si.planShips unavailable after typing ship counts."
    js_ships = plan_state["planShips"]
    for sid, expected in sorted(planned_ships.items()):
        actual = coerce_int(js_ships.get(str(sid), js_ships.get(sid, 0)), -1)
        if actual != expected:
            return f"Aborted: si.planShips[{sid}]={actual} differs from planned {expected}."
    for raw_k, raw_v in js_ships.items():
        k_s = str(raw_k).strip().lstrip("s")
        if k_s.isascii() and k_s.isdigit():
            sid = int(k_s)
            actual = coerce_int(raw_v, 0)
            if actual > 0 and planned_ships.get(sid, 0) != actual:
                return f"Aborted: unexpected si.planShips[{sid}]={actual} (planned {planned_ships.get(sid, 0)})."
    return None


def _sync_hidden_checkbox(client: BrowserClientLike, *, want_hidden: bool) -> str | None:
    try:
        cb = client.driver.find_element(By.CSS_SELECTOR, "#plan-hidden")
        cur_checked = bool(cb.is_selected())
    except _CLICK_ERRORS as exc:
        return f"Aborted: #plan-hidden checkbox missing or unreadable: {exc}"

    if cur_checked != want_hidden:
        err = _click_native_checked(cb, "#plan-hidden")
        if err is not None:
            return err
        try:
            cb = client.driver.find_element(By.CSS_SELECTOR, "#plan-hidden")
            cur_checked = bool(cb.is_selected())
        except _CLICK_ERRORS as exc:
            return f"Aborted: failed re-reading #plan-hidden after toggle: {exc}"

    if cur_checked != want_hidden:
        return f"Aborted: #plan-hidden selected={cur_checked} does not match expected want_hidden={want_hidden}."

    try:
        plan_state = client.driver.execute_script(READ_PLAN_STATE_JS)
    except WebDriverException as exc:
        return f"Aborted: failed reading si.planHiddenFlight: {exc}"
    if not isinstance(plan_state, Mapping):
        return "Aborted: si.planHiddenFlight unavailable after checking #plan-hidden."
    js_hidden = bool(plan_state.get("planHiddenFlight"))
    if js_hidden != want_hidden:
        return f"Aborted: si.planHiddenFlight={js_hidden} does not match expected want_hidden={want_hidden}."
    return None


def _poll_attack_result(client: BrowserClientLike) -> tuple[bool, str, str, object]:
    deadline = _exec_monotonic() + min(5.0, max(0.5, client.timeout * 0.5))
    last_err = ""
    last_att: object = False
    while True:
        client._check_page_guards(client.driver.page_source or "")
        try:
            st = client.driver.execute_script(POLL_FLIGHT_OUTCOME_JS)
        except WebDriverException as exc:
            return (False, f"Failed: polling flightAlien outcome errored: {exc}", "", False)
        if isinstance(st, Mapping):
            last_err = redact_text(str(st.get("err") or "").strip())
            last_att = st.get("att")
            if last_err:
                return (False, f"Failed: black hole attack rejected: {last_err}", last_err, last_att)
            att_truthy = bool(last_att) and str(last_att).strip().lower() not in ("false", "0", "")
            closed = (not bool(st.get("playerPlanAttack"))) or (not bool(st.get("planVisible")))
            if att_truthy or (closed and not bool(st.get("loading"))):
                return (True, "Alien Black Hole attack dispatched.", "", last_att)
        if _exec_monotonic() >= deadline:
            break
        _exec_sleep(0.05)
    return (False, "Failed: timed out waiting for black hole attack confirmation (no retry).", last_err, last_att)


def _execute_live_attack_ui(
    client: BrowserClientLike,
    *,
    planned_ships: Mapping[int, int],
    want_hidden: bool,
) -> tuple[bool, str, str, object]:
    client._switch_frame("F_Hauptframe")
    bh_hit = _find_visible_or_first(client, ".bh-hit, [onclick*='clickBlackHole']")
    if bh_hit is None:
        return (False, "Aborted: .bh-hit black hole tile not found in galaxy DOM.", "", False)
    click_err = _click_native_checked(bh_hit, ".bh-hit")
    if click_err is not None:
        return (False, click_err, "", False)

    plan_btn = _find_visible_or_first(client, "[onclick*='planBlackHoleAttack']")
    if plan_btn is None:
        return (False, "Aborted: planBlackHoleAttack button did not appear after clicking .bh-hit.", "", False)
    click_err = _click_native_checked(plan_btn, "planBlackHoleAttack")
    if click_err is not None:
        return (False, click_err, "", False)

    ship_err = _fill_and_verify_plan_ships(client, planned_ships)
    if ship_err is not None:
        return (False, ship_err, "", False)

    hidden_err = _sync_hidden_checkbox(client, want_hidden=want_hidden)
    if hidden_err is not None:
        return (False, hidden_err, "", False)

    start_btn = _find_visible_or_first(client, "[onclick*='startPlanFlight']")
    if start_btn is None:
        return (False, "Aborted: startPlanFlight button not found in #plan-start.", "", False)
    reason = _control_forbidden_reason(start_btn, "startPlanFlight")
    if reason is not None:
        return (False, reason, "", False)

    call_with_interactive_priority(client._pace)
    click_err = _click_native_checked(start_btn, "startPlanFlight")
    if click_err is not None:
        return (False, click_err, "", False)
    return _poll_attack_result(client)


def _poll_hole_snapshot(client: BrowserClientLike, *, want_g: int, want_s: int) -> tuple[object, int, str | None]:
    deadline = _exec_monotonic() + _HOLE_WAIT_TIMEOUT_S
    snap: object = None
    polls = 0
    while True:
        polls += 1
        client._check_page_guards(client.driver.page_source or "")
        try:
            snap = client.driver.execute_script(READ_HOLE_STATE_JS, want_g, want_s)
        except WebDriverException as exc:
            return (None, polls, f"Aborted: failed to read si.hole state on {want_g}:{want_s}: {exc}")
        if hole_snapshot_is_ready(snap, want_g=want_g, want_s=want_s):
            return (snap, polls, None)
        remaining = deadline - _exec_monotonic()
        if remaining <= 0.0:
            return (snap, polls, None)
        _exec_sleep(min(_HOLE_POLL_STEP_S, remaining))


def execute_alien_attack_impl(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    action: PlannedActionLike,
    *,
    galaxy: int | None = None,
    system: int | None = None,
    explicit_ships: Mapping[int, int] | None = None,
    dry_run: bool = True,
) -> ExecutionResult:
    """Inspect, validate, and optionally execute one Alien Wave Black Hole attack (`ALIEN_ATTACK`)."""
    act = coerce_planned_action(action)
    spec_g, spec_s, spec_ships = parse_alien_attack_spec(act.target_name)
    want_g = galaxy if galaxy is not None else spec_g
    want_s = system if system is not None else spec_s
    chosen_explicit = explicit_ships if explicit_ships is not None else spec_ships
    if want_g is None or want_s is None or want_g <= 0 or want_s <= 0:
        msg = f"Aborted: ALIEN_ATTACK missing valid target galaxy:system ({act.target_name!r})."
        return ExecutionResult(
            executed=False, dry_run=dry_run, action=act, validated=False, validation_error=msg, message=msg
        )

    with page_purpose("alien", rank=RANK_ACTION):
        call_with_interactive_priority(client.ensure_in_game)
        if act.planet_id > 0 and state.active_planet_id != act.planet_id:
            nav_html = navigate_and_select_planet_impl(ctx, client, state, "internalBuildings", act.planet_id)
            if not nav_html:
                msg = f"Aborted: failed to switch active planet to origin planet_id={act.planet_id}."
                return ExecutionResult(
                    executed=False, dry_run=dry_run, action=act, validated=False, validation_error=msg, message=msg
                )
        client.open_galaxy_with_coords(galaxy=want_g, system=want_s, priority="interactive")
        client._switch_frame("F_Hauptframe")
        snap, polls, js_err = _poll_hole_snapshot(client, want_g=want_g, want_s=want_s)
        if js_err is not None:
            return ExecutionResult(
                executed=False, dry_run=dry_run, action=act, validated=False, validation_error=js_err, message=js_err
            )

        if not isinstance(snap, Mapping) or not snap.get("hasHole") or not isinstance(snap.get("hole"), Mapping):
            msg, diag = build_missing_hole_diagnostics(snap, act=act, want_g=want_g, want_s=want_s, polls=polls)
            return ExecutionResult(
                executed=False,
                dry_run=dry_run,
                action=act,
                validated=False,
                validation_error=msg,
                message=msg,
                details=diag,
            )

        err, hole_id, want_hidden, plan, enriched_act, details = evaluate_hole_snapshot(
            act, snap, want_g=want_g, want_s=want_s, chosen_explicit=chosen_explicit
        )
        if err is not None:
            return ExecutionResult(
                executed=False,
                dry_run=dry_run,
                action=enriched_act,
                validated=False,
                validation_error=err,
                message=err,
                details=details,
            )
        if dry_run:
            hole_lvl = details.get("hole_level")
            issue = details.get("issue")
            return ExecutionResult(
                executed=False,
                dry_run=True,
                action=enriched_act,
                validated=True,
                message=(
                    f"[DRY-RUN] Alien Black Hole #{hole_id} at {want_g}:{want_s} valid: "
                    f"hole_level={hole_lvl}, issue={issue!r}, "
                    f"power {plan.total_power}, cargo {plan.total_capacity}, hidden={want_hidden}."
                ),
                details=details,
            )

        ok, live_msg, flight_err, att_after = _execute_live_attack_ui(
            client, planned_ships=plan.ships, want_hidden=want_hidden
        )

    details["last_alien_flight_error"] = flight_err or None
    details["att"] = att_after
    if ok:
        ctx.executed_timestamps.append(ctx.clock())
    return ExecutionResult(
        executed=ok,
        dry_run=False,
        action=enriched_act,
        validated=ok,
        validation_error=None if ok else live_msg,
        message=live_msg,
        details=details,
    )


def read_live_origin_fleet_slot_status(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    origin: PlanetState,
    *,
    active_planet_confirmed: bool = True,
) -> tuple[int, int] | None:
    """Open `origin`'s live `internalFleet` page and return `(available, filled)` slots if confirmed."""
    with page_purpose("alien", rank=RANK_ACTION):
        call_with_interactive_priority(client.ensure_in_game)
        fleet_html = navigate_and_select_planet_impl(
            ctx,
            client,
            state,
            "internalFleet",
            origin.planet_id,
            active_planet_confirmed=active_planet_confirmed,
        )
    if not fleet_html or not fleet_html.strip():
        return None
    obs_coords = extract_internal_fleet_planet_coords(fleet_html)
    exp_coords = normalize_coords(origin.coords or "")
    if obs_coords and exp_coords and obs_coords != exp_coords:
        return None
    return parse_internal_fleet_slot_status(fleet_html)


__all__ = [
    "execute_alien_attack_impl",
    "format_alien_attack_spec",
    "parse_alien_attack_spec",
    "read_live_origin_fleet_slot_status",
]
