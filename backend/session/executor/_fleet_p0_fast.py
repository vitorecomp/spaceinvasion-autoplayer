"""Fast-path batched JS DOM fill, single readback check, and warm nav fallback for P0 escapes."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import re
from typing import Protocol, cast, runtime_checkable

from selenium.common.exceptions import WebDriverException

from backend.core import catalog
from backend.core.hostile_fast import is_p0_warm_session_active, p0_escape_fast_scope
from backend.core.model import PlannedAction
from backend.core.page_timing import ready_wait_extension_scope
from backend.parsing.models import GameState
from backend.session.auth import SpaceInvasionAuthError
from backend.session.client._protocols import SELENIUM_NAV_ERRORS, WebElementLike, invalidate_client_shell_cache
from backend.session.executor._escape_fuel_ops import refresh_step1_live_ships
from backend.session.executor._fleet_p0_js import (
    STEP1_BATCH_FILL_JS as _STEP1_BATCH_FILL_JS,
)
from backend.session.executor._fleet_p0_js import (
    STEP1_BATCH_READBACK_JS as _STEP1_BATCH_READBACK_JS,
)
from backend.session.executor._fleet_step1_dom import Step1Dom, parse_step1_dom
from backend.session.executor._planet_state import confirmed_planet_mismatch_id
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._types import ExecutionResult, call_with_interactive_priority

_DIGITS_WS_RE = re.compile(r"\s+")


_RUBBLE_CHECKBOX_NAMES: tuple[str, ...] = ("rubblefield", "rubble", "debris", "tf")


@dataclass(frozen=True)
class BatchedOutcome:
    """Outcome of a batched JS DOM fill + single readback check."""

    status: str  # "ok", "fallback", "abort"
    abort_result: ExecutionResult | None = None
    submit_el: WebElementLike | None = None


@runtime_checkable
class _ClickableElement(Protocol):
    def click(self) -> None: ...


def extract_clickable_element(raw: object) -> WebElementLike | None:
    """Return `raw` as `WebElementLike` when Selenium returned a clickable DOM element."""
    if isinstance(raw, _ClickableElement):
        return cast(WebElementLike, raw)
    return None


def norm_num_str(raw: object) -> str:
    """Normalize integer readback strings by removing whitespace."""
    if raw is None:
        return ""
    return _DIGITS_WS_RE.sub("", str(raw).strip())


class _HasSessionState(Protocol):
    _state: object


class _HasHealthyEpoch(Protocol):
    dom_healthy_epoch: int


def is_p0_client_dom_warm(client: BrowserClientLike) -> bool:
    """Return True when the browser session is warm inside the active game shell."""
    if is_p0_warm_session_active():
        return True
    try:
        st = cast(_HasSessionState, client)._state
        epoch = cast(_HasHealthyEpoch, st).dom_healthy_epoch
        return isinstance(epoch, int) and epoch > 0
    except AttributeError:
        return False


def wait_complete_frame_fallback_once(client: BrowserClientLike, *, expected_action: str | None) -> str:
    """Wait once for `F_Hauptframe` to reach `complete` only when currently `interactive`/`loading`."""
    try:
        client._switch_frame("F_Hauptframe")
        cur_ready = client.driver.execute_script("return document.readyState;")
    except SELENIUM_NAV_ERRORS:
        cur_ready = None
    if not isinstance(cur_ready, str) or cur_ready not in ("interactive", "loading"):
        return ""
    with ready_wait_extension_scope(), p0_escape_fast_scope(False):
        html = client._wait_frame_ready("F_Hauptframe", expected_action=expected_action, nav_token=None)
    return str(html or "")


def navigate_fleet_p0_warm(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    state: GameState,
    planet_id: int,
    *,
    active_planet_confirmed: bool,
    reuse_current: bool,
    navigate_fleet_fn: Callable[..., str],
) -> str:
    """Run warm P0 fleet navigation skipping shell probes, falling back once on nav failure."""
    try:
        html_fast = navigate_fleet_fn(
            ctx, client, state, planet_id, active_planet_confirmed=active_planet_confirmed, reuse_current=False
        )
        if html_fast or confirmed_planet_mismatch_id(ctx, planet_id) is not None:
            return html_fast
    except SpaceInvasionAuthError as auth_exc:
        low_msg = str(auth_exc).lower()
        if "not present" not in low_msg and "disappeared" not in low_msg:
            raise
        ctx.add_fallback_notice("P0 warm fleet nav lost shell frame; falling back to standard check once.")
    except SELENIUM_NAV_ERRORS as nav_exc:
        ctx.add_fallback_notice(
            f"P0 warm fleet navigation failed ({type(nav_exc).__name__}); falling back to standard check once."
        )
    with p0_escape_fast_scope(False):
        invalidate_client_shell_cache(client)
        call_with_interactive_priority(client.ensure_in_game)
        return str(
            navigate_fleet_fn(
                ctx,
                client,
                state,
                planet_id,
                active_planet_confirmed=active_planet_confirmed,
                reuse_current=reuse_current,
            )
            or ""
        )


def _validate_step1_readback(
    action: PlannedAction,
    read_resp: Mapping[str, object],
    *,
    expected_ships: Mapping[str, str],
    expected_targets: Mapping[str, str],
    want_astro: bool,
    rubble_name: str,
    mission_label: str,
) -> BatchedOutcome:
    if rubble_name and "rubble_is_checkbox" not in read_resp:
        return BatchedOutcome("fallback")
    raw_ships_rb: object = read_resp.get("ships")
    actual_ships: Mapping[str, object] = raw_ships_rb if isinstance(raw_ships_rb, Mapping) else {}
    ship_diffs = {
        k: (exp_v, norm_num_str(actual_ships.get(k)))
        for k, exp_v in expected_ships.items()
        if norm_num_str(actual_ships.get(k)) != exp_v
    }
    if ship_diffs:
        msg = f"Aborted: Step 1 {mission_label} ship readback mismatch ({ship_diffs}); refusing to continue."
        return BatchedOutcome(
            "abort", ExecutionResult(False, False, action, msg, validated=False, validation_error=msg)
        )

    raw_targets_rb: object = read_resp.get("targets")
    actual_targets: Mapping[str, object] = raw_targets_rb if isinstance(raw_targets_rb, Mapping) else {}
    tgt_diffs = {
        k: (exp_v, norm_num_str(actual_targets.get(k)))
        for k, exp_v in expected_targets.items()
        if norm_num_str(actual_targets.get(k)) != exp_v
    }
    rubble_unchecked = bool(rubble_name and read_resp.get("rubble_is_checkbox") and not read_resp.get("rubble"))
    if tgt_diffs or (want_astro and not bool(read_resp.get("astro"))) or rubble_unchecked:
        msg = f"Aborted: Step 1 {mission_label} target readback mismatch (targets={tgt_diffs}); refusing to continue."
        return BatchedOutcome(
            "abort", ExecutionResult(False, False, action, msg, validated=False, validation_error=msg)
        )
    return BatchedOutcome("ok", submit_el=extract_clickable_element(read_resp.get("submit_el")))


def try_fast_step1_batch(
    client: BrowserClientLike,
    action: PlannedAction,
    *,
    step1_form_css: str,
    soup_input_names: set[str],
    ships_to_send: Mapping[str, int],
    t_gal: int,
    t_sys: int,
    t_pos: int,
    is_asteroid: bool,
    mission_kind: str = "ESCAPE",
    step1_submit_css: str = "",
    is_p0_fast: bool = True,
) -> BatchedOutcome:
    """Execute batched JS Step 1 fill + single readback check; abort on ship/target mismatch."""
    ship_specs: list[dict[str, object]] = []
    expected_ships: dict[str, str] = {}
    for skey, qty in ships_to_send.items():
        num = skey[1:]
        cands = [f"ship_{num}", f"ship[{num}]", f"s{num}", f"ship{num}"]
        matched = next((c for c in cands if c in soup_input_names), "")
        qty_str = str(max(1, catalog.cap_json_int(catalog.safe_int(qty, 1))))
        expected_ships[skey] = qty_str
        ship_specs.append({"key": skey, "name": matched, "candidates": cands, "value": qty_str})
    if not ship_specs:
        return BatchedOutcome("fallback")

    expected_targets = {"gal": str(t_gal), "sun": str(t_sys), "pla": str(t_pos)}
    want_astro = bool(is_asteroid and "astro" in soup_input_names)
    rubble_name = (
        next((rb for rb in _RUBBLE_CHECKBOX_NAMES if rb in soup_input_names), "") if mission_kind == "RECYCLE" else ""
    )
    mission_label = "Escape" if (is_p0_fast or mission_kind == "ESCAPE") else mission_kind
    try:
        fill_resp = client.driver.execute_script(
            _STEP1_BATCH_FILL_JS,
            {
                "form_css": step1_form_css,
                "ships": ship_specs,
                "targets": expected_targets,
                "want_astro": want_astro,
                "rubble_name": rubble_name,
            },
        )
    except WebDriverException:
        return BatchedOutcome("fallback")
    if not isinstance(fill_resp, Mapping) or not fill_resp.get("ok"):
        return BatchedOutcome("fallback")
    raw_names = fill_resp.get("filled_names")
    ship_names = dict(raw_names) if isinstance(raw_names, Mapping) else {}
    if set(ship_names.keys()) != set(expected_ships.keys()):
        if not ship_names or not is_p0_fast:
            return BatchedOutcome("fallback")
        msg = (
            f"Aborted: Step 1 {mission_label} ship inputs incomplete "
            f"(expected={sorted(expected_ships)}, filled={sorted(ship_names)})."
        )
        return BatchedOutcome(
            "abort", ExecutionResult(False, False, action, msg, validated=False, validation_error=msg)
        )

    try:
        read_resp = client.driver.execute_script(
            _STEP1_BATCH_READBACK_JS,
            {
                "form_css": step1_form_css,
                "ship_names": ship_names,
                "want_astro": want_astro,
                "rubble_name": rubble_name,
                "submit_css": step1_submit_css,
            },
        )
    except WebDriverException:
        return BatchedOutcome("fallback")
    if not isinstance(read_resp, Mapping) or not read_resp.get("ok"):
        return BatchedOutcome("fallback")

    return _validate_step1_readback(
        action,
        read_resp,
        expected_ships=expected_ships,
        expected_targets=expected_targets,
        want_astro=want_astro,
        rubble_name=rubble_name,
        mission_label=mission_label,
    )


def prepare_step1_fast_or_fallback(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    action: PlannedAction,
    *,
    step1_form_css: str,
    soup_input_names: set[str],
    ships_to_send: Mapping[str, int],
    t_gal: int,
    t_sys: int,
    t_pos: int,
    is_asteroid: bool,
    mission_kind: str = "ESCAPE",
    step1_submit_css: str = "",
    is_p0_fast: bool = True,
) -> tuple[str, str | None, WebElementLike | None, ExecutionResult | None]:
    """Run Step 1 batched JS fill/readback; on P0 failure before submit wait `complete` once."""
    if all(k in soup_input_names for k in ("gal", "sun", "pla")):
        res = try_fast_step1_batch(
            client,
            action,
            step1_form_css=step1_form_css,
            soup_input_names=soup_input_names,
            ships_to_send=ships_to_send,
            t_gal=t_gal,
            t_sys=t_sys,
            t_pos=t_pos,
            is_asteroid=is_asteroid,
            mission_kind=mission_kind,
            step1_submit_css=step1_submit_css,
            is_p0_fast=is_p0_fast,
        )
        if res.status != "fallback":
            return res.status, None, res.submit_el, res.abort_result
    if not is_p0_fast:
        return "fallback", None, None, None
    ctx.add_fallback_notice("P0 Step 1 fast path unavailable; falling back to standard DOM fill once.")
    html_complete = wait_complete_frame_fallback_once(client, expected_action="internalFleet")
    return "fallback", (html_complete if html_complete.strip() else None), None, None


def run_step1_fast_phase(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    action: PlannedAction,
    *,
    dom: Step1Dom,
    cur_ships: Mapping[str, int],
    t_gal: int,
    t_sys: int,
    t_pos: int,
    is_asteroid: bool,
    all_docked_on_dispatch: bool,
    eff_ships_out: dict[str, int] | None,
    mission_kind: str = "ESCAPE",
    is_p0_fast: bool = True,
) -> tuple[bool, Step1Dom, dict[str, int], WebElementLike | None, ExecutionResult | None]:
    """Run Step 1 fast batch/readback; on recoverable failure return refreshed DOM/ships for fallback."""
    cur_map = dict(cur_ships)
    st_fast, re_html, submit_el, f_abort = prepare_step1_fast_or_fallback(
        ctx,
        client,
        action,
        step1_form_css=dom.step1_form_css,
        soup_input_names=dom.soup_input_names,
        ships_to_send=cur_map,
        t_gal=t_gal,
        t_sys=t_sys,
        t_pos=t_pos,
        is_asteroid=is_asteroid,
        mission_kind=mission_kind,
        step1_submit_css=dom.step1_submit_css,
        is_p0_fast=is_p0_fast,
    )
    if f_abort is not None:
        return False, dom, cur_map, None, f_abort
    if st_fast == "ok":
        return True, dom, cur_map, submit_el, None
    if re_html is not None:
        dom = parse_step1_dom(re_html)
        cur_map = refresh_step1_live_ships(
            re_html,
            cur_map,
            all_docked_on_dispatch=all_docked_on_dispatch,
            eff_ships_out=eff_ships_out,
        )
    return False, dom, cur_map, None, None


__all__ = [
    "BatchedOutcome",
    "extract_clickable_element",
    "is_p0_client_dom_warm",
    "navigate_fleet_p0_warm",
    "norm_num_str",
    "prepare_step1_fast_or_fallback",
    "run_step1_fast_phase",
    "try_fast_step1_batch",
    "wait_complete_frame_fallback_once",
]
