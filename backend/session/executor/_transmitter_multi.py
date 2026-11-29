"""Multi-spin (`x5`/`x10`) IDT guard evaluation, click execution, and sid-redacted frame capture."""

from __future__ import annotations

from collections.abc import Mapping
import contextlib
import re

from selenium.webdriver.common.by import By

from backend.core.coercion import coerce_int
from backend.core.model import PlannedAction
from backend.core.redaction import redact_sensitive
from backend.core.transmitter_hold import (
    MAX_TRANSMITTER_SPINS_PER_HOUR,
    TRANSMITTER_SEPARATE_GIFT_POOL_ENABLED,
    compute_transmitter_batch_headroom,
)
from backend.parsing._header import parse_header_urplasma_balance
from backend.parsing._transmitter_multi import (
    TM_BUTTON_ID_BY_PLAY_COUNT,
    extract_transmitter_multi_prizes,
    inspect_transmitter_button_controls,
)
from backend.session.client._protocols import SELENIUM_NAV_ERRORS
from backend.session.executor._dom import mark_frame_nav, safe_click
from backend.session.executor._planet_state import pace_client_action
from backend.session.executor._protocols import BrowserClientLike, ExecutorContext
from backend.session.executor._transmitter_ajax import read_tm_ajax_probe, wait_for_tm_ajax_or_reload
from backend.session.executor._types import ExecutionResult

_VALID_PLAY_COUNTS: tuple[int, ...] = (1, 5, 10)
_FRAME_ALIASES: tuple[str, ...] = ("F_Hauptframe", "Hauptframe")
_LOOKUP_OR_NAV_ERRORS: tuple[type[BaseException], ...] = (LookupError, *SELENIUM_NAV_ERRORS)
_ATTR_OR_NAV_ERRORS: tuple[type[BaseException], ...] = (AttributeError, *SELENIUM_NAV_ERRORS)
_FRAME_READ_ERRORS: tuple[type[BaseException], ...] = (AttributeError, RuntimeError, *SELENIUM_NAV_ERRORS)


def normalize_tm_play_count(raw: object) -> int:
    """Return validated `1 | 5 | 10` play count (defaulting non-multi values to `1`)."""
    if isinstance(raw, int) and not isinstance(raw, bool) and raw in _VALID_PLAY_COUNTS:
        return int(raw)
    return 1


def resolve_allowed_src_id(allowed_src_id: int) -> int:
    if not TRANSMITTER_SEPARATE_GIFT_POOL_ENABLED:
        return 1
    val = int(allowed_src_id)
    return 1 if val in (0, 3) else val


def build_tm_dom_guard_js(
    allowed_src_id: int = 1,
    *,
    button_id: str = "tm.submit",
    play_count: int = 1,
) -> str:
    """Build live DOM guard JS checking `#tm.submit*` visibility, zero Urplasma markers, and free spins."""
    allowed = resolve_allowed_src_id(allowed_src_id)
    cnt = normalize_tm_play_count(play_count)
    btn_js = button_id if button_id in TM_BUTTON_ID_BY_PLAY_COUNT.values() else "tm.submit"
    play_check = "if (play && String(play.value) !== '1') play.value = '1';" if cnt == 1 else ""
    multi_label_check = (
        "if (!/\\b(?:free|gratis|kostenlos|frei)\\b/i.test(btnTxt)) return {ok: false, reason: 'missing_free_label'};"
        if cnt in (5, 10)
        else ""
    )
    return (
        "var form = document.getElementById('tm.form');"
        f"var btn = document.getElementById('{btn_js}');"
        f"if (!form || !btn) return {{ok: false, reason: 'missing_form_or_btn:{btn_js}'}};"
        "var st = window.getComputedStyle ? window.getComputedStyle(btn) : null;"
        "var hidden = Boolean(btn.disabled || btn.getAttribute('aria-disabled') === 'true' "
        "|| btn.style.display === 'none' || btn.style.visibility === 'hidden' "
        "|| (st && (st.display === 'none' || st.visibility === 'hidden')));"
        f"if (hidden) return {{ok: false, reason: 'button_not_visible_or_disabled:{btn_js}'}};"
        "var src = form.querySelector('input[name=\"idtSrc\"]');"
        "if (!src) return {ok: false, reason: 'missing_idtSrc'};"
        f"if (String(src.value) === '3' || String(src.value) !== '{allowed}') "
        "return {ok: false, reason: 'idtSrc=' + src.value};"
        "var play = document.getElementById('tm.play') || form.querySelector('input[name=\"play\"]');"
        "var frei = document.querySelector('[data-idt-teil=\"k-frei\"]');"
        "var freiM = frei ? (frei.innerText || frei.textContent || '').match(/\\d+/) : null;"
        f"if ({allowed} === 1 && freiM && parseInt(freiM[0], 10) < {cnt}) "
        f"return {{ok: false, reason: 'insufficient_k_frei:' + freiM[0] + '<{cnt}'}};"
        f"if (typeof window._freeSpins === 'number' && window._freeSpins < {cnt}) "
        f"return {{ok: false, reason: 'insufficient_js_free_spins:' + window._freeSpins + '<{cnt}'}};"
        "var par = btn.parentElement;"
        "var parTag = par ? String(par.tagName || '').toUpperCase() : '';"
        "var canScopePar = Boolean(par && (parTag === 'TD' || parTag === 'DIV' || parTag === 'SPAN') "
        "&& par.querySelectorAll('button').length <= 1 && par.querySelectorAll('a').length === 0);"
        "var scope = canScopePar ? par : btn;"
        "var hasUp = Boolean(scope.querySelector('.urplasma-icon-30, .urplasma-base, [class*=\"urplasma\"]'));"
        "var btnTxt = (btn.innerText || btn.textContent || '');"
        "var btnStripped = btnTxt.replace(/\\b(?:x\\s*(?:5|10)|(?:5|10)\\s*x)\\b/gi, ' ');"
        "var txt = (scope.innerText || scope.textContent || '').toLowerCase();"
        "var scopeStripped = txt.replace(/\\b(?:x\\s*(?:5|10)|(?:5|10)\\s*x)\\b/gi, ' ');"
        f"{multi_label_check}"
        f"{play_check}"
        "if (hasUp || txt.indexOf('urplasma') !== -1 || txt.indexOf('activate for') !== -1 "
        "|| txt.indexOf('aktivieren') !== -1 || /\\b\\d+\\s*(?:up|urplasma)\\b/i.test(txt) "
        "|| /\\b\\d+\\b/.test(btnStripped) || /\\b\\d+\\b/.test(scopeStripped)) {"
        "  return {ok: false, reason: 'urplasma_button'};"
        "}"
        "return {ok: true};"
    )


def run_tm_dom_guard(
    client: BrowserClientLike,
    *,
    allowed_src_id: int = 1,
    button_id: str = "tm.submit",
    play_count: int = 1,
) -> str | None:
    """Execute live `#tm.form`/`#tm.submit*` JS guard failing CLOSED on errors or non-ok returns."""
    with contextlib.suppress(AttributeError):
        client._switch_frame("F_Hauptframe")
    guard_js = build_tm_dom_guard_js(allowed_src_id, button_id=button_id, play_count=play_count)
    try:
        dom_check = client.driver.execute_script(guard_js)
    except SELENIUM_NAV_ERRORS as exc:
        return f"dom_guard_error:{type(exc).__name__}"
    if not isinstance(dom_check, Mapping):
        return "dom_guard:invalid_result"
    if dom_check.get("ok") is not True:
        return f"dom_guard:{dom_check.get('reason') or 'rejected'}"
    return None


def _check_selenium_button_visible(
    client: BrowserClientLike,
    button_id: str,
    *,
    strict_required: bool,
) -> tuple[bool, bool, str | None]:
    with contextlib.suppress(AttributeError):
        client._switch_frame("F_Hauptframe")
    try:
        btn_el = client.driver.find_element(By.ID, button_id)
    except _LOOKUP_OR_NAV_ERRORS:
        if strict_required:
            return False, False, f"Target button #{button_id} is not present in live DOM."
        return False, True, None
    try:
        displayed = bool(btn_el.is_displayed())
    except _ATTR_OR_NAV_ERRORS:
        displayed = False
    try:
        enabled = bool(btn_el.is_enabled())
    except _ATTR_OR_NAV_ERRORS:
        enabled = False
    if not (displayed and enabled):
        return True, False, f"Target button #{button_id} is hidden, disabled, or unknown visibility."
    return True, True, None


def resolve_active_tab_free_and_spendable(
    info: Mapping[str, object],
    hold_state: Mapping[str, object],
    *,
    allowed_src_id: int = 1,
) -> tuple[int, int]:
    """Return `(active_tab_free, spendable_spins)` bounded strictly to the active tab pool."""
    allowed = resolve_allowed_src_id(allowed_src_id)
    raw_gift_id = info.get("gift_src_id")
    gift_id = int(raw_gift_id) if isinstance(raw_gift_id, int) and not isinstance(raw_gift_id, bool) else None
    if allowed == 1:
        tab_free = max(0, coerce_int(info.get("charges"), coerce_int(info.get("free_spins"), 0)))
    elif gift_id is not None and allowed == gift_id:
        tab_free = max(0, coerce_int(info.get("gift_spins"), 0))
    else:
        tab_free = 0
    raw_spendable = coerce_int(hold_state.get("spendable_spins"), tab_free)
    return tab_free, min(tab_free, max(0, raw_spendable))


def evaluate_transmitter_multi_guard(
    client: BrowserClientLike,
    html: str,
    info: Mapping[str, object],
    hold_state: Mapping[str, object],
    *,
    play_count: int = 1,
    allowed_src_id: int = 1,
    multi_spin_locked: bool = False,
    lock_reason: str = "",
) -> dict[str, object]:
    """Evaluate all safety, headroom, Urplasma, and DOM visibility checks without clicking."""
    cnt = normalize_tm_play_count(play_count)
    btn_id = TM_BUTTON_ID_BY_PLAY_COUNT[cnt]
    free_before, spendable = resolve_active_tab_free_and_spendable(info, hold_state, allowed_src_id=allowed_src_id)
    spins_1h = coerce_int(hold_state.get("activations_last_hour"), 0)
    acts_today = coerce_int(hold_state.get("activations_today"), 0)
    daily_cap = coerce_int(hold_state.get("daily_spin_cap"), 10)
    hourly_cap = coerce_int(hold_state.get("hourly_spin_cap"), MAX_TRANSMITTER_SPINS_PER_HOUR)
    headroom = compute_transmitter_batch_headroom(
        spendable_spins=spendable,
        spins_last_hour=spins_1h,
        activations_today=acts_today,
        daily_spin_cap=daily_cap,
        hourly_spin_cap=hourly_cap,
    )
    html_ctrl = inspect_transmitter_button_controls(html, play_count=cnt)
    reasons: list[str] = []
    if cnt in (5, 10) and multi_spin_locked:
        reasons.append(f"multi_spin_locked:{lock_reason or 'urplasma_balance_changed'}")
    if not info.get("can_activate_free") or info.get("has_urplasma_cost"):
        reasons.append(f"not_free_source(idt_src={info.get('idt_src')})")
    if free_before < cnt:
        reasons.append(f"insufficient_charges({free_before}<{cnt})")
    if bool(hold_state.get("hold_active")) and spendable < cnt:
        reasons.append(f"insufficient_spendable_after_hold({spendable}<{cnt})")
    if headroom["hourly_headroom"] < cnt:
        reasons.append(f"hourly_headroom_below_{cnt}({headroom['hourly_headroom']}<{cnt})")
    if headroom["daily_headroom"] < cnt:
        reasons.append(f"daily_headroom_below_{cnt}({headroom['daily_headroom']}<{cnt})")
    if cnt in (5, 10) and not bool(html_ctrl.get("button_present")):
        reasons.append(f"html_missing_button:{btn_id}")
    elif bool(html_ctrl.get("button_present")) and not bool(html_ctrl.get("button_visible_html")):
        reasons.append(f"html_hidden_or_disabled:{btn_id}")
    if cnt in (5, 10) and bool(html_ctrl.get("button_present")) and not bool(html_ctrl.get("button_has_free_label")):
        reasons.append(f"missing_free_label:{btn_id}")
    if bool(html_ctrl.get("button_has_urplasma")) or bool(html_ctrl.get("adjacent_has_urplasma")):
        reasons.append(f"urplasma_marker_or_price_near:{btn_id}")

    dom_present, dom_vis, vis_err = _check_selenium_button_visible(client, btn_id, strict_required=(cnt in (5, 10)))
    if vis_err is not None:
        reasons.append(vis_err)
    dom_err = run_tm_dom_guard(client, allowed_src_id=allowed_src_id, button_id=btn_id, play_count=cnt)
    if dom_err is not None:
        reasons.append(dom_err)

    urplasma_now = parse_header_urplasma_balance(html) if html else None
    return {
        "allowed": len(reasons) == 0,
        "play_count": cnt,
        "button_id": btn_id,
        "button_present": bool(html_ctrl.get("button_present") or dom_present),
        "button_visible": bool(html_ctrl.get("button_visible_html", False) and dom_vis),
        "button_text": str(html_ctrl.get("button_text") or ""),
        "button_has_urplasma": bool(html_ctrl.get("button_has_urplasma") or html_ctrl.get("adjacent_has_urplasma")),
        "free_spins": free_before,
        "spendable_spins": spendable,
        "hourly_spins_1h": spins_1h,
        "hourly_cap": hourly_cap,
        "hourly_headroom": headroom["hourly_headroom"],
        "daily_activations": acts_today,
        "daily_cap": daily_cap,
        "daily_headroom": headroom["daily_headroom"],
        "batch_headroom": headroom["batch_headroom"],
        "multi_spin_locked": bool(multi_spin_locked),
        "urplasma_balance_before": urplasma_now,
        "reasons": reasons,
    }


def _safe_redact_url(raw: object) -> str:
    txt = str(redact_sensitive(str(raw or "")))
    return re.sub(r"(?i)(sid=)[^&\s\"'>]+", r"\1REDACTED", txt)


def _safe_redact_html(raw: object) -> str:
    txt = str(redact_sensitive(str(raw or "")))
    return re.sub(r"(?i)(sid=)[^&\s\"'>]+", r"\1REDACTED", txt)


def capture_redacted_transmitter_frames(
    client: BrowserClientLike,
    *,
    fallback_html: str = "",
) -> dict[str, object]:
    """Capture sid-redacted `page_frames` snapshot (all frame headers + main frame HTML)."""
    try:
        read_fn = client.read_page_frames  # type: ignore[attr-defined]
    except AttributeError:
        read_fn = None
    if callable(read_fn):
        snap: object = None
        for alias in _FRAME_ALIASES:
            with contextlib.suppress(*_FRAME_READ_ERRORS):
                cand = read_fn(frame=alias, include_html=True)
                if cand is not None and cand.selected_frame is not None:
                    snap = cand
                    break
        if snap is None:
            with contextlib.suppress(*_FRAME_READ_ERRORS):
                snap = read_fn(frame=None, include_html=False)
        if snap is not None:
            try:
                raw_frames = snap.frames  # type: ignore[attr-defined]
                frames_out = [
                    {
                        "name": str(f.name),
                        "url": _safe_redact_url(f.url),
                        "html_bytes": int(f.html_bytes),
                    }
                    for f in (raw_frames or ())
                ]
                out: dict[str, object] = {"ok": True, "command": "page_frames", "frames": frames_out}
                sel = snap.selected_frame  # type: ignore[attr-defined]
                if sel is not None:
                    sel_bytes = snap.selected_html_bytes  # type: ignore[attr-defined]
                    sel_html = snap.selected_html  # type: ignore[attr-defined]
                    out["frame"] = str(sel)
                    out["html_bytes"] = int(sel_bytes or 0)
                    out["html"] = _safe_redact_html(sel_html or fallback_html)
                elif fallback_html:
                    out["html"] = _safe_redact_html(fallback_html)
                return out
            except AttributeError:
                pass
    url_cur = ""
    with contextlib.suppress(AttributeError, *SELENIUM_NAV_ERRORS):
        url_cur = _safe_redact_url(client.driver.current_url)
    red_html = _safe_redact_html(fallback_html)
    return {
        "ok": True,
        "command": "page_frames",
        "frame": "F_Hauptframe",
        "frames": [{"name": "F_Hauptframe", "url": url_cur, "html_bytes": len(red_html.encode("utf-8"))}],
        "html_bytes": len(red_html.encode("utf-8")),
        "html": red_html,
    }


def click_transmitter_submit_and_wait(
    ctx: ExecutorContext,
    client: BrowserClientLike,
    *,
    allowed_src_id: int = 1,
    play_count: int = 1,
    submit_fallback_js: str = "",
) -> tuple[bool, str, bool, str]:
    """Click `#tm.submit` / `.1` / `.2` and wait for AJAX DOM update or frame reload."""
    cnt = normalize_tm_play_count(play_count)
    btn_id = TM_BUTTON_ID_BY_PLAY_COUNT[cnt]
    pace_client_action(ctx, client, priority="interactive")
    before_probe = read_tm_ajax_probe(client)
    nav_token = mark_frame_nav(client, "F_Hauptframe")
    clicked = False
    with contextlib.suppress(LookupError, *SELENIUM_NAV_ERRORS):
        btn_el = client.driver.find_element(By.ID, btn_id)
        try:
            vis = bool(btn_el.is_displayed())
        except AttributeError:
            vis = True
        if vis:
            safe_click(client, btn_el)
            clicked = True
    if not clicked and cnt == 1 and submit_fallback_js:
        with contextlib.suppress(*SELENIUM_NAV_ERRORS):
            clicked = bool(client.driver.execute_script(submit_fallback_js))
    if not clicked:
        return False, "", False, ""
    try:
        after_html, timed_out, ajax_hint = wait_for_tm_ajax_or_reload(
            client, before_probe=before_probe, nav_token=nav_token, timeout_s=20.0, poll_s=0.3
        )
    except SELENIUM_NAV_ERRORS:
        return True, "", True, ""
    return True, after_html, timed_out, ajax_hint


def evaluate_post_spin_multi_metrics(
    *,
    play_count: int,
    before_html: str,
    after_html: str,
    free_before: int,
    free_after: int,
    urplasma_before: int | None,
    urplasma_after: int | None,
    ajax_win_hint: str = "",
) -> dict[str, object]:
    """Compute prize list, exact/partial charge drop, and Urplasma-change lock verdict after a spin."""
    cnt = normalize_tm_play_count(play_count)
    raw_dropped = free_before - free_after
    charges_dropped = max(0, raw_dropped) if after_html else cnt
    exact_drop = (not after_html) or (raw_dropped == cnt)
    partial_drop = bool(cnt in (5, 10) and after_html and 0 < raw_dropped and raw_dropped != cnt)
    urplasma_changed = (
        urplasma_before is not None and urplasma_after is not None and int(urplasma_after) != int(urplasma_before)
    )
    prizes, raw_banner = extract_transmitter_multi_prizes(before_html, after_html, ajax_win_hint=ajax_win_hint)
    if cnt in (5, 10):
        adv_count = charges_dropped if (after_html and charges_dropped > 0) else (cnt if not after_html else 0)
    else:
        adv_count = 1
    return {
        "play_count": cnt,
        "charges_before": free_before,
        "charges_after": free_after,
        "charges_dropped": charges_dropped,
        "exact_drop": exact_drop,
        "partial_drop": partial_drop,
        "urplasma_before": urplasma_before,
        "urplasma_after": urplasma_after,
        "urplasma_changed": urplasma_changed,
        "prizes": prizes,
        "raw_banner_text": raw_banner,
        "activation_count": max(0, int(adv_count)),
    }


def build_multi_guard_outcome(
    action: PlannedAction,
    verdict: Mapping[str, object],
    *,
    dry_run: bool,
    frames_before: Mapping[str, object] | None = None,
) -> ExecutionResult:
    """Build dry-run or live-refusal `ExecutionResult` from a parameterized IDT guard verdict."""
    allowed = bool(verdict.get("allowed", False))
    play_count = normalize_tm_play_count(verdict.get("play_count"))
    btn_id = str(verdict.get("button_id") or TM_BUTTON_ID_BY_PLAY_COUNT[play_count])
    raw_reasons = verdict.get("reasons")
    reasons = [str(r) for r in raw_reasons if str(r)] if isinstance(raw_reasons, (list, tuple)) else []
    reason_txt = "; ".join(reasons) or "IDT guard check failed."
    details: dict[str, object] = {
        "play_count": play_count,
        "guard_verdict": dict(verdict),
        "multi_spin_locked": bool(verdict.get("multi_spin_locked", False)),
        **({"frames_before": dict(frames_before), "frames_after": None} if frames_before is not None else {}),
    }
    msg = (
        f"[DRY-RUN] Guard verdict for x{play_count} (#{btn_id}): "
        f"{'PASS (would click 0 Urplasma)' if allowed else f'BLOCKED ({reason_txt})'} (clicked nothing)."
        if dry_run
        else f"Aborted: IDT x{play_count} guard blocked click ({reason_txt})."
    )
    return ExecutionResult(
        executed=False,
        dry_run=dry_run,
        action=action,
        message=msg,
        validated=allowed if dry_run else False,
        validation_error=None if (dry_run and allowed) else reason_txt,
        details=details,
    )


__all__ = [
    "build_multi_guard_outcome",
    "build_tm_dom_guard_js",
    "capture_redacted_transmitter_frames",
    "click_transmitter_submit_and_wait",
    "evaluate_post_spin_multi_metrics",
    "evaluate_transmitter_multi_guard",
    "normalize_tm_play_count",
    "resolve_active_tab_free_and_spendable",
    "resolve_allowed_src_id",
    "run_tm_dom_guard",
]
