"""Interdimensional Transmitter Homeworld selection, free-source switch, and DOM spin helpers."""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
from dataclasses import replace
import re

from selenium.webdriver.common.by import By

from backend.core.coercion import coerce_int
from backend.core.model import PlannedAction
from backend.core.transmitter_hold import TRANSMITTER_SEPARATE_GIFT_POOL_ENABLED, compute_transmitter_batch_headroom
from backend.parsing.account_pages import parse_transmitter_page
from backend.parsing.models import GameState
from backend.session.client._protocols import SELENIUM_NAV_ERRORS
from backend.session.executor._dom import mark_frame_nav, safe_click
from backend.session.executor._planet_state import (
    extract_selected_planet_id,
    homeworld_planet_id_from_state,
    pace_client_action,
)
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._transmitter_hold_eval import compute_transmitter_hold_state
from backend.session.executor._transmitter_multi import (
    build_tm_dom_guard_js,
    click_transmitter_submit_and_wait,
    normalize_tm_play_count,
    resolve_allowed_src_id,
)
from backend.session.executor._types import ExecutionResult, call_with_interactive_priority, safe_str
from backend.session.executor.planet_select import PlanetSelector

_IDT_SRC_QUERY_RE = re.compile(r"\bidtSrc=(\d+)", re.IGNORECASE | re.ASCII)


def _resolve_allowed_src_id(allowed_src_id: int) -> int:
    return resolve_allowed_src_id(allowed_src_id)


def _build_tm_dom_guard_js(allowed_src_id: int = 1, *, button_id: str = "tm.submit", play_count: int = 1) -> str:
    """Build live DOM guard JS ensuring `#tm.submit*` never triggers Urplasma spend."""
    return build_tm_dom_guard_js(allowed_src_id, button_id=button_id, play_count=play_count)


def _build_tm_submit_fallback_js(allowed_src_id: int = 1) -> str:
    """Build fallback submit JS gated to non-Urplasma `allowed_src_id` (never `tm.submit.1`/`.2`)."""
    allowed = _resolve_allowed_src_id(allowed_src_id)
    return (
        "var f = document.getElementById('tm.form');"
        "var b = document.getElementById('tm.submit');"
        "if (!f || !b) return false;"
        "var src = f.querySelector('input[name=\"idtSrc\"]');"
        f"if (src && (String(src.value) === '3' || String(src.value) !== '{allowed}')) return false;"
        "var p = document.getElementById('tm.play') || f.querySelector('input[name=\"play\"]');"
        "if (p) p.value = '1';"
        "if (String(b.type || '').toLowerCase() === 'button') { b.click(); return true; }"
        "f.submit(); return true;"
    )


def resolve_homeworld_target(
    state: GameState,
    action: PlannedAction,
) -> tuple[int | None, str, bool, PlannedAction]:
    """Resolve the Pos. 1 Homeworld target ID, coordinates, multi-planet flag, and effective action."""
    hw_pid = homeworld_planet_id_from_state(state)
    if (
        hw_pid is None
        and isinstance(action.planet_id, int)
        and not isinstance(action.planet_id, bool)
        and action.planet_id > 0
    ):
        hw_pid = action.planet_id
    if (
        hw_pid is None
        and isinstance(state.active_planet_id, int)
        and not isinstance(state.active_planet_id, bool)
        and state.active_planet_id > 0
    ):
        hw_pid = state.active_planet_id
    multi_planet = len(state.planets) > 1
    hw_planet = next((p for p in state.planets if p.planet_id == hw_pid), None)
    hw_coords = safe_str((hw_planet.coords if hw_planet is not None else "") or action.planet_coords).strip()
    effective_action = (
        replace(action, planet_id=hw_pid, planet_coords=hw_coords or action.planet_coords)
        if hw_pid is not None and (action.planet_id != hw_pid or (hw_coords and action.planet_coords != hw_coords))
        else action
    )
    return hw_pid, hw_coords, multi_planet, effective_action


def navigate_transmitter_on_homeworld(
    selector: PlanetSelector,
    client: BrowserClientLike,
    state: GameState,
    hw_pid: int | None,
    hw_coords: str,
    multi_planet: bool,
) -> tuple[str, str | None]:
    """Navigate to `internalTransmitter` while strictly enforcing Homeworld planet selection."""
    if hw_pid is None or hw_pid <= 0:
        nav_res = call_with_interactive_priority(client.navigate_menu, "internalTransmitter")
        return (nav_res if isinstance(nav_res, str) else ""), None

    html = selector.navigate_and_select_planet(
        client,
        state,
        "internalTransmitter",
        hw_pid,
        active_planet_confirmed=False,
    )
    if not html:
        return "", (
            f"Could not select Homeworld [{hw_coords or hw_pid}] on internalTransmitter; "
            "aborted so the free charge is not claimed on a secondary colony."
        )
    if multi_planet and "newplanet=" not in html.lower() and state.active_planet_id != hw_pid:
        b_html = selector.navigate_and_select_planet(
            client,
            state,
            "internalBuildings",
            hw_pid,
            active_planet_confirmed=False,
        )
        if not b_html:
            return "", (
                f"Could not switch to Homeworld [{hw_coords or hw_pid}] before opening internalTransmitter; aborted."
            )
        nav_res = call_with_interactive_priority(client.navigate_menu, "internalTransmitter")
        html = nav_res if isinstance(nav_res, str) else ""
    return html, None


def _click_visible_src_anchor(
    ctx: ExecutorContext, client: BrowserClientLike, desired_src_id: int
) -> tuple[bool, str | None]:
    if desired_src_id in (0, 3):
        return False, None
    token = f"idtSrc={desired_src_id}"
    for sel in ("a.idt-srcpick__opt[href]", "a[href*='idtSrc=']"):
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            cands = client.driver.find_elements(By.CSS_SELECTOR, sel)
            if not isinstance(cands, list):
                continue
            for el in cands:
                href = safe_str(el.get_attribute("href") or "").strip()
                if not href or "idtsrc=3" in href.lower():
                    continue
                if f"{token}&" not in href and not href.endswith(token):
                    continue
                lbl = ""
                with contextlib.suppress(AttributeError, *SELENIUM_NAV_ERRORS):
                    lbl = safe_str(el.text or "").lower()
                if "urplasma" in lbl:
                    continue
                vis = True
                with contextlib.suppress(AttributeError, *SELENIUM_NAV_ERRORS):
                    vis = bool(el.is_displayed())
                if vis:
                    pace_client_action(ctx, client, priority="interactive")
                    nav_tok_sw = mark_frame_nav(client, "F_Hauptframe")
                    safe_click(client, el)
                    return True, nav_tok_sw
    return False, None


def switch_transmitter_to_free_src(
    ctx: ExecutorContext,
    selector: PlanetSelector,
    client: BrowserClientLike,
    html: str,
    info: Mapping[str, object],
    hw_pid: int | None,
    multi_planet: bool,
    *,
    target_src_href: str | None = None,
    expected_src_id: int | None = None,
) -> tuple[str, dict[str, object]]:
    """Switch `internalTransmitter` to a non-Urplasma source tab by clicking its visible anchor."""
    out_info: dict[str, object] = dict(info)
    current_src = coerce_int(out_info.get("idt_src"), 1)
    can_target = (
        target_src_href
        and expected_src_id not in (None, 0, 3)
        and (TRANSMITTER_SEPARATE_GIFT_POOL_ENABLED or expected_src_id == 1)
        and current_src != expected_src_id
    )
    if can_target:
        raw_href = safe_str(target_src_href).strip()
        desired_src = coerce_int(expected_src_id, 0)
    elif out_info.get("needs_src_switch_to_free"):
        charges_v = coerce_int(out_info.get("charges"), 0)
        fallback_href = out_info.get("free_src_href") if charges_v >= 1 else out_info.get("gift_src_href")
        raw_href = safe_str(fallback_href or out_info.get("free_src_href") or "").strip()
        m_src = _IDT_SRC_QUERY_RE.search(raw_href)
        desired_src = coerce_int(m_src.group(1), 0) if m_src else 0
    else:
        return html, out_info
    if not raw_href or "idtsrc=3" in raw_href.lower() or desired_src in (0, 3) or desired_src == current_src:
        return html, out_info
    with contextlib.suppress(AttributeError):
        client._switch_frame("F_Hauptframe")
    clicked, nav_tok_sw = _click_visible_src_anchor(ctx, client, desired_src)
    if not clicked:
        return html, out_info
    try:
        html = client._wait_frame_ready("F_Hauptframe", expected_action="internalTransmitter", nav_token=nav_tok_sw)
    except AttributeError:
        html = str(client.driver.page_source or html)
    if multi_planet and hw_pid is not None and html:
        obs_after_src = extract_selected_planet_id(html, "internalTransmitter")
        if obs_after_src is not None and obs_after_src != hw_pid:
            sw_ok, sw_html = selector.select_planet_if_needed(client, hw_pid, html=html)
            if sw_ok and sw_html:
                html = sw_html
    return html, dict(parse_transmitter_page(html))


def check_transmitter_live_dom_guard(
    client: BrowserClientLike,
    *,
    allowed_src_id: int = 1,
    button_id: str = "tm.submit",
    play_count: int = 1,
) -> str | None:
    """Inspect live `#tm.form` / `#tm.submit*` DOM to guarantee zero Urplasma spend."""
    with contextlib.suppress(AttributeError):
        client._switch_frame("F_Hauptframe")
    dom_check: object = None
    guard_js = _build_tm_dom_guard_js(allowed_src_id, button_id=button_id, play_count=play_count)
    with contextlib.suppress(*SELENIUM_NAV_ERRORS):
        dom_check = client.driver.execute_script(guard_js)
    if isinstance(dom_check, Mapping) and not dom_check.get("ok", True):
        return f"Live DOM guard blocked Interdimensional Transmitter ({dom_check.get('reason')})."
    return None


def click_free_transmitter_submit_and_wait(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    *,
    allowed_src_id: int = 1,
    play_count: int = 1,
) -> tuple[bool, str, bool, str]:
    """Click `#tm.submit*` and wait for either AJAX DOM update or frame reload (`20s` cap, no exception)."""
    fallback_js = _build_tm_submit_fallback_js(allowed_src_id) if int(play_count) == 1 else ""
    return click_transmitter_submit_and_wait(
        ctx,
        client,
        allowed_src_id=allowed_src_id,
        play_count=play_count,
        submit_fallback_js=fallback_js,
    )


def click_free_transmitter_submit(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    *,
    allowed_src_id: int = 1,
) -> tuple[bool, str]:
    """Click `#tm.submit` (or guarded non-Urplasma JS fallback) and return `(clicked, after_html)`."""
    clicked, after_html, _timed_out, _hint = click_free_transmitter_submit_and_wait(
        ctx, client, allowed_src_id=allowed_src_id
    )
    return clicked, after_html


def tm_abort(action: PlannedAction, err: str) -> ExecutionResult:
    """Return a validated=False failed `ExecutionResult` for transmitter safety aborts."""
    return ExecutionResult(
        executed=False,
        dry_run=False,
        action=action,
        message=f"Aborted: {err}",
        validated=False,
        validation_error=err,
    )


def check_transmitter_pre_spin_guards(
    info: Mapping[str, object],
    effective_action: PlannedAction,
    *,
    daily_bonus_seen: bool,
    daily_bonus_collected: bool,
    hold_decision: Mapping[str, object] | None = None,
    play_count: int = 1,
) -> ExecutionResult | None:
    """Block/skip transmitter clicks when spendable charges or hourly/daily headroom are below `play_count`."""
    free_before = coerce_int(info.get("free_spins"), 0)
    req_cnt = int(play_count) if int(play_count) in (1, 5, 10) else 1
    hold_blocks = bool(
        hold_decision is not None
        and hold_decision.get("hold_active")
        and coerce_int(hold_decision.get("spendable_spins"), 0) < req_cnt
    )
    hourly_limited = bool(hold_decision is not None and hold_decision.get("hourly_rate_limited"))
    daily_limited = bool(hold_decision is not None and hold_decision.get("daily_rate_limited"))
    if hold_decision is not None and req_cnt > 1:
        hr = compute_transmitter_batch_headroom(
            spendable_spins=coerce_int(hold_decision.get("spendable_spins"), free_before),
            spins_last_hour=coerce_int(hold_decision.get("activations_last_hour"), 0),
            activations_today=coerce_int(hold_decision.get("activations_today"), 0),
            daily_spin_cap=coerce_int(hold_decision.get("daily_spin_cap"), 10),
        )
        hourly_limited = hourly_limited or hr["hourly_headroom"] < req_cnt
        daily_limited = daily_limited or hr["daily_headroom"] < req_cnt
    if free_before < req_cnt or hold_blocks or hourly_limited or daily_limited:
        if daily_bonus_seen and not daily_bonus_collected:
            return tm_abort(
                effective_action,
                "Daily login bonus popup on Command Central could not be collected "
                "before checking Interdimensional Transmitter.",
            )
        bonus_note = " (daily login bonus collected on Command Central)" if daily_bonus_collected else ""
        if free_before <= 0:
            unverified_gift = coerce_int(info.get("gift_spins"), 0) if not TRANSMITTER_SEPARATE_GIFT_POOL_ENABLED else 0
            gift_note = (
                f" ({unverified_gift} unverified gift spin(s) on "
                f"{'idtSrc=' + str(info.get('gift_src_id')) if info.get('gift_src_id') is not None else 'alternate pool'}"
                " left untouched; idtSrc=1 only)"
                if unverified_gift > 0
                else ""
            )
            msg = (
                f"Skipped: 0 free Interdimensional Transmitter charges available today{bonus_note}"
                f"{gift_note} (Urplasma spin blocked)."
            )
        elif hourly_limited or daily_limited:
            msg = (
                f"Skipped: Interdimensional Transmitter pacing limit reached{bonus_note} "
                f"(hourly={bool(hourly_limited)}, daily={bool(daily_limited)})."
            )
        else:
            held = coerce_int(hold_decision.get("held_spins"), 0) if hold_decision is not None else 0
            msg = (
                f"Skipped: holding {held} gift Interdimensional Transmitter spin(s){bonus_note} "
                f"(free={free_before}, spendable=0)."
            )
        return ExecutionResult(executed=False, dry_run=False, action=effective_action, message=msg, validated=True)
    if not info.get("can_activate_free") or info.get("has_urplasma_cost"):
        return tm_abort(
            effective_action,
            "Interdimensional Transmitter spin is not free "
            f"(idt_src={info.get('idt_src')}, button={info.get('button_label')!r}); blocked to protect Urplasma.",
        )
    return None


def extract_transmitter_exec_request(state: GameState) -> tuple[int, bool, bool, str]:
    """Read `(play_count, include_frames, multi_locked, lock_reason)` from `state.raid_stats`."""
    raw_req = state.raid_stats.get("transmitter_request") if isinstance(state.raid_stats, Mapping) else None
    req = raw_req if isinstance(raw_req, Mapping) else {}
    play_count = normalize_tm_play_count(req.get("play_count", 1))
    include_frames = bool(req.get("include_frames", False))
    raw_lock = state.raid_stats.get("transmitter_multi_lock") if isinstance(state.raid_stats, Mapping) else None
    multi_locked = bool(isinstance(raw_lock, Mapping) and raw_lock.get("locked"))
    lock_reason = safe_str(raw_lock.get("reason") or "") if isinstance(raw_lock, Mapping) else ""
    return play_count, include_frames, multi_locked, lock_reason


def extract_transmitter_auto_batch(state: GameState) -> bool:
    """Return True when the API/commander request enabled automatic `(10, 5, 1)` IDT batching."""
    raw_req = state.raid_stats.get("transmitter_request") if isinstance(state.raid_stats, Mapping) else None
    return bool(isinstance(raw_req, Mapping) and raw_req.get("auto_batch", False))


__all__ = [
    "check_transmitter_live_dom_guard",
    "check_transmitter_pre_spin_guards",
    "click_free_transmitter_submit",
    "click_free_transmitter_submit_and_wait",
    "compute_transmitter_hold_state",
    "extract_transmitter_auto_batch",
    "extract_transmitter_exec_request",
    "navigate_transmitter_on_homeworld",
    "resolve_homeworld_target",
    "switch_transmitter_to_free_src",
    "tm_abort",
]
