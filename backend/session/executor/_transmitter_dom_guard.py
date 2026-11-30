"""Fail-closed live DOM JS guard builder and executor for Interdimensional Transmitter."""

from __future__ import annotations

from collections.abc import Mapping
import contextlib

from backend.core.transmitter_hold import TRANSMITTER_SEPARATE_GIFT_POOL_ENABLED
from backend.parsing._transmitter_multi import TM_BUTTON_ID_BY_PLAY_COUNT
from backend.session.client._protocols import SELENIUM_NAV_ERRORS
from backend.session.executor._protocols import BrowserClientLike

_VALID_PLAY_COUNTS: tuple[int, ...] = (1, 5, 10)


def normalize_tm_play_count(raw: object) -> int:
    """Return validated `1 | 5 | 10` play count (defaulting non-multi values to `1`)."""
    if isinstance(raw, int) and not isinstance(raw, bool) and raw in _VALID_PLAY_COUNTS:
        return int(raw)
    return 1


def resolve_allowed_src_id(allowed_src_id: int) -> int:
    """Resolve allowed non-Urplasma `idtSrc` ID (coercing `0`/`3` back to `1`)."""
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


__all__ = [
    "build_tm_dom_guard_js",
    "normalize_tm_play_count",
    "resolve_allowed_src_id",
    "run_tm_dom_guard",
]
