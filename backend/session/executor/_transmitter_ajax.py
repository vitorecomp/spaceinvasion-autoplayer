"""In-place AJAX DOM polling and reload-race helpers for Interdimensional Transmitter spins."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import contextlib
import time

from backend.core.bounded_poll import WAIT_FRAME_MAX_TIMEOUT_SECONDS, run_bounded_poll
from backend.session.client._protocols import SELENIUM_NAV_ERRORS
from backend.session.executor._protocols import BrowserClientLike
from backend.session.executor._types import safe_str

_READ_TM_AJAX_PROBE_JS: str = (
    "var frei = document.querySelector('[data-idt-teil=\"k-frei\"]');"
    "var mel = document.querySelector('[data-idt-teil=\"meldung\"]');"
    "var gew = document.querySelector('[data-idt-teil=\"gewinn\"]');"
    "var winEl = document.querySelector('#winning');"
    "var unten = document.querySelector('[data-idt-teil=\"unten\"]');"
    "var rows = (unten ? unten : document).querySelectorAll('tr.hover-gray, table tr');"
    "var topDate = '', topReward = '';"
    "for (var i = 0; i < rows.length; i++) {"
    "  var r = rows[i];"
    "  if (r.querySelector('td.rahmen')) continue;"
    "  var tds = r.querySelectorAll('td');"
    "  if (tds.length >= 2) {"
    "    var d = (tds[0].innerText || tds[0].textContent || '').trim();"
    "    var w = (tds[1].innerText || tds[1].textContent || '').trim();"
    "    if (d && w && d !== '---' && w !== '---' && d.toLowerCase() !== 'date') {"
    "      topDate = d; topReward = w; break;"
    "    }"
    "  }"
    "}"
    "var visTxt = function(el) {"
    "  if (!el) return '';"
    "  var t = (typeof el.innerText === 'string' && el.innerText.length) ? el.innerText : (el.textContent || '');"
    "  return String(t).trim();"
    "};"
    "var freiTxt = visTxt(frei);"
    "var m = freiTxt.match(/\\d+/);"
    "return {"
    "  ok_probe: true,"
    "  charges: m ? parseInt(m[0], 10) : null,"
    "  winning: visTxt(winEl),"
    "  meldung: mel && typeof mel.innerText === 'string' ? mel.innerText.trim() : visTxt(mel),"
    "  gewinn: gew && typeof gew.innerText === 'string' ? gew.innerText.trim() : visTxt(gew),"
    "  top_date: topDate,"
    "  top_reward: topReward"
    "};"
)


def read_tm_ajax_probe(client: BrowserClientLike) -> dict[str, object] | None:
    """Read live `[data-idt-teil]` charges, banners, and top history row without reloading."""
    with contextlib.suppress(AttributeError, *SELENIUM_NAV_ERRORS):
        client._switch_frame("F_Hauptframe")
    try:
        raw = client.driver.execute_script(_READ_TM_AJAX_PROBE_JS)
    except SELENIUM_NAV_ERRORS:
        return None
    if isinstance(raw, Mapping) and raw.get("ok_probe") is True:
        return dict(raw)
    return None


def _opt_probe_int(raw: object) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    return None


def has_tm_ajax_progressed(
    before: Mapping[str, object],
    after: Mapping[str, object],
) -> tuple[bool, bool]:
    """Return `(progressed, row_or_charges_settled)` comparing pre- and post-click AJAX DOM state."""
    b_chg, a_chg = _opt_probe_int(before.get("charges")), _opt_probe_int(after.get("charges"))
    charges_dropped = b_chg is not None and a_chg is not None and a_chg < b_chg
    b_d, b_r = safe_str(before.get("top_date")).strip(), safe_str(before.get("top_reward")).strip()
    a_d, a_r = safe_str(after.get("top_date")).strip(), safe_str(after.get("top_reward")).strip()
    new_row = bool((a_d or a_r) and (a_d != b_d or a_r != b_r))
    b_w = safe_str(before.get("winning")).strip()
    a_w = safe_str(after.get("winning")).strip()
    b_m, b_g = safe_str(before.get("meldung")).strip(), safe_str(before.get("gewinn")).strip()
    a_m, a_g = safe_str(after.get("meldung")).strip(), safe_str(after.get("gewinn")).strip()
    banner_changed = bool((a_w and a_w != b_w) or (a_m and a_m != b_m) or (a_g and a_g != b_g))
    return bool(charges_dropped or new_row or banner_changed), bool(charges_dropped or new_row)


def _extract_probe_win_hint(before: Mapping[str, object] | None, probe: Mapping[str, object] | None) -> str:
    if probe is None:
        return ""
    for key in ("winning", "gewinn", "meldung"):
        prev = safe_str(before.get(key)).strip() if before is not None else ""
        cur = safe_str(probe.get(key)).strip()
        if cur and cur != prev:
            return cur[:160]
    return ""


def _read_in_place_html(client: BrowserClientLike) -> str:
    with contextlib.suppress(AttributeError, *SELENIUM_NAV_ERRORS):
        client._switch_frame("F_Hauptframe")
    html = str(client.driver.page_source or "")
    if html:
        with contextlib.suppress(AttributeError):
            client._check_page_guards(html)
    return html


def wait_for_tm_ajax_or_reload(
    client: BrowserClientLike,
    *,
    before_probe: Mapping[str, object] | None,
    nav_token: str | None,
    timeout_s: float = 20.0,
    poll_s: float = 0.3,
    sleep_fn: Callable[[float], None] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
) -> tuple[str, bool, str]:
    """Wait up to `timeout_s` for either in-place AJAX DOM update or full frame reload (whichever first)."""
    eff_sleep = sleep_fn if sleep_fn is not None else time.sleep
    eff_monotonic = monotonic_fn if monotonic_fn is not None else time.monotonic
    poll_method = next(
        (
            cls.__dict__["_try_read_landed_frame"]
            for cls in type(client).__mro__
            if "_try_read_landed_frame" in cls.__dict__
        ),
        None,
    )
    if not callable(poll_method):
        if before_probe is not None and (probe := read_tm_ajax_probe(client)) is not None:
            if has_tm_ajax_progressed(before_probe, probe)[0]:
                return _read_in_place_html(client), False, _extract_probe_win_hint(before_probe, probe)
        try:
            after = client._wait_frame_ready("F_Hauptframe", expected_action="internalTransmitter", nav_token=nav_token)
            return (after if isinstance(after, str) else ""), False, ""
        except AttributeError:
            return _read_in_place_html(client), False, ""
        except SELENIUM_NAV_ERRORS:
            return "", True, ""

    step = max(0.02, float(poll_s))

    def _step() -> tuple[bool, tuple[str, bool, str] | None]:
        assert callable(poll_method)
        landed = poll_method(client, "F_Hauptframe", "internalTransmitter", nav_token=nav_token)
        if isinstance(landed, str) and landed:
            return True, (landed, False, "")
        if before_probe is not None and (probe := read_tm_ajax_probe(client)) is not None:
            progressed, settled = has_tm_ajax_progressed(before_probe, probe)
            if progressed:
                for _ in range(3):
                    if settled:
                        break
                    eff_sleep(min(step, 0.25))
                    nxt = read_tm_ajax_probe(client)
                    if nxt is not None:
                        probe = nxt
                        _, settled = has_tm_ajax_progressed(before_probe, probe)
                return True, (_read_in_place_html(client), False, _extract_probe_win_hint(before_probe, probe))
        return False, None

    res, timed_out = run_bounded_poll(
        _step,
        timeout_s=timeout_s,
        poll_s=poll_s,
        min_timeout_s=0.5,
        max_timeout_s=WAIT_FRAME_MAX_TIMEOUT_SECONDS,
        min_poll_s=0.02,
        wait_label="transmitter.ajax_confirm",
        clock_fn=eff_monotonic,
        sleep_fn=eff_sleep,
        emit_timeout_event=True,
    )
    if not timed_out and res is not None:
        return res
    return "", True, ""


__all__ = [
    "has_tm_ajax_progressed",
    "read_tm_ajax_probe",
    "wait_for_tm_ajax_or_reload",
]
